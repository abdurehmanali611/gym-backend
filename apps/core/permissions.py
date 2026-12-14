from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.permissions import BasePermission

from . import roles as R


class TenantOnHold(APIException):
    status_code = 403
    default_detail = "This branch is on a billing hold. Contact Apex to have it released."
    default_code = "tenant_locked"


class TenantLocked(APIException):
    status_code = 403
    default_detail = "This branch is locked because a fee to Apex Solution is unpaid."
    default_code = "tenant_locked"


def effective_base_role(user) -> str:
    custom = getattr(user, "custom_role", None)
    return custom.base_role if custom else user.role


def permitted_actions(user, module: str) -> set[str]:
    if user.role == R.APEX_ADMIN:
        return set(R.ACTIONS)
    custom = getattr(user, "custom_role", None)
    if custom:
        return {p.action for p in custom.permissions.all() if p.module == module}
    return set(R.TEMPLATES.get(user.role, {}).get(module, set()))


def user_can(user, module: str, action: str) -> bool:
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if action == R.APPROVE and module == "payments":
        # Only the receptionist may approve payments, by design.
        return effective_base_role(user) == R.RECEPTIONIST and action in permitted_actions(user, module)
    return action in permitted_actions(user, module)


_ACTION_MAP = {
    "list": R.VIEW, "retrieve": R.VIEW, "create": R.CREATE,
    "update": R.EDIT, "partial_update": R.EDIT, "destroy": R.DELETE,
}


class ModulePermission(BasePermission):
    """The view declares `module`; `perm_map` maps custom @actions to an action.

    Also enforces tenant state: a locked or suspended tenant can only reach views
    that set `allow_when_locked = True` (billing).
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        module = getattr(view, "module", None)
        if module is None:
            return True
        tenant = getattr(user, "tenant", None)
        if tenant is not None and tenant.status in ("locked", "suspended") \
                and not getattr(view, "allow_when_locked", False):
            raise TenantLocked()
        if tenant is not None and getattr(tenant, "billing_hold", False) and not getattr(view, "allow_when_locked", False):
            raise TenantOnHold()
        action_name = getattr(view, "action", None) or request.method.lower()
        # NOTE: DRF itself stores {http method: action} in `view.action_map`, so the per-action
        # permission map is `perm_map`. (Older views still declare `action_map`; it never matched and
        # custom actions fall back to edit for writes. Left as is on purpose.)
        custom = getattr(view, "perm_map", None) or {}
        needed = custom.get(action_name) or _ACTION_MAP.get(action_name)
        if needed is None:
            needed = R.VIEW if request.method in ("GET", "HEAD", "OPTIONS") else R.EDIT
        if not user_can(user, module, needed):
            raise PermissionDenied("You do not have permission to do this.")
        feature = getattr(view, "tenant_module", None)
        if feature and tenant is not None and feature not in (tenant.modules or []):
            raise ModuleDisabled()
        return True


def ensure_tenant_module(user, feature: str):
    """For endpoints without a module permission (members): the branch must subscribe to `feature`."""
    tenant = getattr(user, "tenant", None)
    if tenant is not None and feature not in (tenant.modules or []):
        raise ModuleDisabled()


class ModuleDisabled(APIException):
    status_code = 403
    default_detail = "This feature is not part of this branch's subscription."
    default_code = "module_disabled"
