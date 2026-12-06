"""Tenant isolation. Every tenant-scoped queryset goes through here."""
from rest_framework.exceptions import PermissionDenied, ValidationError

from . import roles as R


def _requested_tenant_id(request):
    value = request.query_params.get("tenant")
    if value:
        return value
    data = getattr(request, "data", None)
    if hasattr(data, "get"):
        return data.get("tenant")
    return None


def resolve_tenant(request):
    """The tenant a request acts on.

    Branch staff and members: their own tenant, always (a `tenant` param is
    ignored). Owners: one of their group's branches, chosen with `?tenant=<id>`.
    Apex admins: any tenant, chosen with `?tenant=<id>`.
    """
    from apps.tenants.models import Tenant

    user = request.user
    if user.tenant_id:
        return user.tenant
    wanted = _requested_tenant_id(request)
    if user.role == R.OWNER and user.owner_group_id:
        if not wanted:
            raise ValidationError({"tenant": "Choose a branch."})
        try:
            return Tenant.objects.get(pk=wanted, owner_group_id=user.owner_group_id)
        except (Tenant.DoesNotExist, ValueError):
            raise PermissionDenied("That branch is not in your group.")
    if user.role == R.APEX_ADMIN:
        if not wanted:
            raise ValidationError({"tenant": "Choose a tenant."})
        try:
            return Tenant.objects.get(pk=wanted)
        except (Tenant.DoesNotExist, ValueError):
            raise ValidationError({"tenant": "Unknown tenant."})
    raise PermissionDenied("No branch is linked to this account.")


class TenantScopedMixin:
    """Filters by the request tenant and stamps it on create."""

    def get_request_tenant(self):
        if not hasattr(self, "_tenant_cache"):
            self._tenant_cache = resolve_tenant(self.request)
        return self._tenant_cache

    def get_queryset(self):
        return super().get_queryset().filter(tenant=self.get_request_tenant())

    def perform_create(self, serializer):
        serializer.save(tenant=self.get_request_tenant())


class TenantContextMixin(TenantScopedMixin):
    """Also hands the request tenant to serializers (context["tenant"])."""

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["tenant"] = self.get_request_tenant()
        return ctx
