"""Link API: the trainer system talks to the gym backend here (server to server)."""
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.audit import record
from apps.door import services as door
from apps.freelancers.models import FreelanceClient, FreelanceTrainer
from apps.members.serializers import same_number
from apps.members.views import evaluation_json
from apps.payments import services as pay
from apps.payments.models import BankAccount, PaymentRequest
from apps.payments.serializers import BankAccountSerializer, PaymentRequestSerializer
from apps.tenants.models import Tenant

from .auth import IsLink, LinkAuthentication
from .events import emit
from .models import LinkEvent


class LinkView(APIView):
    authentication_classes = [LinkAuthentication]
    permission_classes = [IsLink]


class TenantPending(APIException):
    """The branch exists but apex has not activated it: say so, instead of a 404 that reads as "not linked"."""

    status_code = 409
    default_detail = "This gym is registered but not active yet. Try again once the platform activates it."
    default_code = "tenant_pending"


def _tenant(tin) -> Tenant:
    tenant = Tenant.objects.filter(tin=str(tin or "")).first()
    if tenant is None:
        raise NotFound("No branch with this TIN.")
    if tenant.status == Tenant.Status.PENDING:
        raise TenantPending()
    return tenant


def _trainer(tenant, trainer_ref) -> FreelanceTrainer:
    trainer = FreelanceTrainer.objects.filter(tenant=tenant, trainer_ref=trainer_ref).first()
    if trainer is None:
        raise NotFound("This trainer is not registered at this branch.")
    return trainer


class TenantByTinView(LinkView):
    """Is this TIN one of our gym branches? Returns found=false for strangers."""

    def get(self, request, tin):
        tenant = Tenant.objects.filter(tin=tin).first()
        if tenant is None:
            return Response({"found": False})
        return Response({"found": True, "name": tenant.name, "tin": tenant.tin, "city": tenant.city,
                         "address": tenant.address, "status": tenant.status})


class TenantBankAccountsView(LinkView):
    def get(self, request, tin):
        tenant = _tenant(tin)
        accounts = BankAccount.objects.filter(tenant=tenant, is_active=True)
        return Response(BankAccountSerializer(accounts, many=True).data)


class ClaimView(LinkView):
    """A freelance trainer says "I work at this gym". Creates a pending request
    the receptionist must accept, or activates a trainer the receptionist already
    registered (matched by phone)."""

    @transaction.atomic
    def post(self, request):
        d = request.data
        for f in ("tin", "trainer_ref", "full_name", "phone"):
            if not str(d.get(f, "")).strip():
                raise ValidationError({f: "This field is required."})
        tenant = _tenant(d["tin"])
        ref, phone = str(d["trainer_ref"]), str(d["phone"]).strip()
        trainer = FreelanceTrainer.objects.filter(tenant=tenant, trainer_ref=ref).first()
        if trainer is None:
            trainer = FreelanceTrainer.objects.filter(tenant=tenant, phone__in=same_number(phone), trainer_ref__isnull=True).first()
            if trainer is not None:
                trainer.trainer_ref = ref
                trainer.save(update_fields=["trainer_ref", "updated_at"])
                if trainer.link_status == "active":
                    emit(tenant, "link_activated", ref, status="active")
        if trainer is None:
            if FreelanceTrainer.objects.filter(tenant=tenant, phone__in=same_number(phone)).exists():
                raise ValidationError({"phone": "Another trainer is registered with this phone number here."})
            trainer = FreelanceTrainer.objects.create(
                tenant=tenant, trainer_ref=ref, full_name=str(d["full_name"])[:160], phone=phone,
                link_status="pending", status="inactive", joined_on=timezone.localdate())
            record(None, "freelancer.claimed", tenant=tenant, entity="freelancer", entity_id=trainer.id,
                   trainer_ref=ref)
        return Response(_trainer_state(trainer), status=status.HTTP_200_OK)


def _trainer_state(trainer):
    return {"link_status": trainer.link_status, "status": trainer.status, "machine_id": trainer.machine_id,
            "tin": trainer.tenant.tin, "gym": trainer.tenant.name}


class TrainerPaymentsView(LinkView):
    """GET ?tin= : the trainer's current payment state at one gym, with the open
    request (created if the engine says one is due) and the gym's bank accounts."""

    def get(self, request, trainer_ref):
        tenant = _tenant(request.query_params.get("tin"))
        trainer = _trainer(tenant, trainer_ref)
        body = _trainer_state(trainer)
        if trainer.link_status != "active":
            return Response({**body, "status_detail": None, "requests": [], "bank_accounts": []})
        ev, _ = pay.sync_request(trainer)
        reqs = trainer.payment_requests.order_by("-due_date", "-id")[:12]
        accounts = BankAccount.objects.filter(tenant=tenant, is_active=True)
        return Response({**body, "status_detail": evaluation_json(ev),
                         "requests": PaymentRequestSerializer(reqs, many=True).data,
                         "bank_accounts": BankAccountSerializer(accounts, many=True).data})


class TrainerSubmitView(LinkView):
    """POST {tin, method, reference}: the trainer reports a transfer; the gym
    receptionist then approves or rejects it."""

    def post(self, request, trainer_ref, request_id):
        tenant = _tenant(request.data.get("tin"))
        trainer = _trainer(tenant, trainer_ref)
        req = PaymentRequest.objects.filter(pk=request_id, freelancer=trainer).first()
        if req is None:
            raise NotFound("Unknown payment request.")
        from apps.payments.views import _submit  # reuse the member flow
        return _submit(req, request.data, None)


class FreelanceClientView(LinkView):
    """PUT: create or update a trainer's client and (once) allocate their machine ID.
    DELETE ?tin=: deactivate. IDs are never reused."""

    @transaction.atomic
    def put(self, request, source_ref):
        d = request.data
        tenant = _tenant(d.get("tin"))
        trainer = _trainer(tenant, str(d.get("trainer_ref", "")))
        if trainer.link_status != "active":
            return Response({"detail": "This trainer is not active at this branch yet.", "code": "not_linked"},
                            status=status.HTTP_409_CONFLICT)
        name = str(d.get("full_name", "")).strip()
        if not name:
            raise ValidationError({"full_name": "This field is required."})
        st = d.get("status", "active")
        if st not in ("active", "inactive"):
            raise ValidationError({"status": "Use active or inactive."})
        client = FreelanceClient.objects.filter(tenant=tenant, source_ref=str(source_ref)).first()
        if client is None:
            client = FreelanceClient.objects.create(
                tenant=tenant, trainer=trainer, source_ref=str(source_ref), full_name=name[:160], status=st,
                machine_id=tenant.allocate_machine_id())
        else:
            client.trainer, client.full_name, client.status = trainer, name[:160], st
            client.save()
        ident = door.sync_identity(client)
        record(None, "freelance_client.synced", tenant=tenant, entity="freelance_client", entity_id=client.id)
        return Response({"machine_id": client.machine_id, "status": client.status,
                         "allowed": ident.allowed if ident else False})

    @transaction.atomic
    def delete(self, request, source_ref):
        tenant = _tenant(request.query_params.get("tin"))
        client = FreelanceClient.objects.filter(tenant=tenant, source_ref=str(source_ref)).first()
        if client is None:
            raise NotFound("Unknown client.")
        client.status = "inactive"
        client.save(update_fields=["status", "updated_at"])
        door.sync_identity(client)
        return Response(status=status.HTTP_204_NO_CONTENT)


class EventsView(LinkView):
    """GET ?after=<id>&trainer_ref=<ref>: events for the trainer system (pull)."""

    def get(self, request):
        qs = LinkEvent.objects.filter(id__gt=int(request.query_params.get("after") or 0))
        if request.query_params.get("trainer_ref"):
            qs = qs.filter(trainer_ref=request.query_params["trainer_ref"])
        rows = list(qs[:200])
        return Response({"events": [{"id": e.id, "kind": e.kind, "trainer_ref": e.trainer_ref,
                                     "payload": e.payload, "created_at": e.created_at} for e in rows]})


class EventsAckView(LinkView):
    def post(self, request):
        ids = request.data.get("ids")
        if not isinstance(ids, list):
            raise ValidationError({"ids": "Send a list of event ids."})
        n = LinkEvent.objects.filter(id__in=ids, delivered_at__isnull=True).update(delivered_at=timezone.now())
        return Response({"acknowledged": n})
