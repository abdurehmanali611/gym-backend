from rest_framework import serializers

from .models import Member, MembershipPlan

WALKIN_HOURS = (3, 4, 8, 24)


class PlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = MembershipPlan
        fields = ["id", "name", "cycle", "price", "description", "is_active", "walkin_hours"]
        extra_kwargs = {"cycle": {"required": False}}

    def validate_walkin_hours(self, value):
        if value is not None and value not in WALKIN_HOURS:
            raise serializers.ValidationError("A walk-in pass lasts 3, 4, 8 or 24 hours.")
        return value

    def validate(self, attrs):
        tenant = self.context["tenant"]
        # A walk-in plan is paid once for a few hours, so it has no billing cycle of its own.
        hours = attrs.get("walkin_hours", self.instance.walkin_hours if self.instance else None)
        if hours:
            attrs["cycle"] = "daily"
        elif not self.instance and not attrs.get("cycle"):
            raise serializers.ValidationError({"cycle": "This field is required."})
        elif attrs.get("cycle") == "daily":
            # A day is the 24-hour walk-in pass; a membership is weekly or longer.
            raise serializers.ValidationError({"cycle": "A membership is weekly, monthly, quarterly or yearly. Use a walk-in plan for a day."})
        elif self.instance and self.instance.walkin_hours and "walkin_hours" in attrs:
            raise serializers.ValidationError({"walkin_hours": "A walk-in plan stays a walk-in plan."})
        name = attrs.get("name")
        if name:
            qs = MembershipPlan.objects.filter(tenant=tenant, name=name)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({"name": "A plan with this name already exists."})
        return attrs


def same_number(phone: str) -> list[str]:
    """The ways one Ethiopian number gets written: 0911…, 251911… and +251911…"""
    digits = "".join(ch for ch in phone if ch.isdigit())
    for prefix in ("251", "0"):
        rest = digits[len(prefix):]
        if digits.startswith(prefix) and len(rest) == 9:
            return [phone, f"0{rest}", f"251{rest}", f"+251{rest}"]
    return [phone]


class FirstPaymentSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=["cash", "telebirr", "cbe"])
    reference = serializers.CharField(required=False, allow_blank=True)


class MemberSerializer(serializers.ModelSerializer):
    plan_name = serializers.CharField(source="plan.name", read_only=True, default=None)
    first_payment = FirstPaymentSerializer(write_only=True, required=False)
    has_login = serializers.SerializerMethodField()
    assigned_trainer_name = serializers.CharField(source="assigned_trainer.display_name", read_only=True,
                                                  default=None)

    class Meta:
        model = Member
        fields = ["id", "full_name", "phone", "gender", "birth_date", "photo_url", "status", "plan",
                  "plan_name", "joined_on", "machine_id", "biometric_consent", "notes", "has_login",
                  "assigned_trainer", "assigned_trainer_name", "first_payment", "created_at"]
        read_only_fields = ["id", "machine_id", "created_at", "assigned_trainer"]
        extra_kwargs = {"joined_on": {"required": False}}

    def get_has_login(self, obj):
        return obj.user_id is not None

    def validate_plan(self, plan):
        if plan is not None and plan.tenant_id != self.context["tenant"].id:
            raise serializers.ValidationError("Unknown plan for this branch.")
        if plan is not None and plan.walkin_hours:
            raise serializers.ValidationError("A walk-in plan cannot be given to a member.")
        return plan

    def validate_phone(self, value):
        if self.instance and value == self.instance.phone:
            return value
        qs = Member.objects.filter(tenant=self.context["tenant"], phone__in=same_number(value))
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A member with this phone number already exists.")
        return value

    def validate(self, attrs):
        if self.instance is None:
            tenant = self.context["tenant"]
            if Member.objects.filter(tenant=tenant).count() >= tenant.member_limit:
                raise serializers.ValidationError("The member limit for this branch is reached.")
            if not attrs.get("biometric_consent"):
                raise serializers.ValidationError(
                    {"biometric_consent": "Consent to store a fingerprint or face on the door device is required."})
            if attrs.get("first_payment") and not attrs.get("plan"):
                raise serializers.ValidationError({"first_payment": "Choose a plan first."})
        return attrs


class MyMemberSerializer(serializers.ModelSerializer):
    plan_name = serializers.CharField(source="plan.name", read_only=True, default=None)
    branch = serializers.SerializerMethodField()
    assigned_trainer_name = serializers.CharField(source="assigned_trainer.display_name", read_only=True,
                                                  default=None)

    class Meta:
        model = Member
        fields = ["id", "full_name", "phone", "photo_url", "status", "plan_name", "joined_on",
                  "machine_id", "assigned_trainer_name", "branch"]

    def get_branch(self, obj):
        t = obj.tenant
        return {"id": t.id, "name": t.name, "tin": t.tin, "address": t.address, "phone": t.phone,
                "city": t.city, "logo_url": t.logo_url}
