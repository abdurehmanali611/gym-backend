"""Public gym self-registration with a setup payment, and apex's approval of it."""
from django.contrib.auth import password_validation
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.billing.models import ApexInvoice, ApexPayment, ApexPaymentLine
from apps.billing.services import ensure_initial_invoices, settle_payment
from apps.core import roles as R
from apps.core.audit import record, reference_in_use
from apps.core.permissions import ModulePermission
from apps.notifications import services as notifications
from apps.payments.services import normalize_reference
from apps.tenants.models import OwnerGroup, Tenant
from apps.tenants.serializers import price_for, validate_modules

from .models import GymSignup


def _quote(modules, member_limit):
    rule = price_for(modules, member_limit)
    if rule is None:
        raise ValidationError({"modules": "No price covers these modules and member limit yet. "
                                          "Change them or contact Apex Solution."})
    return rule


def _check_tin(tin, *, signup=None):
    if not (tin.isdigit() and len(tin) == 10):
        raise ValidationError({"tin": "TIN must be exactly 10 digits."})
    if tin.startswith("000"):
        raise ValidationError({"tin": "TINs starting with 000 are reserved."})
    if Tenant.objects.filter(tin=tin).exists():
        raise ValidationError({"tin": "A gym with this TIN is already registered."})
    waiting = GymSignup.objects.filter(tin=tin, status=GymSignup.Status.PENDING)
    if signup is not None:
        waiting = waiting.exclude(pk=signup.pk)
    if waiting.exists():
        raise ValidationError({"tin": "A request with this TIN is already waiting for approval."})


def _check_username(username, *, signup=None):
    if User.objects.filter(username__iexact=username).exists():
        raise ValidationError({"manager_username": "This username is taken."})
    waiting = GymSignup.objects.filter(manager_username__iexact=username, status=GymSignup.Status.PENDING)
    if signup is not None:
        waiting = waiting.exclude(pk=signup.pk)
    if waiting.exists():
        raise ValidationError({"manager_username": "This username is taken."})


def _check_reference(value, *, signup=None):
    ref = normalize_reference(value)
    if not ref:
        raise ValidationError({"reference": "Enter the transaction reference number."})
    if len(ref) < 4:
        raise ValidationError({"reference": "That reference number is too short."})
    if reference_in_use(ref, exclude=signup):
        raise ValidationError({"reference": "This reference number was already used."})
    return ref


class PaymentInputSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=GymSignup.Method.choices)
    reference = serializers.CharField(max_length=64)


class GymSignupInputSerializer(PaymentInputSerializer):
    gym_name = serializers.CharField(max_length=160)
    branch_name = serializers.CharField(max_length=160)
    is_main = serializers.BooleanField(required=False, default=True)
    tin = serializers.CharField(max_length=10)
    modules = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    member_limit = serializers.IntegerField(min_value=1, max_value=100000)
    logo_url = serializers.URLField(required=False, allow_blank=True, default="")
    manager_username = serializers.CharField(max_length=150, validators=[User.username_validator])
    manager_password = serializers.CharField(min_length=8, max_length=128)
    website = serializers.CharField(required=False, allow_blank=True)  # honeypot: humans leave it empty

    def validate_modules(self, value):
        return validate_modules(value)


class PublicStatusSerializer(serializers.ModelSerializer):
    """What the applicant may see with the token. No password hash, no staff names."""

    class Meta:
        model = GymSignup
        fields = ["token", "status", "gym_name", "branch_name", "is_main", "tin", "modules", "member_limit",
                  "manager_username", "setup_fee", "yearly_fee", "method", "reference",
                  "submitted_at", "decision_note", "decided_at"]


class ApexGymSignupSerializer(serializers.ModelSerializer):
    decided_by_name = serializers.CharField(source="decided_by.display_name", read_only=True, default=None)

    class Meta:
        model = GymSignup
        fields = ["id", "status", "gym_name", "branch_name", "is_main", "tin", "modules", "member_limit",
                  "logo_url", "manager_username", "setup_fee", "yearly_fee", "method",
                  "reference", "submitted_at", "rejected_reference",
                  "decision_note", "decided_at", "decided_by_name", "created_tenant"]


class _Public(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]


class PublicQuoteView(_Public):
    """`GET /public/pricing/quote/?modules=a,b&member_limit=N`: the catalog price, nothing else."""

    throttle_scope = "public_quote"

    def get(self, request):
        modules = validate_modules([m for m in (request.query_params.get("modules") or "").split(",") if m])
        try:
            limit = int(request.query_params.get("member_limit") or 0)
        except ValueError:
            raise ValidationError({"member_limit": "Enter a number."})
        if limit < 1:
            raise ValidationError({"member_limit": "Enter a member limit of at least 1."})
        rule = price_for(modules, limit)
        if rule is None:
            return Response({"detail": "No price covers these modules and member limit yet.",
                             "code": "no_pricing_rule"}, status=status.HTTP_404_NOT_FOUND)
        return Response({"setup_fee": str(rule.setup_fee), "yearly_fee": str(rule.yearly_fee),
                         "total_due": str(rule.setup_fee + rule.yearly_fee), "max_members": rule.max_members})


class PublicGymSignupView(_Public):
    """`POST /public/gym-signups/`: register a gym and send the setup payment reference."""

    throttle_scope = "public_gym_signup"

    @transaction.atomic
    def post(self, request):
        ser = GymSignupInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = dict(ser.validated_data)
        if d.pop("website", ""):
            raise ValidationError("The request could not be accepted.")
        d["tin"] = d["tin"].strip()
        d["manager_username"] = d["manager_username"].strip()
        _check_tin(d["tin"])
        _check_username(d["manager_username"])
        password = d.pop("manager_password")
        try:
            password_validation.validate_password(password, User(username=d["manager_username"]))
        except Exception as exc:
            raise ValidationError({"manager_password": getattr(exc, "messages", [str(exc)])})
        d["reference"] = _check_reference(d["reference"])
        d["modules"] = validate_modules(d.get("modules") or [])
        rule = _quote(d["modules"], d["member_limit"])
        signup = GymSignup.objects.create(manager_password=make_password(password), setup_fee=rule.setup_fee,
                                          yearly_fee=rule.yearly_fee, amount_paid=rule.setup_fee,
                                          submitted_at=timezone.now(), **d)
        notifications.notify_many(notifications.apex_staff(), "new_lead", "New gym sign-up",
                                  f"{signup.gym_name} sent a setup payment for approval.", dedupe_key=None)
        return Response(PublicStatusSerializer(signup).data, status=status.HTTP_201_CREATED)


class PublicGymSignupStatusView(_Public):
    throttle_scope = "public_gym_status"

    def get(self, request, token):
        return Response(PublicStatusSerializer(get_object_or_404(GymSignup, token=token)).data)


class PublicGymSignupPaymentView(_Public):
    """Send the payment details again after a rejection."""

    throttle_scope = "public_gym_signup"

    @transaction.atomic
    def post(self, request, token):
        signup = get_object_or_404(GymSignup.objects.select_for_update(), token=token)
        if signup.status != GymSignup.Status.REJECTED:
            raise ValidationError("Payment details can only be sent again after a rejection.")
        ser = PaymentInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        _check_tin(signup.tin, signup=signup)
        _check_username(signup.manager_username, signup=signup)
        signup.reference = _check_reference(d["reference"], signup=signup)
        signup.method = d["method"]
        rule = _quote(signup.modules, signup.member_limit)
        signup.setup_fee, signup.yearly_fee = rule.setup_fee, rule.yearly_fee
        signup.amount_paid = rule.setup_fee
        signup.status, signup.submitted_at = GymSignup.Status.PENDING, timezone.now()
        signup.decided_by = signup.decided_at = None
        signup.save()
        notifications.notify_many(notifications.apex_staff(), "new_lead", "Gym sign-up payment sent again",
                                  f"{signup.gym_name} sent new payment details.", dedupe_key=None)
        return Response(PublicStatusSerializer(signup).data)


class GymSignupViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Apex only: check the transfer, then approve (creates the gym) or reject with a reason."""

    module = "platform"
    permission_classes = [ModulePermission]
    serializer_class = ApexGymSignupSerializer
    queryset = GymSignup.objects.select_related("decided_by")
    perm_map = {"approve": "approve", "reject": "approve"}

    def get_queryset(self):
        qs = super().get_queryset()
        wanted = self.request.query_params.get("status")
        return qs.filter(status=wanted) if wanted else qs

    def _pending(self):
        signup = GymSignup.objects.select_for_update().get(pk=self.get_object().pk)
        if signup.status != GymSignup.Status.PENDING:
            raise ValidationError("This request was already decided.")
        return signup

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def approve(self, request, pk=None):
        signup = self._pending()
        _check_tin(signup.tin, signup=signup)
        _check_username(signup.manager_username, signup=signup)
        if reference_in_use(signup.reference, exclude=signup):
            raise ValidationError({"reference": "This reference number was already used."})

        group = OwnerGroup.objects.create(name=signup.gym_name)
        tenant = Tenant.objects.create(
            name=signup.branch_name, tin=signup.tin, owner_group=group, is_main=signup.is_main,
            modules=signup.modules, member_limit=signup.member_limit, logo_url=signup.logo_url,
            setup_fee=signup.setup_fee, yearly_fee=signup.yearly_fee, status=Tenant.Status.ACTIVE)
        manager = User(username=signup.manager_username, role=R.MANAGER, tenant=tenant,
                       must_change_password=False)
        manager.password = signup.manager_password
        manager.save()

        ensure_initial_invoices(tenant)
        # The applicant pays the setup fee now; the first yearly fee falls due at the end of that year.
        yearly = tenant.apex_invoices.filter(kind=ApexInvoice.Kind.YEARLY).first()
        if yearly and yearly.period_end:
            yearly.due_date = yearly.period_end
            yearly.save(update_fields=["due_date", "updated_at"])
        setup = tenant.apex_invoices.filter(kind=ApexInvoice.Kind.SETUP).first()
        signup.status = GymSignup.Status.APPROVED
        signup.decided_by, signup.decided_at = request.user, timezone.now()
        signup.created_tenant = tenant
        signup.save()
        if setup:
            payment = ApexPayment.objects.create(
                paid_by=manager, owner_group=group, method=signup.method, reference=signup.reference,
                total_amount=setup.amount, status=ApexPayment.Status.APPROVED,
                decided_by=request.user, decided_at=signup.decided_at, decision_note="Gym sign-up")
            ApexPaymentLine.objects.create(payment=payment, invoice=setup, amount=setup.amount)
            settle_payment(payment)
        record(request.user, "gym_signup.approved", tenant=tenant, entity="gym_signup", entity_id=signup.id)
        return Response(ApexGymSignupSerializer(signup).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def reject(self, request, pk=None):
        signup = self._pending()
        note = str(request.data.get("note", "")).strip()[:240]
        if not note:
            raise ValidationError({"note": "Say why, so the gym can fix it."})
        signup.status, signup.decision_note = GymSignup.Status.REJECTED, note
        signup.rejected_reference = signup.reference
        signup.decided_by, signup.decided_at = request.user, timezone.now()
        signup.save()
        record(request.user, "gym_signup.rejected", entity="gym_signup", entity_id=signup.id, reason=note)
        return Response(ApexGymSignupSerializer(signup).data)
