from django.contrib.auth import password_validation
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from apps.billing import services as billing
from apps.billing.renewal import RenewalRequired, can_pay, issue_token
from apps.core import roles as R
from apps.core.permissions import permitted_actions

from .access import AccessBlocked, block_message
from .models import Role, RolePermission, User


def permission_map(user) -> dict[str, list[str]]:
    out = {}
    for module in R.MODULES:
        actions = permitted_actions(user, module)
        if actions:
            out[module] = sorted(actions)
    return out


def user_payload(user) -> dict:
    tenant = user.tenant
    return {
        "id": user.id,
        "username": user.username,
        "name": user.display_name,
        "phone": user.phone,
        "photo_url": user.photo_url,
        "role": user.role,
        "custom_role": user.custom_role.name if user.custom_role_id else None,
        # Changing a password is each person's own choice: no app is told to force it.
        "must_change_password": False,
        "owner_group_id": user.owner_group_id,
        # `name` is the branch; the gym it belongs to and its logo head the staff app.
        "tenant": ({"id": tenant.id, "name": tenant.name, "tin": tenant.tin, "status": tenant.status,
                    "gym_name": tenant.owner_group.name if tenant.owner_group_id else tenant.name,
                    "logo_url": tenant.logo_url}
                   if tenant else None),
        "permissions": permission_map(user),
    }


class LoginSerializer(TokenObtainPairSerializer):
    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        token["role"] = user.role
        token["tenant_id"] = user.tenant_id
        return token

    def validate(self, attrs):
        data = super().validate(attrs)  # wrong credentials fail first, so a reason is never leaked
        message = block_message(self.user)
        if message:
            # The manager of a branch locked for non-payment is sent on to pay; everyone else gets the reason.
            if can_pay(self.user) and billing.is_payment_lock(self.user.tenant):
                raise RenewalRequired(message, issue_token(self.user))
            raise AccessBlocked(message)
        data["user"] = user_payload(self.user)
        return data


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        user = self.context["request"].user
        if not user.check_password(attrs["old_password"]):
            raise serializers.ValidationError({"old_password": "Current password is wrong."})
        password_validation.validate_password(attrs["new_password"], user)
        return attrs


class StaffSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False, min_length=8)
    custom_role_name = serializers.CharField(source="custom_role.name", read_only=True, default=None)
    years_experience = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=60)
    certifications = serializers.ListField(child=serializers.URLField(max_length=500), required=False,
                                           max_length=10)

    class Meta:
        model = User
        fields = ["id", "username", "first_name", "last_name", "phone", "role", "custom_role",
                  "custom_role_name", "is_active", "password", "date_joined", "email", "gender", "specialty",
                  "years_experience", "photo_url", "certifications", "biometric_consent", "machine_id"]
        read_only_fields = ["id", "date_joined", "machine_id"]

    def _creatable_roles(self):
        creator = self.context["request"].user
        if creator.role == R.OWNER:
            return {R.MANAGER}
        if creator.role == R.APEX_ADMIN:
            return set(R.STAFF_ROLES)
        return R.STAFF_ROLES - {R.MANAGER}

    def validate_role(self, value):
        if value not in self._creatable_roles():
            raise serializers.ValidationError("You cannot create or assign this role.")
        return value

    def validate_custom_role(self, role):
        tenant = self.context["tenant"]
        if role is not None and role.tenant_id != tenant.id:
            raise serializers.ValidationError("Unknown role for this branch.")
        return role

    def may_consent_for(self, user):
        """A manager's consent is their own to give; only whoever may create managers can record it for them."""
        return user.pk == self.context["request"].user.pk or R.MANAGER in self._creatable_roles()

    def validate(self, attrs):
        if (self.instance is not None and self.instance.role == R.MANAGER and "biometric_consent" in attrs
                and not self.may_consent_for(self.instance)):
            raise serializers.ValidationError({"biometric_consent": "Only the manager can give this consent."})
        if self.instance is None:
            if "password" not in attrs:
                raise serializers.ValidationError({"password": "Set an initial password."})
            if attrs.get("role") in R.CUSTOM_ROLE_BASES and not attrs.get("biometric_consent"):
                raise serializers.ValidationError(
                    {"biometric_consent": "Consent to store a fingerprint or face on the door device is required."})
            tenant = self.context["tenant"]
            active_staff = User.objects.filter(tenant=tenant, role__in=R.STAFF_ROLES, is_active=True).count()
            if active_staff >= tenant.staff_limit:
                raise serializers.ValidationError("The staff limit for this branch is reached.")
        return attrs

    @staticmethod
    def _enrol(user):
        """Give a consenting staff member their ID on the door device, once."""
        if user.biometric_consent and user.machine_id is None and user.role in R.STAFF_ROLES:
            user.machine_id = user.tenant.allocate_machine_id()
            user.save(update_fields=["machine_id"])

    def create(self, validated):
        password = validated.pop("password")
        user = User(**validated, tenant=self.context["tenant"], must_change_password=True)
        password_validation.validate_password(password, user)
        user.set_password(password)
        user.save()
        self._enrol(user)
        return user

    def update(self, instance, validated):
        password = validated.pop("password", None)
        for k, v in validated.items():
            setattr(instance, k, v)
        if password:
            password_validation.validate_password(password, instance)
            instance.set_password(password)
            instance.must_change_password = True
        instance.save()
        self._enrol(instance)
        return instance


class RoleSerializer(serializers.ModelSerializer):
    permissions = serializers.ListField(child=serializers.CharField(), write_only=True, required=False,
                                        help_text='List of "module:action" strings.')
    granted = serializers.SerializerMethodField()

    class Meta:
        model = Role
        fields = ["id", "name", "base_role", "permissions", "granted"]

    def get_granted(self, obj):
        return sorted(f"{p.module}:{p.action}" for p in obj.permissions.all())

    def validate_permissions(self, value):
        clean = set()
        for item in value:
            module, _, action = item.partition(":")
            if module not in R.MODULES or action not in R.ACTIONS:
                raise serializers.ValidationError(f"Unknown permission: {item}")
            if action == R.APPROVE and module == "payments":
                continue  # approval follows the base role, never granted directly
            clean.add((module, action))
        return clean

    def _save_permissions(self, role, perms):
        role.permissions.all().delete()
        RolePermission.objects.bulk_create(
            [RolePermission(role=role, module=m, action=a) for m, a in sorted(perms)]
        )

    def create(self, validated):
        perms = validated.pop("permissions", set())
        role = Role.objects.create(tenant=self.context["tenant"], **validated)
        self._save_permissions(role, perms)
        if role.base_role == R.RECEPTIONIST:
            RolePermission.objects.get_or_create(role=role, module="payments", action=R.APPROVE)
        return role

    def update(self, instance, validated):
        perms = validated.pop("permissions", None)
        for k, v in validated.items():
            setattr(instance, k, v)
        instance.save()
        if perms is not None:
            self._save_permissions(instance, perms)
        if instance.base_role == R.RECEPTIONIST:
            RolePermission.objects.get_or_create(role=instance, module="payments", action=R.APPROVE)
        else:
            instance.permissions.filter(module="payments", action=R.APPROVE).delete()
        return instance
