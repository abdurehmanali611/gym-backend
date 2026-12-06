from django.contrib.auth import password_validation
from django.db import transaction
from rest_framework import serializers

from apps.accounts.models import User
from apps.core import roles as R

from .models import BranchRequest, OwnerGroup, PricingRule, Tenant, tin_validators

MODULE_KEYS = [
    "memberships", "access_control", "classes", "payments", "inventory", "hr", "marketing", "equipment",
]
REQUIRED_MODULES = ["memberships"]


def validate_modules(value):
    unknown = [m for m in value if m not in MODULE_KEYS]
    if unknown:
        raise serializers.ValidationError(f"Unknown modules: {', '.join(unknown)}")
    return sorted(set(value) | set(REQUIRED_MODULES))


def price_for(modules, member_limit):
    """The active catalog rule that prices `modules` for `member_limit` members, or None."""
    wanted = set(modules) | set(REQUIRED_MODULES)
    for rule in PricingRule.objects.filter(is_active=True, max_members__gte=member_limit).order_by("max_members", "id"):
        if (set(rule.modules) | set(REQUIRED_MODULES)) == wanted:
            return rule
    return None


class PricingRuleSerializer(serializers.ModelSerializer):
    class Meta:
        model = PricingRule
        fields = ["id", "modules", "max_members", "setup_fee", "yearly_fee", "description", "is_active",
                  "created_at"]
        read_only_fields = ["id", "created_at"]

    def validate_modules(self, value):
        return validate_modules(value)

    def validate_max_members(self, value):
        if value < 1:
            raise serializers.ValidationError("Must be at least 1.")
        return value

    def validate(self, attrs):
        for f in ("setup_fee", "yearly_fee"):
            if attrs.get(f) is not None and attrs[f] < 0:
                raise serializers.ValidationError({f: "Must be 0 or more."})
        modules = attrs.get("modules", getattr(self.instance, "modules", []))
        cap = attrs.get("max_members", getattr(self.instance, "max_members", None))
        active = attrs.get("is_active", getattr(self.instance, "is_active", True))
        if active and cap is not None:
            dupes = PricingRule.objects.filter(is_active=True, max_members=cap)
            if self.instance:
                dupes = dupes.exclude(pk=self.instance.pk)
            if any(set(r.modules) == set(modules) for r in dupes):
                raise serializers.ValidationError("An active rule already covers these modules and member cap.")
        return attrs


class ManagerUpdateSerializer(serializers.Serializer):
    """Change a branch's manager login: both fields optional, but a branch with no manager needs both."""

    username = serializers.CharField(max_length=150, required=False)
    password = serializers.CharField(write_only=True, min_length=8, required=False)


class TenantSerializer(serializers.ModelSerializer):
    owner_group_name = serializers.CharField(source="owner_group.name", read_only=True, default=None)
    manager = ManagerUpdateSerializer(required=False, write_only=True)

    class Meta:
        model = Tenant
        fields = ["id", "name", "tin", "status", "owner_group", "owner_group_name", "modules",
                  "member_limit", "staff_limit", "city", "address", "phone", "logo_url",
                  "setup_fee", "yearly_fee", "sales_agent", "status_reason", "is_main", "created_at", "manager",
                  "free_trial_ends_at", "is_illustration", "billing_notes", "billing_hold"]
        read_only_fields = ["id", "status", "status_reason", "created_at"]

    def validate_modules(self, value):
        return validate_modules(value)

    def validate_sales_agent(self, user):
        if user is not None and user.role != R.SALES_AGENT:
            raise serializers.ValidationError("Choose a sales agent.")
        return user

    def validate(self, attrs):
        if self.instance is not None and attrs.get("is_main") is False and self.instance.is_main:
            raise serializers.ValidationError({"is_main": "Make another branch the main one instead."})
        return attrs

    def update(self, instance, validated):
        manager_data = validated.pop("manager", None)
        with transaction.atomic():
            tenant = super().update(instance, validated)
            if manager_data:
                self._save_manager(tenant, manager_data)
            if validated.get("is_main") and tenant.owner_group_id:
                Tenant.objects.filter(owner_group_id=tenant.owner_group_id).exclude(pk=tenant.pk).update(is_main=False)
        return tenant


    def _save_manager(self, tenant, data):
        manager = User.objects.filter(tenant=tenant, role=R.MANAGER).order_by("id").first()
        username = data.get("username")
        password = data.get("password")
        if manager is None:
            if not (username and password):
                raise serializers.ValidationError({"manager": "Enter both a manager username and password."})
            manager = User(role=R.MANAGER, tenant=tenant, must_change_password=False, username=username)
        elif username and username != manager.username:
            manager.username = username
        if username and User.objects.filter(username__iexact=username).exclude(pk=manager.pk).exists():
            raise serializers.ValidationError({"manager": "This username is taken."})
        if password:
            password_validation.validate_password(password, manager)
            manager.set_password(password)
            manager.must_change_password = True
        manager.save()


class OwnerInputSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, min_length=8)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=32, required=False, allow_blank=True)

    def validate_username(self, value):
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("This username is taken.")
        return value


class CreateTenantSerializer(TenantSerializer):
    """The apex "create tenant" sheet: gym details, modules, member limit and an optional manager.

    Fees come from the pricing catalog unless both are sent. The owner is optional: it can be created
    later from the tenant's detail page (an owner group is made for the gym when none is given)."""

    owner = OwnerInputSerializer(required=False, write_only=True)
    manager = OwnerInputSerializer(required=False, write_only=True)
    new_owner_group_name = serializers.CharField(required=False, write_only=True, allow_blank=True)

    class Meta(TenantSerializer.Meta):
        fields = TenantSerializer.Meta.fields + ["owner", "manager", "new_owner_group_name"]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "setup_fee" not in attrs and "yearly_fee" not in attrs:
            modules = attrs.get("modules") or list(REQUIRED_MODULES)
            rule = price_for(modules, attrs.get("member_limit", 500))
            if rule is None:
                raise serializers.ValidationError(
                    "No active pricing rule covers these modules and member limit. Add one in the pricing catalog.")
            attrs["setup_fee"] = rule.setup_fee
            attrs["yearly_fee"] = rule.yearly_fee
        if attrs.get("manager") and attrs.get("owner") and attrs["manager"]["username"].lower() == attrs["owner"]["username"].lower():
            raise serializers.ValidationError("The manager and owner need different usernames.")
        return attrs

    @transaction.atomic
    def create(self, validated):
        owner_data = validated.pop("owner", None)
        manager_data = validated.pop("manager", None)
        group_name = validated.pop("new_owner_group_name", "") or validated["name"]
        group = validated.get("owner_group")
        if group is None:
            group = OwnerGroup.objects.create(name=group_name)
            validated["owner_group"] = group
        validated.setdefault("modules", REQUIRED_MODULES)
        # The first branch of a tenant is its main branch; a later one is main only when asked to be.
        has_main = Tenant.objects.filter(owner_group=group, is_main=True).exists()
        validated["is_main"] = bool(validated.get("is_main")) or not has_main
        if validated["is_main"]:
            Tenant.objects.filter(owner_group=group).update(is_main=False)
        tenant = Tenant.objects.create(status=Tenant.Status.ACTIVE, **validated)
        if owner_data:
            password = owner_data.pop("password")
            owner = User(role=R.OWNER, owner_group=group, must_change_password=True, **owner_data)
            password_validation.validate_password(password, owner)
            owner.set_password(password)
            owner.save()
        if manager_data:
            password = manager_data.pop("password")
            manager = User(role=R.MANAGER, tenant=tenant, must_change_password=False, **manager_data)
            password_validation.validate_password(password, manager)
            manager.set_password(password)
            manager.save()
        return tenant


class BranchRequestSerializer(serializers.ModelSerializer):
    owner_group_name = serializers.CharField(source="owner_group.name", read_only=True)

    class Meta:
        model = BranchRequest
        fields = ["id", "owner_group", "owner_group_name", "name", "city", "address", "phone", "tin",
                  "status", "decision_note", "decided_at", "tenant", "created_at"]
        read_only_fields = ["id", "owner_group", "status", "decision_note", "decided_at", "tenant",
                            "created_at"]


class ApproveBranchSerializer(serializers.Serializer):
    tin = serializers.CharField(validators=tin_validators)
    setup_fee = serializers.DecimalField(max_digits=12, decimal_places=2, default=0)
    yearly_fee = serializers.DecimalField(max_digits=12, decimal_places=2, default=0)
    modules = serializers.ListField(child=serializers.CharField(), required=False)
    member_limit = serializers.IntegerField(required=False, min_value=1)
    staff_limit = serializers.IntegerField(required=False, min_value=1)

    def validate_tin(self, value):
        if Tenant.objects.filter(tin=value).exists():
            raise serializers.ValidationError("This TIN is already used by another branch.")
        return value

    def validate_modules(self, value):
        return validate_modules(value)


class RejectSerializer(serializers.Serializer):
    note = serializers.CharField(max_length=240, required=False, allow_blank=True)


class BranchInfoSerializer(serializers.ModelSerializer):
    """What a manager may see and change about their own branch."""

    class Meta:
        model = Tenant
        fields = ["id", "name", "tin", "status", "city", "address", "phone", "logo_url", "modules",
                  "member_limit", "staff_limit"]
        read_only_fields = ["id", "tin", "status", "modules", "member_limit", "staff_limit"]


class OwnerGroupSerializer(serializers.ModelSerializer):
    branch_count = serializers.SerializerMethodField()

    class Meta:
        model = OwnerGroup
        fields = ["id", "name", "contact_name", "contact_phone", "contact_email", "branch_count"]
        read_only_fields = ["id", "branch_count"]

    def get_branch_count(self, obj):
        return obj.branches.count()
