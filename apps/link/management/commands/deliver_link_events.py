"""Push queued link events to the trainer system (optional; it can also pull
GET /api/link/events/). Needs TRAINER_LINK_URL and LINK_SHARED_SECRET. Failed events are
retried with backoff and dead-lettered after LINK_MAX_ATTEMPTS (see `reconcile_link`)."""
from django.core.management.base import BaseCommand

from apps.link import services


class Command(BaseCommand):
    help = "Deliver undelivered link events to TRAINER_LINK_URL."

    def handle(self, *args, **opts):
        out = services.retry_undelivered()
        if not out["configured"]:
            self.stdout.write("TRAINER_LINK_URL or LINK_SHARED_SECRET is not set; nothing to do.")
            return
        self.stdout.write(f"{out['sent']} delivered, {out['failed']} failed, {out['dead']} dead-lettered, "
                          f"{out['waiting']} waiting for retry.")
