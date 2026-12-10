import secrets

from django.db import transaction
from django.utils import timezone
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission
from apps.door import services as door
from apps.core.tenancy import TenantContextMixin, resolve_tenant
from apps.payments import services
from apps.payments.models import PaymentInstruction

from . import services as member_services
from .models import Member, MembershipPlan
from .serializers import MemberSerializer, MyMemberSerializer, PlanSerializer

# Days before the deadline that the payment request opens, by cycle.
ASK_DAYS = {"daily": 0, "weekly": 2, "monthly": 5, "quarterly": 7, "yearly": 14}


class PlanViewSet(TenantContextMixin, viewsets.ModelViewSet):
    module = "plans"
    permission_classes = [ModulePermission]
    serializer_class = PlanSerializer
    queryset = MembershipPlan.objects.all()

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action != "list":
            return qs
        # Membership plans by default; the Plans page asks for both kinds.
        kind = self.request.query_params.get("kind", "member")
        if kind == "walkin":
            return qs.filter(walkin_hours__isnull=False)
        return qs if kind == "all" else qs.filter(walkin_hours__isnull=True)

    @transaction.atomic
    def perform_destroy(self, plan):
        # Only deleted members may still point here; living ones keep protecting the plan.
        Member.everyone.filter(plan=plan, deleted_at__isnull=False).update(plan=None)
        plan.delete()


def evaluation_json(ev):
    return ev.timeline | {"blocked": ev.blocked, "required": ev.required}


class MemberViewSet(TenantContextMixin, viewsets.ModelViewSet):
    module = "members"
    permission_classes = [ModulePermission]
    serializer_class = MemberSerializer
    queryset = Member.objects.select_related("plan", "user", "assigned_trainer")
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    action_map = {"payment_status": "view", "issue_credentials": "edit", "reset_password": "edit", "assign_trainer": "edit"}

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("assigned_trainer", "").isdigit():
            qs = qs.filter(assigned_trainer_id=p["assigned_trainer"])
        if p.get("q"):
            q = p["q"]
            qs = qs.filter(full_name__icontains=q) | qs.filter(phone__icontains=q)
        return qs

    @transaction.atomic
    def perform_create(self, serializer):
        tenant = self.get_request_tenant()
        first_payment = serializer.validated_data.pop("first_payment", None)
        plan = serializer.validated_data.get("plan")
        member = serializer.save(
            tenant=tenant, registered_by=self.request.user,
            joined_on=serializer.validated_data.get("joined_on") or timezone.localdate(),
            machine_id=tenant.allocate_machine_id(),
        )
        if plan is not None:
            PaymentInstruction.objects.create(
                tenant=tenant, member=member, billing_cycle=plan.cycle, amount=plan.price,
                is_prepayment=True, start_ask_days=ASK_DAYS.get(plan.cycle, 3),
            )
        if first_payment:
            services.record_first_payment(
                member, method=first_payment["method"], reference=first_payment.get("reference"),
                user=self.request.user,
            )
        door.refresh_subject(member)
        record(self.request.user, "member.registered", tenant=tenant, entity="member", entity_id=member.id)

    def perform_update(self, serializer):
        old = serializer.instance.status
        member = serializer.save()
        door.refresh_subject(member)
        if old != member.status:
            record(self.request.user, "member.status_changed", tenant=member.tenant, entity="member",
                   entity_id=member.id, old=old, new=member.status)

    def perform_destroy(self, member):
        member_services.delete_member(member, by=self.request.user)

    @action(detail=True, methods=["get"], url_path="payment-status")
    def payment_status(self, request, pk=None):
        member = self.get_object()
        ev, req = services.sync_request(member)
        return Response({"status": evaluation_json(ev), "request_id": req.id if req else None})

    @action(detail=True, methods=["post"], url_path="assign-trainer")
    def assign_trainer(self, request, pk=None):
        """Body {trainer: <user id>|null}. Manager and receptionist assign an employee trainer."""
        member = self.get_object()
        trainer_id = request.data.get("trainer")
        trainer = None
        if trainer_id not in (None, ""):
            trainer = User.objects.filter(pk=trainer_id, tenant=member.tenant, role=R.EMPLOYEE_TRAINER,
                                          is_active=True).first()
            if trainer is None:
                raise ValidationError({"trainer": "Choose an active employee trainer of this branch."})
        member.assigned_trainer = trainer
        member.save(update_fields=["assigned_trainer", "updated_at"])
        record(request.user, "member.trainer_assigned", tenant=member.tenant, entity="member",
               entity_id=member.id, trainer=trainer.id if trainer else None)
        return Response(MemberSerializer(member).data)

    @action(detail=True, methods=["post"], url_path="issue-credentials")
    def issue_credentials(self, request, pk=None):
        member = self.get_object()
        if member.user_id:
            raise ValidationError("This member already has a login.")
        username = member.phone
        if User.objects.filter(username__iexact=username).exists():
            raise ValidationError({"username": "This phone number is already used as a login."})
        password = request.data.get("password") or secrets.token_urlsafe(6)
        user = User(username=username, role=R.MEMBER, tenant=member.tenant, phone=member.phone,
                    first_name=member.full_name, must_change_password=True)
        user.set_password(password)
        user.save()
        member.user = user
        member.save(update_fields=["user", "updated_at"])
        # The temporary password is shown once, here, and never stored in clear.
        return Response({"username": username, "temporary_password": password})

    @action(detail=True, methods=["post"], url_path="reset-password")
    def reset_password(self, request, pk=None):
        """Gives a member who forgot their password a new temporary one, shown once."""
        member = self.get_object()
        user = member.user
        if user is None:
            raise ValidationError("This member has no login yet. Issue one first.")
        password = secrets.token_urlsafe(6)
        user.set_password(password)
        user.must_change_password = True
        user.save()
        record(request.user, "member.password_reset", tenant=member.tenant, entity="member", entity_id=member.id)
        return Response({"username": user.username, "temporary_password": password})


class MyMemberView(APIView):
    """gym-client: the signed-in member's own profile."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        member = getattr(request.user, "member_profile", None)
        if member is None:
            raise NotFound("No member profile is linked to this login.")
        ev, _ = services.sync_request(member)
        data = MyMemberSerializer(member).data
        data["payment"] = evaluation_json(ev)
        return Response(data)


class TrainerListView(APIView):
    """`GET /trainers/` - the branch's active employee trainers (for the assign dropdown)."""

    permission_classes = [ModulePermission]
    module = "members"

    def get(self, request):
        tenant = resolve_tenant(request)
        rows = User.objects.filter(tenant=tenant, role=R.EMPLOYEE_TRAINER, is_active=True).order_by("first_name",
                                                                                                    "username")
        return Response([{"id": u.id, "name": u.display_name, "phone": u.phone,
                          "clients": u.assigned_members.filter(status="active").count(),
                          "email": u.email, "gender": u.gender, "specialty": u.specialty,
                          "years_experience": u.years_experience, "photo_url": u.photo_url,
                          "certifications": u.certifications,
                          "machine_id": u.machine_id, "biometric_consent": u.biometric_consent,
                          "joined_on": timezone.localtime(u.date_joined).date().isoformat()} for u in rows])
