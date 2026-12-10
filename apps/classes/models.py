from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel


class _Led:
    """A class may have several trainers: `trainer` leads, `co_trainers` join them."""

    @property
    def all_trainers(self) -> list:
        lead = [self.trainer] if self.trainer_id else []
        return lead + [u for u in self.co_trainers.all() if u.id != self.trainer_id]


class ClassTemplate(_Led, TenantScopedModel):
    """A weekly recurring class (e.g. Yoga, Mondays 18:00). Sessions are generated
    from it for the coming weeks; a one-off class is a session without a template."""

    name = models.CharField(max_length=120)
    description = models.CharField(max_length=300, blank=True)
    trainer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+")
    co_trainers = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="co_led_templates")
    weekday = models.PositiveSmallIntegerField(help_text="0 = Monday ... 6 = Sunday")
    # Every day of the week it is held; `weekday` stays the first of them.
    weekdays = models.JSONField(default=list, blank=True)
    # The template runs for `weeks` weeks counted from `starts_on`, or with no end if `ongoing`.
    starts_on = models.DateField(null=True, blank=True)
    weeks = models.PositiveSmallIntegerField(null=True, blank=True)
    ongoing = models.BooleanField(default=False)
    # An ongoing class has its sessions made up to this day; later ones are added as time passes.
    filled_until = models.DateField(null=True, blank=True, editable=False)
    start_time = models.TimeField()
    duration_minutes = models.PositiveIntegerField(default=60)
    capacity = models.PositiveIntegerField(default=20)
    room = models.CharField(max_length=80, blank=True)
    cancel_cutoff_minutes = models.PositiveIntegerField(default=120)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["weekday", "start_time"]

    @property
    def days(self) -> list:
        return self.weekdays or [self.weekday]


class ClassSession(_Led, TenantScopedModel):
    """One class at one time, with its own capacity."""

    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        CANCELLED = "cancelled", "Cancelled"

    template = models.ForeignKey(ClassTemplate, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="sessions")
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=300, blank=True)
    trainer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="class_sessions")
    co_trainers = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="co_led_sessions")
    # Days of one run (the same class held daily between two dates) share this; empty for a single class.
    series = models.UUIDField(null=True, blank=True, db_index=True, editable=False)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    capacity = models.PositiveIntegerField(default=20)
    room = models.CharField(max_length=80, blank=True)
    cancel_cutoff_minutes = models.PositiveIntegerField(default=120)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SCHEDULED)

    class Meta:
        ordering = ["starts_at", "id"]
        indexes = [models.Index(fields=["tenant", "starts_at"])]
        constraints = [models.UniqueConstraint(fields=["template", "starts_at"],
                                               name="uniq_session_per_template_start")]


class Booking(TenantScopedModel):
    class Status(models.TextChoices):
        BOOKED = "booked", "Booked"
        WAITLIST = "waitlist", "Waitlist"
        CANCELLED = "cancelled", "Cancelled"
        ATTENDED = "attended", "Attended"

    session = models.ForeignKey(ClassSession, on_delete=models.CASCADE, related_name="bookings")
    member = models.ForeignKey("members.Member", on_delete=models.CASCADE, related_name="class_bookings")
    status = models.CharField(max_length=10, choices=Status.choices)
    # When the member joined the waitlist; the oldest is promoted first.
    waitlisted_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    booked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["session", "member"], name="uniq_booking_per_member")]
