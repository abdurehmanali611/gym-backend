"""Create (or reset) a platform apex admin login for gym-admin.

    python manage.py create_apex_admin --username apex --password "..."

The password comes from the command line or the prompt, never from the repo.
"""
import getpass

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import User
from apps.core import roles as R


class Command(BaseCommand):
    help = "Create an apex admin (platform operator) account."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True)
        parser.add_argument("--password")
        parser.add_argument("--name", default="")

    def handle(self, *args, **opts):
        password = opts["password"] or getpass.getpass("Password: ")
        if len(password) < 8:
            raise CommandError("Use a password of at least 8 characters.")
        user, created = User.objects.get_or_create(
            username=opts["username"], defaults={"role": R.APEX_ADMIN, "first_name": opts["name"]})
        if not created and user.role != R.APEX_ADMIN:
            raise CommandError("That username belongs to a non-apex account.")
        user.role = R.APEX_ADMIN
        user.set_password(password)
        user.save()
        self.stdout.write(self.style.SUCCESS(f"Apex admin '{user.username}' {'created' if created else 'updated'}."))
