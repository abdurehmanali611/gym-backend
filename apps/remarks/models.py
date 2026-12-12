"""What the front desk records about trainers: whether their events and classes happened, what it
thought of their plans and progress entries, and feedback. The manager reads it."""
from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel

USER = settings.AUTH_USER_MODEL


class SessionOutcome(TenantScopedModel):
    """Whether one past event or class was done successfully."""

    session = models.OneToOneField("classes.ClassSession", on_delete=models.CASCADE, related_name="outcome")
    done = models.BooleanField()
    reason = models.CharField(max_length=500, blank=True)  # required when not done
    marked_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    marked_at = models.DateTimeField()
    acknowledged_at = models.DateTimeField(null=True, blank=True)


class ReviewLog(TenantScopedModel):
    """One decision on a plan or progress entry. The entry holds its current state; this keeps the history."""

    class Kind(models.TextChoices):
        PLAN = "plan", "Workout plan"
        PROGRESS = "progress", "Progress entry"

    class Decision(models.TextChoices):
        ACCEPTED = "accepted", "Accepted"
        SENT_BACK = "sent_back", "Sent back"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    plan = models.ForeignKey("workouts.WorkoutPlan", null=True, blank=True, on_delete=models.CASCADE,
                             related_name="review_log")
    progress = models.ForeignKey("workouts.ProgressEntry", null=True, blank=True, on_delete=models.CASCADE,
                                 related_name="review_log")
    trainer = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    decision = models.CharField(max_length=10, choices=Decision.choices)
    comment = models.CharField(max_length=500, blank=True)
    reviewed_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["tenant", "trainer", "created_at"])]


class TrainerFeedback(TenantScopedModel):
    trainer = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    author = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    message = models.TextField(max_length=2000)
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["tenant", "trainer", "created_at"])]
