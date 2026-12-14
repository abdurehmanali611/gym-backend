from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing import services
from apps.billing.models import ApexInvoice
from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_user
from apps.tenants.models import PricingRule, Tenant


class YearlyRenewal(TestCase):
    def setUp(self):
        cache.clear()
        self.today = timezone.localdate()
        self.br = Branch("Alpha", "1000000001")
        self.br.tenant.yearly_fee = Decimal("12000")
        self.br.tenant.save()
        self.apex = make_user("apex1", R.APEX_ADMIN)
        for u in (self.br.manager, self.br.receptionist):
            u.set_password("Testpass-123")
            u.save()

    def invoice(self, days, amount="12000"):
        """A paid-in-arrears yearly invoice whose deadline is `days` away."""
        due = self.today + timedelta(days=days)
        return ApexInvoice.objects.create(tenant=self.br.tenant, kind="yearly", amount=Decimal(amount),
                                          period_start=due - timedelta(days=364), period_end=due, due_date=due)

    def login(self, user):
        return APIClient().post("/api/auth/login/", {"username": user.username, "password": "Testpass-123"},
                                format="json")

    def state(self):
        manager = type(self.br.manager).objects.get(pk=self.br.manager.pk)  # as a real request loads it
        return client_for(manager).get("/api/apex/renewal/").json()

    def test_manager_is_asked_only_inside_the_last_thirty_days(self):
        inv = self.invoice(31)
        self.assertFalse(self.state()["show"])
        inv.due_date = inv.period_end = self.today + timedelta(days=30)
        inv.save()
        s = self.state()
        self.assertEqual((s["show"], s["days_left"], s["amount"], s["locked"]), (True, 30, "12000.00", False))
        self.assertEqual(client_for(self.br.receptionist).get("/api/apex/renewal/").status_code, 403)

    def test_amount_follows_the_fee_apex_set_for_the_branch(self):
        inv = self.invoice(5)
        r = client_for(self.apex).patch(f"/api/apex/tenants/{self.br.tenant.id}/", {"yearly_fee": "9500"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        inv.refresh_from_db()
        self.assertEqual(inv.amount, Decimal("9500"))
        self.assertEqual(self.state()["amount"], "9500.00")

    def test_catalog_price_changes_reach_only_branches_on_the_catalog_price(self):
        t = self.br.tenant
        rule = PricingRule.objects.create(modules=t.modules, max_members=t.member_limit, yearly_fee=12000)
        other = Branch("Beta", "1000000002").tenant
        other.modules, other.member_limit, other.yearly_fee = t.modules, t.member_limit, Decimal("7000")
        other.save()
        self.invoice(5)
        r = client_for(self.apex).patch(f"/api/apex/pricing-rules/{rule.id}/", {"yearly_fee": "15000"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        other.refresh_from_db()
        self.assertEqual(other.yearly_fee, Decimal("7000"))
        self.assertEqual(self.state()["amount"], "15000.00")

    def test_manager_pays_early_and_stays_open(self):
        self.invoice(3)
        c = client_for(self.br.manager)
        wrong = c.post("/api/apex/renewal/", {"method": "other", "reference": "AB1", "amount": "1"}, format="json")
        self.assertEqual(wrong.status_code, 400)
        ok = c.post("/api/apex/renewal/", {"method": "other", "reference": "ab1", "amount": "12000.00"}, format="json")
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(ok.json()["pending"]["reference"], "AB1")
        services.enforce(self.br.tenant, self.today + timedelta(days=30))
        self.assertEqual(self.br.tenant.status, Tenant.Status.ACTIVE)  # waiting for apex, not locked

    def test_after_the_deadline_staff_are_blocked_and_the_manager_is_sent_to_pay(self):
        self.invoice(-15)
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)  # the last grace day still works
        inv = ApexInvoice.objects.order_by("period_start").first()
        inv.due_date = inv.period_end = self.today - timedelta(days=16)
        inv.save()
        staff = self.login(self.br.receptionist)
        self.assertEqual((staff.status_code, staff.json()["code"]), (403, "access_blocked"))
        mgr = self.login(self.br.manager)
        self.assertEqual((mgr.status_code, mgr.json()["code"]), (403, "renewal_required"))
        self.assertNotIn("access", mgr.json())
        token = mgr.json()["renewal_token"]
        anon = APIClient()
        s = anon.post("/api/public/renewal/", {"token": token}, format="json").json()
        self.assertEqual((s["locked"], s["amount"]), (True, "12000.00"))
        self.assertEqual(anon.post("/api/public/renewal/", {"token": "x"}, format="json").status_code, 403)
        paid = anon.post("/api/public/renewal/pay/",
                         {"token": token, "method": "telebirr", "reference": "TB9", "amount": "12000.00"},
                         format="json")
        self.assertEqual(paid.status_code, 201, paid.content)
        self.assertEqual(self.login(self.br.manager).json()["code"], "renewal_required")  # until apex approves
        payment = services.ApexPayment.objects.get()
        # It is what gym-admin's Yearly payments queue lists.
        queue = client_for(self.apex).get("/api/apex/payments/?status=submitted").json()["results"]
        self.assertEqual([(p["id"], p["method"], p["reference"], p["paid_by_role"], [x["kind"] for x in p["lines"]])
                          for p in queue], [(payment.id, "telebirr", "TB9", "manager", ["yearly"])])
        client_for(self.apex).post(f"/api/apex/payments/{payment.id}/approve/")
        self.assertEqual(self.login(self.br.manager).status_code, 200)
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)

    def test_a_suspended_branch_gets_no_payment_page(self):
        self.invoice(-5)
        self.br.tenant.status = "suspended"
        self.br.tenant.save()
        self.assertEqual(self.login(self.br.manager).json()["code"], "access_blocked")

    def test_a_new_branch_is_not_asked_for_the_yearly_fee_until_the_year_ends(self):
        services.ensure_initial_invoices(self.br.tenant, start=self.today - timedelta(days=90))
        inv = self.br.tenant.apex_invoices.get(kind="yearly")
        self.assertEqual(inv.due_date, inv.period_end)
        self.assertFalse(self.state()["show"])
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)

    def test_a_yearly_fee_stored_as_due_on_opening_day_still_waits_for_the_year_end(self):
        start = self.today - timedelta(days=90)
        ApexInvoice.objects.create(tenant=self.br.tenant, kind="yearly", amount=Decimal("12000"), due_date=start,
                                   period_start=start, period_end=start + timedelta(days=364))
        self.assertFalse(self.state()["show"])
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)

    def test_the_grace_days_tell_the_manager_when_the_branch_locks(self):
        self.invoice(-3)
        s = self.state()
        self.assertEqual((s["show"], s["locked"], s["days_left"]), (True, False, -3))
        self.assertEqual(s["lock_date"], (self.today + timedelta(days=13)).isoformat())

    def test_unlocking_gives_a_fresh_window(self):
        self.invoice(-20)
        self.assertEqual(self.login(self.br.receptionist).status_code, 403)
        r = client_for(self.apex).post(f"/api/apex/tenants/{self.br.tenant.id}/unlock/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)
        self.assertEqual(self.state()["days_left"], 30)

    def test_renewals_keep_the_branch_billed_at_the_end_of_the_year(self):
        first = self.invoice(20)
        first.status = "paid"
        first.save()
        nxt = services.renew_tenant(self.br.tenant)
        self.assertEqual(nxt.due_date, nxt.period_end)


class FreeTrial(TestCase):
    def setUp(self):
        cache.clear()
        self.today = timezone.localdate()
        self.br = Branch("Alpha", "1000000001")
        self.br.tenant.setup_fee, self.br.tenant.yearly_fee = Decimal("30000"), Decimal("12000")
        self.br.tenant.save()
        services.ensure_initial_invoices(self.br.tenant, start=self.today - timedelta(days=30))  # opened a month ago
        self.apex = make_user("apex1", R.APEX_ADMIN)
        for u in (self.br.manager, self.br.receptionist):
            u.set_password("Testpass-123")
            u.save()

    def give_trial(self, days):
        r = client_for(self.apex).patch(f"/api/apex/tenants/{self.br.tenant.id}/",
                                        {"free_trial_ends_at": (self.today + timedelta(days=days)).isoformat()},
                                        format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.br.tenant.refresh_from_db()

    def end_trial(self):
        Tenant.objects.filter(pk=self.br.tenant.pk).update(free_trial_ends_at=self.today - timedelta(days=1))

    def state(self):
        manager = type(self.br.manager).objects.get(pk=self.br.manager.pk)
        return client_for(manager).get("/api/apex/renewal/").json()

    def login(self, user):
        return APIClient().post("/api/auth/login/", {"username": user.username, "password": "Testpass-123"},
                                format="json")

    def test_asked_for_the_setup_fee_only_in_the_last_seven_days(self):
        self.give_trial(8)
        self.assertFalse(self.state()["show"])
        self.give_trial(7)
        s = self.state()
        self.assertEqual((s["show"], s["trial"], s["days_left"], s["amount"]), (True, True, 7, "30000.00"))
        self.assertEqual([i["kind"] for i in s["items"]], ["setup"])
        yearly = self.br.tenant.apex_invoices.get(kind="yearly")
        self.assertEqual(yearly.due_date, yearly.period_end)  # at the end of the first year

    def test_setup_amount_follows_the_billing_tab(self):
        self.give_trial(3)
        r = client_for(self.apex).patch(f"/api/apex/tenants/{self.br.tenant.id}/", {"setup_fee": "25000"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.state()["amount"], "25000.00")

    def test_blocked_the_day_after_the_trial_and_paid_through_setup_payments(self):
        self.give_trial(0)
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)  # the trial's last day
        self.end_trial()
        staff = self.login(self.br.receptionist)
        self.assertEqual(staff.json()["code"], "access_blocked")
        self.assertIn("free trial has ended", staff.json()["detail"])
        mgr = self.login(self.br.manager).json()
        self.assertEqual(mgr["code"], "renewal_required")
        paid = APIClient().post("/api/public/renewal/pay/", {"token": mgr["renewal_token"], "method": "cbe",
                                                             "reference": "FT1", "amount": "30000.00"}, format="json")
        self.assertEqual(paid.status_code, 201, paid.content)
        queue = client_for(self.apex).get("/api/apex/payments/?status=submitted").json()["results"]
        self.assertEqual([x["kind"] for p in queue for x in p["lines"]], ["setup"])
        self.assertEqual(client_for(self.apex).get("/api/apex/gym-signups/").json()["count"], 0)
        client_for(self.apex).post(f"/api/apex/payments/{queue[0]['id']}/approve/")
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)

    def test_unlocking_an_ended_trial_gives_seven_more_days(self):
        self.give_trial(0)
        self.end_trial()
        self.assertEqual(self.login(self.br.receptionist).status_code, 403)
        client_for(self.apex).post(f"/api/apex/tenants/{self.br.tenant.id}/unlock/")
        self.assertEqual(self.login(self.br.receptionist).status_code, 200)
        self.assertEqual(self.state()["days_left"], 7)
