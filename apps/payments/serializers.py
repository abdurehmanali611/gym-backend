from django.db import transaction
from rest_framework import serializers

from apps.freelancers.models import FreelanceTrainer
from apps.members.models import CYCLE_CHOICES, Member

from .models import BankAccount, PaymentInstruction, PaymentPeriod, PaymentRequest, WalkIn


class BankAccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = BankAccount
        fields = ["id", "bank", "account_name", "account_number", "is_active", "audience"]

    def validate(self, attrs):
        tenant = self.context["tenant"]
        bank, number = attrs.get("bank"), attrs.get("account_number")
        if bank and number:
            qs = BankAccount.objects.filter(tenant=tenant, bank=bank, account_number=number)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError("This account is already saved.")
        return attrs


class PaymentPeriodSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentPeriod
        fields = ["id", "start_date", "end_date", "amount", "is_trial"]

    def validate(self, attrs):
        if attrs["end_date"] < attrs["start_date"]:
            raise serializers.ValidationError("A period cannot end before it starts.")
        if not attrs.get("is_trial") and attrs.get("amount", 0) <= 0:
            raise serializers.ValidationError({"amount": "A discount needs an amount above zero."})
        return attrs


class InstructionSerializer(serializers.ModelSerializer):
    periods = PaymentPeriodSerializer(many=True, required=False)
    member_name = serializers.CharField(source="member.full_name", read_only=True)
    billing_cycle = serializers.ChoiceField(choices=CYCLE_CHOICES)

    class Meta:
        model = PaymentInstruction
        fields = ["id", "member", "member_name", "billing_cycle", "amount", "is_prepayment",
                  "start_ask_days", "grace_days", "is_active", "periods"]

    def validate_member(self, member):
        if member.tenant_id != self.context["tenant"].id:
            raise serializers.ValidationError("Unknown member for this branch.")
        return member

    def validate(self, attrs):
        if self.instance is None and PaymentInstruction.objects.filter(member=attrs["member"]).exists():
            raise serializers.ValidationError({"member": "This member already has an instruction. Edit it."})
        if self.instance is not None and "member" in attrs and attrs["member"] != self.instance.member:
            raise serializers.ValidationError({"member": "The member cannot be changed."})
        return attrs

    def _save_periods(self, instruction, periods):
        instruction.periods.all().delete()
        PaymentPeriod.objects.bulk_create(
            [PaymentPeriod(tenant=instruction.tenant, instruction=instruction, **p) for p in periods]
        )

    @transaction.atomic
    def create(self, validated):
        periods = validated.pop("periods", [])
        instruction = PaymentInstruction.objects.create(tenant=self.context["tenant"], **validated)
        self._save_periods(instruction, periods)
        return instruction

    @transaction.atomic
    def update(self, instance, validated):
        periods = validated.pop("periods", None)
        for k, v in validated.items():
            setattr(instance, k, v)
        instance.save()
        if periods is not None:
            self._save_periods(instance, periods)
        return instance


class PaymentRequestSerializer(serializers.ModelSerializer):
    member_name = serializers.CharField(source="member.full_name", read_only=True, default=None)
    member_phone = serializers.CharField(source="member.phone", read_only=True, default=None)
    freelancer_name = serializers.CharField(source="freelancer.full_name", read_only=True, default=None)
    subject_type = serializers.CharField(read_only=True)
    subject_name = serializers.CharField(read_only=True)
    expected_amount = serializers.DecimalField(source="instruction.amount", max_digits=12, decimal_places=2,
                                               read_only=True, default=None)
    customized_amount = serializers.BooleanField(read_only=True)
    decided_by_name = serializers.CharField(source="decided_by.username", read_only=True, default=None)

    class Meta:
        model = PaymentRequest
        fields = ["id", "subject_type", "subject_name", "member", "member_name", "member_phone", "freelancer",
                  "freelancer_name", "period_start", "period_end", "due_date",
                  "amount_due", "expected_amount", "customized_amount", "status", "method", "reference",
                  "rejected_reference", "submitted_at", "decided_by_name", "decided_at", "decision_note",
                  "created_at"]
        read_only_fields = fields


class SubmitSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=["telebirr", "cbe"])
    reference = serializers.CharField(max_length=64)


class ApproveSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=["cash", "telebirr", "cbe"], required=False)
    reference = serializers.CharField(max_length=64, required=False, allow_blank=True)


class RejectSerializer(serializers.Serializer):
    note = serializers.CharField(max_length=240, required=False, allow_blank=True)


class GenerateSerializer(serializers.Serializer):
    member = serializers.PrimaryKeyRelatedField(queryset=Member.objects.all(), required=False)
    freelancer = serializers.PrimaryKeyRelatedField(queryset=FreelanceTrainer.objects.all(), required=False)

    def validate(self, attrs):
        if bool(attrs.get("member")) == bool(attrs.get("freelancer")):
            raise serializers.ValidationError("Choose either a member or a freelancer.")
        return attrs


class WalkInSerializer(serializers.ModelSerializer):
    approved_by_name = serializers.CharField(source="approved_by.username", read_only=True, default=None)
    seconds_left = serializers.SerializerMethodField()

    class Meta:
        model = WalkIn
        fields = ["id", "full_name", "phone", "amount", "method", "reference", "valid_from", "valid_until",
                  "seconds_left", "approved_by_name", "note", "plan", "plan_name", "hours"]
        read_only_fields = ["id", "valid_from", "valid_until", "seconds_left", "approved_by_name",
                            "plan_name", "hours"]
        # The price comes from the plan, so the desk does not type it when registering.
        extra_kwargs = {"amount": {"required": False}}

    def get_seconds_left(self, obj):
        from django.utils import timezone
        return max(0, int((obj.valid_until - timezone.now()).total_seconds()))
