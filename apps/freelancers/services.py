from django.db import transaction
from django.utils import timezone

from apps.core.audit import record
from apps.door import services as door
from apps.link.events import emit
from apps.members.serializers import same_number
from apps.payments.models import PaymentInstruction, PaymentRequest

from .models import FreelanceTrainer


def _make_instruction(trainer, data):
    return PaymentInstruction.objects.create(
        tenant=trainer.tenant, freelancer=trainer, billing_cycle=data["billing_cycle"], amount=data["amount"],
        is_prepayment=data.get("is_prepayment", True), start_ask_days=data.get("start_ask_days", 5),
        grace_days=data.get("grace_days", 0))


@transaction.atomic
def register(tenant, data: dict, user) -> FreelanceTrainer:
    """The receptionist registers a freelance trainer with a payment instruction.
    If the trainer already claimed this branch from the trainer system (matched by
    phone), the pending link is activated instead."""
    trainer = FreelanceTrainer.objects.filter(tenant=tenant, phone__in=same_number(data["phone"]), link_status="pending").first()
    if trainer is not None:
        return activate(trainer, data, user)
    trainer = FreelanceTrainer.objects.create(
        tenant=tenant, full_name=data["full_name"], phone=data["phone"], trainer_ref=data.get("trainer_ref"),
        joined_on=data.get("joined_on") or timezone.localdate(), biometric_consent=True,
        machine_id=tenant.allocate_machine_id(), registered_by=user, link_status="active")
    _make_instruction(trainer, data)
    door.refresh_subject(trainer)
    record(user, "freelancer.registered", tenant=tenant, entity="freelancer", entity_id=trainer.id)
    emit(tenant, "link_activated", trainer.trainer_ref, status="active")
    return trainer


@transaction.atomic
def activate(trainer: FreelanceTrainer, data: dict, user) -> FreelanceTrainer:
    """Accept a trainer who claimed this branch: give them a machine ID and the
    payment instruction, and tell the trainer system."""
    if trainer.link_status == "active":
        return trainer
    tenant = trainer.tenant
    trainer.link_status = "active"
    trainer.status = "active"
    trainer.biometric_consent = True
    trainer.registered_by = user
    trainer.joined_on = timezone.localdate()
    if trainer.machine_id is None:
        trainer.machine_id = tenant.allocate_machine_id()
    trainer.save()
    PaymentInstruction.objects.filter(freelancer=trainer).delete()
    _make_instruction(trainer, data)
    door.refresh_subject(trainer)
    record(user, "freelancer.accepted", tenant=tenant, entity="freelancer", entity_id=trainer.id)
    emit(tenant, "link_activated", trainer.trainer_ref, status="active")
    return trainer


@transaction.atomic
def remove(trainer: FreelanceTrainer, user):
    trainer.link_status = "removed"
    trainer.status = "inactive"
    trainer.save(update_fields=["link_status", "status", "updated_at"])
    door.refresh_subject(trainer)
    record(user, "freelancer.removed", tenant=trainer.tenant, entity="freelancer", entity_id=trainer.id)
    emit(trainer.tenant, "link_removed", trainer.trainer_ref, status="removed")


@transaction.atomic
def delete(trainer: FreelanceTrainer, user):
    """Take a freelance trainer off the books. The money already taken stays; everything that would
    act for them (door, open requests, billing, the trainer-app link) is taken away."""
    phone, ref, was_removed = trainer.phone, trainer.trainer_ref, trainer.link_status == "removed"

    PaymentRequest.objects.filter(freelancer=trainer).exclude(status=PaymentRequest.Status.APPROVED).delete()
    PaymentInstruction.objects.filter(freelancer=trainer).delete()
    if not was_removed:
        emit(trainer.tenant, "link_removed", ref, status="removed")

    trainer.deleted_at = timezone.now()
    trainer.link_status = "removed"
    trainer.status = "inactive"
    # The number and trainer-app ID become free to use again; the machine ID is never handed out again.
    trainer.phone = f"{phone[:20]}~{trainer.pk}"
    trainer.trainer_ref = None
    trainer.save()

    # The door identities stay, now refusing, so the bridge hears about it on its next call.
    door.refresh_subject(FreelanceTrainer.everyone.get(pk=trainer.pk))
    record(user, "freelancer.deleted", tenant=trainer.tenant, entity="freelancer", entity_id=trainer.id,
           name=trainer.full_name, phone=phone, machine_id=trainer.machine_id)
