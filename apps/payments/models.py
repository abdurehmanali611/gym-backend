from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel

PAYMENT_METHODS = [("cash", "Cash"), ("telebirr", "Telebirr"), ("cbe", "CBE")]


class BankAccount(TenantScopedModel):
    """Where members and freelancers pay the branch. Entered by the manager."""

    @classmethod
    def shown_to(cls, tenant, who: str):
        """The active accounts offered to `who`: 'members' or 'freelancers'."""
        return cls.objects.filter(tenant=tenant, is_active=True, audience__in=[cls.Audience.EVERYONE, who])

    class Bank(models.TextChoices):
        CBE = "cbe", "Commercial Bank of Ethiopia"
        TELEBIRR = "telebirr", "Telebirr"

    bank = models.CharField(max_length=10, choices=Bank.choices)
    account_name = models.CharField(max_length=120)
    account_number = models.CharField(max_length=40)
    is_active = models.BooleanField(default=True)

    class Audience(models.TextChoices):
        EVERYONE = "everyone", "Members and freelance trainers"
        MEMBERS = "members", "Members only"
        FREELANCERS = "freelancers", "Freelance trainers only"

    # Who is shown this account when they pay: the branch can keep one account for members, another for
    # the freelance trainers who rent its space.
    audience = models.CharField(max_length=12, choices=Audience.choices, default=Audience.EVERYONE)

    class Meta:
        ordering = ["bank", "account_name"]
        unique_together = [("tenant", "bank", "account_number")]


class PaymentInstruction(TenantScopedModel):
    """The agreed cycle and amount for one member."""

    # Exactly one subject: a member, or a freelance trainer renting the space.
    member = models.OneToOneField("members.Member", null=True, blank=True, on_delete=models.CASCADE,
                                  related_name="instruction")
    freelancer = models.OneToOneField("freelancers.FreelanceTrainer", null=True, blank=True,
                                      on_delete=models.CASCADE, related_name="instruction")
    billing_cycle = models.CharField(max_length=12)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    is_prepayment = models.BooleanField(default=True)
    start_ask_days = models.PositiveIntegerField(default=3)
    grace_days = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(member__isnull=False, freelancer__isnull=True)
                           | models.Q(member__isnull=True, freelancer__isnull=False)),
                name="instruction_has_exactly_one_subject"),
        ]

    def __str__(self):
        return f"{self.member_id or self.freelancer_id}: {self.billing_cycle} {self.amount}"


class PaymentPeriod(TenantScopedModel):
    """A free trial or a discounted period (non-trial with amount > 0)."""

    instruction = models.ForeignKey(PaymentInstruction, on_delete=models.CASCADE, related_name="periods")
    start_date = models.DateField()
    end_date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    is_trial = models.BooleanField(default=False)

    class Meta:
        ordering = ["start_date"]


class PaymentRequest(TenantScopedModel):
    """One due payment. Members pay by Telebirr or CBE and submit a reference
    number (or pay cash at the desk); only a receptionist approves."""

    class Status(models.TextChoices):
        DUE = "due", "Due"
        SUBMITTED = "submitted", "Submitted"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    member = models.ForeignKey("members.Member", null=True, blank=True, on_delete=models.CASCADE,
                               related_name="payment_requests")
    freelancer = models.ForeignKey("freelancers.FreelanceTrainer", null=True, blank=True,
                                   on_delete=models.CASCADE, related_name="payment_requests")
    instruction = models.ForeignKey(PaymentInstruction, null=True, on_delete=models.SET_NULL,
                                    related_name="requests")
    period = models.ForeignKey(PaymentPeriod, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="requests")
    period_start = models.DateField()
    period_end = models.DateField()
    # The engine matches requests to cycles by this date (the cycle start).
    due_date = models.DateField()
    amount_due = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DUE)
    method = models.CharField(max_length=10, choices=PAYMENT_METHODS, blank=True)
    # Globally unique across all branches while the request is not rejected.
    reference = models.CharField(max_length=64, null=True, blank=True, unique=True)
    rejected_reference = models.CharField(max_length=64, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=240, blank=True)

    class Meta:
        ordering = ["-due_date", "-id"]
        indexes = [models.Index(fields=["tenant", "status"])]

    @property
    def customized_amount(self) -> bool:
        """True when this request's amount differs from the instruction price,
        for example a customized discount. The receptionist sees a marker."""
        return bool(self.instruction_id) and self.amount_due != self.instruction.amount

    @property
    def subject_name(self) -> str:
        subject = self.member or self.freelancer
        return subject.full_name if subject else ""

    @property
    def subject_type(self) -> str:
        return "member" if self.member_id else "freelancer"


class WalkIn(TenantScopedModel):
    """A daily payer at the front desk. Not enrolled on the door; the receptionist
    admits them manually. Valid for 24 hours from approval (re-entry the same day)."""

    full_name = models.CharField(max_length=160, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=10, choices=PAYMENT_METHODS)
    reference = models.CharField(max_length=64, null=True, blank=True, unique=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                    related_name="+")
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField()
    note = models.CharField(max_length=240, blank=True)
    # The walk-in plan this pass was bought on, and what it was called and how long it ran then.
    plan = models.ForeignKey("members.MembershipPlan", null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")
    plan_name = models.CharField(max_length=80, blank=True)
    hours = models.PositiveSmallIntegerField(default=24)

    class Meta:
        ordering = ["-valid_from"]
        indexes = [models.Index(fields=["tenant", "valid_until"])]
