"""Detailed branch reports, one section per area of the gym.

Every section answers in the same shape (figures, charts, tables) so the web app draws them all with one
renderer. A section needs the `reports` permission and the view permission of the data it shows.
Time filtering uses plain datetime ranges and groups in Python, so it does not depend on the database
having time zone tables.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.cashbook.models import Expense
from apps.classes.models import Booking, ClassSession, ClassTemplate
from apps.core import roles as R
from apps.core.audit import branch_trail
from apps.core.permissions import ModulePermission, effective_base_role, user_can
from apps.core.tenancy import resolve_tenant
from apps.door.models import DoorDevice, DoorEvent, DoorIdentity
from apps.freelancers.models import FreelanceClient, FreelanceTrainer
from apps.members.models import Member, MembershipPlan
from apps.payments.models import PaymentInstruction, PaymentRequest, WalkIn
from apps.workouts.models import ProgressEntry, WorkoutPlan

from .views import _range

ROW_LIMIT = 2000
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
OPEN = ["due", "submitted", "rejected"]


# ---------------------------------------------------------------- helpers

def num(v) -> float:
    return float(v or 0)


def title(v) -> str:
    if v == "cbe":
        return "CBE"
    return str(v or "").replace("_", " ").capitalize()


def person(u) -> str:
    return u.display_name if u else ""


def stamp(dt):
    return timezone.localtime(dt).isoformat(timespec="minutes") if dt else None


def day_of(dt) -> date:
    return timezone.localtime(dt).date()


def between(field, start: date, end: date) -> dict:
    """Filter arguments for a datetime column falling on the days start..end, local time."""
    tz = timezone.get_current_timezone()
    return {f"{field}__gte": timezone.make_aware(datetime.combine(start, time.min), tz),
            f"{field}__lt": timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min), tz)}


class Timeline:
    """Chart columns across a range: days, then weeks, then months. A single day is shown with the six
    days before it, so there is something to compare with."""

    def __init__(self, start: date, end: date):
        self.single = start == end
        self.start = start - timedelta(days=6) if self.single else start
        self.end = end
        span = (end - self.start).days + 1
        self.unit = "day" if span <= 31 else "week" if span <= 100 else "month"
        self.keys = []
        d = self.start
        while d <= end:
            k = self.key(d)
            if k not in self.keys:
                self.keys.append(k)
            d += timedelta(days=1)

    def key(self, d: date) -> date:
        if self.unit == "day":
            return d
        if self.unit == "week":
            return max(d - timedelta(days=d.weekday()), self.start)
        return d.replace(day=1)

    def label(self, k: date) -> str:
        return k.strftime("%b %Y") if self.unit == "month" else f"{k.day} {k.strftime('%b')}"

    def caption(self) -> str:
        return "The week up to this day" if self.single else f"Per {self.unit}"

    def series(self, **sources):
        """sources: name -> iterable of (date, amount)."""
        totals = {name: defaultdict(float) for name in sources}
        for name, rows in sources.items():
            for d, v in rows:
                if d and self.start <= d <= self.end:
                    totals[name][self.key(d)] += float(v or 0)
        return [{"label": self.label(k), **{n: round(totals[n][k], 2) for n in sources}} for k in self.keys]


def kpi(label, value, kind="number", sub=""):
    return {"label": label, "value": value, "kind": kind, "sub": sub}


def chart(title_, type_, data, series, unit="count", wide=False, stacked=False, note=""):
    return {"title": title_, "type": type_, "data": data, "series": [{"key": k, "label": v} for k, v in series],
            "unit": unit, "wide": wide, "stacked": stacked, "note": note}


def split(title_, counts, unit="count", type_="donut", limit=12, note=""):
    """A single-value breakdown from a {name: value} mapping, biggest first."""
    rows = sorted(((n, v) for n, v in counts.items() if v), key=lambda r: -r[1])[:limit]
    return chart(title_, type_, [{"label": str(n), "value": round(float(v), 2)} for n, v in rows],
                 [("value", "Total")], unit=unit, note=note)


def table(title_, columns, rows, note=""):
    """columns: (key, label, kind). kinds: text, number, money, date, datetime, status, percent."""
    rows = list(rows)
    return {"title": title_, "note": note, "columns": [{"key": k, "label": l, "kind": t} for k, l, t in columns],
            "rows": rows[:ROW_LIMIT], "total": len(rows)}


def visits_by(tenant, start, end, field):
    """Allowed entries in the range per member / freelancer / client id."""
    qs = DoorEvent.objects.filter(tenant=tenant, result="allow", **between("occurred_at", start, end),
                                  **{f"identity__{field}__isnull": False})
    return Counter(qs.values_list(f"identity__{field}", flat=True))


def last_visits(tenant, field):
    qs = (DoorEvent.objects.filter(tenant=tenant, result="allow", **{f"identity__{field}__isnull": False})
          .values(f"identity__{field}").annotate(last=Max("occurred_at")))
    return {r[f"identity__{field}"]: r["last"] for r in qs}


def approved_in(tenant, start, end):
    return PaymentRequest.objects.filter(tenant=tenant, status="approved", **between("decided_at", start, end))


# ---------------------------------------------------------------- sections

def members_report(tenant, start, end, user):
    members = list(Member.objects.filter(tenant=tenant).select_related("plan", "assigned_trainer", "registered_by"))
    new = [m for m in members if start <= m.joined_on <= end]
    visits = visits_by(tenant, start, end, "member")
    last = last_visits(tenant, "member")
    paid, owed = defaultdict(Decimal), defaultdict(Decimal)
    for pid, amount in approved_in(tenant, start, end).filter(member__isnull=False).values_list("member", "amount_due"):
        paid[pid] += amount
    for pid, amount in PaymentRequest.objects.filter(tenant=tenant, status__in=OPEN, member__isnull=False) \
            .values_list("member", "amount_due"):
        owed[pid] += amount
    today = timezone.localdate()

    def age(m):
        b = m.birth_date
        return today.year - b.year - ((today.month, today.day) < (b.month, b.day)) if b else None

    bands = Counter()
    for m in members:
        a = age(m)
        bands["Not given" if a is None else "Under 18" if a < 18 else "18 – 25" if a <= 25 else
              "26 – 35" if a <= 35 else "36 – 50" if a <= 50 else "Over 50"] += 1
    status = Counter(title(m.status) for m in members)
    line = Timeline(start, end)

    def row(m):
        return {"id": m.id, "name": m.full_name, "phone": m.phone, "gender": title(m.gender), "age": age(m),
                "plan": m.plan.name if m.plan else "No plan", "status": m.status, "joined": m.joined_on.isoformat(),
                "trainer": person(m.assigned_trainer), "machine": m.machine_id,
                "registered_by": person(m.registered_by), "visits": visits.get(m.id, 0),
                "last_visit": stamp(last.get(m.id)), "paid": num(paid.get(m.id)), "owed": num(owed.get(m.id))}

    columns = [("name", "Member", "text"), ("phone", "Phone", "text"), ("gender", "Gender", "text"),
               ("age", "Age", "number"), ("plan", "Plan", "text"), ("status", "Status", "status"),
               ("joined", "Joined", "date"), ("trainer", "Trainer", "text"), ("machine", "Machine ID", "text"),
               ("visits", "Visits", "number"), ("last_visit", "Last visit", "datetime"),
               ("paid", "Paid in period", "money"), ("owed", "Owes now", "money")]
    return {
        "kpis": [
            kpi("Members", len(members), sub="Registered at this branch"),
            kpi("New registrations", len(new), sub="In this period"),
            kpi("Active", status.get("Active", 0), sub=f"{status.get('Frozen', 0)} frozen · {status.get('Inactive', 0)} inactive"),
            kpi("Visited", len(visits), sub="Members through the door"),
            kpi("Paid by members", num(sum(paid.values(), Decimal(0))), "money", "Approved in this period"),
            kpi("Members owing", len(owed), sub="With an unpaid request now"),
        ],
        "charts": [
            chart("Registrations", "area", line.series(joined=[(m.joined_on, 1) for m in members]),
                  [("joined", "Registered")], wide=True, note=line.caption()),
            split("Status", status),
            split("Members per plan", Counter(m.plan.name if m.plan else "No plan" for m in members), type_="hbar"),
            split("Gender", Counter(title(m.gender) or "Not given" for m in members)),
            split("Age groups", bands, type_="hbar"),
            split("Registered by", Counter(person(m.registered_by) or "Unknown" for m in new), type_="hbar", note="In this period"),
        ],
        "tables": [
            table("Registered in this period", columns[:8] + [("registered_by", "Registered by", "text")],
                  [row(m) for m in sorted(new, key=lambda m: m.joined_on, reverse=True)]),
            table("All members", columns, [row(m) for m in members]),
        ],
    }


def clients_report(tenant, start, end, user):
    """Everyone being coached: members with a branch trainer, and freelance trainers' clients."""
    members = list(Member.objects.filter(tenant=tenant).select_related("plan", "assigned_trainer"))
    coached = [m for m in members if m.assigned_trainer_id]
    plans = list(WorkoutPlan.objects.filter(tenant=tenant).select_related("member", "trainer").order_by("-created_at"))
    active_plan = {}
    for p in plans:
        if p.is_active:
            active_plan.setdefault(p.member_id, p.title)
    progress = list(ProgressEntry.objects.filter(tenant=tenant).select_related("member", "recorded_by").order_by("-date", "-id"))
    in_range = [p for p in progress if start <= p.date <= end]
    per_member, latest = Counter(p.member_id for p in in_range), {}
    for p in progress:
        latest.setdefault(p.member_id, p)
    visits, last = visits_by(tenant, start, end, "member"), last_visits(tenant, "member")
    outside = []
    if user_can(user, "freelancers", R.VIEW):
        outside = list(FreelanceClient.objects.filter(tenant=tenant, trainer__deleted_at__isnull=True).select_related("trainer"))
    access = {i.client_id: i for i in DoorIdentity.objects.filter(tenant=tenant, client__isnull=False)}
    cvisits, clast = visits_by(tenant, start, end, "client"), last_visits(tenant, "client")
    per_trainer = Counter(person(m.assigned_trainer) for m in coached)
    for c in outside:
        per_trainer[f"{c.trainer.full_name} (freelance)"] += 1
    line = Timeline(start, end)
    with_plan = sum(1 for m in coached if m.id in active_plan)
    return {
        "kpis": [
            kpi("Coached members", len(coached), sub=f"{len(members) - len(coached)} without a trainer"),
            kpi("Freelance clients", len(outside), sub=f"{sum(1 for c in outside if c.status == 'active')} active"),
            kpi("With a workout plan", with_plan, sub="Coached members"),
            kpi("Plan coverage", round(100 * with_plan / len(coached)) if coached else 0, "percent", "Of coached members"),
            kpi("Progress records", len(in_range), sub="Logged in this period"),
            kpi("Client visits", sum(visits.get(m.id, 0) for m in coached) + sum(cvisits.values()), sub="Entries in this period"),
        ],
        "charts": [
            chart("Progress records", "area", line.series(records=[(p.date, 1) for p in progress]),
                  [("records", "Records")], wide=True, note=line.caption()),
            split("Client type", {"Coached members": len(coached), "Freelance clients": len(outside)}),
            split("Clients per trainer", per_trainer, type_="hbar"),
            split("Workout plan coverage", {"With a plan": with_plan, "Without a plan": len(coached) - with_plan}),
        ],
        "tables": [
            table("Coached members", [
                ("name", "Member", "text"), ("phone", "Phone", "text"), ("trainer", "Trainer", "text"),
                ("plan", "Membership", "text"), ("status", "Status", "status"), ("workout", "Workout plan", "text"),
                ("records", "Records in period", "number"), ("last_record", "Last record", "date"),
                ("weight", "Weight (kg)", "number"), ("fat", "Body fat %", "number"), ("visits", "Visits", "number"),
                ("last_visit", "Last visit", "datetime")],
                [{"name": m.full_name, "phone": m.phone, "trainer": person(m.assigned_trainer),
                  "plan": m.plan.name if m.plan else "No plan", "status": m.status, "workout": active_plan.get(m.id, ""),
                  "records": per_member.get(m.id, 0), "last_record": latest[m.id].date.isoformat() if m.id in latest else None,
                  "weight": num(latest[m.id].weight) if m.id in latest and latest[m.id].weight else None,
                  "fat": num(latest[m.id].body_fat) if m.id in latest and latest[m.id].body_fat else None,
                  "visits": visits.get(m.id, 0), "last_visit": stamp(last.get(m.id))} for m in coached]),
            table("Freelance clients", [
                ("name", "Client", "text"), ("trainer", "Trainer", "text"), ("status", "Status", "status"),
                ("door", "Door", "status"), ("until", "Allowed until", "date"), ("machine", "Machine ID", "text"),
                ("visits", "Visits", "number"), ("last_visit", "Last visit", "datetime")],
                [{"name": c.full_name, "trainer": c.trainer.full_name, "status": c.status,
                  "door": "allowed" if c.id in access and access[c.id].allowed else "blocked",
                  "until": access[c.id].allowed_until.isoformat() if c.id in access and access[c.id].allowed_until else None,
                  "machine": c.machine_id, "visits": cvisits.get(c.id, 0), "last_visit": stamp(clast.get(c.id))}
                 for c in outside]),
            table("Workout plans", [
                ("member", "Member", "text"), ("title", "Plan", "text"), ("trainer", "Written by", "text"),
                ("days", "Training days", "number"), ("status", "Status", "status"), ("created", "Created", "date")],
                [{"member": p.member.full_name, "title": p.title, "trainer": person(p.trainer), "days": len(p.days or []),
                  "status": "active" if p.is_active else "inactive", "created": day_of(p.created_at).isoformat()}
                 for p in plans]),
            table("Progress records in this period", [
                ("date", "Date", "date"), ("member", "Member", "text"), ("weight", "Weight (kg)", "number"),
                ("fat", "Body fat %", "number"), ("note", "Note", "text"), ("by", "Recorded by", "text")],
                [{"date": p.date.isoformat(), "member": p.member.full_name,
                  "weight": num(p.weight) if p.weight else None, "fat": num(p.body_fat) if p.body_fat else None,
                  "note": p.note, "by": person(p.recorded_by)} for p in in_range]),
        ],
    }


def trainers_report(tenant, start, end, user):
    staff = [u for u in User.objects.filter(tenant=tenant).exclude(role=R.MEMBER).select_related("custom_role")
             if effective_base_role(u) == R.EMPLOYEE_TRAINER]
    assigned = Counter(Member.objects.filter(tenant=tenant, assigned_trainer__isnull=False)
                       .values_list("assigned_trainer", flat=True))
    wplans = Counter(WorkoutPlan.objects.filter(tenant=tenant, is_active=True).values_list("trainer", flat=True))
    records = Counter(ProgressEntry.objects.filter(tenant=tenant, date__gte=start, date__lte=end)
                      .values_list("recorded_by", flat=True))
    sessions = ClassSession.objects.filter(tenant=tenant, status="scheduled", **between("starts_at", start, end))
    led = {s.id: [u.id for u in s.all_trainers] for s in sessions.prefetch_related("co_trainers").select_related("trainer")}
    taught = Counter(u for ids in led.values() for u in ids)
    attended = Counter(u for sid in Booking.objects.filter(session__in=sessions, status="attended").values_list("session", flat=True)
                       for u in led.get(sid, []))

    free = list(FreelanceTrainer.objects.filter(tenant=tenant).annotate(n=Count("clients", distinct=True)))
    paid, owed = defaultdict(Decimal), defaultdict(Decimal)
    approved = list(approved_in(tenant, start, end).filter(freelancer__isnull=False))
    for p in approved:
        paid[p.freelancer_id] += p.amount_due
    for fid, amount in PaymentRequest.objects.filter(tenant=tenant, status__in=OPEN, freelancer__isnull=False) \
            .values_list("freelancer", "amount_due"):
        owed[fid] += amount
    fees = {i.freelancer_id: i for i in PaymentInstruction.objects.filter(tenant=tenant, freelancer__isnull=False, is_active=True)}
    visits, last = visits_by(tenant, start, end, "freelancer"), last_visits(tenant, "freelancer")
    line = Timeline(start, end)
    fee_series = PaymentRequest.objects.filter(tenant=tenant, status="approved", freelancer__isnull=False,
                                               **between("decided_at", line.start, end))
    return {
        "kpis": [
            kpi("Branch trainers", len(staff), sub=f"{sum(1 for u in staff if u.is_active)} active"),
            kpi("Freelance trainers", len(free), sub=f"{sum(1 for f in free if f.link_status == 'active' and f.status == 'active')} active"),
            kpi("Clients coached", sum(assigned.values()) + sum(f.n for f in free), sub="Branch and freelance"),
            kpi("Events and classes taught", sum(taught.values()), sub="Scheduled in this period"),
            kpi("Freelance fees", num(sum(paid.values(), Decimal(0))), "money", "Approved in this period"),
            kpi("Fees owed", num(sum(owed.values(), Decimal(0))), "money", "Unpaid right now"),
        ],
        "charts": [
            chart("Freelance fees collected", "area",
                  line.series(fees=[(day_of(p.decided_at), p.amount_due) for p in fee_series]),
                  [("fees", "Fees")], unit="money", wide=True, note=line.caption()),
            split("Trainer type", {"Branch trainers": len(staff), "Freelance trainers": len(free)}),
            split("Members per branch trainer", {person(u): assigned.get(u.id, 0) for u in staff}, type_="hbar"),
            split("Clients per freelance trainer", {f.full_name: f.n for f in free}, type_="hbar"),
            split("Events and classes per trainer", {person(u): taught.get(u.id, 0) for u in staff}, type_="hbar", note="In this period"),
        ],
        "tables": [
            table("Branch trainers", [
                ("name", "Trainer", "text"), ("phone", "Phone", "text"), ("status", "Status", "status"),
                ("members", "Members", "number"), ("plans", "Active workout plans", "number"),
                ("records", "Progress logged", "number"), ("classes", "Events and classes", "number"),
                ("attended", "Attendances", "number"), ("joined", "Since", "date")],
                [{"name": person(u), "phone": u.phone, "status": "active" if u.is_active else "inactive",
                  "members": assigned.get(u.id, 0), "plans": wplans.get(u.id, 0), "records": records.get(u.id, 0),
                  "classes": taught.get(u.id, 0), "attended": attended.get(u.id, 0),
                  "joined": day_of(u.date_joined).isoformat()} for u in staff]),
            table("Freelance trainers", [
                ("name", "Trainer", "text"), ("phone", "Phone", "text"), ("link", "Link", "status"),
                ("status", "Status", "status"), ("clients", "Clients", "number"), ("cycle", "Fee cycle", "text"),
                ("fee", "Fee", "money"), ("paid", "Paid in period", "money"), ("owed", "Owes now", "money"),
                ("visits", "Visits", "number"), ("last_visit", "Last visit", "datetime"), ("joined", "Joined", "date")],
                [{"name": f.full_name, "phone": f.phone, "link": f.link_status, "status": f.status, "clients": f.n,
                  "cycle": title(fees[f.id].billing_cycle) if f.id in fees else "",
                  "fee": num(fees[f.id].amount) if f.id in fees else None, "paid": num(paid.get(f.id)),
                  "owed": num(owed.get(f.id)), "visits": visits.get(f.id, 0), "last_visit": stamp(last.get(f.id)),
                  "joined": f.joined_on.isoformat() if f.joined_on else None} for f in free]),
        ],
    }


def payments_report(tenant, start, end, user):
    base = PaymentRequest.objects.filter(tenant=tenant).select_related("member", "freelancer", "decided_by")
    in_range = list(base.filter(Q(due_date__gte=start, due_date__lte=end) | Q(**between("decided_at", start, end))
                                | Q(**between("submitted_at", start, end))))
    approved = list(approved_in(tenant, start, end).select_related("decided_by"))
    open_now = list(base.filter(status__in=OPEN).order_by("due_date"))
    rejected = [p for p in in_range if p.status == "rejected"]
    total = sum((p.amount_due for p in approved), Decimal(0))
    waiting = [p for p in open_now if p.status == "submitted"]
    today = timezone.localdate()
    line = Timeline(start, end)
    history = list(PaymentRequest.objects.filter(tenant=tenant, status="approved", **between("decided_at", line.start, end)))
    methods, approvers = defaultdict(Decimal), defaultdict(Decimal)
    for p in approved:
        methods[title(p.method) or "Other"] += p.amount_due
        approvers[person(p.decided_by) or "Automatic"] += p.amount_due

    def who(p):
        return p.member or p.freelancer

    def row(p):
        w = who(p)
        return {"payer": w.full_name if w else "", "type": "Member" if p.member_id else "Freelance trainer",
                "phone": w.phone if w else "", "due": p.due_date.isoformat(), "from": p.period_start.isoformat(),
                "to": p.period_end.isoformat(), "amount": num(p.amount_due), "status": p.status,
                "method": title(p.method), "reference": p.reference or p.rejected_reference or "",
                "by": person(p.decided_by), "decided": stamp(p.decided_at), "note": p.decision_note,
                "late": max((today - p.due_date).days, 0)}

    columns = [("payer", "Payer", "text"), ("type", "Type", "text"), ("phone", "Phone", "text"), ("due", "Due", "date"),
               ("from", "Covers from", "date"), ("to", "Covers to", "date"), ("amount", "Amount", "money"),
               ("status", "Status", "status"), ("method", "Method", "text"), ("reference", "Reference", "text"),
               ("by", "Decided by", "text"), ("decided", "Decided", "datetime"), ("note", "Note", "text")]
    return {
        "kpis": [
            kpi("Collected", num(total), "money", f"{len(approved)} approved payments"),
            kpi("Average payment", num(total / len(approved)) if approved else 0, "money"),
            kpi("Waiting approval", len(waiting), sub="Submitted, not decided"),
            kpi("Open dues", num(sum((p.amount_due for p in open_now), Decimal(0))), "money", f"{len(open_now)} requests now"),
            kpi("Overdue", sum(1 for p in open_now if p.due_date < today), sub="Past their due date"),
            kpi("Rejected", len(rejected), sub="In this period"),
        ],
        "charts": [
            chart("Collections", "bar", line.series(
                members=[(day_of(p.decided_at), p.amount_due) for p in history if p.member_id],
                freelancers=[(day_of(p.decided_at), p.amount_due) for p in history if p.freelancer_id]),
                [("members", "Members"), ("freelancers", "Freelance trainers")], unit="money", wide=True,
                stacked=True, note=line.caption()),
            split("By method", methods, unit="money"),
            split("Requests by status", Counter(title(p.status) for p in in_range)),
            split("Approved by", approvers, unit="money", type_="hbar"),
            split("Open dues by status", Counter(title(p.status) for p in open_now)),
        ],
        "tables": [
            table("Payments in this period", columns, [row(p) for p in sorted(in_range, key=lambda p: p.due_date, reverse=True)]),
            table("Open dues right now", [("payer", "Payer", "text"), ("type", "Type", "text"), ("phone", "Phone", "text"),
                                          ("due", "Due", "date"), ("late", "Days late", "number"),
                                          ("amount", "Amount", "money"), ("status", "Status", "status")],
                  [row(p) for p in open_now]),
        ],
    }


def walkins_report(tenant, start, end, user):
    rows = list(WalkIn.objects.filter(tenant=tenant, **between("valid_from", start, end)).select_related("approved_by"))
    total = sum((w.amount for w in rows), Decimal(0))
    phones = Counter(w.phone for w in rows if w.phone)
    line = Timeline(start, end)
    history = list(WalkIn.objects.filter(tenant=tenant, **between("valid_from", line.start, end)))
    methods = defaultdict(Decimal)
    for w in rows:
        methods[title(w.method)] += w.amount
    hours = Counter(timezone.localtime(w.valid_from).hour for w in rows)
    return {
        "kpis": [
            kpi("Walk-ins", len(rows), sub="In this period"),
            kpi("Revenue", num(total), "money"),
            kpi("Average fee", num(total / len(rows)) if rows else 0, "money"),
            kpi("Returning visitors", sum(1 for n in phones.values() if n > 1), sub="Same phone more than once"),
        ],
        "charts": [
            chart("Visits", "area", line.series(visits=[(day_of(w.valid_from), 1) for w in history]),
                  [("visits", "Walk-ins")], wide=True, note=line.caption()),
            split("Revenue by method", methods, unit="money"),
            chart("Revenue", "bar", line.series(revenue=[(day_of(w.valid_from), w.amount) for w in history]),
                  [("revenue", "Revenue")], unit="money", wide=True, note=line.caption()),
            split("Recorded by", Counter(person(w.approved_by) or "Unknown" for w in rows), type_="hbar"),
            chart("Arrival hour", "bar", [{"label": f"{h:02d}:00", "visits": hours[h]} for h in sorted(hours)],
                  [("visits", "Walk-ins")], wide=True),
        ],
        "tables": [
            table("Walk-ins in this period", [
                ("when", "Admitted", "datetime"), ("name", "Name", "text"), ("phone", "Phone", "text"),
                ("amount", "Amount", "money"), ("method", "Method", "text"), ("reference", "Reference", "text"),
                ("until", "Valid until", "datetime"), ("by", "Recorded by", "text"), ("note", "Note", "text")],
                [{"when": stamp(w.valid_from), "name": w.full_name, "phone": w.phone, "amount": num(w.amount),
                  "method": title(w.method), "reference": w.reference or "", "until": stamp(w.valid_until),
                  "by": person(w.approved_by), "note": w.note} for w in rows]),
        ],
    }


STAFF_COLUMNS = [
    ("name", "Name", "text"), ("machine", "Machine ID", "text"), ("days", "Days present", "number"),
    ("rate", "Attendance", "text"), ("arrives", "Usual arrival", "text"), ("last", "Last seen", "datetime")]


def staff_attendance(tenant, role, allowed, start, end):
    """One row per active staff member of `role`: the days the door let them in during the period.
    Days still ahead are not counted against them, nor days before they joined."""
    scans = {}
    for e in allowed:
        scans.setdefault(e.machine_id, []).append(timezone.localtime(e.occurred_at))
    rows = []
    for u in User.objects.filter(tenant=tenant, role=role, is_active=True):
        seen = scans.get(u.machine_id, []) if u.machine_id else []
        first_of_day = {}
        for at in sorted(seen):
            first_of_day.setdefault(at.date(), at)
        since = max(start, timezone.localtime(u.date_joined).date())
        possible = (min(end, timezone.localdate()) - since).days + 1
        possible = max(possible, len(first_of_day))
        minutes = [a.hour * 60 + a.minute for a in first_of_day.values()]
        usual = round(sum(minutes) / len(minutes)) if minutes else None
        rows.append({
            "name": u.display_name, "machine": u.machine_id or "Not enrolled", "days": len(first_of_day),
            "rate": f"{round(100 * len(first_of_day) / possible)}%" if u.machine_id and possible > 0 else "—",
            "arrives": f"{usual // 60:02d}:{usual % 60:02d}" if usual is not None else "—",
            "last": stamp(max(seen)) if seen else None})
    return sorted(rows, key=lambda r: (-r["days"], r["name"]))


def attendance_report(tenant, start, end, user):
    events = list(DoorEvent.objects.filter(tenant=tenant, **between("occurred_at", start, end))
                  .select_related("device").order_by("-occurred_at"))
    allowed = [e for e in events if e.result == "allow"]
    denied = [e for e in events if e.result != "allow"]
    line = Timeline(start, end)
    history = list(DoorEvent.objects.filter(tenant=tenant, **between("occurred_at", line.start, end))
                   .values_list("occurred_at", "result"))
    hours, weekdays = Counter(), Counter()
    for e in allowed:
        local = timezone.localtime(e.occurred_at)
        hours[local.hour] += 1
        weekdays[local.weekday()] += 1
    people = {}
    for e in reversed(events):
        p = people.setdefault((e.machine_id, e.display_name), {
            "name": e.display_name or f"Machine {e.machine_id}", "type": title(e.person_type) or "Unknown",
            "machine": e.machine_id, "visits": 0, "denied": 0, "first": stamp(e.occurred_at)})
        p["visits" if e.result == "allow" else "denied"] += 1
        p["last"] = stamp(e.occurred_at)
    days = (end - start).days + 1
    devices = list(DoorDevice.objects.filter(tenant=tenant))
    identities = list(DoorIdentity.objects.filter(tenant=tenant).exclude(member__deleted_at__isnull=False)
                      .exclude(freelancer__deleted_at__isnull=False).exclude(client__trainer__deleted_at__isnull=False)
                      .exclude(person_type__in=DoorIdentity.STAFF_TYPES, staff__isnull=True))
    trainer_rows = staff_attendance(tenant, "employee_trainer", allowed, start, end)
    desk_rows = staff_attendance(tenant, "receptionist", allowed, start, end)
    manager_rows = staff_attendance(tenant, "manager", allowed, start, end)
    peak = max(hours.items(), key=lambda h: h[1])[0] if hours else None
    return {
        "kpis": [
            kpi("Entries", len(allowed), sub=f"{round(len(allowed) / days, 1)} a day on average"),
            kpi("Denied", len(denied), sub="Turned away at the door"),
            kpi("Visitors", len({e.machine_id for e in allowed}), sub="Different people"),
            kpi("Busiest hour", f"{peak:02d}:00" if peak is not None else "—", "text"),
            kpi("Allowed to enter", sum(1 for i in identities if i.allowed), sub=f"of {len(identities)} on the door list"),
            kpi("Door devices", sum(1 for d in devices if d.is_active), sub=f"{len(devices)} registered"),
        ],
        "charts": [
            chart("Door traffic", "bar", line.series(
                allowed=[(day_of(at), 1) for at, r in history if r == "allow"],
                denied=[(day_of(at), 1) for at, r in history if r != "allow"]),
                [("allowed", "Allowed"), ("denied", "Denied")], wide=True, stacked=True, note=line.caption()),
            split("Who came", Counter(title(e.person_type) or "Unknown" for e in allowed)),
            chart("Trainer attendance", "hbar", [{"label": r["name"], "value": r["days"]} for r in trainer_rows if r["days"]],
                  [("value", "Days present")], wide=True),
            chart("Entries by hour", "bar", [{"label": f"{h:02d}:00", "entries": hours[h]} for h in range(24)] if hours else [],
                  [("entries", "Entries")], wide=True),
            split("Why people were denied", Counter(title(e.reason) or "No reason" for e in denied), type_="hbar"),
            chart("Entries by weekday", "bar", [{"label": n, "entries": weekdays[i]} for i, n in enumerate(WEEKDAYS)] if weekdays else [],
                  [("entries", "Entries")], wide=True),
            split("Door list", {"Allowed": sum(1 for i in identities if i.allowed), "Blocked": sum(1 for i in identities if not i.allowed)}),
        ],
        "tables": [
            table("Trainer attendance", STAFF_COLUMNS, trainer_rows),
            table("Reception attendance", STAFF_COLUMNS, desk_rows),
            table("Manager attendance", STAFF_COLUMNS, manager_rows),
            table("Visitors in this period", [
                ("name", "Name", "text"), ("type", "Type", "text"), ("machine", "Machine ID", "text"),
                ("visits", "Entries", "number"), ("denied", "Denied", "number"), ("first", "First scan", "datetime"),
                ("last", "Last scan", "datetime")], sorted(people.values(), key=lambda p: -p["visits"])),
            table("Door log", [
                ("when", "Time", "datetime"), ("name", "Name", "text"), ("type", "Type", "text"),
                ("result", "Result", "status"), ("reason", "Reason", "text"), ("device", "Device", "text")],
                [{"when": stamp(e.occurred_at), "name": e.display_name or f"Machine {e.machine_id}",
                  "type": title(e.person_type), "result": "allowed" if e.result == "allow" else "denied",
                  "reason": title(e.reason), "device": e.device.name if e.device else "Deleted device"} for e in events]),
            table("Door access list", [
                ("name", "Name", "text"), ("type", "Type", "text"), ("machine", "Machine ID", "text"),
                ("door", "Access", "status"), ("until", "Until", "date"), ("reason", "Reason", "text")],
                [{"name": i.display_name, "type": title(i.person_type), "machine": i.machine_id,
                  "door": "allowed" if i.allowed else "blocked",
                  "until": i.allowed_until.isoformat() if i.allowed_until else None, "reason": title(i.reason)}
                 for i in identities]),
            table("Devices", [
                ("name", "Device", "text"), ("serial", "Serial", "text"), ("vendor", "Vendor", "text"),
                ("status", "Status", "status"), ("seen", "Last seen", "datetime"), ("sync", "Last sync", "datetime")],
                [{"name": d.name, "serial": d.serial, "vendor": d.vendor, "status": "active" if d.is_active else "inactive",
                  "seen": stamp(d.last_seen_at), "sync": stamp(d.last_sync_at)} for d in devices]),
        ],
    }


def classes_report(tenant, start, end, user):
    sessions = list(ClassSession.objects.filter(tenant=tenant, **between("starts_at", start, end))
                    .select_related("trainer").prefetch_related("co_trainers").order_by("-starts_at"))
    bookings = list(Booking.objects.filter(session__in=sessions).select_related("session", "member", "booked_by"))
    counts = defaultdict(Counter)
    for b in bookings:
        counts[b.session_id][b.status] += 1

    def taken(s):
        return counts[s.id]["booked"] + counts[s.id]["attended"]

    held = [s for s in sessions if s.status == "scheduled"]
    seats = sum(s.capacity for s in held)
    filled = sum(taken(s) for s in held)
    line = Timeline(start, end)
    history = ClassSession.objects.filter(tenant=tenant, **between("starts_at", line.start, end)).values_list("starts_at", "status")
    by_class, by_trainer = Counter(), Counter()
    for s in held:
        by_class[s.name] += taken(s)
        for name in [person(u) for u in s.all_trainers] or ["No trainer"]:
            by_trainer[name] += 1
    templates = list(ClassTemplate.objects.filter(tenant=tenant).select_related("trainer").prefetch_related("co_trainers"))

    def led(x):
        return ", ".join(person(u) for u in x.all_trainers)
    return {
        "kpis": [
            kpi("Sessions", len(held), sub=f"{len(sessions) - len(held)} cancelled"),
            kpi("Seats booked", filled, sub=f"of {seats} offered"),
            kpi("Fill rate", round(100 * filled / seats) if seats else 0, "percent"),
            kpi("Attended", sum(1 for b in bookings if b.status == "attended"), sub="Marked present"),
            kpi("Waitlisted", sum(1 for b in bookings if b.status == "waitlist")),
            kpi("Cancelled bookings", sum(1 for b in bookings if b.status == "cancelled")),
        ],
        "charts": [
            chart("Sessions", "bar", line.series(
                held=[(day_of(at), 1) for at, s in history if s == "scheduled"],
                cancelled=[(day_of(at), 1) for at, s in history if s != "scheduled"]),
                [("held", "Scheduled"), ("cancelled", "Cancelled")], wide=True, stacked=True, note=line.caption()),
            split("Booking status", Counter(title(b.status) for b in bookings)),
            split("Bookings per event or class", by_class, type_="hbar"),
            split("Sessions per trainer", by_trainer, type_="hbar"),
        ],
        "tables": [
            table("Sessions in this period", [
                ("when", "Starts", "datetime"), ("name", "Event or class", "text"), ("trainer", "Trainer", "text"),
                ("room", "Room", "text"), ("capacity", "Capacity", "number"), ("booked", "Booked", "number"),
                ("attended", "Attended", "number"), ("waitlist", "Waitlist", "number"), ("fill", "Fill", "percent"),
                ("status", "Status", "status")],
                [{"when": stamp(s.starts_at), "name": s.name, "trainer": led(s), "room": s.room,
                  "capacity": s.capacity, "booked": taken(s), "attended": counts[s.id]["attended"],
                  "waitlist": counts[s.id]["waitlist"], "fill": round(100 * taken(s) / s.capacity) if s.capacity else 0,
                  "status": s.status} for s in sessions]),
            table("Bookings", [
                ("when", "Time", "datetime"), ("class", "Event or class", "text"), ("member", "Member", "text"),
                ("phone", "Phone", "text"), ("status", "Status", "status"), ("by", "Booked by", "text")],
                [{"when": stamp(b.session.starts_at), "class": b.session.name, "member": b.member.full_name,
                  "phone": b.member.phone, "status": b.status, "by": person(b.booked_by)}
                 for b in sorted(bookings, key=lambda b: b.session.starts_at, reverse=True)]),
            table("Weekly timetable", [
                ("day", "Day", "text"), ("time", "Time", "text"), ("name", "Event or class", "text"), ("trainer", "Trainer", "text"),
                ("minutes", "Minutes", "number"), ("capacity", "Capacity", "number"), ("room", "Room", "text"),
                ("status", "Status", "status")],
                [{"day": ", ".join(WEEKDAYS[d] for d in t.days), "time": t.start_time.strftime("%H:%M"), "name": t.name,
                  "trainer": led(t), "minutes": t.duration_minutes, "capacity": t.capacity, "room": t.room,
                  "status": "active" if t.is_active else "inactive"} for t in templates]),
        ],
    }


def cashbook_report(tenant, start, end, user):
    """Revenue (approved membership payments and walk-ins, every method) against expenses, day by day."""
    expenses = list(Expense.objects.filter(tenant=tenant, spent_on__gte=start, spent_on__lte=end).select_related("recorded_by"))
    line = Timeline(start, end)
    income = [(day_of(p.decided_at), p.method, p.amount_due, "Memberships")
              for p in approved_in(tenant, line.start, end)]
    income += [(day_of(w.valid_from), w.method, w.amount, "Walk-ins")
               for w in WalkIn.objects.filter(tenant=tenant, **between("valid_from", line.start, end))]
    methods = ["cash", "telebirr", "cbe", "other"]
    days = defaultdict(lambda: defaultdict(Decimal))
    sources = defaultdict(Decimal)
    for d, method, amount, source in income:
        if start <= d <= end:
            days[d][method if method in methods else "other"] += amount
            days[d]["revenue"] += amount
            sources[source] += amount
    categories = defaultdict(Decimal)
    for e in expenses:
        days[e.spent_on]["expenses"] += e.amount
        categories[e.get_category_display()] += e.amount

    def total(key):
        return sum((f[key] for f in days.values()), Decimal(0))

    revenue, spent = total("revenue"), total("expenses")
    earning = sum(1 for f in days.values() if f["revenue"])
    history = Expense.objects.filter(tenant=tenant, spent_on__gte=line.start, spent_on__lte=end).values_list("spent_on", "amount")
    by_method = {"Cash": total("cash"), "Telebirr": total("telebirr"), "CBE": total("cbe"), "Other": total("other")}
    return {
        "kpis": [
            kpi("Revenue", num(revenue), "money", "Memberships and walk-ins"),
            kpi("Expenses", num(spent), "money", f"{len(expenses)} entries"),
            kpi("Net", num(revenue - spent), "money", "Revenue less expenses"),
            kpi("Average daily revenue", num(round(revenue / earning, 2) if earning else 0), "money",
                f"Over {earning} {'day' if earning == 1 else 'days'} with revenue"),
            kpi("Cash", num(by_method["Cash"]), "money"),
            kpi("Telebirr and CBE", num(by_method["Telebirr"] + by_method["CBE"]), "money"),
        ],
        "charts": [
            chart("Revenue and expenses", "bar", line.series(revenue=[(d, v) for d, _, v, _ in income], spent=list(history)),
                  [("revenue", "Revenue"), ("spent", "Expenses")], unit="money", wide=True, note=line.caption()),
            split("Revenue by method", by_method, unit="money"),
            split("Revenue by source", sources, unit="money"),
            split("Expenses by category", categories, unit="money", type_="hbar"),
        ],
        "tables": [
            table("Daily revenue", [
                ("date", "Date", "date"), ("cash", "Cash", "money"), ("telebirr", "Telebirr", "money"),
                ("cbe", "CBE", "money"), ("other", "Other", "money"), ("revenue", "Revenue", "money"),
                ("expenses", "Expenses", "money"), ("net", "Net", "money")],
                [{"date": d.isoformat(), **{k: num(f[k]) for k in [*methods, "revenue", "expenses"]},
                  "net": num(f["revenue"] - f["expenses"])} for d, f in sorted(days.items(), reverse=True)]),
            table("Expenses", [("date", "Date", "date"), ("category", "Category", "text"), ("amount", "Amount", "money"),
                               ("note", "Note", "text"), ("by", "Recorded by", "text")],
                  [{"date": e.spent_on.isoformat(), "category": e.get_category_display(), "amount": num(e.amount),
                    "note": e.note, "by": person(e.recorded_by)} for e in expenses]),
        ],
    }


def plans_report(tenant, start, end, user):
    plans = list(MembershipPlan.objects.filter(tenant=tenant))
    members = list(Member.objects.filter(tenant=tenant).values_list("plan", "status", "joined_on"))
    total, active, new = Counter(), Counter(), Counter()
    for plan, status, joined in members:
        total[plan] += 1
        active[plan] += status == "active"
        new[plan] += start <= joined <= end
    revenue = defaultdict(Decimal)
    for plan, amount in approved_in(tenant, start, end).filter(member__isnull=False).values_list("member__plan", "amount_due"):
        revenue[plan] += amount
    names = {p.id: p.name for p in plans}
    best = max(plans, key=lambda p: total[p.id], default=None)
    return {
        "kpis": [
            kpi("Plans", len(plans), sub=f"{sum(1 for p in plans if p.is_active)} on sale"),
            kpi("Most popular", best.name if best and total[best.id] else "—", "text"),
            kpi("Without a plan", total[None], sub="Members"),
            kpi("New on a plan", sum(v for k, v in new.items() if k), sub="Joined in this period"),
            kpi("Plan revenue", num(sum(revenue.values(), Decimal(0))), "money", "Approved in this period"),
        ],
        "charts": [
            split("Members per plan", {names.get(k, "No plan"): v for k, v in total.items()}),
            split("Revenue per plan", {names.get(k, "No plan"): v for k, v in revenue.items()}, unit="money"),
            split("New members per plan", {names.get(k, "No plan"): v for k, v in new.items()}, type_="hbar", note="In this period"),
        ],
        "tables": [
            table("Plans", [
                ("name", "Plan", "text"), ("cycle", "Cycle", "text"), ("price", "Price", "money"),
                ("members", "Members", "number"), ("active", "Active", "number"), ("new", "New in period", "number"),
                ("revenue", "Collected in period", "money"), ("status", "Status", "status")],
                [{"name": p.name, "cycle": title(p.cycle), "price": num(p.price), "members": total[p.id],
                  "active": active[p.id], "new": new[p.id], "revenue": num(revenue.get(p.id)),
                  "status": "active" if p.is_active else "inactive"} for p in plans]),
        ],
    }


def staff_report(tenant, start, end, user):
    staff = list(User.objects.filter(tenant=tenant).exclude(role=R.MEMBER).select_related("custom_role"))
    registered = Counter(Member.objects.filter(tenant=tenant, joined_on__gte=start, joined_on__lte=end)
                         .values_list("registered_by", flat=True))
    approvals, amounts = Counter(), defaultdict(Decimal)
    for uid, amount in approved_in(tenant, start, end).values_list("decided_by", "amount_due"):
        approvals[uid] += 1
        amounts[uid] += amount
    walkins = Counter(WalkIn.objects.filter(tenant=tenant, **between("valid_from", start, end)).values_list("approved_by", flat=True))
    spent = Counter(Expense.objects.filter(tenant=tenant, spent_on__gte=start, spent_on__lte=end).values_list("recorded_by", flat=True))
    logs = []
    if user_can(user, "audit", R.VIEW):
        logs = list(branch_trail(tenant).filter(**between("created_at", start, end)).order_by("-created_at"))
    actions = Counter(a.actor_id for a in logs)

    def role(u):
        return u.custom_role.name if u.custom_role else u.get_role_display()

    return {
        "kpis": [
            kpi("Staff accounts", len(staff), sub=f"{sum(1 for u in staff if u.is_active)} active"),
            kpi("Members registered", sum(registered.values()), sub="In this period"),
            kpi("Payments approved", sum(approvals.values()), sub="In this period"),
            kpi("Amount approved", num(sum(amounts.values(), Decimal(0))), "money"),
            kpi("Walk-ins recorded", sum(walkins.values())),
            kpi("Logged actions", len(logs), sub="From the audit log"),
        ],
        "charts": [
            split("Staff by role", Counter(role(u) for u in staff)),
            split("Registrations by staff", {person(u): registered.get(u.id, 0) for u in staff}, type_="hbar"),
            split("Amount approved by staff", {person(u): amounts.get(u.id, 0) for u in staff}, unit="money", type_="hbar"),
            split("Actions by staff", {person(u): actions.get(u.id, 0) for u in staff}, type_="hbar"),
        ],
        "tables": [
            table("Staff performance", [
                ("name", "Name", "text"), ("username", "Username", "text"), ("role", "Role", "text"),
                ("status", "Status", "status"), ("registered", "Registered", "number"),
                ("approvals", "Approvals", "number"), ("approved", "Approved amount", "money"),
                ("walkins", "Walk-ins", "number"), ("expenses", "Expenses entered", "number"),
                ("actions", "Actions", "number"), ("last_login", "Last sign-in", "datetime"), ("joined", "Since", "date")],
                [{"name": person(u), "username": u.username, "role": role(u),
                  "status": "active" if u.is_active else "inactive", "registered": registered.get(u.id, 0),
                  "approvals": approvals.get(u.id, 0), "approved": num(amounts.get(u.id)), "walkins": walkins.get(u.id, 0),
                  "expenses": spent.get(u.id, 0), "actions": actions.get(u.id, 0), "last_login": stamp(u.last_login),
                  "joined": day_of(u.date_joined).isoformat()} for u in staff]),
            table("Activity log", [("when", "Time", "datetime"), ("who", "Who", "text"), ("action", "Action", "text"),
                                   ("entity", "On", "text")],
                  [{"when": stamp(a.created_at), "who": a.actor_name, "action": title(a.action.replace(".", " ")),
                    "entity": title(a.entity)} for a in logs]),
        ],
    }


# key -> (module whose view permission is needed, branch feature or None, builder)
SECTIONS = {
    "members": ("members", None, members_report),
    "clients": ("members", None, clients_report),
    "trainers": ("freelancers", None, trainers_report),
    "payments": ("payments", None, payments_report),
    "walk-ins": ("walkins", None, walkins_report),
    "attendance": ("door", None, attendance_report),
    "classes": ("classes", "classes", classes_report),
    "cashbook": ("cashbook", None, cashbook_report),
    "plans": ("plans", None, plans_report),
    "staff": ("staff", None, staff_report),
}


def available(user, tenant):
    return [key for key, (module, feature, _) in SECTIONS.items()
            if user_can(user, module, R.VIEW) and (not feature or feature in (tenant.modules or []))]


class SectionListView(APIView):
    """The report sections this account may open."""

    module = "reports"
    permission_classes = [ModulePermission]
    allow_when_locked = True

    def get(self, request):
        return Response({"sections": available(request.user, resolve_tenant(request))})


class SectionView(APIView):
    module = "reports"
    permission_classes = [ModulePermission]
    allow_when_locked = True

    def get(self, request, section):
        if section not in SECTIONS:
            raise NotFound("There is no such report.")
        tenant = resolve_tenant(request)
        if section not in available(request.user, tenant):
            raise PermissionDenied("Your role cannot open this report.")
        start, end = _range(request)
        body = SECTIONS[section][2](tenant, start, end, request.user)
        return Response({"section": section, "range": {"from": start.isoformat(), "to": end.isoformat()}, **body})
