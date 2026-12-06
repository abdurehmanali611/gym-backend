from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from apps.core import roles as R
from apps.tenants.models import Tenant

from .helpers import Branch, make_user

PASSWORD = "Strong-pass-4821"


class BlockedBranch(TestCase):
    def setUp(self):
        cache.clear()
        self.br = Branch()
        for user in (self.br.manager, self.br.receptionist):
            user.set_password(PASSWORD)
            user.save()
        self.c = APIClient()

    def login(self, user, password=PASSWORD):
        return self.c.post("/api/auth/login/", {"username": user.username, "password": password}, format="json")

    def put(self, status, reason=""):
        self.br.tenant.status, self.br.tenant.status_reason = status, reason
        self.br.tenant.save()

    def test_suspended_and_locked_branches_cannot_sign_in_and_see_the_reason(self):
        for status, word in ((Tenant.Status.SUSPENDED, "suspended"), (Tenant.Status.LOCKED, "locked")):
            self.put(status, "Broke the terms")
            for user in (self.br.manager, self.br.receptionist):
                r = self.login(user)
                self.assertEqual(r.status_code, 403, r.content)
                self.assertEqual(r.json()["code"], "access_blocked")
                self.assertIn(word, r.json()["detail"])
                self.assertIn("Broke the terms", r.json()["detail"])
                self.assertNotIn("access", r.json())

    def test_wrong_password_does_not_reveal_the_reason(self):
        self.put(Tenant.Status.SUSPENDED, "Broke the terms")
        r = self.login(self.br.manager, "nope")
        self.assertEqual(r.status_code, 401)
        self.assertNotIn("Broke", r.content.decode())

    def test_an_open_session_ends_everywhere_including_billing(self):
        tokens = self.login(self.br.manager).json()
        self.put(Tenant.Status.LOCKED, "Under review")
        self.c.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        for url in ("/api/auth/me/", "/api/members/", "/api/apex/invoices/"):
            r = self.c.get(url)
            self.assertEqual(r.status_code, 403, url)
            self.assertEqual(r.json()["code"], "access_blocked", url)
        self.c.credentials()
        r = self.c.post("/api/auth/refresh/", {"refresh": tokens["refresh"]}, format="json")
        self.assertEqual(r.json()["code"], "access_blocked")

    def test_unlocking_lets_them_back_in(self):
        self.put(Tenant.Status.LOCKED)
        self.assertEqual(self.login(self.br.manager).status_code, 403)
        self.put(Tenant.Status.ACTIVE)
        self.assertEqual(self.login(self.br.manager).status_code, 200)
