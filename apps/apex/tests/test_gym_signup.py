from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.apex.models import GymSignup
from apps.billing.models import ApexPayment
from apps.core import roles as R
from apps.tenants.models import PricingRule, Tenant

URL = "/api/public/gym-signups/"


def body(**over):
    data = {"gym_name": "Iron Works", "branch_name": "Bole", "tin": "1234567890", "modules": ["payments"],
            "member_limit": 150, "manager_username": "iron.manager", "manager_password": "Strong-pass-4821",
            "method": "cbe", "reference": "FT99887766"}
    data.update(over)
    return data


class GymSignupTests(TestCase):
    def setUp(self):
        cache.clear()
        PricingRule.objects.create(modules=["memberships", "payments"], max_members=200, setup_fee=5000,
                                   yearly_fee=10000)
        apex = User.objects.create_user(username="apex", password="Strong-pass-4821", role=R.APEX_ADMIN)
        self.public = APIClient()
        self.apex = APIClient()
        self.apex.force_authenticate(apex)

    def submit(self, **over):
        return self.public.post(URL, body(**over), format="json")

    def test_quote_is_public(self):
        r = self.public.get("/api/public/pricing/quote/?modules=payments&member_limit=150")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data["total_due"], "15000.00")
        r = self.public.get("/api/public/pricing/quote/?modules=classes&member_limit=150")
        self.assertEqual(r.status_code, 404)

    def test_submit_creates_nothing_but_the_request(self):
        r = self.submit()
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["status"], "pending")
        self.assertNotIn("manager_password", r.data)
        self.assertFalse(Tenant.objects.exists())
        self.assertFalse(User.objects.filter(username="iron.manager").exists())
        self.assertNotEqual(GymSignup.objects.get().manager_password, "Strong-pass-4821")

    def test_reference_and_tin_cannot_be_reused_while_waiting(self):
        self.submit()
        r = self.submit(tin="2234567890", manager_username="other.manager")
        self.assertEqual(r.status_code, 400)
        self.assertIn("reference", r.data["errors"])
        r = self.submit(reference="FT11111111", manager_username="other.manager")
        self.assertIn("tin", r.data["errors"])

    def test_approve_creates_gym_manager_and_pays_only_the_setup_fee(self):
        token = self.submit().data["token"]
        pk = GymSignup.objects.get().pk
        r = self.apex.post(f"/api/apex/gym-signups/{pk}/approve/")
        self.assertEqual(r.status_code, 200, r.content)
        tenant = Tenant.objects.get(tin="1234567890")
        self.assertTrue(tenant.is_main)
        self.assertEqual(tenant.owner_group.name, "Iron Works")
        self.assertEqual(tenant.apex_invoices.get(kind="setup").status, "paid")
        yearly = tenant.apex_invoices.get(kind="yearly")
        self.assertEqual(yearly.status, "due")
        self.assertEqual(yearly.due_date, yearly.period_end)
        self.assertEqual(ApexPayment.objects.get().total_amount, 5000)
        self.assertEqual(self.public.get(f"{URL}{token}/").data["status"], "approved")
        login = self.public.post("/api/auth/login/", {"username": "iron.manager", "password": "Strong-pass-4821"},
                                 format="json")
        self.assertEqual(login.status_code, 200, login.content)

    def test_rejected_payment_can_be_sent_again(self):
        token = self.submit().data["token"]
        pk = GymSignup.objects.get().pk
        again = {"method": "telebirr", "reference": "TB55554444"}
        self.assertEqual(self.public.post(f"{URL}{token}/payment/", again, format="json").status_code, 400)
        r = self.apex.post(f"/api/apex/gym-signups/{pk}/reject/", {"note": "Not found"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.public.get(f"{URL}{token}/").data["decision_note"], "Not found")
        r = self.public.post(f"{URL}{token}/payment/", again, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data["status"], "pending")

    def test_only_apex_sees_the_requests(self):
        self.submit()
        self.assertIn(self.public.get("/api/apex/gym-signups/").status_code, (401, 403))
        agent = User.objects.create_user(username="agent", password="Strong-pass-4821", role=R.SALES_AGENT)
        c = APIClient()
        c.force_authenticate(agent)
        self.assertEqual(c.get("/api/apex/gym-signups/").status_code, 403)
