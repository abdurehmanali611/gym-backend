from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel

EXPENSE_CATEGORIES = [
    ("rent", "Rent"), ("utilities", "Utilities"), ("salary", "Salaries"), ("equipment", "Equipment"),
    ("supplies", "Supplies"), ("maintenance", "Maintenance"), ("marketing", "Marketing"), ("other", "Other"),
]
SHIFTS = [("morning", "Morning"), ("afternoon", "Afternoon"), ("evening", "Evening"), ("full_day", "Full day")]


class Expense(TenantScopedModel):
    category = models.CharField(max_length=20, choices=EXPENSE_CATEGORIES, default="other")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    note = models.CharField(max_length=240, blank=True)
    spent_on = models.DateField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")

    class Meta:
        ordering = ["-spent_on", "-id"]
        indexes = [models.Index(fields=["tenant", "spent_on"])]


class CashClosing(TenantScopedModel):
    """The cash drawer at the end of a shift. cash_in, expenses, expected and difference
    are computed by the server; only `opening` and `counted` come from the user."""

    date = models.DateField()
    shift = models.CharField(max_length=10, choices=SHIFTS, default="full_day")
    opening = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cash_in = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    expenses = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    expected = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    counted = models.DecimalField(max_digits=12, decimal_places=2)
    difference = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    note = models.CharField(max_length=240, blank=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")
    locked = models.BooleanField(default=False)
    locked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")
    locked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        constraints = [models.UniqueConstraint(fields=["tenant", "date", "shift", "closed_by"],
                                               name="uniq_closing_per_shift_and_user")]
