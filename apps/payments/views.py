from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission, effective_base_role
from apps.core.tenancy import TenantContextMixin
from apps.door import services as door
from apps.link.events import emit
from apps.members.views import evaluation_json
from apps.notifications import services as notifications

from . import services
from .models import BankAccount, PaymentInstruction, PaymentRequest, WalkIn
from .serializers import (ApproveSerializer, BankAccountSerializer, GenerateSerializer, InstructionSerializer,
                          PaymentRequestSerializer, RejectSerializer, SubmitSerializer, WalkInSerializer)


class BankAccountViewSet(TenantContextMixin, viewsets.ModelViewSet):
    """Entered by the manager; shown to members and freelancers who need to pay."""

    module = "bank_accounts"
    permission_classes = [ModulePermission]
    serializer_class = BankAccountSerializer
    queryset = BankAccount.objects.all()

    def perform_create(self, serializer):
        obj = serializer.save(tenant=self.get_request_tenant())
        record(self.request.user, "bank_account.created", entity="bank_account", entity_id=obj.id,
               tenant=obj.tenant, bank=obj.bank)

    def perform_update(self, serializer):
        obj = serializer.save()
        record(self.request.user, "bank_account.updated", entity="bank_account", entity_id=obj.id,
               tenant=obj.tenant, bank=obj.bank, active=obj.is_active)

    def perform_destroy(self, instance):
        # Payments keep the reference they were paid with, not a link to the account, so deleting is safe.
        record(self.request.user, "bank_account.deleted", entity="bank_account", entity_id=instance.id,
               tenant=instance.tenant, bank=instance.bank, account_number=instance.account_number)
        instance.delete()


class InstructionViewSet(TenantContextMixin, viewsets.ModelViewSet):
    module = "instructions"
    permission_classes = [ModulePermission]
    serializer_class = InstructionSerializer
    queryset = PaymentInstruction.objects.select_related("member").prefetch_related("periods")
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset().filter(member__isnull=False)  # freelancers: /api/freelancers/
        if self.request.query_params.get("member"):
            qs = qs.filter(member_id=self.request.query_params["member"])
        return qs

    def perform_create(self, serializer):
        obj = serializer.save()
        record(self.request.user, "instruction.created", entity="instruction", entity_id=obj.id,
               tenant=obj.tenant, member=obj.member_id)
        door.refresh_subject(obj.member)

    def perform_update(self, serializer):
        obj = serializer.save()
        record(self.request.user, "instruction.updated", entity="instruction", entity_id=obj.id,
               tenant=obj.tenant, member=obj.member_id, amount=obj.amount)
        door.refresh_subject(obj.member)


def _after_payment_change(req: PaymentRequest, kind: str):
    """Door state and the trainer system both depend on payment decisions."""
    subject = req.member or req.freelancer
    door.refresh_subject(subject)
    notifications.payment_decided(req)
    if req.freelancer_id:
        emit(req.tenant, kind, req.freelancer.trainer_ref, request_id=req.id,
             period_start=req.period_start, period_end=req.period_end, amount=req.amount_due,
             status=req.status)


class PaymentRequestViewSet(TenantContextMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                            viewsets.GenericViewSet):
    """The receptionist's approval queue (members and freelance trainers). Only
    receptionists may approve or reject."""

    module = "payments"
    permission_classes = [ModulePermission]
    serializer_class = PaymentRequestSerializer
    queryset = PaymentRequest.objects.select_related("member", "freelancer", "instruction", "decided_by")
    action_map = {"approve": "approve", "reject": "approve", "generate": "create", "submit": "edit"}

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("member"):
            qs = qs.filter(member_id=p["member"])
        if p.get("freelancer"):
            qs = qs.filter(freelancer_id=p["freelancer"])
        if p.get("subject") in ("member", "freelancer"):
            qs = qs.filter(**{f"{p['subject']}__isnull": False})
        return qs

    @action(detail=False, methods=["post"])
    def generate(self, request):
        """Open the due request for a member or freelancer if the engine says one is open."""
        ser = GenerateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        subject = ser.validated_data.get("member") or ser.validated_data.get("freelancer")
        if subject.tenant_id != self.get_request_tenant().id:
            raise ValidationError("Unknown member or freelancer for this branch.")
        ev, req = services.sync_request(subject)
        return Response({"status": evaluation_json(ev),
                         "request": PaymentRequestSerializer(req).data if req else None})

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        """The receptionist records a reference the payer gave in person."""
        return _submit(self.get_object(), request.data, request.user)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def approve(self, request, pk=None):
        req = PaymentRequest.objects.select_for_update().get(pk=self.get_object().pk)
        if req.status == PaymentRequest.Status.APPROVED:
            raise ValidationError("This payment is already approved.")
        ser = ApproveSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        method = ser.validated_data.get("method") or req.method
        if method not in ("cash", "telebirr", "cbe"):
            raise ValidationError({"method": "Choose how it was paid."})
        ref = services.normalize_reference(ser.validated_data.get("reference")) or req.reference
        if method != "cash" and not ref:
            raise ValidationError({"reference": "A reference number is required for Telebirr and CBE."})
        services.check_reference_free(ref if method != "cash" else None, exclude=req)
        try:
            with transaction.atomic():
                req.method = method
                req.reference = ref if method != "cash" else None
                req.status = PaymentRequest.Status.APPROVED
                req.decided_by = request.user
                req.decided_at = timezone.now()
                req.submitted_at = req.submitted_at or timezone.now()
                req.save()
        except IntegrityError:
            raise ValidationError({"reference": "This reference number was already used."})
        record(request.user, "payment.approved", tenant=req.tenant, entity="payment_request",
               entity_id=req.id, amount=req.amount_due, method=method, reference=req.reference,
               subject=req.subject_type, customized=req.customized_amount)
        _after_payment_change(req, "payment_approved")
        return Response(PaymentRequestSerializer(req).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def reject(self, request, pk=None):
        req = PaymentRequest.objects.select_for_update().get(pk=self.get_object().pk)
        if req.status == PaymentRequest.Status.APPROVED:
            raise ValidationError("An approved payment cannot be rejected.")
        ser = RejectSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        req.rejected_reference = req.reference or req.rejected_reference
        req.reference = None
        req.status = PaymentRequest.Status.REJECTED
        req.decision_note = ser.validated_data.get("note", "")
        req.decided_by = request.user
        req.decided_at = timezone.now()
        req.save()
        record(request.user, "payment.rejected", tenant=req.tenant, entity="payment_request",
               entity_id=req.id, note=req.decision_note)
        _after_payment_change(req, "payment_rejected")
        return Response(PaymentRequestSerializer(req).data)


def _submit(req, data, actor):
    if req.status not in (PaymentRequest.Status.DUE, PaymentRequest.Status.REJECTED):
        raise ValidationError("This payment cannot be submitted now.")
    ser = SubmitSerializer(data=data)
    ser.is_valid(raise_exception=True)
    ref = services.normalize_reference(ser.validated_data["reference"])
    services.check_reference_free(ref, exclude=req)
    try:
        with transaction.atomic():
            req.method = ser.validated_data["method"]
            req.reference = ref
            req.status = PaymentRequest.Status.SUBMITTED
            req.submitted_at = timezone.now()
            req.save()
    except IntegrityError:
        raise ValidationError({"reference": "This reference number was already used."})
    record(actor, "payment.submitted", tenant=req.tenant, entity="payment_request", entity_id=req.id,
           method=req.method, reference=ref)
    return Response(PaymentRequestSerializer(req).data)


class WalkInViewSet(TenantContextMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                    mixins.CreateModelMixin, mixins.UpdateModelMixin, mixins.DestroyModelMixin,
                    viewsets.GenericViewSet):
    """Daily payers at the desk. Created already approved by the receptionist and
    valid for 24 hours; the receptionist admits them manually, and can correct or
    delete a pass while it is still valid."""

    module = "walkins"
    permission_classes = [ModulePermission]
    serializer_class = WalkInSerializer
    queryset = WalkIn.objects.select_related("approved_by")

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.query_params.get("valid") == "1":
            qs = qs.filter(valid_until__gt=timezone.now())
        if self.request.query_params.get("date"):
            qs = qs.filter(valid_from__date=self.request.query_params["date"])
        return qs

    def _desk_only(self):
        user = self.request.user
        if effective_base_role(user) != R.RECEPTIONIST and user.role != R.APEX_ADMIN:
            raise ValidationError("Only the receptionist records walk-ins.")

    def _open_pass(self):
        """A pass that has ended is part of the takings and is left as it was."""
        self._desk_only()
        walk = self.get_object()
        if walk.valid_until <= timezone.now():
            raise ValidationError("This pass has ended and can no longer be changed.")
        return walk

    def update(self, request, *args, **kwargs):
        walk = self._open_pass()
        ser = self.get_serializer(walk, data=request.data, partial=kwargs.pop("partial", False))
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        method = d.get("method", walk.method)
        ref = None if method == "cash" else services.normalize_reference(d.get("reference", walk.reference))
        if method != "cash" and not ref:
            raise ValidationError({"reference": "A reference number is required for Telebirr and CBE."})
        services.check_reference_free(ref, exclude=walk)
        was = {"was_amount": walk.amount, "was_method": walk.method, "was_reference": walk.reference or ""}
        for key in ("full_name", "phone", "amount", "note"):  # the plan and its hours stay as sold
            if key in d:
                setattr(walk, key, d[key])
        walk.method, walk.reference = method, ref
        try:
            with transaction.atomic():
                walk.save()
        except IntegrityError:
            raise ValidationError({"reference": "This reference number was already used."})
        record(request.user, "walkin.updated", tenant=walk.tenant, entity="walkin", entity_id=walk.id,
               amount=walk.amount, method=walk.method, **was)
        return Response(WalkInSerializer(walk).data)

    def destroy(self, request, *args, **kwargs):
        walk = self._open_pass()
        # The audit entry keeps what was removed: it leaves the takings with it.
        record(request.user, "walkin.deleted", tenant=walk.tenant, entity="walkin", entity_id=walk.id,
               amount=walk.amount, method=walk.method, reference=walk.reference or "", name=walk.full_name)
        walk.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def create(self, request, *args, **kwargs):
        self._desk_only()
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        plan = d.get("plan")
        if not plan or not plan.walkin_hours or plan.tenant_id != self.get_request_tenant().id:
            raise ValidationError({"plan": "Choose one of the walk-in plans."})
        if not plan.is_active:
            raise ValidationError({"plan": "This walk-in plan is paused."})
        ref = services.normalize_reference(d.get("reference"))
        if d["method"] != "cash" and not ref:
            raise ValidationError({"reference": "A reference number is required for Telebirr and CBE."})
        services.check_reference_free(ref if d["method"] != "cash" else None)
        now = timezone.now()
        try:
            walk = WalkIn.objects.create(
                tenant=self.get_request_tenant(), full_name=d.get("full_name", ""), phone=d.get("phone", ""),
                amount=plan.price, method=d["method"], reference=ref if d["method"] != "cash" else None,
                approved_by=request.user, valid_from=now, valid_until=now + timedelta(hours=plan.walkin_hours),
                note=d.get("note", ""), plan=plan, plan_name=plan.name, hours=plan.walkin_hours)
        except IntegrityError:
            raise ValidationError({"reference": "This reference number was already used."})
        record(request.user, "walkin.recorded", tenant=walk.tenant, entity="walkin", entity_id=walk.id,
               amount=walk.amount, method=walk.method)
        return Response(WalkInSerializer(walk).data, status=status.HTTP_201_CREATED)


# --- gym-client: a member's own payments --------------------------------------------


def _my_member(request):
    member = getattr(request.user, "member_profile", None)
    if member is None or request.user.role != R.MEMBER:
        raise NotFound("No member profile is linked to this login.")
    return member


class MyPaymentRequestViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = PaymentRequestSerializer

    def get_queryset(self):
        member = _my_member(self.request)
        return PaymentRequest.objects.filter(member=member).select_related("member", "freelancer", "instruction")

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        return _submit(self.get_object(), request.data, request.user)


class MyBankAccountsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        member = _my_member(request)
        accounts = BankAccount.shown_to(member.tenant, "members")
        return Response(BankAccountSerializer(accounts, many=True).data)
