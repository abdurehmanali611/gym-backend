"""Recompute every door identity (run daily, shortly after midnight): payment
deadlines pass without any event."""
from django.core.management.base import BaseCommand

from apps.door import services


class Command(BaseCommand):
    help = "Recompute door access for all active branches."

    def handle(self, *args, **opts):
        n = services.refresh_all()
        self.stdout.write(f"Checked {n} door identities.")
