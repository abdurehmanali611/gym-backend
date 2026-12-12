"""Booking rules: capacity, waitlist (promoted on cancel), cancel cutoff, one booking per
member per session, and only active, paid-up members may book. A trainer leads one class at a time:
two scheduled sessions that share a trainer may not overlap (back to back is fine)."""
from __future__ import annotations

from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException

from apps.accounts.models import User
from apps.notifications import services as notifications
from apps.payments import services as pay

from .models import Booking, ClassSession, ClassTemplate


class BookingError(APIException):
    status_code = 409

    def __init__(self, detail, code, status_code=None):
        super().__init__(detail=detail, code=code)
        if status_code:
            self.status_code = status_code


def led_by(trainer_ids) -> Q:
    """Sessions any of these trainers is on. Use with `.distinct()`."""
    return Q(trainer_id__in=trainer_ids) | Q(co_trainers__id__in=trainer_ids)


def clashes(tenant, trainer_ids, starts, ends, exclude=()) -> list[ClassSession]:
    """Scheduled sessions that overlap this time and share one of these trainers."""
    if not trainer_ids:
        return []
    return list(ClassSession.objects.filter(
        led_by(trainer_ids), tenant=tenant, status=ClassSession.Status.SCHEDULED,
        starts_at__lt=ends, ends_at__gt=starts)
        .exclude(pk__in=[x for x in exclude if x]).distinct().order_by("starts_at", "id"))


def label(session) -> str:
    """What a session is called: a template makes classes, one scheduled on its own is an event."""
    return "class" if session.template_id else "event"


class TrainerClash(Exception):
    """A trainer would be in two classes at once. `body()` is what the client is told."""

    def __init__(self, tenant, trainers, starts, ends, found, exclude=()):
        super().__init__("A trainer is already booked at this time.")
        self.tenant, self.trainers, self.starts, self.ends = tenant, list(trainers), starts, ends
        self.found, self.exclude = found, list(exclude)

    def body(self) -> dict:
        ids = [u.id for u in self.trainers]
        # The first time at or after the wanted one when all of them are free for as long.
        free, length = self.starts, self.ends - self.starts
        for _ in range(200):
            busy = clashes(self.tenant, ids, free, free + length, self.exclude)
            if not busy:
                break
            free = max(s.ends_at for s in busy)
        stamp = lambda t: timezone.localtime(t).isoformat()
        return {
            "detail": str(self), "code": "trainer_conflict",
            "conflicts": [{
                "id": s.id, "name": s.name, "room": s.room, "starts_at": stamp(s.starts_at),
                "ends_at": stamp(s.ends_at), "booked_count": taken_seats(s),
                "trainers": [u.display_name for u in s.all_trainers if u.id in ids],
            } for s in self.found],
            "next_free": {"starts_at": stamp(free), "ends_at": stamp(free + length)},
        }


def assert_trainers_free(tenant, trainers, starts, ends, exclude=()):
    """Call inside a transaction: the trainers' rows are locked so two saves cannot both slip through."""
    ids = [u.id for u in trainers]
    list(User.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    found = clashes(tenant, ids, starts, ends, exclude)
    if found:
        raise TrainerClash(tenant, trainers, starts, ends, found, exclude)


@transaction.atomic
def merge_sessions(tenant, into_ids, draft: dict, people: list, source: ClassSession | None = None) -> ClassSession:
    """Fold a new or edited session (`draft`, led by `people`) into the sessions it clashes with. The
    earliest of those stays; it covers the whole time, with every trainer and every booking."""
    targets = list(ClassSession.objects.select_for_update()
                   .filter(tenant=tenant, pk__in=into_ids, status=ClassSession.Status.SCHEDULED)
                   .order_by("starts_at", "id"))
    if not targets or len(targets) != len(set(into_ids)) or (source and source.id in into_ids):
        raise BookingError("What you are merging with has changed. Check the schedule and try again.",
                           "merge_stale")
    keeper = targets[0]
    absorbed = targets[1:] + ([source] if source else [])
    starts = min([draft["starts_at"]] + [s.starts_at for s in targets])
    ends = max([draft["ends_at"]] + [s.ends_at for s in targets])
    trainers = {}
    for u in [u for s in targets for u in s.all_trainers] + list(people):
        trainers.setdefault(u.id, u)
    trainers = list(trainers.values())
    assert_trainers_free(tenant, trainers, starts, ends, [s.id for s in targets + absorbed])

    name = " + ".join(dict.fromkeys([s.name for s in targets] + [draft["name"]]))[:120]
    capacity = max([draft.get("capacity") or 1] + [s.capacity for s in targets])
    room = next((r for r in [s.room for s in targets] + [draft.get("room", "")] if r), "")
    live = Booking.objects.exclude(status=Booking.Status.CANCELLED)
    # Who was told what, so that only people whose class changed hear about it.
    before = {b.member_id: b for b in live.filter(session__in=targets + absorbed)
              .select_related("session", "member__user")}
    told = {m: (b.session.starts_at, b.session.name) for m, b in before.items()}

    held = {b.member_id: b for b in keeper.bookings.select_for_update()}
    for old in absorbed:
        for b in list(live.filter(session=old)):
            mine = held.get(b.member_id)
            if mine is None:
                b.session = keeper
                b.save(update_fields=["session", "updated_at"])
                held[b.member_id] = b
                continue
            # Already on the class that stays: keep one booking, the better of the two.
            if mine.status == Booking.Status.CANCELLED or (
                    mine.status == Booking.Status.WAITLIST and b.status != Booking.Status.WAITLIST):
                mine.status, mine.waitlisted_at, mine.cancelled_at = b.status, b.waitlisted_at, None
                mine.booked_by = b.booked_by
                mine.save()
            b.status, b.cancelled_at, b.waitlisted_at = Booking.Status.CANCELLED, timezone.now(), None
            b.save()

    moved_from = (keeper.starts_at, keeper.ends_at) if keeper.starts_at != starts else None
    keeper.name, keeper.starts_at, keeper.ends_at, keeper.room = name, starts, ends, room
    keeper.capacity = max(capacity, taken_seats(keeper))
    keeper.trainer = trainers[0] if trainers else None
    keeper.save()
    keeper.co_trainers.set(trainers[1:])

    for old in absorbed:
        if old.template_id:
            # Kept as cancelled, so generating the weekly template does not bring it back.
            old.status = ClassSession.Status.CANCELLED
            old.save(update_fields=["status", "updated_at"])
        else:
            old.delete()
    if moved_from and keeper.template_id:
        ClassSession.objects.create(
            tenant=tenant, template=keeper.template, name=keeper.name, starts_at=moved_from[0],
            ends_at=moved_from[1], capacity=keeper.capacity, status=ClassSession.Status.CANCELLED)
    promote_waitlist(keeper)

    when = f"{timezone.localtime(starts):%b %d at %H:%M}"
    for member_id, b in before.items():
        if b.member.user_id and told[member_id] != (starts, name):
            notifications.notify(
                b.member.user, "class_changed", "Booking updated",
                f"Your booking for {told[member_id][1]} is now part of {name} on {when}.",
                data={"session_id": keeper.id}, tenant=tenant,
                dedupe_key=f"session:{keeper.id}:merged:{member_id}:{keeper.updated_at.timestamp()}")
    return keeper


def taken_seats(session) -> int:
    return session.bookings.filter(status__in=[Booking.Status.BOOKED, Booking.Status.ATTENDED]).count()


def seats_left(session) -> int:
    return max(session.capacity - taken_seats(session), 0)


def assert_member_can_book(member):
    if member.status != "active":
        raise BookingError("Only active members can book.", "member_not_active", 403)
    ev = pay.evaluate_subject(member)
    if ev.needs_setup:
        raise BookingError("Your membership has no payment plan yet. Ask the front desk.", "no_payment_plan", 403)
    if ev.blocked:
        raise BookingError("Your payment is overdue. Pay to book.", "payment_overdue", 403)


@transaction.atomic
def book(session: ClassSession, member, *, by=None) -> Booking:
    session = ClassSession.objects.select_for_update().get(pk=session.pk)
    if session.tenant_id != member.tenant_id:
        raise BookingError("Unknown event or class.", "not_found", 404)
    if session.status != ClassSession.Status.SCHEDULED:
        raise BookingError(f"This {label(session)} was cancelled.", "session_cancelled")
    if session.starts_at <= timezone.now():
        raise BookingError(f"This {label(session)} already started.", "session_started")
    assert_member_can_book(member)
    existing = Booking.objects.filter(session=session, member=member).first()
    if existing and existing.status != Booking.Status.CANCELLED:
        raise BookingError(f"You already have a booking for this {label(session)}.", "already_booked")
    status = Booking.Status.BOOKED if taken_seats(session) < session.capacity else Booking.Status.WAITLIST
    now = timezone.now()
    if existing:  # re-booking after a cancel reuses the row (one booking per member per session)
        existing.status, existing.cancelled_at, existing.booked_by = status, None, by
        existing.waitlisted_at = now if status == Booking.Status.WAITLIST else None
        existing.save()
        return existing
    return Booking.objects.create(
        tenant=session.tenant, session=session, member=member, status=status, booked_by=by,
        waitlisted_at=now if status == Booking.Status.WAITLIST else None)


def promote_waitlist(session: ClassSession) -> list[Booking]:
    """Fill free seats from the waitlist, oldest first, and tell the members."""
    promoted = []
    while taken_seats(session) < session.capacity:
        nxt = session.bookings.filter(status=Booking.Status.WAITLIST).select_related("member__user") \
            .order_by("waitlisted_at", "id").first()
        if nxt is None:
            break
        nxt.status, nxt.waitlisted_at = Booking.Status.BOOKED, None
        nxt.save(update_fields=["status", "waitlisted_at", "updated_at"])
        promoted.append(nxt)
        if nxt.member.user_id:
            notifications.notify(
                nxt.member.user, "class_waitlist_promoted", "You got a spot",
                f"A seat opened up in {session.name} on {timezone.localtime(session.starts_at):%b %d at %H:%M}.",
                data={"session_id": session.id, "booking_id": nxt.id}, tenant=session.tenant,
                dedupe_key=f"booking:{nxt.id}:promoted:{nxt.updated_at.timestamp()}")
    return promoted


@transaction.atomic
def cancel(booking: Booking, *, by_member: bool) -> Booking:
    """A member cancels before the cutoff; staff can always cancel."""
    session = ClassSession.objects.select_for_update().get(pk=booking.session_id)
    booking = Booking.objects.get(pk=booking.pk)
    if booking.status in (Booking.Status.CANCELLED, Booking.Status.ATTENDED):
        raise BookingError("This booking can no longer be cancelled.", "not_cancellable")
    if by_member and booking.status == Booking.Status.BOOKED:
        cutoff = session.starts_at - timedelta(minutes=session.cancel_cutoff_minutes)
        if timezone.now() >= cutoff:
            raise BookingError(
                f"Bookings can be cancelled up to {session.cancel_cutoff_minutes} minutes before the {label(session)}.",
                "cancel_cutoff")
    was_booked = booking.status == Booking.Status.BOOKED
    booking.status, booking.cancelled_at, booking.waitlisted_at = Booking.Status.CANCELLED, timezone.now(), None
    booking.save()
    if was_booked:
        promote_waitlist(session)
    return booking


@transaction.atomic
def cancel_session(session: ClassSession, reason: str = ""):
    session.status = ClassSession.Status.CANCELLED
    session.save(update_fields=["status", "updated_at"])
    affected = list(session.bookings.exclude(status=Booking.Status.CANCELLED).select_related("member__user"))
    now = timezone.now()
    for b in affected:
        b.status, b.cancelled_at = Booking.Status.CANCELLED, now
        b.save(update_fields=["status", "cancelled_at", "updated_at"])
        if b.member.user_id:
            why = f" {reason}" if reason else ""
            notifications.notify(b.member.user, "class_cancelled", f"{label(session).title()} cancelled",
                                 f"{session.name} on {timezone.localtime(session.starts_at):%b %d at %H:%M} was cancelled.{why}",
                                 data={"session_id": session.id}, tenant=session.tenant,
                                 dedupe_key=f"session:{session.id}:cancelled")
    return len(affected)


@transaction.atomic
def mark_attendance(session: ClassSession, marks: list[dict]) -> int:
    """marks = [{booking: id, attended: bool}]. Only booked members can attend;
    un-marking returns the booking to `booked`."""
    n = 0
    bookings = {b.id: b for b in session.bookings.select_for_update()}
    for m in marks:
        b = bookings.get(m["booking"])
        if b is None:
            raise BookingError("Unknown booking for this event or class.", "unknown_booking", 400)
        if m["attended"]:
            if b.status not in (Booking.Status.BOOKED, Booking.Status.ATTENDED):
                raise BookingError("Only booked members can be marked as attended.", "not_booked", 400)
            b.status = Booking.Status.ATTENDED
        elif b.status == Booking.Status.ATTENDED:
            b.status = Booking.Status.BOOKED
        else:
            continue
        b.save(update_fields=["status", "updated_at"])
        n += 1
    return n


# How far ahead the sessions of a class with no end date exist.
ONGOING_WEEKS = 8


def top_up(template: ClassTemplate, again: bool = False) -> list[ClassSession]:
    """Make an ongoing class's sessions up to `ONGOING_WEEKS` ahead. Only days never filled before are
    looked at, so a session someone deleted stays deleted; `again` redoes the whole stretch, for when
    the days of the week changed."""
    with transaction.atomic():
        # Two people opening the page at once must not both make the same session.
        locked = ClassTemplate.objects.select_for_update().get(pk=template.pk)
        if not (locked.ongoing and locked.is_active and locked.starts_on):
            return []
        first = max(locked.starts_on, timezone.localdate())
        until = first + timedelta(weeks=ONGOING_WEEKS, days=-1)
        if locked.filled_until and not again:
            first = max(first, locked.filled_until + timedelta(days=1))
        if first > until:
            return []
        made = generate_sessions(template, start=first, until=until)
        ClassTemplate.objects.filter(pk=template.pk).update(filled_until=until)
    return made


def top_up_all(tenant) -> int:
    """Bring every ongoing class of a branch up to date. Cheap when there is nothing to add."""
    target = timezone.localdate() + timedelta(weeks=ONGOING_WEEKS, days=-1)
    behind = ClassTemplate.objects.filter(Q(filled_until=None) | Q(filled_until__lt=target),
                                          tenant=tenant, ongoing=True, is_active=True)
    return sum(len(top_up(t)) for t in behind)


def generate_sessions(template: ClassTemplate, weeks: int = 0, start=None, until=None) -> list[ClassSession]:
    """Create the template's sessions on each of its days for `weeks` weeks from `start` (today),
    or up to and including `until`.
    Idempotent: one session per day. A trainer who already has a class at one of those times is left
    off that session, and named in its `left_off`."""
    tz = timezone.get_current_timezone()
    start = start or timezone.localdate()
    wanted = set(template.days)
    made = []
    for i in range((until - start).days + 1 if until else weeks * 7):
        day = start + timedelta(days=i)
        if day.weekday() not in wanted:
            continue
        starts = timezone.make_aware(datetime.combine(day, template.start_time), tz)
        if starts <= timezone.now():
            continue
        if ClassSession.objects.filter(template=template, starts_at__date=day).exists():
            continue
        ends = starts + timedelta(minutes=template.duration_minutes)
        people = template.all_trainers
        busy = {u.id for s in clashes(template.tenant, [u.id for u in people], starts, ends) for u in s.all_trainers}
        free = [u for u in people if u.id not in busy]
        session = ClassSession.objects.create(
            template=template, starts_at=starts, tenant=template.tenant, name=template.name,
            description=template.description, trainer=free[0] if free else None, ends_at=ends,
            capacity=template.capacity, room=template.room,
            cancel_cutoff_minutes=template.cancel_cutoff_minutes)
        session.co_trainers.set(free[1:])
        session.left_off = [u.display_name for u in people if u.id in busy]
        made.append(session)
    return made
