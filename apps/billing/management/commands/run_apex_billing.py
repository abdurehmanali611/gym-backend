"""Daily apex billing job (run from a scheduler): create renewal invoices, mark
overdue invoices and lock branches that are past the grace days."""
from django.core.management.base import BaseCommand

from apps.billing import services


class Command(BaseCommand):
    help = "Create renewals, mark overdue invoices and lock branches past grace."

    def handle(self, *args, **opts):
        renewed = services.create_renewals()
        locked = services.refresh_overdue_and_locks()
        self.stdout.write(f"{len(renewed)} renewal invoice(s) created, {len(locked)} branch(es) locked.")
