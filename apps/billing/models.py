from django.conf import settings
from django.db import models

from apps.core.models import TimeStampedModel


class ApexInvoice(TimeStampedModel):
    """What one branch owes apex. One branch = one invoice stream (billing is
    never shared between branches, even when the owner pays several at once)."""

    class Kind(models.TextChoices):
        SETUP = "setup", "Setup fee"
        YEARLY = "yearly", "Yearly subscription"

    class Status(models.TextChoices):
        DUE = "due", "Due"
        SUBMITTED = "submitted", "Payment submitted"
        PAID = "paid", "Paid"
        OVERDUE = "overdue", "Overdue"

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.PROTECT, related_name="apex_invoices")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    due_date = models.DateField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DUE)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-due_date", "-id"]
        indexes = [models.Index(fields=["tenant", "status"])]


class ApexPayment(TimeStampedModel):
    """One transfer (Telebirr, CBE or cash) that settles one or more branch
    invoices. The amount must equal the sum of the invoices it pays."""

    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                related_name="+")
    owner_group = models.ForeignKey("tenants.OwnerGroup", null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="apex_payments")
    method = models.CharField(max_length=10, choices=[("cash", "Cash"), ("telebirr", "Telebirr"),
                                                      ("cbe", "CBE"), ("other", "Other")])
    reference = models.CharField(max_length=64, null=True, blank=True)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SUBMITTED)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=240, blank=True)

    class Meta:
        ordering = ["-created_at"]


class ApexPaymentLine(models.Model):
    payment = models.ForeignKey(ApexPayment, on_delete=models.CASCADE, related_name="lines")
    invoice = models.ForeignKey(ApexInvoice, on_delete=models.PROTECT, related_name="payment_lines")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
