"""Daily job (run from a scheduler): payment due/grace/blocked and membership expiring
for members, apex invoice due/overdue/locked for owners and managers, and scheduled
announcements. Safe to run more than once a day: each notification is created once."""
from datetime import date

from django.core.management.base import BaseCommand

from apps.notifications import services


class Command(BaseCommand):
    help = "Generate the daily notifications (idempotent per day)."

    def add_arguments(self, parser):
        parser.add_argument("--date", help="Run as if today were YYYY-MM-DD.")

    def handle(self, *args, **opts):
        today = date.fromisoformat(opts["date"]) if opts.get("date") else None
        out = services.generate_all(today)
        self.stdout.write("Created: " + ", ".join(f"{v} {k}" for k, v in out.items()) + ".")
