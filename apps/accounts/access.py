"""A locked or suspended branch cannot sign in at all: its people only get the reason.

Enforced at sign-in, at token refresh and on every request made with a token, so a session that was
open when apex locked the branch ends too."""
from rest_framework.exceptions import APIException
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken

from apps.billing import services as billing
from apps.core import roles as R
from apps.tenants.models import Tenant

from .models import User

BLOCKED = (Tenant.Status.LOCKED, Tenant.Status.SUSPENDED)


class AccessBlocked(APIException):
    status_code = 403
    default_code = "access_blocked"
    default_detail = "Access is blocked. Contact Apex Solution."


def _message(tenant, subject):
    word = "suspended" if tenant.status == Tenant.Status.SUSPENDED else "locked"
    reason = (tenant.status_reason or "").strip()
    why = f"Reason: {reason.rstrip('.')}." if reason else "No reason was recorded."
    return f"{subject} is {word}. {why} Contact Apex Solution."


def block_message(user) -> str | None:
    """Why this person may not use the system, or None. Members and apex people are not affected."""
    if user.role == R.MEMBER:
        return None
    tenant = user.tenant
    if tenant is not None:
        billing.enforce(tenant)  # an unpaid yearly fee locks the branch the moment its deadline passes
        return _message(tenant, tenant.name) if tenant.status in BLOCKED else None
    if user.role == R.OWNER and user.owner_group_id:
        # An owner is shut out only when none of their branches may operate.
        branches = list(Tenant.objects.filter(owner_group_id=user.owner_group_id).order_by("-is_main", "id"))
        for branch in branches:
            billing.enforce(branch)
        if branches and all(b.status in BLOCKED for b in branches):
            return _message(branches[0], user.owner_group.name)
    return None


def ensure_not_blocked(user):
    message = block_message(user)
    if message:
        raise AccessBlocked(message)


class BranchAwareJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        ensure_not_blocked(user)
        return user


class BranchAwareRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        token = RefreshToken(attrs["refresh"])
        user = User.objects.filter(**{api_settings.USER_ID_FIELD: token.get(api_settings.USER_ID_CLAIM)}).first()
        if user is not None:
            ensure_not_blocked(user)
        return super().validate(attrs)
