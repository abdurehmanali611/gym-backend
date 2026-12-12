from django.db.models import Q
from django.utils.dateparse import parse_date
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from . import roles as R
from .audit import branch_trail
from .models import AuditLog
from .permissions import ModulePermission
from .tenancy import resolve_tenant


class AuditSerializer(serializers.ModelSerializer):
    class Meta:
        model = AuditLog
        fields = ["id", "tenant", "actor_name", "action", "entity", "entity_id", "detail", "created_at"]


# An audit action reads "<thing>.<verb>"; an area is a set of things. Whatever is in
# none of them is "setup" (the branch, devices, and anything added later). "system" is
# everything that is neither money nor people, so it takes in "activity" and "setup".
AUDIT_AREAS = {
    "money": ["payment", "walkin", "expense", "cash_closing", "apex_payment", "bank_account", "instruction"],
    "people": ["member", "staff", "freelancer", "freelance_client", "owner", "owner_group", "lead", "link",
               "link_event", "class_booking", "workout_plan", "feedback", "session_outcome", "review",
               "trainer_feedback"],
    "activity": ["class_session", "class_template", "announcement"],
}


def _area_q(area: str) -> Q:
    if area in AUDIT_AREAS:
        things = AUDIT_AREAS[area]
    elif area == "system":
        things = AUDIT_AREAS["money"] + AUDIT_AREAS["people"]
    else:
        things = [t for ts in AUDIT_AREAS.values() for t in ts]
    q = Q()
    for thing in things:
        q |= Q(action__startswith=f"{thing}.")
    return q if area in AUDIT_AREAS else ~q


class AuditViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Branch audit trail for managers and owners, without what Apex staff did; apex sees everything.

    Filters: `area`, `action`, `actor` (a username, or "-" for the system), `entity`,
    `from` and `to` (dates)."""

    module = "audit"
    permission_classes = [ModulePermission]
    serializer_class = AuditSerializer
    queryset = AuditLog.objects.all()
    allow_when_locked = True

    def _scoped(self):
        if self.request.user.role != R.APEX_ADMIN:
            return branch_trail(resolve_tenant(self.request))
        qs = super().get_queryset()
        if not self.request.query_params.get("tenant"):
            return qs
        return qs.filter(tenant=resolve_tenant(self.request))

    def _dated(self, qs):
        for param, lookup in (("from", "created_at__date__gte"), ("to", "created_at__date__lte")):
            raw = self.request.query_params.get(param)
            if not raw:
                continue
            try:
                day = parse_date(raw)
            except ValueError:
                day = None
            if day is None:
                raise ValidationError({param: "Use a date like 2026-01-31."})
            qs = qs.filter(**{lookup: day})
        return qs

    def _by_actor(self, qs):
        actor = self.request.query_params.get("actor")
        if not actor:
            return qs
        return qs.filter(actor_name="" if actor == "-" else actor)

    def _by_area(self, qs):
        area = self.request.query_params.get("area")
        if not area:
            return qs
        if area not in AUDIT_AREAS and area not in ("setup", "system"):
            raise ValidationError({"area": "Unknown area."})
        return qs.filter(_area_q(area))

    def get_queryset(self):
        p = self.request.query_params
        qs = self._by_area(self._by_actor(self._dated(self._scoped())))
        if p.get("action"):
            qs = qs.filter(action=p["action"])
        if p.get("entity"):
            qs = qs.filter(entity=p["entity"])
        return qs

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Totals per area, and the people and actions there are to filter by."""
        dated = self._dated(self._scoped())
        by_actor = self._by_actor(dated)
        counts = {area: by_actor.filter(_area_q(area)).count() for area in [*AUDIT_AREAS, "setup", "system"]}
        counts["all"] = by_actor.count()
        return Response({
            "counts": counts,
            "actors": list(dated.order_by("actor_name").values_list("actor_name", flat=True).distinct()),
            "actions": list(self._by_area(by_actor).order_by("action").values_list("action", flat=True).distinct()),
        })
