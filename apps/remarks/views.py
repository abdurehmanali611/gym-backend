from datetime import date, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.classes import services as class_services
from apps.classes.models import ClassSession
from apps.classes.serializers import SessionSerializer
from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission, TenantLocked, effective_base_role
from apps.core.tenancy import resolve_tenant
from apps.notifications import services as notifications
from apps.workouts.models import ProgressEntry, WorkoutPlan

from .models import ReviewLog, SessionOutcome, TrainerFeedback

PAGE = 50
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _day(value, name, default=None):
    if not value:
        return default
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({name: "Use dates like 2026-03-31."})


def _range(request, days=30):
    """`?from=&to=`, by default the last `days` days up to today."""
    end = _day(request.query_params.get("to"), "to", timezone.localdate())
    start = _day(request.query_params.get("from"), "from", end - timedelta(days=days))
    if start > end:
        raise ValidationError({"from": "Must not be after the end date."})
    if (end - start).days > 366:
        raise ValidationError({"from": "Choose a year or less."})
    return start, end


def _trainer_id(request):
    value = request.query_params.get("trainer")
    if value and not value.isdigit():
        raise ValidationError({"trainer": "Use a trainer's number."})
    return int(value) if value else None


def _trainers(tenant):
    return User.objects.filter(tenant=tenant).filter(
        Q(role=R.EMPLOYEE_TRAINER) | Q(custom_role__base_role=R.EMPLOYEE_TRAINER))


def _name(user):
    return user.display_name if user else None


def _kind(session) -> str:
    return "class" if session.template_id else "event"


class _Staff(APIView):
    permission_classes = [ModulePermission]
    module = "remarks"

    @property
    def tenant(self):
        if not hasattr(self, "_tenant"):
            self._tenant = resolve_tenant(self.request)
        return self._tenant


# --- outcomes ------------------------------------------------------------------------


def _past_sessions(tenant, start, end, trainer=None):
    """Events and classes that are over, were not cancelled and had a trainer."""
    qs = ClassSession.objects.filter(tenant=tenant, status=ClassSession.Status.SCHEDULED, ends_at__lte=timezone.now(),
                                     starts_at__date__gte=start, starts_at__date__lte=end)
    qs = qs.filter(Q(trainer__isnull=False) | Q(co_trainers__isnull=False))
    if trainer:
        qs = qs.filter(pk__in=ClassSession.objects.filter(class_services.led_by([trainer])).values("pk"))
    return qs.distinct().select_related("trainer", "outcome__marked_by").prefetch_related("co_trainers") \
        .order_by("-starts_at", "-id")


def _outcome_row(s):
    o = getattr(s, "outcome", None)
    return {"session": s.id, "name": s.name, "kind": _kind(s), "starts_at": s.starts_at, "ends_at": s.ends_at,
            "room": s.room, "trainers": [{"id": u.id, "name": u.display_name} for u in s.all_trainers],
            "outcome": None if o is None else {
                "id": o.id, "done": o.done, "reason": o.reason, "marked_by_name": _name(o.marked_by),
                "marked_at": o.marked_at, "acknowledged_at": o.acknowledged_at}}


def _state(row) -> str:
    return "pending" if row["outcome"] is None else "done" if row["outcome"]["done"] else "not_done"


class Outcomes(_Staff):
    tenant_module = "classes"

    def get(self, request):
        start, end = _range(request)
        rows = [_outcome_row(s) for s in _past_sessions(self.tenant, start, end, _trainer_id(request))]
        kind = request.query_params.get("kind")
        if kind:
            rows = [r for r in rows if r["kind"] == kind]
        summary = {k: sum(_state(r) == k for r in rows) for k in ("pending", "done", "not_done")}
        wanted = request.query_params.get("state")
        if wanted:
            rows = [r for r in rows if _state(r) == wanted]
        return Response({"from": start, "to": end, "summary": summary, "count": len(rows), "results": rows})


class OutcomeInput(serializers.Serializer):
    done = serializers.BooleanField()
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if not attrs["done"] and not attrs["reason"].strip():
            raise serializers.ValidationError({"reason": "Say why it was not done."})
        attrs["reason"] = "" if attrs["done"] else attrs["reason"].strip()
        return attrs


class MarkOutcome(_Staff):
    tenant_module = "classes"
    perm_map = {"put": R.EDIT}

    @transaction.atomic
    def put(self, request, session_id):
        session = ClassSession.objects.filter(tenant=self.tenant, pk=session_id).first()
        if session is None:
            raise NotFound("Unknown event or class.")
        people = session.all_trainers
        if session.status == ClassSession.Status.CANCELLED or session.ends_at > timezone.now():
            raise ValidationError("Only a past event or class can be marked.")
        if not people:
            raise ValidationError("It had no trainer, so there is nothing to mark.")
        ser = OutcomeInput(data=request.data)
        ser.is_valid(raise_exception=True)
        done, reason = ser.validated_data["done"], ser.validated_data["reason"]
        # An outcome is final. One row per session, so two people marking at once cannot both win.
        _outcome, created = SessionOutcome.objects.get_or_create(
            session=session, defaults={"done": done, "reason": reason, "tenant": self.tenant,
                                       "marked_by": request.user, "marked_at": timezone.now()})
        if not created:
            return Response({"detail": "This was already marked.", "code": "already_marked"},
                            status=status.HTTP_409_CONFLICT)
        record(request.user, "session_outcome.marked", tenant=self.tenant, entity="class_session",
               entity_id=session.id, done=done)
        label = _kind(session)
        body = f"{session.name} on {timezone.localtime(session.starts_at):%b %d at %H:%M}."
        for user in people:
            notifications.notify(user, "outcome_marked", f"Your {label} was marked {'done' if done else 'not done'}",
                                 body if done else f"{body} Reason: {reason}", data={"session_id": session.id},
                                 tenant=self.tenant)
        session = ClassSession.objects.select_related("trainer", "outcome__marked_by").get(pk=session.pk)
        return Response(_outcome_row(session))


# --- reviews -------------------------------------------------------------------------


def _reviewable(tenant, kind):
    """Plans or progress entries written by a trainer (members' own entries are not reviewed)."""
    if kind == "plan":
        model, author = WorkoutPlan, "trainer"
    elif kind == "progress":
        model, author = ProgressEntry, "recorded_by"
    else:
        raise ValidationError({"kind": "Use plan or progress."})
    qs = model.objects.filter(tenant=tenant, **{f"{author}__in": _trainers(tenant).values("id")})
    return qs.select_related("member", author, "reviewed_by").order_by("-updated_at", "-id"), author


def _title(kind, entry) -> str:
    return entry.title if kind == "plan" else f"Progress on {entry.date:%b %d, %Y}"


def _review_row(kind, obj, author):
    who = getattr(obj, author)
    if kind == "plan":
        day = timezone.localtime(obj.created_at).date()
        content = {"notes": obj.notes, "days": obj.days, "is_active": obj.is_active}
    else:
        day = obj.date
        content = {"weight": None if obj.weight is None else str(obj.weight),
                   "body_fat": None if obj.body_fat is None else str(obj.body_fat),
                   "measurements": obj.measurements, "note": obj.note}
    return {"kind": kind, "id": obj.id, "trainer": who.id, "trainer_name": who.display_name, "member": obj.member_id,
            "member_name": obj.member.full_name, "title": _title(kind, obj), "date": day,
            "updated_at": obj.updated_at, "status": obj.review_status, "comment": obj.review_comment,
            "reviewed_by_name": _name(obj.reviewed_by), "reviewed_at": obj.reviewed_at, "content": content}


class Reviews(_Staff):
    def get(self, request):
        kind = request.query_params.get("kind", "plan")
        qs, author = _reviewable(self.tenant, kind)
        trainer = _trainer_id(request)
        if trainer:
            qs = qs.filter(**{f"{author}_id": trainer})
        summary = {k: qs.filter(review_status=k).count() for k in ("pending", "accepted", "sent_back")}
        wanted = request.query_params.get("status")
        if wanted:
            qs = qs.filter(review_status=wanted)
        page = request.query_params.get("page", "1")
        page = max(int(page), 1) if page.isdigit() else 1
        count = qs.count()
        rows = [_review_row(kind, o, author) for o in qs[(page - 1) * PAGE:page * PAGE]]
        return Response({"summary": summary, "count": count, "page": page, "page_size": PAGE, "results": rows})


class DecisionInput(serializers.Serializer):
    decision = serializers.ChoiceField(choices=ReviewLog.Decision.choices)
    comment = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")

    def validate(self, attrs):
        attrs["comment"] = attrs["comment"].strip()
        if attrs["decision"] == "sent_back" and not attrs["comment"]:
            raise serializers.ValidationError({"comment": "Say what should be revised."})
        return attrs


class Decide(_Staff):
    perm_map = {"post": R.EDIT}

    @transaction.atomic
    def post(self, request, kind, pk):
        qs, author = _reviewable(self.tenant, kind)
        obj = qs.filter(pk=pk).first()
        if obj is None:
            raise NotFound("Unknown entry.")
        ser = DecisionInput(data=request.data)
        ser.is_valid(raise_exception=True)
        decision, comment = ser.validated_data["decision"], ser.validated_data["comment"]
        # A decision is final; only the trainer's next edit opens the entry again. The condition is part of
        # the update so that two people deciding at once cannot both win. `update` leaves `updated_at` alone.
        decided = type(obj).objects.filter(pk=obj.pk, review_status="pending").update(
            review_status=decision, review_comment=comment, reviewed_by=request.user, reviewed_at=timezone.now())
        if not decided:
            return Response({"detail": "This was already reviewed. It opens again when the trainer changes it.",
                             "code": "already_reviewed"}, status=status.HTTP_409_CONFLICT)
        obj.refresh_from_db(fields=["review_status", "review_comment", "reviewed_by", "reviewed_at"])
        who = getattr(obj, author)
        ReviewLog.objects.create(tenant=self.tenant, kind=kind, trainer=who, decision=decision, comment=comment,
                                 reviewed_by=request.user, **{kind: obj})
        record(request.user, f"review.{decision}", tenant=self.tenant, entity=kind, entity_id=obj.id)
        what = "workout plan" if kind == "plan" else "progress entry"
        verdict = "accepted" if decision == "accepted" else "sent back"
        notifications.notify(who, "review_decided", f"Your {what} was {verdict}",
                             f"For {obj.member.full_name}." + (f" {comment}" if comment else ""),
                             data={"kind": kind, "id": obj.id, "member_id": obj.member_id}, tenant=self.tenant)
        return Response(_review_row(kind, obj, author))


# --- feedback ------------------------------------------------------------------------


def _feedback_row(f):
    return {"id": f.id, "trainer": f.trainer_id, "trainer_name": f.trainer.display_name, "message": f.message,
            "author_name": _name(f.author), "created_at": f.created_at, "acknowledged_at": f.acknowledged_at}


def _feedback(tenant):
    return TrainerFeedback.objects.filter(tenant=tenant).select_related("trainer", "author")


class FeedbackInput(serializers.Serializer):
    trainer = serializers.IntegerField()
    message = serializers.CharField(max_length=2000)


class Feedback(_Staff):
    perm_map = {"post": R.CREATE}

    def get(self, request):
        start, end = _range(request, days=90)
        qs = _feedback(self.tenant).filter(created_at__date__gte=start, created_at__date__lte=end)
        trainer = _trainer_id(request)
        if trainer:
            qs = qs.filter(trainer_id=trainer)
        rows = [_feedback_row(f) for f in qs]
        return Response({"from": start, "to": end, "count": len(rows), "results": rows})

    def post(self, request):
        ser = FeedbackInput(data=request.data)
        ser.is_valid(raise_exception=True)
        trainer = _trainers(self.tenant).filter(pk=ser.validated_data["trainer"], is_active=True).first()
        if trainer is None:
            raise ValidationError({"trainer": "Choose a trainer of this branch."})
        row = TrainerFeedback.objects.create(tenant=self.tenant, trainer=trainer, author=request.user,
                                             message=ser.validated_data["message"])
        record(request.user, "trainer_feedback.created", tenant=self.tenant, entity="trainer_feedback",
               entity_id=row.id, trainer=trainer.id)
        notifications.notify(trainer, "trainer_feedback", "New feedback from the front desk", row.message,
                             data={"feedback_id": row.id}, tenant=self.tenant)
        return Response(_feedback_row(row), status=status.HTTP_201_CREATED)


# --- manager views -------------------------------------------------------------------


def _outcome_item(o):
    s = o.session
    return {"id": o.id, "session": s.id, "name": s.name, "kind": _kind(s), "starts_at": s.starts_at, "done": o.done,
            "reason": o.reason, "marked_by_name": _name(o.marked_by), "marked_at": o.marked_at,
            "acknowledged_at": o.acknowledged_at}


def _review_item(r):
    entry = r.plan if r.kind == "plan" else r.progress
    return {"id": r.id, "kind": r.kind, "entry": entry.id, "title": _title(r.kind, entry),
            "member": entry.member_id, "member_name": entry.member.full_name, "decision": r.decision,
            "comment": r.comment, "reviewed_by_name": _name(r.reviewed_by), "created_at": r.created_at,
            "acknowledged_at": r.acknowledged_at, "current_status": entry.review_status}


def _outcomes(tenant):
    return SessionOutcome.objects.filter(tenant=tenant).select_related("session__trainer", "marked_by") \
        .prefetch_related("session__co_trainers").order_by("-marked_at", "-id")


def _outcomes_of(tenant, trainer_id):
    led = ClassSession.objects.filter(class_services.led_by([trainer_id])).values("pk")
    return _outcomes(tenant).filter(session_id__in=led)


def _reviews(tenant):
    return ReviewLog.objects.filter(tenant=tenant).select_related("trainer", "reviewed_by", "plan__member",
                                                                  "progress__member")


class Activity(_Staff):
    """Outcomes, review decisions and feedback, newest first."""

    def get(self, request):
        start, end = _range(request)
        trainer = _trainer_id(request)
        outcomes = _outcomes_of(self.tenant, trainer) if trainer else _outcomes(self.tenant)
        reviews = _reviews(self.tenant)
        feedback = _feedback(self.tenant)
        if trainer:
            reviews, feedback = reviews.filter(trainer_id=trainer), feedback.filter(trainer_id=trainer)
        items = []
        for o in outcomes.filter(marked_at__date__gte=start, marked_at__date__lte=end):
            items.append({"type": "outcome", "id": o.id, "at": o.marked_at, "ok": o.done,
                          "trainer_name": ", ".join(u.display_name for u in o.session.all_trainers),
                          "title": o.session.name, "kind": _kind(o.session), "detail": o.reason,
                          "by_name": _name(o.marked_by)})
        for r in reviews.filter(created_at__date__gte=start, created_at__date__lte=end):
            item = _review_item(r)
            items.append({"type": "review", "id": r.id, "at": r.created_at, "ok": r.decision == "accepted",
                          "trainer_name": r.trainer.display_name,
                          "title": f"{item['title']} · {item['member_name']}", "kind": r.kind, "detail": r.comment,
                          "by_name": item["reviewed_by_name"]})
        for f in feedback.filter(created_at__date__gte=start, created_at__date__lte=end):
            items.append({"type": "feedback", "id": f.id, "at": f.created_at, "ok": None,
                          "trainer_name": f.trainer.display_name, "title": "Feedback", "kind": "feedback",
                          "detail": f.message, "by_name": _name(f.author)})
        items.sort(key=lambda i: i["at"], reverse=True)
        return Response({"from": start, "to": end, "count": len(items), "results": items[:200]})


class Report(_Staff):
    """Per trainer for a date range: events and classes done or not, reviews, feedback."""

    def get(self, request):
        start, end = _range(request)
        only = _trainer_id(request)
        people = _trainers(self.tenant).order_by("first_name", "username")
        if only:
            people = people.filter(pk=only)
        rows = {u.id: {"trainer": u.id, "name": u.display_name,
                       "events": {"done": 0, "not_done": 0, "pending": 0},
                       "classes": {"done": 0, "not_done": 0, "pending": 0},
                       "plans": {"accepted": 0, "sent_back": 0},
                       "progress": {"accepted": 0, "sent_back": 0}, "feedback": 0} for u in people}
        not_done = []
        for s in _past_sessions(self.tenant, start, end, only):
            row = _outcome_row(s)
            state = _state(row)
            for t in row["trainers"]:
                if t["id"] in rows:
                    rows[t["id"]]["classes" if row["kind"] == "class" else "events"][state] += 1
            if state == "not_done":
                not_done.append({"session": s.id, "name": s.name, "kind": row["kind"], "starts_at": s.starts_at,
                                 "trainer_names": ", ".join(t["name"] for t in row["trainers"]),
                                 "reason": row["outcome"]["reason"]})
        in_range = {"tenant": self.tenant, "created_at__date__gte": start, "created_at__date__lte": end}
        for r in ReviewLog.objects.filter(**in_range):
            if r.trainer_id in rows:
                rows[r.trainer_id]["plans" if r.kind == "plan" else "progress"][r.decision] += 1
        for f in TrainerFeedback.objects.filter(**in_range):
            if f.trainer_id in rows:
                rows[f.trainer_id]["feedback"] += 1
        return Response({"from": start, "to": end, "trainers": list(rows.values()), "not_done": not_done})


# --- the trainer's own ---------------------------------------------------------------


class _Trainer(APIView):
    """For the signed-in employee trainer only."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        user = request.user
        if not user.tenant_id or effective_base_role(user) != R.EMPLOYEE_TRAINER:
            raise PermissionDenied("Only a trainer can use this.")
        if user.tenant.status in ("locked", "suspended") or getattr(user.tenant, "billing_hold", False):
            raise TenantLocked()


class MyRemarks(_Trainer):
    """`GET /trainer/remarks/?unacknowledged=1`."""

    def get(self, request):
        user = request.user
        outcomes = _outcomes_of(user.tenant, user.id)
        reviews = _reviews(user.tenant).filter(trainer=user)
        feedback = _feedback(user.tenant).filter(trainer=user)
        waiting = sum(q.filter(acknowledged_at__isnull=True).count() for q in (outcomes, reviews, feedback))
        if request.query_params.get("unacknowledged") in ("1", "true"):
            outcomes, reviews, feedback = (q.filter(acknowledged_at__isnull=True)
                                           for q in (outcomes, reviews, feedback))
        return Response({"unacknowledged": waiting, "outcomes": [_outcome_item(o) for o in outcomes[:100]],
                         "reviews": [_review_item(r) for r in reviews[:100]],
                         "feedback": [_feedback_row(f) for f in feedback[:100]]})


class Acknowledge(_Trainer):
    """The trainer accepts an outcome, review or feedback."""

    def post(self, request, what, pk):
        user = request.user
        if what == "outcome":
            qs = _outcomes_of(user.tenant, user.id)
        elif what == "review":
            qs = _reviews(user.tenant).filter(trainer=user)
        elif what == "feedback":
            qs = _feedback(user.tenant).filter(trainer=user)
        else:
            raise NotFound("Use outcome, review or feedback.")
        row = qs.filter(pk=pk).first()
        if row is None:
            raise NotFound("Not found.")
        if row.acknowledged_at is None:
            row.acknowledged_at = timezone.now()
            row.save(update_fields=["acknowledged_at", "updated_at"])
        return Response({"id": row.id, "acknowledged_at": row.acknowledged_at})


def _is_day(value, weekday: int) -> bool:
    """"Monday", "monday" or "Mon" all mean Monday."""
    text = str(value or "").strip().lower()
    return len(text) >= 3 and WEEKDAYS[weekday].lower().startswith(text)


class MyDay(_Trainer):
    """`GET /trainer/day/?date=`: the trainer's events and classes that day, and the active plans they wrote
    that have a day for that weekday."""

    def get(self, request):
        user = request.user
        day = _day(request.query_params.get("date"), "date", timezone.localdate())
        sessions = []
        if "classes" in (user.tenant.modules or []):
            class_services.top_up_all(user.tenant)
            led = ClassSession.objects.filter(class_services.led_by([user.id])).values("pk")
            sessions = ClassSession.objects.filter(pk__in=led, tenant=user.tenant, starts_at__date=day) \
                .select_related("trainer").prefetch_related("bookings", "co_trainers").order_by("starts_at", "id")
        plans = []
        for p in WorkoutPlan.objects.filter(tenant=user.tenant, trainer=user, is_active=True,
                                            member__assigned_trainer=user).select_related("member") \
                .order_by("member__full_name", "id"):
            for d in p.days or []:
                if isinstance(d, dict) and _is_day(d.get("day"), day.weekday()):
                    plans.append({"plan": p.id, "member": p.member_id, "member_name": p.member.full_name,
                                  "title": p.title, "day_name": d.get("name") or d.get("day"),
                                  "exercises": d.get("exercises", []), "review_status": p.review_status})
        return Response({"date": day, "weekday": WEEKDAYS[day.weekday()],
                         "sessions": SessionSerializer(sessions, many=True, context={"tenant": user.tenant}).data,
                         "plans": plans})
