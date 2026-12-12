from django.db.models import Max, Q
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.generics import ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission, effective_base_role
from apps.core.tenancy import TenantContextMixin
from apps.members.models import Member

from .models import ProgressEntry, WorkoutPlan
from .serializers import (MyPlanSerializer, MyProgressSerializer, PlanSerializer, ProgressSerializer)


def _is_trainer(user) -> bool:
    return effective_base_role(user) == R.EMPLOYEE_TRAINER


class _TrainerScoped:
    """Employee trainers only reach members assigned to them; manager and receptionist
    can read everything in the branch."""

    def scope_members(self, qs, field="member"):
        if _is_trainer(self.request.user):
            return qs.filter(**{f"{field}__assigned_trainer": self.request.user})
        return qs

    def check_member_writable(self, member):
        if _is_trainer(self.request.user) and member.assigned_trainer_id != self.request.user.id:
            raise PermissionDenied("This member is not assigned to you.")


def _resubmit(serializer, fields):
    """An edit that changes what was reviewed puts the entry back to pending."""
    old = serializer.instance
    if any(k in serializer.validated_data and serializer.validated_data[k] != getattr(old, k) for k in fields):
        return {"review_status": "pending", "review_comment": "", "reviewed_by": None, "reviewed_at": None}
    return {}


class PlanViewSet(_TrainerScoped, TenantContextMixin, viewsets.ModelViewSet):
    module = "workouts"
    permission_classes = [ModulePermission]
    serializer_class = PlanSerializer
    queryset = WorkoutPlan.objects.select_related("member", "trainer")

    def get_queryset(self):
        qs = self.scope_members(super().get_queryset())
        p = self.request.query_params
        if p.get("member"):
            qs = qs.filter(member_id=p["member"])
        if p.get("trainer", "").isdigit():  # plans this trainer wrote
            qs = qs.filter(trainer_id=p["trainer"])
        if p.get("active") in ("1", "true"):
            qs = qs.filter(is_active=True)
        return qs

    def perform_create(self, serializer):
        member = serializer.validated_data["member"]
        self.check_member_writable(member)
        obj = serializer.save(tenant=self.get_request_tenant(), trainer=self.request.user)
        record(self.request.user, "workout_plan.created", tenant=obj.tenant, entity="workout_plan",
               entity_id=obj.id, member=member.id)

    def perform_update(self, serializer):
        obj = serializer.save(**_resubmit(serializer, ("title", "notes", "days")))
        record(self.request.user, "workout_plan.updated", tenant=obj.tenant, entity="workout_plan",
               entity_id=obj.id)


class ProgressViewSet(_TrainerScoped, TenantContextMixin, viewsets.ModelViewSet):
    module = "workouts"
    permission_classes = [ModulePermission]
    serializer_class = ProgressSerializer
    queryset = ProgressEntry.objects.select_related("member", "recorded_by")

    def get_queryset(self):
        qs = self.scope_members(super().get_queryset())
        p = self.request.query_params
        if p.get("member"):
            qs = qs.filter(member_id=p["member"])
        if p.get("trainer", "").isdigit():  # members this trainer coaches
            qs = qs.filter(member__assigned_trainer_id=p["trainer"])
        return qs

    def perform_update(self, serializer):
        serializer.save(**_resubmit(serializer, ("date", "weight", "body_fat", "measurements", "note")))

    def perform_create(self, serializer):
        member = serializer.validated_data["member"]
        self.check_member_writable(member)
        serializer.save(tenant=self.get_request_tenant(), recorded_by=self.request.user,
                        date=serializer.validated_data.get("date") or timezone.localdate())


class TrainerClientsView(ListAPIView):
    """`GET /trainer/clients/?q=` — members assigned to the signed-in employee trainer."""

    permission_classes = [ModulePermission]
    module = "workouts"

    def list(self, request, *args, **kwargs):
        qs = Member.objects.filter(tenant_id=request.user.tenant_id, assigned_trainer=request.user) \
            .select_related("plan").annotate(last_progress_on=Max("progress__date")).order_by("full_name")
        q = request.query_params.get("q")
        if q:
            qs = qs.filter(Q(full_name__icontains=q) | Q(phone__icontains=q))
        if request.query_params.get("status"):
            qs = qs.filter(status=request.query_params["status"])
        plans = {}
        for p in WorkoutPlan.objects.filter(member__in=qs, is_active=True).order_by("created_at"):
            plans[p.member_id] = p
        rows = [{
            "id": m.id, "full_name": m.full_name, "phone": m.phone, "photo_url": m.photo_url,
            "status": m.status, "plan_name": m.plan.name if m.plan_id else None, "joined_on": m.joined_on,
            "active_workout_plan": ({"id": plans[m.id].id, "title": plans[m.id].title} if m.id in plans else None),
            "last_progress_on": m.last_progress_on,
        } for m in qs]
        return Response({"count": len(rows), "results": rows})


# --- gym-client ---------------------------------------------------------------------


def _my_member(request) -> Member:
    member = getattr(request.user, "member_profile", None)
    if member is None or request.user.role != R.MEMBER:
        raise NotFound("No member profile is linked to this login.")
    return member


class MyPlanViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = MyPlanSerializer

    def get_queryset(self):
        qs = WorkoutPlan.objects.filter(member=_my_member(self.request)).select_related("trainer")
        if self.request.query_params.get("active") in ("1", "true"):
            qs = qs.filter(is_active=True)
        return qs


class MyProgressViewSet(mixins.ListModelMixin, mixins.CreateModelMixin, mixins.DestroyModelMixin,
                        viewsets.GenericViewSet):
    """Members read their progress and log their own; they can only delete entries they logged."""

    permission_classes = [IsAuthenticated]
    serializer_class = MyProgressSerializer

    def get_queryset(self):
        return ProgressEntry.objects.filter(member=_my_member(self.request)).select_related("recorded_by")

    def perform_create(self, serializer):
        member = _my_member(self.request)
        serializer.save(tenant=member.tenant, member=member, recorded_by=self.request.user,
                        date=serializer.validated_data.get("date") or timezone.localdate())

    def perform_destroy(self, instance):
        if instance.recorded_by_id != self.request.user.id:
            raise PermissionDenied("You can only delete entries you logged yourself.")
        instance.delete()
