"""Runs: one class held every day from a first date to a last date, at the same time of day. Each day
is its own session, with its own seats, bookings and attendance; the days of a run share `series`."""
from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.notifications import services as notifications

from . import services
from .models import Booking, ClassSession

MAX_DAYS = 366


def local_day(session) -> date:
    return timezone.localtime(session.starts_at).date()


def run_of(session) -> list[ClassSession]:
    """Every day of the run this session belongs to; a single class is a run of its own."""
    if not session.series:
        return [session]
    return list(ClassSession.objects.filter(tenant=session.tenant, series=session.series).order_by("starts_at", "id"))


def _at(day: date, clock: time) -> datetime:
    return timezone.make_aware(datetime.combine(day, clock), timezone.get_current_timezone())


class RunClash(services.TrainerClash):
    """A trainer is already busy on some days of the run."""

    def __init__(self, tenant, trainers, plan, found, exclude):
        starts, ends = plan[0][1], plan[0][2]
        super().__init__(tenant, trainers, starts, ends, found, exclude)
        self.plan = plan

    def body(self) -> dict:
        data = super().body()
        data["next_free"] = self._next_free()
        return data

    def _next_free(self):
        """The first time of day, at or after the wanted one, free on every day that was checked."""
        ids = [u.id for u in self.trainers]
        tz = timezone.get_current_timezone()
        first_day, starts, ends = self.plan[0][0], self.plan[0][1], self.plan[0][2]
        length, clock = ends - starts, timezone.localtime(starts).time()
        for _ in range(200):
            latest = None
            for day, *_rest in self.plan:
                at = _at(day, clock)
                busy = services.clashes(self.tenant, ids, at, at + length, self.exclude)
                for s in busy:
                    over = timezone.localtime(s.ends_at, tz)
                    if over.date() != day:
                        return None
                    latest = over.time() if latest is None else max(latest, over.time())
            if latest is None:
                at = _at(first_day, clock)
                return {"starts_at": timezone.localtime(at).isoformat(),
                        "ends_at": timezone.localtime(at + length).isoformat()}
            clock = latest
            if timezone.localtime(_at(first_day, clock) + length).date() != first_day:
                return None
        return None


def _tell(session, kind: str, title: str, body: str, key: str):
    for b in session.bookings.exclude(status=Booking.Status.CANCELLED).select_related("member__user"):
        if b.member.user_id:
            notifications.notify(b.member.user, kind, title, body, data={"session_id": session.id},
                                 tenant=session.tenant, dedupe_key=f"{key}:{b.member_id}")


@transaction.atomic
def delete_sessions(sessions) -> int:
    """Remove these days with their bookings. Members booked on a day still to come are told."""
    now = timezone.now()
    for s in sessions:
        if s.status == ClassSession.Status.SCHEDULED and s.starts_at > now:
            _tell(s, "class_cancelled", f"{services.label(s).title()} cancelled",
                  f"{s.name} on {timezone.localtime(s.starts_at):%b %d at %H:%M} was removed from the schedule.",
                  f"session:{s.id}:deleted")
        s.delete()
    return len(sessions)


@transaction.atomic
def save_run(tenant, *, source: ClassSession | None, fields: dict, people: list, from_date: date, to_date: date,
             start_time: time, end_time: time, into=(), may_delete=lambda: None) -> dict:
    """Create a run, or change the one `source` belongs to. Days that already began stay as they were.
    A day taken out of a run (deleted or merged away) stays out unless it lies beyond the old dates.
    `into` names the clashing sessions to merge with."""
    now = timezone.now()
    days = [from_date + timedelta(days=i) for i in range((to_date - from_date).days + 1)]
    existing = run_of(source) if source else []
    # A single class can be edited whenever; in a longer run, history is left alone.
    frozen = [s for s in existing if s.starts_at <= now] if len(existing) > 1 else []
    editable = [s for s in existing if s not in frozen]
    held = {local_day(s) for s in frozen}
    mine = {local_day(s): s for s in editable}
    span = (min(map(local_day, existing)), max(map(local_day, existing))) if existing else None
    if len(existing) == 1 and local_day(existing[0]) not in days:
        mine, span = {from_date: existing[0]}, (from_date, from_date)  # moved to other dates, bookings and all
    removed = [s for day, s in mine.items() if day not in days]

    wanted_ids = {u.id for u in people}
    plan = []  # (day, starts, ends, session or None, needs a clash check)
    for day in days:
        if day in held:
            continue
        starts, ends = _at(day, start_time), _at(day, end_time)
        s = mine.get(day)
        if s is None:
            if span and span[0] <= day <= span[1]:
                continue
            if source and starts <= now:
                continue
            plan.append((day, starts, ends, None, True))
            continue
        moved = (starts, ends) != (s.starts_at, s.ends_at)
        crew = wanted_ids != {u.id for u in s.all_trainers}
        plan.append((day, starts, ends, s, s.status == ClassSession.Status.SCHEDULED and (moved or crew)))

    list(User.objects.select_for_update().filter(pk__in=wanted_ids).order_by("pk"))
    own = [s.id for s in editable]
    clashing = {}
    for day, starts, ends, s, check in plan:
        found = services.clashes(tenant, list(wanted_ids), starts, ends, own) if check else []
        if found:
            clashing[day] = found
    unmerged = {s.id: s for found in clashing.values() for s in found if s.id not in set(into)}
    if unmerged:
        found = {s.id: s for rows in clashing.values() for s in rows}
        checked = [p for p in plan if p[4]]
        raise RunClash(tenant, people, checked, sorted(found.values(), key=lambda s: (s.starts_at, s.id)), own)

    if removed:
        may_delete()
    series = (source.series if source else None) or (uuid.uuid4() if len(days) > 1 else None)
    saved, merged = [], []
    for day, starts, ends, s, check in plan:
        if day in clashing:
            draft = {**fields, "starts_at": starts, "ends_at": ends}
            merged.append(services.merge_sessions(tenant, [c.id for c in clashing[day]], draft, people, s))
            continue
        saved.append(_write(tenant, s, fields, people, starts, ends, series))
    for s in frozen:
        if s.series != series:
            s.series = series
            s.save(update_fields=["series", "updated_at"])
    delete_sessions(removed)
    if not saved and not merged and not frozen:
        raise services.BookingError("None of these days can be scheduled. Choose dates still to come.",
                                    "empty_run", 400)
    return {"sessions": saved + merged, "saved": len(saved), "merged": len(merged), "removed": len(removed)}


def _write(tenant, session, fields, people, starts, ends, series) -> ClassSession:
    """Create or change one day."""
    lead = people[0] if people else None
    if session is None:
        session = ClassSession.objects.create(tenant=tenant, series=series, trainer=lead, starts_at=starts,
                                              ends_at=ends, **fields)
        session.co_trainers.set(people[1:])
        return session
    taken = services.taken_seats(session)
    if fields["capacity"] < taken:
        raise services.BookingError(
            f"{timezone.localtime(session.starts_at):%b %d} already has {taken} members booked. "
            "Raise the capacity.", "capacity_below_taken", 400)
    moved = (starts, ends) != (session.starts_at, session.ends_at)
    for key, value in fields.items():
        setattr(session, key, value)
    session.trainer, session.starts_at, session.ends_at, session.series = lead, starts, ends, series
    session.save()
    session.co_trainers.set(people[1:])
    if moved and session.status == ClassSession.Status.SCHEDULED and starts > timezone.now():
        _tell(session, "class_changed", f"{services.label(session).title()} time changed",
              f"{session.name} is now on {timezone.localtime(starts):%b %d at %H:%M}.",
              f"session:{session.id}:moved:{session.updated_at.timestamp()}")
    if session.status == ClassSession.Status.SCHEDULED:
        services.promote_waitlist(session)
    return session
