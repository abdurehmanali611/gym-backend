from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, Sum
from django.db.models.functions import ExtractHour, TruncDate
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import ApexInvoice
from apps.core import roles as R
from apps.core.permissions import ModulePermission
from apps.core.tenancy import resolve_tenant
from apps.door.models import DoorEvent, DoorIdentity
from apps.freelancers.models import FreelanceTrainer
from apps.members.models import Member
from apps.payments.models import PaymentRequest, WalkIn
from apps.tenants.models import Tenant


def _range(request):
    p = request.query_params
    today = timezone.localdate()
    try:
        start = date.fromisoformat(p["from"]) if p.get("from") else today.replace(day=1)
        end = date.fromisoformat(p["to"]) if p.get("to") else today
    except ValueError:
        raise ValidationError("Use dates like 2026-03-31.")
    if end < start:
        raise ValidationError("The end date is before the start date.")
    if (end - start).days > 400:
        raise ValidationError("Choose a range of at most 400 days.")
    return start, end


def _money(v) -> str:
    return str(Decimal(v or 0).quantize(Decimal("0.01")))


def branch_summary(tenant, start: date, end: date) -> dict:
    approved = PaymentRequest.objects.filter(tenant=tenant, status="approved", decided_at__date__gte=start,
                                             decided_at__date__lte=end)
    walkins = WalkIn.objects.filter(tenant=tenant, valid_from__date__gte=start, valid_from__date__lte=end)
    by_method = {m: Decimal("0") for m in ("cash", "telebirr", "cbe")}
    for row in approved.values("method").annotate(total=Sum("amount_due")):
        by_method[row["method"]] += row["total"] or 0
    for row in walkins.values("method").annotate(total=Sum("amount")):
        by_method[row["method"]] += row["total"] or 0
    members_rev = approved.filter(member__isnull=False).aggregate(t=Sum("amount_due"))["t"] or 0
    free_rev = approved.filter(freelancer__isnull=False).aggregate(t=Sum("amount_due"))["t"] or 0
    walk_rev = walkins.aggregate(t=Sum("amount"))["t"] or 0

    events = DoorEvent.objects.filter(tenant=tenant, occurred_at__date__gte=start, occurred_at__date__lte=end)
    by_day = {}
    for row in events.annotate(d=TruncDate("occurred_at")).values("d", "result").annotate(n=Count("id")):
        slot = by_day.setdefault(row["d"].isoformat(), {"date": row["d"].isoformat(), "allowed": 0, "denied": 0})
        slot["allowed" if row["result"] == "allow" else "denied"] += row["n"]
    peak = {h: 0 for h in range(24)}
    for row in events.filter(result="allow").annotate(h=ExtractHour("occurred_at")).values("h").annotate(n=Count("id")):
        peak[row["h"]] = row["n"]

    open_reqs = PaymentRequest.objects.filter(tenant=tenant, status__in=["due", "submitted", "rejected"])
    soon = timezone.localdate() + timedelta(days=7)
    return {
        "tenant": {"id": tenant.id, "name": tenant.name, "tin": tenant.tin, "status": tenant.status},
        "range": {"from": start.isoformat(), "to": end.isoformat()},
        "revenue": {
            "total": _money(Decimal(members_rev) + Decimal(free_rev) + Decimal(walk_rev)),
            "members": _money(members_rev), "freelancers": _money(free_rev), "walk_ins": _money(walk_rev),
            "by_method": {k: _money(v) for k, v in by_method.items()},
        },
        "members": {
            "total": Member.objects.filter(tenant=tenant).count(),
            "new": Member.objects.filter(tenant=tenant, joined_on__gte=start, joined_on__lte=end).count(),
            "by_status": {r["status"]: r["n"] for r in
                          Member.objects.filter(tenant=tenant).values("status").annotate(n=Count("id"))},
            "freelancers_active": FreelanceTrainer.objects.filter(tenant=tenant, link_status="active",
                                                                  status="active").count(),
        },
        "attendance": {
            "allowed": events.filter(result="allow").count(), "denied": events.filter(result="deny").count(),
            "by_day": sorted(by_day.values(), key=lambda r: r["date"]),
            "peak_hours": [{"hour": h, "count": c} for h, c in peak.items()],
        },
        "dues": {"open_requests": open_reqs.count(), "open_amount": _money(open_reqs.aggregate(t=Sum("amount_due"))["t"])},
        "expiring_soon": DoorIdentity.objects.filter(tenant=tenant, allowed=True, allowed_until__lte=soon).count(),
    }


class SummaryView(APIView):
    """Branch report. Staff: their branch. Owners: `?tenant=<id>` in their group."""

    module = "reports"
    permission_classes = [ModulePermission]
    allow_when_locked = True

    def get(self, request):
        start, end = _range(request)
        return Response(branch_summary(resolve_tenant(request), start, end))


class GroupView(APIView):
    """Owner report across every branch in the group, plus apex billing status."""

    module = "reports"
    permission_classes = [ModulePermission]
    allow_when_locked = True

    def get(self, request):
        user = request.user
        if user.role != R.OWNER or not user.owner_group_id:
            raise ValidationError("Only owners have a group report.")
        start, end = _range(request)
        branches = Tenant.objects.filter(owner_group_id=user.owner_group_id).order_by("name")
        rows, total = [], Decimal("0")
        for t in branches:
            s = branch_summary(t, start, end)
            # Illustration branches never pay, so nothing is shown as owed.
            unpaid = t.apex_invoices.exclude(status="paid")
            if t.is_illustration:
                unpaid = unpaid.none()
            s["apex"] = {"unpaid_invoices": unpaid.count(),
                         "unpaid_amount": _money(unpaid.aggregate(t=Sum("amount"))["t"]),
                         "overdue": unpaid.filter(status="overdue").count()}
            total += Decimal(s["revenue"]["total"])
            rows.append(s)
        return Response({"range": {"from": start.isoformat(), "to": end.isoformat()},
                         "revenue_total": _money(total), "branches": rows})
