"""Door access: who is let in right now, and until when.

The door depends on the **gym payment only**. A freelancer's apex (trainer system)
status is never an input: an apex block stops their trainer-system logins, not the
door. A freelancer's clients follow their trainer's gym payment.
"""
from __future__ import annotations

from datetime import date, timedelta

from django.utils import timezone

from apps.payments import services as pay

from .models import DoorIdentity

ONE_DAY = timedelta(days=1)
LOOKAHEAD_STEPS = 60  # how many paid cycles ahead the access window may extend
MAX_WINDOW_DAYS = 400


def _until_from(ev, grace: int):
    if ev.phase in ("ask", "grace", "upcoming") and ev.blocked_from:
        return ev.blocked_from - ONE_DAY
    if ev.phase == "covered":
        base = ev.next_due_on or ev.cycle_end
        return base + timedelta(days=grace) if base else None
    return ev.cycle_end  # trial and similar


def _decide(inputs, grace: int, today: date):
    ev = pay.evaluate_inputs(inputs, today)
    if ev.kind == "inactive":
        return False, None, "inactive"
    if ev.needs_setup:
        return False, None, "no_payment_plan"
    if ev.phase == "blocked":
        return False, None, "payment_overdue"
    return True, _until_from(ev, grace), ""


def _window(subject, today: date):
    inputs = pay.load_inputs(subject)
    instr = pay.get_instruction(subject)
    grace = instr.grace_days if instr else 0
    allowed, until, reason = _decide(inputs, grace, today)
    if allowed and until:
        cap = today + timedelta(days=MAX_WINDOW_DAYS)
        for _ in range(LOOKAHEAD_STEPS):
            ok, nxt, _r = _decide(inputs, grace, until + ONE_DAY)
            if not ok or not nxt or nxt <= until:
                break
            until = min(nxt, cap)
        until = min(until, cap)
    return allowed, until, reason


def person_kind(person) -> str:
    name = type(person).__name__
    return {"Member": "member", "FreelanceTrainer": "freelance_trainer",
            "FreelanceClient": "freelance_client"}[name]


def compute_access(person, today: date | None = None):
    """(allowed, allowed_until, reason) for a member, freelance trainer or client."""
    today = today or timezone.localdate()
    kind = person_kind(person)
    if kind == "member":
        if person.deleted_at:
            return False, None, "deleted"
        return _window(person, today)
    if kind == "freelance_trainer":
        if person.deleted_at:
            return False, None, "deleted"
        if person.link_status != "active":
            return False, None, "not_linked"
        return _window(person, today)
    if person.status != "active":
        return False, None, "inactive"
    trainer = person.trainer
    if trainer.link_status != "active":
        return False, None, "trainer_not_linked"
    return _window(trainer, today)


_FIELD = {"member": "member", "freelance_trainer": "freelancer", "freelance_client": "client"}


def sync_identity(person, today: date | None = None) -> DoorIdentity | None:
    """Create or update the person's door identity; `changed_at` moves only when
    the decision (or name) changes."""
    if person.machine_id is None:
        return None
    kind = person_kind(person)
    field = _FIELD[kind]
    allowed, until, reason = compute_access(person, today)
    identity = DoorIdentity.objects.filter(**{field: person}).first()
    if identity is None:
        return DoorIdentity.objects.create(
            tenant=person.tenant, machine_id=person.machine_id, person_type=kind,
            display_name=person.full_name, allowed=allowed, allowed_until=until, reason=reason,
            **{field: person})
    changed = (identity.allowed, identity.allowed_until, identity.reason, identity.display_name,
               identity.machine_id) != (allowed, until, reason, person.full_name, person.machine_id)
    if changed:
        identity.allowed, identity.allowed_until, identity.reason = allowed, until, reason
        identity.display_name, identity.machine_id = person.full_name, person.machine_id
        identity.changed_at = timezone.now()
        identity.save()
    return identity


def refresh_subject(subject):
    """Recompute after a payment, a status change or a registration. For a
    freelancer this also refreshes their clients."""
    sync_identity(subject)
    if person_kind(subject) == "freelance_trainer":
        for client in subject.clients.all():
            sync_identity(client)


def refresh_all(tenant=None, today: date | None = None) -> int:
    """Time-based recompute (run daily): deadlines pass without any event."""
    from apps.freelancers.models import FreelanceClient, FreelanceTrainer
    from apps.members.models import Member

    n = 0
    for model in (Member, FreelanceTrainer, FreelanceClient):
        qs = model.objects.exclude(machine_id=None).filter(tenant__status="active").select_related("tenant")
        if tenant is not None:
            qs = qs.filter(tenant=tenant)
        for person in qs:
            sync_identity(person, today)
            n += 1
    return n
