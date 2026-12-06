from django.contrib.auth import password_validation
from django.db import transaction
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.services import ensure_initial_invoices, extend_after_unlock, start_trial, sync_amounts
from apps.core import roles as R
from apps.core.audit import record
from apps.accounts.models import User
from apps.core.permissions import ModulePermission
from apps.core.tenancy import resolve_tenant
from apps.notifications import services as notifications

from .models import BranchRequest, PricingRule, Tenant
from .serializers import (ApproveBranchSerializer, BranchInfoSerializer, BranchRequestSerializer,
                          CreateTenantSerializer, OwnerGroupSerializer, OwnerInputSerializer,
                          PricingRuleSerializer, price_for, validate_modules,
                          RejectSerializer, TenantSerializer)


class ApexTenantViewSet(viewsets.ModelViewSet):
    """gym-admin: tenants. Apex admins manage, sales agents only read."""

    module = "tenants"
    permission_classes = [ModulePermission]
    queryset = Tenant.objects.select_related("owner_group").order_by("name")
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    action_map = {"lock": "edit", "unlock": "edit", "suspend": "edit", "activate": "edit"}

    def get_serializer_class(self):
        return CreateTenantSerializer if self.action == "create" else TenantSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("tin"):
            qs = qs.filter(tin=p["tin"])
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("q"):
            qs = qs.filter(name__icontains=p["q"])
        if self.request.user.role == R.SALES_AGENT:
            qs = qs.filter(sales_agent=self.request.user)
        return qs

    def _set_status(self, tenant, new_status):
        old = tenant.status
        reason = str(self.request.data.get("reason", "") or "").strip()[:240]
        tenant.status = new_status
        tenant.status_reason = reason
        tenant.save(update_fields=["status", "status_reason", "updated_at"])
        if new_status == Tenant.Status.ACTIVE:
            extend_after_unlock(tenant)
        record(self.request.user, "tenant.status_changed", tenant=tenant, entity="tenant", entity_id=tenant.id,
               old=old, new=new_status, reason=reason)
        notifications.tenant_status_changed(tenant, new_status, reason)
        return Response(TenantSerializer(tenant).data)

    def perform_update(self, serializer):
        old = serializer.instance
        before = (old.setup_fee, old.yearly_fee, old.free_trial_ends_at)
        tenant = serializer.save()
        if (tenant.setup_fee, tenant.yearly_fee, tenant.free_trial_ends_at) != before:
            start_trial(tenant)
            sync_amounts(tenant)  # unpaid invoices follow the amounts set here

    def perform_create(self, serializer):
        tenant = serializer.save()
        ensure_initial_invoices(tenant)
        start_trial(tenant)
        record(self.request.user, "tenant.created", tenant=tenant, entity="tenant", entity_id=tenant.id,
               tin=tenant.tin)

    @transaction.atomic
    def destroy(self, request, pk=None):
        """Delete a branch that has no history: no staff, members or paid invoices. Unpaid initial invoices go with it."""
        from django.db.models import ProtectedError

        from apps.billing.models import ApexInvoice

        tenant = self.get_object()
        if tenant.is_main and Tenant.objects.filter(owner_group_id=tenant.owner_group_id).exclude(pk=tenant.pk).exists():
            raise ValidationError("This is the main branch. Make another branch the main one first.")
        ApexInvoice.objects.filter(tenant=tenant, status="due").delete()
        try:
            record(request.user, "tenant.deleted", tenant=None, entity="tenant", entity_id=tenant.id, tin=tenant.tin, name=tenant.name)
            tenant.delete()
        except ProtectedError:
            transaction.set_rollback(True)
            raise ValidationError("This branch already has staff, members or billing history, so it cannot be deleted. Suspend it instead.")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def lock(self, request, pk=None):
        return self._set_status(self.get_object(), Tenant.Status.LOCKED)

    @action(detail=True, methods=["post"])
    def unlock(self, request, pk=None):
        return self._set_status(self.get_object(), Tenant.Status.ACTIVE)

    @action(detail=True, methods=["post"])
    def suspend(self, request, pk=None):
        return self._set_status(self.get_object(), Tenant.Status.SUSPENDED)

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        return self._set_status(self.get_object(), Tenant.Status.ACTIVE)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def owner(self, request, pk=None):
        """Create an owner login for this gym's owner group (owners are added after the tenant exists)."""
        tenant = self.get_object()
        ser = OwnerInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = dict(ser.validated_data)
        password = data.pop("password")
        if tenant.owner_group_id is None:
            from .models import OwnerGroup

            tenant.owner_group = OwnerGroup.objects.create(name=tenant.name)
            tenant.save(update_fields=["owner_group", "updated_at"])
        owner = User(role=R.OWNER, owner_group_id=tenant.owner_group_id, must_change_password=True, **data)
        password_validation.validate_password(password, owner)
        owner.set_password(password)
        owner.save()
        record(request.user, "owner.created", tenant=tenant, entity="user", entity_id=owner.id)
        return Response({"id": owner.id, "username": owner.username, "name": owner.display_name,
                         "owner_group": tenant.owner_group_id}, status=status.HTTP_201_CREATED)


class MyBranchesViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """gym-owner: the branches of the caller's owner group."""

    module = "branches"
    permission_classes = [ModulePermission]
    serializer_class = TenantSerializer
    allow_when_locked = True

    def get_queryset(self):
        user = self.request.user
        if user.role == R.OWNER and user.owner_group_id:
            return Tenant.objects.filter(owner_group_id=user.owner_group_id).order_by("name")
        return Tenant.objects.none()


class BranchRequestViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                           viewsets.GenericViewSet):
    """Owners request a branch; apex approves (creating the tenant) or rejects."""

    module = "branches"
    permission_classes = [ModulePermission]
    serializer_class = BranchRequestSerializer
    queryset = BranchRequest.objects.select_related("owner_group")
    action_map = {"approve": "approve", "reject": "approve"}

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.role == R.OWNER:
            return qs.filter(owner_group_id=user.owner_group_id)
        if self.request.query_params.get("status"):
            qs = qs.filter(status=self.request.query_params["status"])
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        if user.role != R.OWNER or not user.owner_group_id:
            raise ValidationError("Only owners can request a branch.")
        serializer.save(owner_group_id=user.owner_group_id, requested_by=user)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def approve(self, request, pk=None):
        req = self.get_object()
        if req.status != BranchRequest.Status.PENDING:
            raise ValidationError("This request was already decided.")
        ser = ApproveBranchSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        tenant = Tenant.objects.create(
            name=req.name, tin=d["tin"], status=Tenant.Status.ACTIVE, owner_group=req.owner_group,
            city=req.city, address=req.address, phone=req.phone, setup_fee=d["setup_fee"],
            yearly_fee=d["yearly_fee"], modules=d.get("modules", ["memberships"]),
            member_limit=d.get("member_limit", 500), staff_limit=d.get("staff_limit", 10),
        )
        req.status = BranchRequest.Status.APPROVED
        req.tenant = tenant
        req.tin = d["tin"]
        req.decided_by = request.user
        req.decided_at = timezone.now()
        req.save()
        ensure_initial_invoices(tenant)
        record(request.user, "branch_request.approved", tenant=tenant, entity="branch_request", entity_id=req.id,
               tin=tenant.tin)
        notifications.branch_request_decided(req)
        return Response(BranchRequestSerializer(req).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        req = self.get_object()
        if req.status != BranchRequest.Status.PENDING:
            raise ValidationError("This request was already decided.")
        ser = RejectSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        req.status = BranchRequest.Status.REJECTED
        req.decision_note = ser.validated_data.get("note", "")
        req.decided_by = request.user
        req.decided_at = timezone.now()
        req.save()
        record(request.user, "branch_request.rejected", entity="branch_request", entity_id=req.id,
               note=req.decision_note)
        notifications.branch_request_decided(req)
        return Response(BranchRequestSerializer(req).data)


class BranchInfoView(APIView):
    """`GET/PATCH /branch/` - the manager reads and edits their own branch's details.
    Modules, limits, TIN and status are read-only here (apex sets them). Owners and apex pass `?tenant=`."""

    module = "settings"
    permission_classes = [ModulePermission]
    EDITABLE = ("name", "city", "address", "phone", "logo_url")

    def get(self, request):
        return Response(BranchInfoSerializer(resolve_tenant(request)).data)

    def patch(self, request):
        tenant = resolve_tenant(request)
        ser = BranchInfoSerializer(tenant, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        record(request.user, "branch.updated", tenant=tenant, entity="tenant", entity_id=tenant.id,
               fields=sorted(ser.validated_data))
        return Response(ser.data)


class MyGroupView(APIView):
    """`GET/PATCH /my/group/` - the owner's company profile (name and contact)."""

    module = "group"
    permission_classes = [ModulePermission]
    allow_when_locked = True

    def _group(self, request):
        from rest_framework.exceptions import NotFound
        user = request.user
        if user.role != R.OWNER or not user.owner_group_id:
            raise NotFound("No owner group is linked to this login.")
        return user.owner_group

    def get(self, request):
        return Response(OwnerGroupSerializer(self._group(request)).data)

    def patch(self, request):
        group = self._group(request)
        ser = OwnerGroupSerializer(group, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        record(request.user, "owner_group.updated", entity="owner_group", entity_id=group.id,
               fields=sorted(ser.validated_data))
        return Response(ser.data)


class MyManagersView(APIView):
    """`GET /my/managers/` - the managers of every branch in the owner's group."""

    module = "staff"
    permission_classes = [ModulePermission]
    allow_when_locked = True

    def get(self, request):
        user = request.user
        if user.role != R.OWNER or not user.owner_group_id:
            return Response({"count": 0, "results": []})
        qs = User.objects.filter(role=R.MANAGER, tenant__owner_group_id=user.owner_group_id)             .select_related("tenant").order_by("tenant__name", "username")
        rows = [{"id": m.id, "username": m.username, "name": m.display_name, "phone": m.phone,
                 "is_active": m.is_active, "last_login": m.last_login,
                 "branch": {"id": m.tenant_id, "name": m.tenant.name, "tin": m.tenant.tin,
                            "status": m.tenant.status}} for m in qs]
        return Response({"count": len(rows), "results": rows})


class PricingRuleViewSet(viewsets.ModelViewSet):
    """gym-admin: the pricing catalog. Apex only."""

    module = "platform"
    permission_classes = [ModulePermission]
    serializer_class = PricingRuleSerializer
    queryset = PricingRule.objects.all()
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    perm_map = {"quote": "view"}

    @transaction.atomic
    def perform_update(self, serializer):
        before = {f: getattr(serializer.instance, f) for f in ("setup_fee", "yearly_fee")}
        rule = serializer.save()
        for field, old in before.items():
            if old <= 0 or getattr(rule, field) == old:
                continue
            # Branches still on the old catalog price follow it; an amount apex set for one branch stays.
            for tenant in Tenant.objects.filter(**{field: old}):
                if price_for(tenant.modules, tenant.member_limit) == rule:
                    setattr(tenant, field, getattr(rule, field))
                    tenant.save(update_fields=[field, "updated_at"])
                    sync_amounts(tenant)

    @action(detail=False, methods=["get"])
    def quote(self, request):
        """`?modules=a,b&member_limit=N` -> the rule that would price a gym with these (or 404)."""
        mods = [m for m in (request.query_params.get("modules") or "").split(",") if m]
        try:
            limit = int(request.query_params.get("member_limit") or 0)
        except ValueError:
            raise ValidationError({"member_limit": "Enter a number."})
        if limit < 1:
            raise ValidationError({"member_limit": "Enter a member limit of at least 1."})
        rule = price_for(validate_modules(mods), limit)
        if rule is None:
            return Response({"detail": "No active pricing rule covers this combination.", "code": "no_pricing_rule"},
                            status=status.HTTP_404_NOT_FOUND)
        return Response(PricingRuleSerializer(rule).data)
