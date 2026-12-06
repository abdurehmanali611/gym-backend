"""Link reconcile job (run from a scheduler, e.g. every 15 minutes): retries undelivered events with
backoff, compares gym freelancer and client state with what the trainer system reported, prints a
drift report and repairs the safe cases. Idempotent."""
import json

from django.core.management.base import BaseCommand, CommandError

from apps.link import services
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = "Retry undelivered link events, report drift with the trainer system and repair safe cases."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report only; change nothing.")
        parser.add_argument("--no-retry", action="store_true", help="Skip pushing undelivered events.")
        parser.add_argument("--revive-dead", action="store_true", help="Give dead-lettered events a fresh start.")
        parser.add_argument("--tin", help="Only this branch.")
        parser.add_argument("--json", action="store_true", help="Print the report as JSON.")

    def handle(self, *args, **opts):
        tenant = None
        if opts["tin"]:
            tenant = Tenant.objects.filter(tin=opts["tin"]).first()
            if tenant is None:
                raise CommandError("No branch with this TIN.")
        if opts["revive_dead"] and not opts["dry_run"]:
            self.stdout.write(f"Revived {services.revive_dead_events()} dead-lettered event(s).")
        report = services.reconcile(tenant, repair=not opts["dry_run"], retry=not (opts["no_retry"] or opts["dry_run"]))
        if opts["json"]:
            self.stdout.write(json.dumps(report, default=str, indent=2))
            return
        r = report["retry"]
        if r:
            self.stdout.write(f"Delivery: {r['sent']} sent, {r['failed']} failed, {r['dead']} dead, "
                              f"{r['waiting']} waiting" + ("" if r["configured"] else " (pull mode: nothing pushed)"))
        for i in report["drift"]:
            mark = "FIXED " if i["repaired"] else "OPEN  "
            self.stdout.write(f"{mark}[{i['code']}] {i['entity']} #{i['id']} (branch {i['tenant']}): {i['detail']}")
        s = report["summary"]
        self.stdout.write(f"Drift: {s['found']} found, {s['repaired']} repaired, {s['needs_attention']} need attention.")
