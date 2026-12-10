import hashlib
import secrets

from django.db import models
from django.utils import timezone

from apps.core.models import TenantScopedModel, TimeStampedModel


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class DoorDevice(TenantScopedModel):
    """A fingerprint or face terminal at the branch entrance. The device keeps
    biometric templates; we only know machine IDs. A small bridge service at the
    gym talks to this API with the device's token."""

    name = models.CharField(max_length=80)
    serial = models.CharField(max_length=80, unique=True)
    vendor = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    token_hash = models.CharField(max_length=64, unique=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name", "id"]

    @staticmethod
    def new_token() -> str:
        return "gdb_" + secrets.token_urlsafe(32)

    def set_token(self) -> str:
        token = self.new_token()
        self.token_hash = hash_token(token)
        return token


class DoorIdentity(TenantScopedModel):
    """Who holds which machine ID on this branch, and whether the door should let
    them in right now. `changed_at` moves only when the decision changes, so the
    bridge can fetch deltas."""

    class PersonType(models.TextChoices):
        MEMBER = "member", "Member"
        FREELANCE_TRAINER = "freelance_trainer", "Freelance trainer"
        FREELANCE_CLIENT = "freelance_client", "Freelance client"
        EMPLOYEE_TRAINER = "employee_trainer", "Employee trainer"
        RECEPTIONIST = "receptionist", "Receptionist"
        MANAGER = "manager", "Manager"

    STAFF_TYPES = ("employee_trainer", "receptionist", "manager")

    machine_id = models.PositiveIntegerField()
    person_type = models.CharField(max_length=20, choices=PersonType.choices)
    member = models.OneToOneField("members.Member", null=True, blank=True, on_delete=models.CASCADE,
                                  related_name="door_identity")
    freelancer = models.OneToOneField("freelancers.FreelanceTrainer", null=True, blank=True,
                                      on_delete=models.CASCADE, related_name="door_identity")
    client = models.OneToOneField("freelancers.FreelanceClient", null=True, blank=True,
                                  on_delete=models.CASCADE, related_name="door_identity")
    # Kept (emptied) when the account is deleted, so the bridge still learns to refuse that ID.
    staff = models.OneToOneField("accounts.User", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="door_identity")
    display_name = models.CharField(max_length=160, blank=True)
    allowed = models.BooleanField(default=False)
    allowed_until = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=40, blank=True)
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["machine_id"]
        constraints = [models.UniqueConstraint(fields=["tenant", "machine_id"], name="uniq_door_machine_id")]


class DoorEvent(TenantScopedModel):
    """One scan reported by a device."""

    device = models.ForeignKey(DoorDevice, null=True, on_delete=models.SET_NULL, related_name="events")
    machine_id = models.PositiveIntegerField()
    identity = models.ForeignKey(DoorIdentity, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="events")
    person_type = models.CharField(max_length=20, blank=True)
    display_name = models.CharField(max_length=160, blank=True)
    result = models.CharField(max_length=5, choices=[("allow", "Allowed"), ("deny", "Denied")])
    reason = models.CharField(max_length=40, blank=True)
    occurred_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-occurred_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["device", "machine_id", "occurred_at"], name="uniq_door_event"),
        ]
