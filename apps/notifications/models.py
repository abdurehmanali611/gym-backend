from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel, TimeStampedModel


class Announcement(TenantScopedModel):
    """A notice from the branch to its members, its staff, or both."""

    class Audience(models.TextChoices):
        MEMBER = "member", "Members"
        STAFF = "staff", "Staff"
        ALL = "all", "Everyone"

    title = models.CharField(max_length=160)
    body = models.TextField()
    audience = models.CharField(max_length=10, choices=Audience.choices, default=Audience.MEMBER)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    published_at = models.DateTimeField()
    expires_at = models.DateTimeField(null=True, blank=True)
    # Set once the in-app notifications for this announcement were created.
    notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-published_at", "-id"]
        indexes = [models.Index(fields=["tenant", "published_at"])]


class Notification(TimeStampedModel):
    """An in-app notification for one user. `dedupe_key` makes the daily
    generators idempotent: the same key is never created twice for a user."""

    tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.CASCADE,
                               related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    kind = models.CharField(max_length=40)
    title = models.CharField(max_length=160)
    body = models.CharField(max_length=500, blank=True)
    data = models.JSONField(default=dict, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    dedupe_key = models.CharField(max_length=120, null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["user", "read_at"])]
        constraints = [models.UniqueConstraint(fields=["user", "dedupe_key"], name="uniq_notification_dedupe")]


class PushToken(TimeStampedModel):
    """An Expo push token registered by a signed-in device."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="push_tokens")
    token = models.CharField(max_length=200, unique=True)
    platform = models.CharField(max_length=10, choices=[("ios", "iOS"), ("android", "Android"), ("web", "Web")],
                                default="android")
