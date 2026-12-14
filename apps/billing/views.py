from django.db import transaction
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission

from . import services
from .models import ApexInvoice, ApexPayment
from .serializers import CreatePaymentSerializer, InvoiceSerializer, PaymentSerializer


def _scope(qs, user, tenant_path: str, group_path: str, request):
    """Apex sees all; owners their group's branches; managers their branch."""
    if user.role == R.APEX_ADMIN:
        tenant = request.query_params.get("tenant")
        return qs.filter(**{tenant_path: tenant}) if tenant else qs
    if user.role == R.OWNER:
        qs = qs.filter(**{group_path: user.owner_group_id})
        tenant = request.query_params.get("tenant")
        return qs.filter(**{tenant_path: tenant}) if tenant else qs
    return qs.filter(**{tenant_path: user.tenant_id})


class InvoiceViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Yearly and setup invoices. Visible even when the branch is locked, so it
    can pay its way out."""

    module = "apex"
    permission_classes = [ModulePermission]
    serializer_class = InvoiceSerializer
    queryset = ApexInvoice.objects.select_related("tenant")
    allow_when_locked = True

    def get_queryset(self):
        qs = _scope(super().get_queryset(), self.request.user, "tenant_id", "tenant__owner_group_id", self.request)
        if self.request.user.role != R.APEX_ADMIN:
            # Illustration branches never pay: their owner and manager are not shown open invoices.
            qs = qs.exclude(tenant__is_illustration=True, status__in=["due", "overdue"])
        p = self.request.query_params
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("kind"):
            qs = qs.filter(kind=p["kind"])
        return qs


class PaymentViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                     viewsets.GenericViewSet):
    """Owners pay one, several or all branches in one transfer; managers pay their
    own. Only apex approves."""

    module = "apex"
    permission_classes = [ModulePermission]
    queryset = ApexPayment.objects.prefetch_related("lines__invoice__tenant").select_related("paid_by")
    allow_when_locked = True
    action_map = {"approve": "approve", "reject": "approve"}

    def get_serializer_class(self):
        return CreatePaymentSerializer if self.action == "create" else PaymentSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        if user.role == R.APEX_ADMIN:
            pass
        elif user.role == R.OWNER:
            qs = qs.filter(lines__invoice__tenant__owner_group_id=user.owner_group_id).distinct()
        else:
            qs = qs.filter(lines__invoice__tenant_id=user.tenant_id).distinct()
        if self.request.query_params.get("status"):
            qs = qs.filter(status=self.request.query_params["status"])
        return qs

    def create(self, request, *args, **kwargs):
        ser = CreatePaymentSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        payment = ser.save()
        return Response(PaymentSerializer(payment).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def approve(self, request, pk=None):
        payment = ApexPayment.objects.select_for_update().get(pk=self.get_object().pk)
        if payment.status != ApexPayment.Status.SUBMITTED:
            raise ValidationError("This payment was already decided.")
        payment.status = ApexPayment.Status.APPROVED
        payment.decided_by, payment.decided_at = request.user, timezone.now()
        payment.save()
        services.settle_payment(payment)
        record(request.user, "apex_payment.approved", entity="apex_payment", entity_id=payment.id,
               total=payment.total_amount)
        return Response(PaymentSerializer(payment).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def reject(self, request, pk=None):
        payment = ApexPayment.objects.select_for_update().get(pk=self.get_object().pk)
        if payment.status != ApexPayment.Status.SUBMITTED:
            raise ValidationError("This payment was already decided.")
        payment.status = ApexPayment.Status.REJECTED
        payment.decision_note = str(request.data.get("note", ""))[:240]
        payment.decided_by, payment.decided_at = request.user, timezone.now()
        payment.save()
        services.release_payment(payment)
        record(request.user, "apex_payment.rejected", entity="apex_payment", entity_id=payment.id)
        return Response(PaymentSerializer(payment).data)
