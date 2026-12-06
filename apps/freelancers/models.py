from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel


class PresentTrainers(models.Manager):
    """Freelance trainers who have not been deleted: what every list, count and lookup sees."""

    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class FreelanceTrainer(TenantScopedModel):
    """A freelance trainer who rents the branch's space. Their agreement is with
    apex (through the trainer system); the branch only receives their space
    payment and lets them through the door."""

    class LinkStatus(models.TextChoices):
        PENDING = "pending", "Waiting for the receptionist"
        ACTIVE = "active", "Active"
        REMOVED = "removed", "Removed"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"

    # The trainer's id in the trainer system; empty until they link.
    trainer_ref = models.CharField(max_length=64, null=True, blank=True)
    full_name = models.CharField(max_length=160)
    phone = models.CharField(max_length=32)
    link_status = models.CharField(max_length=10, choices=LinkStatus.choices, default=LinkStatus.ACTIVE)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    joined_on = models.DateField()
    machine_id = models.PositiveIntegerField(null=True, blank=True)
    biometric_consent = models.BooleanField(default=False)
    registered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                      on_delete=models.SET_NULL, related_name="+")

    # A deleted trainer leaves every list, but the row stays so that approved payments and visits
    # keep the name they belong to.
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False)

    objects = PresentTrainers()
    everyone = models.Manager()

    class Meta:
        # Following a relation from a payment or a client still finds a deleted trainer.
        base_manager_name = "everyone"
        ordering = ["full_name"]
        constraints = [
            models.UniqueConstraint(fields=["tenant", "phone"], name="uniq_freelancer_phone_per_tenant"),
            models.UniqueConstraint(fields=["tenant", "machine_id"], name="uniq_freelancer_machine_per_tenant"),
            models.UniqueConstraint(fields=["tenant", "trainer_ref"], name="uniq_freelancer_ref_per_tenant"),
        ]

    def __str__(self):
        return self.full_name


class FreelanceClient(TenantScopedModel):
    """A client of a freelance trainer. Registered by the trainer in the trainer
    system and mirrored here only so the door can let them in. Not a gym member."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"

    trainer = models.ForeignKey(FreelanceTrainer, on_delete=models.CASCADE, related_name="clients")
    source_ref = models.CharField(max_length=64)  # the client's id in the trainer system
    full_name = models.CharField(max_length=160)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    machine_id = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["full_name"]
        constraints = [
            models.UniqueConstraint(fields=["tenant", "source_ref"], name="uniq_freelance_client_ref"),
            models.UniqueConstraint(fields=["tenant", "machine_id"], name="uniq_freelance_client_machine"),
        ]
