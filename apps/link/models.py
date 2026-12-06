from django.db import models


class LinkEvent(models.Model):
    """Outbox for the trainer system. Events are pulled with GET /api/link/events/
    (and can be pushed by `deliver_link_events` when a trainer URL is configured)."""

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=40)
    trainer_ref = models.CharField(max_length=64, blank=True, db_index=True)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    # Push retries: not tried again before next_attempt_at; after too many failures the
    # event is dead-lettered (dead_at) and shows up in the reconcile report.
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=240, blank=True)
    dead_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
