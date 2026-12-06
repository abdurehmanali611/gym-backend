from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models, transaction

from apps.core.models import TimeStampedModel

tin_validator = RegexValidator(r"^\d{10}$", "TIN must be exactly 10 digits.")
# The trainer system generates its own placeholder TINs with this prefix; real branches never use it.
reserved_tin_validator = RegexValidator(r"^(?!000)", "TINs starting with 000 are reserved.")
tin_validators = [tin_validator, reserved_tin_validator]


class OwnerGroup(TimeStampedModel):
    """The set of branch tenants one owner controls. Used for reporting and for
    paying several branches in one apex payment; every branch is still billed on
    its own."""

    name = models.CharField(max_length=160)
    contact_name = models.CharField(max_length=120, blank=True)
    contact_phone = models.CharField(max_length=32, blank=True)
    contact_email = models.EmailField(blank=True)

    def __str__(self):
        return self.name


class Tenant(TimeStampedModel):
    """One branch = one tenant = one TIN. Standalone for billing, staff and data."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACTIVE = "active", "Active"
        LOCKED = "locked", "Locked (yearly fee overdue)"
        SUSPENDED = "suspended", "Suspended"

    name = models.CharField(max_length=160)
    tin = models.CharField(max_length=10, unique=True, validators=tin_validators)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    # Why apex last locked, unlocked, suspended or activated this branch (optional).
    status_reason = models.CharField(max_length=240, blank=True)
    owner_group = models.ForeignKey(OwnerGroup, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name="branches")
    # One branch per owner group is the main branch (its detail page carries the owner and branch management).
    is_main = models.BooleanField(default=False)
    modules = models.JSONField(default=list, blank=True)
    member_limit = models.PositiveIntegerField(default=500)
    staff_limit = models.PositiveIntegerField(default=10)
    city = models.CharField(max_length=80, blank=True)
    address = models.CharField(max_length=240, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    logo_url = models.URLField(blank=True)
    # Setup and yearly fees agreed for this branch (ETB). Apex billing builds on these.
    setup_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    yearly_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    sales_agent = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="referred_tenants")
    # Free trial: until this date (inclusive) no invoice is chased and the branch is never locked for non-payment.
    free_trial_ends_at = models.DateField(null=True, blank=True)
    # Illustration (demo) branch: never overdue, never locked, no renewal invoices.
    is_illustration = models.BooleanField(default=False)
    billing_notes = models.TextField(blank=True)
    # Billing hold: apex pauses billing for this branch and blocks its staff until the hold is released.
    billing_hold = models.BooleanField(default=False)
    # Highest machine ID handed out so far on this branch's door devices.
    machine_id_cursor = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.tin})"

    def allocate_machine_id(self) -> int:
        """Next free person ID on this branch's door devices (never reused)."""
        from django.conf import settings as dj_settings

        with transaction.atomic():
            row = Tenant.objects.select_for_update().get(pk=self.pk)
            nxt = row.machine_id_cursor + 1
            if nxt > dj_settings.MACHINE_ID_MAX:
                raise ValueError("No free machine IDs left on this branch.")
            row.machine_id_cursor = nxt
            row.save(update_fields=["machine_id_cursor", "updated_at"])
        self.machine_id_cursor = nxt
        return nxt


class BranchRequest(TimeStampedModel):
    """An owner asks for a new branch; apex approves and a Tenant is created."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    owner_group = models.ForeignKey(OwnerGroup, on_delete=models.CASCADE, related_name="branch_requests")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                     related_name="+")
    name = models.CharField(max_length=160)
    city = models.CharField(max_length=80, blank=True)
    address = models.CharField(max_length=240, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    tin = models.CharField(max_length=10, blank=True, validators=tin_validators)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=240, blank=True)
    tenant = models.OneToOneField(Tenant, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="branch_request")

    class Meta:
        ordering = ["-created_at"]


class PricingRule(TimeStampedModel):
    """Apex pricing catalog entry: the setup and yearly fee for a set of modules up to a member cap.

    A new branch is priced by the active rule that has exactly its modules (memberships is always on)
    and the smallest `max_members` that still covers the branch's member limit."""

    modules = models.JSONField(default=list, blank=True)
    max_members = models.PositiveIntegerField()
    setup_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    yearly_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    description = models.CharField(max_length=240, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["max_members", "id"]

    def __str__(self):
        return f"{','.join(self.modules)} up to {self.max_members} members"
