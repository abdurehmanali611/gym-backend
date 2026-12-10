from rest_framework import status, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView

from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission
from apps.core.tenancy import TenantScopedMixin
from apps.door import services as door

from .models import Role, User
from .serializers import (ChangePasswordSerializer, LoginSerializer, RoleSerializer, StaffSerializer,
                          user_payload)


class LoginView(TokenObtainPairView):
    permission_classes = []
    authentication_classes = []
    serializer_class = LoginSerializer


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(user_payload(request.user))


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        ser = ChangePasswordSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        request.user.set_password(ser.validated_data["new_password"])
        request.user.must_change_password = False
        request.user.save(update_fields=["password", "must_change_password"])
        return Response({"detail": "Password changed."}, status=status.HTTP_200_OK)


class StaffViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """Branch staff accounts. Deactivating keeps the account; deleting removes it for good, while the
    records it touched stay with the person's name taken off."""

    module = "staff"
    permission_classes = [ModulePermission]
    serializer_class = StaffSerializer
    queryset = User.objects.filter(role__in=R.STAFF_ROLES).select_related("custom_role").order_by("username")
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["tenant"] = self.get_request_tenant()
        return ctx

    def perform_create(self, serializer):
        user = serializer.save()  # the serializer stamps the tenant from its context
        door.refresh_subject(user)
        record(self.request.user, "staff.created", tenant=user.tenant, entity="user", entity_id=user.id,
               role=user.role)

    def perform_update(self, serializer):
        user = serializer.save()
        door.refresh_subject(user)  # switching an account off also closes the door to them
        record(self.request.user, "staff.updated", tenant=user.tenant, entity="user", entity_id=user.id,
               role=user.role, active=user.is_active)

    def perform_destroy(self, user):
        if user.pk == self.request.user.pk:
            raise PermissionDenied("You cannot delete your own account.")
        # Only the roles you may create: a manager deletes desk staff and trainers, never a manager.
        if user.role not in self.get_serializer()._creatable_roles():
            raise PermissionDenied("You cannot delete this account.")
        tenant, entity_id, role, username = user.tenant, user.id, user.role, user.username
        door.revoke_staff(user)
        user.delete()
        record(self.request.user, "staff.deleted", tenant=tenant, entity="user", entity_id=entity_id,
               role=role, username=username)


class RoleViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    module = "roles"
    permission_classes = [ModulePermission]
    serializer_class = RoleSerializer
    queryset = Role.objects.prefetch_related("permissions")

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["tenant"] = self.get_request_tenant()
        return ctx

    def perform_create(self, serializer):
        serializer.save()  # the serializer stamps the tenant from its context

    def perform_destroy(self, role):
        # Its people stay, and go back to the standard permissions of the role it was built on.
        tenant, entity_id, name, people = role.tenant, role.id, role.name, role.users.count()
        role.delete()
        record(self.request.user, "role.deleted", tenant=tenant, entity="role", entity_id=entity_id,
               name=name, people=people)
