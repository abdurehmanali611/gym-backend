from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel


class Reviewed(models.Model):
    """What the front desk thought of what a trainer wrote (see apps.remarks)."""

    class Review(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        SENT_BACK = "sent_back", "Sent back"

    review_status = models.CharField(max_length=10, choices=Review.choices, default=Review.PENDING)
    review_comment = models.CharField(max_length=500, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True


class WorkoutPlan(Reviewed, TenantScopedModel):
    """A trainer's plan for one member. `days` is structured JSON:
    [{"day": "Monday", "name": "Push", "exercises": [{"name": "Bench press", "sets": 4, "reps": "8-10",
    "rest_seconds": 90, "note": ""}]}]."""

    member = models.ForeignKey("members.Member", on_delete=models.CASCADE, related_name="workout_plans")
    trainer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+")
    title = models.CharField(max_length=160)
    notes = models.TextField(blank=True)
    days = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-is_active", "-created_at", "-id"]


class ProgressEntry(Reviewed, TenantScopedModel):
    member = models.ForeignKey("members.Member", on_delete=models.CASCADE, related_name="progress")
    date = models.DateField()
    weight = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True, help_text="kg")
    body_fat = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True, help_text="percent")
    measurements = models.JSONField(default=dict, blank=True, help_text='e.g. {"chest": 98, "waist": 82} in cm')
    note = models.CharField(max_length=300, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [models.Index(fields=["member", "date"])]
