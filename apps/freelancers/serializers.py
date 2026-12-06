from datetime import date

from rest_framework import serializers

from apps.members.models import CYCLE_CHOICES
from apps.members.serializers import same_number
from apps.payments.models import PaymentInstruction

from .models import FreelanceClient, FreelanceTrainer


class InstructionFieldsSerializer(serializers.Serializer):
    billing_cycle = serializers.ChoiceField(choices=CYCLE_CHOICES)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0)
    is_prepayment = serializers.BooleanField(required=False, default=True)
    start_ask_days = serializers.IntegerField(required=False, min_value=0, default=5)
    grace_days = serializers.IntegerField(required=False, min_value=0, default=0)


class FreelancerSerializer(serializers.ModelSerializer):
    instruction = serializers.SerializerMethodField()
    client_count = serializers.SerializerMethodField()

    class Meta:
        model = FreelanceTrainer
        fields = ["id", "trainer_ref", "full_name", "phone", "link_status", "status", "joined_on",
                  "machine_id", "biometric_consent", "instruction", "client_count", "created_at"]
        read_only_fields = fields

    def get_instruction(self, obj):
        try:
            i = obj.instruction
        except PaymentInstruction.DoesNotExist:
            return None
        return {"billing_cycle": i.billing_cycle, "amount": str(i.amount), "is_prepayment": i.is_prepayment,
                "start_ask_days": i.start_ask_days, "grace_days": i.grace_days, "is_active": i.is_active}

    def get_client_count(self, obj):
        return obj.clients.filter(status="active").count()


class RegisterFreelancerSerializer(InstructionFieldsSerializer):
    full_name = serializers.CharField(max_length=160)
    phone = serializers.CharField(max_length=32)
    trainer_ref = serializers.CharField(max_length=64, required=False, allow_blank=True)
    biometric_consent = serializers.BooleanField()
    joined_on = serializers.DateField(required=False)

    def validate_biometric_consent(self, value):
        if not value:
            raise serializers.ValidationError("Consent to store a fingerprint or face on the door device is required.")
        return value

    def validate_phone(self, value):
        tenant = self.context["tenant"]
        if FreelanceTrainer.objects.filter(tenant=tenant, phone__in=same_number(value)).exists():
            raise serializers.ValidationError("A freelance trainer with this phone number is already registered.")
        return value

    def validate_trainer_ref(self, value):
        if value and FreelanceTrainer.objects.filter(tenant=self.context["tenant"], trainer_ref=value).exists():
            raise serializers.ValidationError("This trainer is already registered at this branch.")
        return value or None


class AcceptFreelancerSerializer(InstructionFieldsSerializer):
    biometric_consent = serializers.BooleanField()

    def validate_biometric_consent(self, value):
        if not value:
            raise serializers.ValidationError("Consent to store a fingerprint or face on the door device is required.")
        return value


class UpdateFreelancerSerializer(serializers.Serializer):
    full_name = serializers.CharField(max_length=160, required=False)
    phone = serializers.CharField(max_length=32, required=False)
    status = serializers.ChoiceField(choices=["active", "inactive"], required=False)
    billing_cycle = serializers.ChoiceField(choices=CYCLE_CHOICES, required=False)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0, required=False)
    is_prepayment = serializers.BooleanField(required=False)
    start_ask_days = serializers.IntegerField(required=False, min_value=0)
    grace_days = serializers.IntegerField(required=False, min_value=0)

    def validate_phone(self, value):
        trainer = self.context["trainer"]
        others = FreelanceTrainer.objects.filter(tenant=trainer.tenant, phone__in=same_number(value)).exclude(pk=trainer.pk)
        if others.exists():
            raise serializers.ValidationError("A freelance trainer with this phone number is already registered.")
        return value


class FreelanceClientSerializer(serializers.ModelSerializer):
    trainer_name = serializers.CharField(source="trainer.full_name", read_only=True)
    allowed = serializers.SerializerMethodField()

    class Meta:
        model = FreelanceClient
        fields = ["id", "trainer", "trainer_name", "source_ref", "full_name", "status", "machine_id", "allowed"]

    def get_allowed(self, obj):
        ident = getattr(obj, "door_identity", None)
        return ident.allowed if ident else None
