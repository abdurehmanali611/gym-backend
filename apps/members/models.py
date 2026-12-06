from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel

CYCLE_CHOICES = [
    ("daily", "Daily (walk-in)"),
    ("weekly", "Weekly"),
    ("monthly", "Monthly"),
    ("quarterly", "Quarterly"),
    ("yearly", "Yearly"),
]


class MembershipPlan(TenantScopedModel):
    name = models.CharField(max_length=80)
    cycle = models.CharField(max_length=12, choices=CYCLE_CHOICES)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    description = models.CharField(max_length=240, blank=True)
    is_active = models.BooleanField(default=True)
    # Set on a walk-in plan: how many hours one pass lasts. Membership plans leave it empty.
    walkin_hours = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["price"]
        unique_together = [("tenant", "name")]

    def __str__(self):
        return f"{self.name} ({self.cycle})"


class PresentMembers(models.Manager):
    """Members who have not been deleted: what every list, count and lookup sees."""

    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class Member(TenantScopedModel):
    """A gym member with a single home branch (their tenant)."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        FROZEN = "frozen", "Frozen"
        INACTIVE = "inactive", "Inactive"

    full_name = models.CharField(max_length=160)
    phone = models.CharField(max_length=32)
    gender = models.CharField(max_length=10, blank=True)
    birth_date = models.DateField(null=True, blank=True)
    photo_url = models.URLField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    plan = models.ForeignKey(MembershipPlan, null=True, blank=True, on_delete=models.PROTECT,
                             related_name="members")
    joined_on = models.DateField()
    # Door device ID. Unique per branch; never reused.
    machine_id = models.PositiveIntegerField(null=True, blank=True)
    biometric_consent = models.BooleanField(default=False)
    notes = models.CharField(max_length=240, blank=True)
    registered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                      on_delete=models.SET_NULL, related_name="+")
    user = models.OneToOneField(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="member_profile")
    # The employee trainer who coaches this member (workout plans, progress).
    assigned_trainer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                         on_delete=models.SET_NULL, related_name="assigned_members")

    # A deleted member leaves every list, but the row stays so that approved payments, visits and
    # bookings keep the name they belong to.
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False)

    objects = PresentMembers()
    everyone = models.Manager()

    class Meta:
        # Following a relation from a payment or a booking still finds a deleted member.
        base_manager_name = "everyone"
        ordering = ["full_name"]
        constraints = [
            models.UniqueConstraint(fields=["tenant", "machine_id"], name="uniq_member_machine_id_per_tenant"),
            models.UniqueConstraint(fields=["tenant", "phone"], name="uniq_member_phone_per_tenant"),
        ]

    def __str__(self):
        return self.full_name
