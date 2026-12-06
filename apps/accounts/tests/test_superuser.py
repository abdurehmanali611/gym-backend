import os
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core import roles as R


class SuperuserLoginTests(TestCase):
    def _create(self, **extra):
        env = {"DJANGO_SUPERUSER_PASSWORD": "Sup3r-secret-pw"}
        with mock.patch.dict(os.environ, env):
            call_command("createsuperuser", interactive=False, username="boss", **extra)

    def test_createsuperuser_makes_an_apex_admin_without_asking_for_a_role(self):
        self._create()
        user = User.objects.get(username="boss")
        self.assertTrue(user.is_superuser)
        self.assertEqual(user.role, R.APEX_ADMIN)
        self.assertIsNone(user.tenant_id)

    def test_the_superuser_can_sign_in_to_gym_admin(self):
        self._create()
        res = APIClient().post("/api/auth/login/", {"username": "boss", "password": "Sup3r-secret-pw"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["user"]["role"], R.APEX_ADMIN)
        self.assertIn("platform", body["user"]["permissions"])

    def test_an_existing_superuser_with_another_role_is_corrected_on_save(self):
        user = User.objects.create_user("old", password="Passw0rd!x", role=R.MANAGER)
        user.is_superuser = True
        user.save()
        user.refresh_from_db()
        self.assertEqual(user.role, R.APEX_ADMIN)
