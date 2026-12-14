from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.billing import services
from apps.billing.models import ApexInvoice
from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_user
from apps.payments import services as pay
from apps.members.models import Member
from apps.tenants.models import Tenant


def with_fees(branch, setup="3000", yearly="12000"):
    branch.tenant.setup_fee, branch.tenant.yearly_fee = Decimal(setup), Decimal(yearly)
    branch.tenant.save()
    services.ensure_initial_invoices(branch.tenant, start=date(2026, 1, 10))
    return branch


class ApexPayments(TestCase):
    def setUp(self):
        self.apex = make_user("apex1", R.APEX_ADMIN)
        self.a = with_fees(Branch("Alpha", "1000000001"))
        group = self.a.tenant.owner_group
        self.b = with_fees(Branch("Beta", "1000000002", group=group), "0", "9000")
        self.owner = make_user("owner1", R.OWNER, group=group)
        self.other = with_fees(Branch("Other", "1000000003"))

    def yearly(self, branch):
        return branch.tenant.apex_invoices.get(kind="yearly")

    def test_initial_invoices_are_created_per_branch(self):
        self.assertEqual(self.a.tenant.apex_invoices.count(), 2)  # setup + yearly
        self.assertEqual(self.b.tenant.apex_invoices.count(), 1)  # no setup fee
        self.assertEqual(self.yearly(self.a).period_end, date(2027, 1, 9))

    def test_owner_pays_several_branches_with_the_exact_sum(self):
        ids = [self.yearly(self.a).id, self.yearly(self.b).id]
        c = client_for(self.owner)
        bad = c.post("/api/apex/payments/", {"invoice_ids": ids, "method": "cbe", "reference": "R1",
                                             "amount": "20000"}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("amount", bad.json()["errors"])
        ok = c.post("/api/apex/payments/", {"invoice_ids": ids, "method": "cbe", "reference": "R1",
                                            "amount": "21000"}, format="json")
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(len(ok.json()["lines"]), 2)
        self.assertEqual(self.yearly(self.a).status, "submitted")
        # Apex approves; both invoices are paid and the managers see it as settled.
        r = client_for(self.apex).post(f"/api/apex/payments/{ok.json()['id']}/approve/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.yearly(self.a).status, "paid")
        self.assertEqual(self.yearly(self.b).status, "paid")
        mgr = client_for(self.b.manager).get("/api/apex/invoices/").json()["results"]
        self.assertEqual({i["status"] for i in mgr}, {"paid"})

    def test_owner_cannot_pay_another_groups_branch(self):
        r = client_for(self.owner).post("/api/apex/payments/", {
            "invoice_ids": [self.yearly(self.other).id], "method": "cash", "amount": "12000"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_manager_pays_only_their_own_branch(self):
        c = client_for(self.b.manager)
        self.assertEqual(c.post("/api/apex/payments/", {
            "invoice_ids": [self.yearly(self.a).id], "method": "cash", "amount": "12000"},
            format="json").status_code, 400)
        self.assertEqual(c.post("/api/apex/payments/", {
            "invoice_ids": [self.yearly(self.b).id], "method": "cash", "amount": "9000"},
            format="json").status_code, 201)

    def test_an_invoice_cannot_be_paid_twice(self):
        body = {"invoice_ids": [self.yearly(self.b).id], "method": "cash", "amount": "9000"}
        c = client_for(self.owner)
        self.assertEqual(c.post("/api/apex/payments/", body, format="json").status_code, 201)
        self.assertEqual(c.post("/api/apex/payments/", body, format="json").status_code, 400)

    def test_owner_and_manager_cannot_approve(self):
        r = client_for(self.owner).post("/api/apex/payments/", {
            "invoice_ids": [self.yearly(self.b).id], "method": "cash", "amount": "9000"}, format="json")
        pid = r.json()["id"]
        self.assertEqual(client_for(self.owner).post(f"/api/apex/payments/{pid}/approve/").status_code, 403)
        self.assertEqual(client_for(self.b.manager).post(f"/api/apex/payments/{pid}/approve/").status_code, 403)

    def test_rejected_payment_puts_invoices_back_and_frees_the_reference(self):
        c = client_for(self.owner)
        body = {"invoice_ids": [self.yearly(self.b).id], "method": "telebirr", "reference": "ZZ9", "amount": "9000"}
        pid = c.post("/api/apex/payments/", body, format="json").json()["id"]
        client_for(self.apex).post(f"/api/apex/payments/{pid}/reject/", {"note": "no such transfer"}, format="json")
        self.assertIn(self.yearly(self.b).status, ("due", "overdue"))
        self.assertEqual(c.post("/api/apex/payments/", body, format="json").status_code, 201)

    def test_reference_is_unique_across_gym_and_apex_payments(self):
        r = client_for(self.a.receptionist).post("/api/members/", {
            "full_name": "Abel", "phone": "0911000001", "biometric_consent": True, "plan": self.a.plan.id,
            "joined_on": "2026-03-01", "first_payment": {"method": "telebirr", "reference": "SHARED1"}},
            format="json")
        self.assertEqual(r.status_code, 201, r.content)
        dup = client_for(self.owner).post("/api/apex/payments/", {
            "invoice_ids": [self.yearly(self.b).id], "method": "telebirr", "reference": "shared1",
            "amount": "9000"}, format="json")
        self.assertEqual(dup.status_code, 400)

    def test_overdue_invoices_lock_the_branch_and_payment_unlocks_it(self):
        locked = services.refresh_overdue_and_locks(today=date(2026, 3, 1))
        # Beta owes only a yearly fee, which is not due before its year ends.
        self.assertEqual({t.tin for t in locked}, {"1000000001", "1000000003"})
        self.assertEqual(services.refresh_overdue_and_locks(today=date(2027, 1, 24)), [])
        self.assertEqual({t.tin for t in services.refresh_overdue_and_locks(today=date(2027, 1, 25))},
                         {"1000000002"})
        self.a.tenant.refresh_from_db()
        self.assertEqual(self.a.tenant.status, Tenant.Status.LOCKED)
        # A locked branch is blocked from operations but can still see and pay its invoices.
        c = client_for(self.a.manager)
        self.assertEqual(c.get("/api/members/").json()["code"], "tenant_locked")
        invoices = c.get("/api/apex/invoices/").json()["results"]
        ids = [i["id"] for i in invoices]
        total = sum(float(i["amount"]) for i in invoices)
        r = c.post("/api/apex/payments/", {"invoice_ids": ids, "method": "cash", "amount": f"{total:.2f}"},
                   format="json")
        self.assertEqual(r.status_code, 201, r.content)
        client_for(self.apex).post(f"/api/apex/payments/{r.json()['id']}/approve/")
        self.a.tenant.refresh_from_db()
        self.assertEqual(self.a.tenant.status, Tenant.Status.ACTIVE)
        self.assertEqual(c.get("/api/members/").status_code, 200)

    def test_free_trial_and_illustration_branches_are_not_locked(self):
        self.a.tenant.free_trial_ends_at = date(2026, 3, 10)
        self.a.tenant.save()
        self.b.tenant.is_illustration = True
        self.b.tenant.save()
        locked = services.refresh_overdue_and_locks(today=date(2026, 3, 1))
        self.assertEqual({t.tin for t in locked}, {"1000000003"})
        # The trial's last day is the deadline: the yearly fee locks the branch the day after it.
        self.assertEqual(services.refresh_overdue_and_locks(today=date(2026, 3, 10)), [])
        locked = services.refresh_overdue_and_locks(today=date(2026, 3, 11))
        self.assertEqual({t.tin for t in locked}, {"1000000001"})
        self.assertEqual(services.create_renewals(today=date(2026, 12, 20)) and {i.tenant.tin for i in services.create_renewals(today=date(2026, 12, 20))}, set())

    def test_billing_hold_blocks_staff_and_pauses_chasing(self):
        self.a.tenant.billing_hold = True
        self.a.tenant.save()
        locked = services.refresh_overdue_and_locks(today=date(2026, 3, 1))
        self.assertNotIn("1000000001", {t.tin for t in locked})
        c = client_for(self.a.manager)
        r = c.get("/api/members/")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "tenant_locked")
        self.assertEqual(c.get("/api/apex/invoices/").status_code, 200)  # billing stays reachable

    def test_submitted_invoices_do_not_lock(self):
        c = client_for(self.owner)
        ids = [self.yearly(self.b).id]
        c.post("/api/apex/payments/", {"invoice_ids": ids, "method": "cash", "amount": "9000"}, format="json")
        services.refresh_overdue_and_locks(today=date(2026, 6, 1))
        self.b.tenant.refresh_from_db()
        self.assertEqual(self.b.tenant.status, Tenant.Status.ACTIVE)

    def test_renewal_invoice_is_created_before_the_period_ends(self):
        created = services.create_renewals(today=date(2026, 12, 20))
        self.assertEqual(len(created), 3)
        again = services.create_renewals(today=date(2026, 12, 21))
        self.assertEqual(again, [])  # idempotent
        self.assertEqual(self.a.tenant.apex_invoices.filter(kind="yearly").count(), 2)

    def test_apex_sees_all_and_filters_by_status(self):
        r = client_for(self.apex).get("/api/apex/invoices/?status=due").json()
        self.assertEqual(r["count"], 5)

    def test_illustration_branches_show_nothing_owed(self):
        self.a.tenant.is_illustration = True
        self.a.tenant.save()
        self.a.tenant.apex_invoices.update(status="overdue")
        self.assertEqual(client_for(self.a.manager).get("/api/apex/invoices/").json()["count"], 0)
        rows = client_for(self.owner).get("/api/reports/group/").json()["branches"]
        alpha = next(r for r in rows if r["apex"]["unpaid_invoices"] == 0)
        self.assertEqual((alpha["apex"]["unpaid_amount"], alpha["apex"]["overdue"]), ("0.00", 0))
        self.assertEqual(client_for(self.apex).get(f"/api/apex/invoices/?status=overdue").json()["count"], 2)
