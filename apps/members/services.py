"""Removing a member. The money already taken stays on the books; everything that would act for them
(door, login, open requests, billing, bookings, coaching) is taken away."""
from django.db import transaction
from django.utils import timezone

from apps.classes import services as classes
from apps.classes.models import Booking
from apps.core.audit import record
from apps.door import services as door
from apps.payments.models import PaymentInstruction, PaymentRequest

from .models import Member


@transaction.atomic
def delete_member(member: Member, *, by):
    phone, login = member.phone, member.user

    upcoming = Booking.objects.filter(member=member, session__starts_at__gt=timezone.now()) \
        .exclude(status=Booking.Status.CANCELLED).select_related("session")
    sessions = [b.session for b in upcoming]
    upcoming.update(status=Booking.Status.CANCELLED, cancelled_at=timezone.now(), waitlisted_at=None)

    PaymentRequest.objects.filter(member=member).exclude(status=PaymentRequest.Status.APPROVED).delete()
    PaymentInstruction.objects.filter(member=member).delete()

    member.deleted_at = timezone.now()
    member.status = Member.Status.INACTIVE
    member.assigned_trainer = None
    member.user = None
    # The number becomes free for a new registration; the machine ID is never handed out again.
    member.phone = f"{phone[:20]}~{member.pk}"
    member.save()
    if login is not None:
        login.delete()

    # The door identity stays, now refusing, so the bridge hears about it on its next call.
    door.refresh_subject(member)
    for session in sessions:
        classes.promote_waitlist(session)
    record(by, "member.deleted", tenant=member.tenant, entity="member", entity_id=member.id,
           name=member.full_name, phone=phone, machine_id=member.machine_id)
