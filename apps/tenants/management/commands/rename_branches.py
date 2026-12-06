from django.core.management.base import BaseCommand, CommandError

from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = (
        "Set the branch name of existing tenants. Without --apply it only lists what would change.\n"
        "Examples:\n"
        "  python manage.py rename_branches \"Bole branch\"             (dry run, every tenant)\n"
        "  python manage.py rename_branches \"Bole branch\" --apply\n"
        "  python manage.py rename_branches \"Bole branch\" --tin 1234567890 --apply"
    )

    def add_arguments(self, parser):
        parser.add_argument("name", help="The new branch name.")
        parser.add_argument("--tin", action="append", default=[], help="Only this TIN (repeat for several).")
        parser.add_argument("--apply", action="store_true", help="Write the change. Without it nothing is saved.")

    def handle(self, *args, **opts):
        name = opts["name"].strip()
        if not name:
            raise CommandError("Give a branch name.")
        qs = Tenant.objects.all().order_by("name")
        if opts["tin"]:
            qs = qs.filter(tin__in=opts["tin"])
        rows = list(qs)
        if not rows:
            raise CommandError("No tenants match.")
        for t in rows:
            self.stdout.write(f"{t.tin}  {t.name!r} -> {name!r}")
        if not opts["apply"]:
            self.stdout.write(self.style.WARNING(f"Dry run: {len(rows)} tenant(s) would change. Add --apply to save."))
            return
        qs.update(name=name)
        self.stdout.write(self.style.SUCCESS(f"Renamed {len(rows)} tenant(s) to {name!r}."))
