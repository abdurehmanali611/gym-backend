from decimal import Decimal

from django.db import IntegrityError, transaction
from rest_framework import serializers

from apps.core import roles as R
from apps.core.audit import record, reference_in_use
from apps.payments.services import normalize_reference

from .models import ApexInvoice, ApexPayment, ApexPaymentLine


class InvoiceSerializer(serializers.ModelSerializer):
    tenant_name = serializers.CharField(source="tenant.name", read_only=True)
    tenant_tin = serializers.CharField(source="tenant.tin", read_only=True)

    class Meta:
        model = ApexInvoice
        fields = ["id", "tenant", "tenant_name", "tenant_tin", "kind", "amount", "period_start",
                  "period_end", "due_date", "status", "paid_at"]


class PaymentLineSerializer(serializers.ModelSerializer):
    tenant = serializers.IntegerField(source="invoice.tenant_id", read_only=True)
    tenant_name = serializers.CharField(source="invoice.tenant.name", read_only=True)
    kind = serializers.CharField(source="invoice.kind", read_only=True)

    class Meta:
        model = ApexPaymentLine
        fields = ["invoice", "tenant", "tenant_name", "kind", "amount"]


class PaymentSerializer(serializers.ModelSerializer):
    lines = PaymentLineSerializer(many=True, read_only=True)
    paid_by_name = serializers.CharField(source="paid_by.username", read_only=True, default=None)
    paid_by_role = serializers.CharField(source="paid_by.role", read_only=True, default=None)

    class Meta:
        model = ApexPayment
        fields = ["id", "method", "reference", "total_amount", "status", "paid_by_name", "paid_by_role",
                  "decision_note", "decided_at", "created_at", "lines"]


class CreatePaymentSerializer(serializers.Serializer):
    invoice_ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)
    method = serializers.ChoiceField(choices=["cash", "telebirr", "cbe"])
    reference = serializers.CharField(max_length=64, required=False, allow_blank=True)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)

    def validate(self, attrs):
        user = self.context["request"].user
        ids = sorted(set(attrs["invoice_ids"]))
        invoices = list(ApexInvoice.objects.select_related("tenant").filter(pk__in=ids))
        if len(invoices) != len(ids):
            raise serializers.ValidationError({"invoice_ids": "Unknown invoice."})
        for inv in invoices:
            allowed = (
                (user.role == R.OWNER and inv.tenant.owner_group_id == user.owner_group_id)
                or (user.role == R.MANAGER and inv.tenant_id == user.tenant_id)
            )
            if not allowed:
                raise serializers.ValidationError({"invoice_ids": f"You cannot pay for {inv.tenant.name}."})
            if inv.status not in (ApexInvoice.Status.DUE, ApexInvoice.Status.OVERDUE):
                raise serializers.ValidationError(
                    {"invoice_ids": f"Invoice {inv.id} is {inv.status}; it cannot be paid again."})
        total = sum((i.amount for i in invoices), Decimal("0"))
        if attrs["amount"] != total:
            raise serializers.ValidationError(
                {"amount": f"The amount must equal the sum of the selected invoices ({total})."})
        ref = normalize_reference(attrs.get("reference"))
        if attrs["method"] != "cash" and not ref:
            raise serializers.ValidationError({"reference": "A reference number is required for Telebirr and CBE."})
        if reference_in_use(ref):
            raise serializers.ValidationError({"reference": "This reference number was already used."})
        attrs["invoices"], attrs["total"], attrs["ref"] = invoices, total, ref
        return attrs

    @transaction.atomic
    def create(self, validated):
        user = self.context["request"].user
        try:
            payment = ApexPayment.objects.create(
                paid_by=user, owner_group=user.owner_group, method=validated["method"],
                reference=validated["ref"], total_amount=validated["total"])
        except IntegrityError:
            raise serializers.ValidationError({"reference": "This reference number was already used."})
        for inv in validated["invoices"]:
            ApexPaymentLine.objects.create(payment=payment, invoice=inv, amount=inv.amount)
            inv.status = ApexInvoice.Status.SUBMITTED
            inv.save(update_fields=["status", "updated_at"])
        record(user, "apex_payment.submitted", entity="apex_payment", entity_id=payment.id,
               tenant=user.tenant, total=validated["total"], invoices=[i.id for i in validated["invoices"]])
        return payment
