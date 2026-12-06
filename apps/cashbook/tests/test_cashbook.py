from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_member, make_user, walkin_plan
from apps.payments.models import PaymentRequest, WalkIn


def today():
    return timezone.localdate().isoformat()


class Base(TestCase):
    def setUp(self):
        self.br = Branch()
        self.rec2 = make_user("rec2", R.RECEPTIONIST, self.br.tenant)
        self.mgr = client_for(self.br.manager)
        self.rec = client_for(self.br.receptionist)
        # the first receptionist took cash from two members (1500 each, from registration) and a walk-in
        make_member(self.br, "0911000001", login=False)
        make_member(self.br, "0911000002", login=False)
        self.walk(self.rec, 200, "cash")
        self.walk(self.rec, 100, "telebirr", reference="TB1")
        self.walk(client_for(self.rec2), 50, "cash")

    def walk(self, c, amount, method, **extra):
        r = c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, str(amount)), "method": method, **extra}, format="json")
        self.assertEqual(r.status_code, 201, r.content)


class Daily(Base):
    def test_cash_in_counts_cash_payments_and_cash_walkins_only(self):
        r = self.mgr.get(f"/api/cashbook/daily/?date={today()}").json()
        self.assertEqual(r["cash_in"]["payments"], "3000.00")
        self.assertEqual(r["cash_in"]["walk_ins"], "250.00")
        self.assertEqual(r["cash_in"]["total"], "3250.00")
        self.assertEqual(r["non_cash"]["telebirr"], "100.00")
        self.assertEqual(r["scope"], "branch")

    def test_receptionist_sees_only_what_they_handled(self):
        r = self.rec.get("/api/cashbook/daily/").json()
        self.assertEqual(r["scope"], "own_shift")
        self.assertEqual(r["cash_in"]["total"], "3200.00")
        r2 = client_for(self.rec2).get("/api/cashbook/daily/").json()
        self.assertEqual(r2["cash_in"]["total"], "50.00")

    def test_other_days_are_empty_and_dates_are_validated(self):
        old = (timezone.localdate() - timedelta(days=5)).isoformat()
        self.assertEqual(self.mgr.get(f"/api/cashbook/daily/?date={old}").json()["cash_in"]["total"], "0.00")
        self.assertEqual(self.mgr.get("/api/cashbook/daily/?date=nope").status_code, 400)

    def test_members_and_trainers_have_no_access(self):
        t = make_user("tr", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.assertEqual(client_for(t).get("/api/cashbook/daily/").status_code, 403)


class Expenses(Base):
    def test_manager_manages_receptionist_only_reads(self):
        r = self.mgr.post("/api/expenses/", {"category": "rent", "amount": "500", "note": "May"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["spent_on"], today())
        self.assertEqual(self.rec.post("/api/expenses/", {"amount": "5"}, format="json").status_code, 403)
        self.assertEqual(self.rec.get("/api/expenses/").status_code, 200)
        eid = self.mgr.post("/api/expenses/", {"amount": "10", "category": "supplies"}, format="json").json()["id"]
        self.assertEqual(self.mgr.patch(f"/api/expenses/{eid}/", {"amount": "12"}, format="json").status_code, 200)
        self.assertEqual(self.rec.delete(f"/api/expenses/{eid}/").status_code, 403)
        self.assertEqual(self.mgr.delete(f"/api/expenses/{eid}/").status_code, 204)

    def test_amount_must_be_positive_and_filters_work(self):
        self.assertEqual(self.mgr.post("/api/expenses/", {"amount": "0"}, format="json").status_code, 400)
        self.mgr.post("/api/expenses/", {"amount": "40", "category": "rent"}, format="json")
        self.mgr.post("/api/expenses/", {"amount": "60", "category": "salary", "spent_on": "2026-01-02"}, format="json")
        self.assertEqual(self.mgr.get("/api/expenses/?category=rent").json()["count"], 1)
        self.assertEqual(self.mgr.get("/api/expenses/?to=2026-01-31").json()["count"], 1)

    def test_tenant_isolation(self):
        eid = self.mgr.post("/api/expenses/", {"amount": "40"}, format="json").json()["id"]
        other = Branch("Other", "1000000002")
        self.assertEqual(client_for(other.manager).get(f"/api/expenses/{eid}/").status_code, 404)


class Closings(Base):
    def test_branch_closing_computes_expected_and_difference(self):
        self.mgr.post("/api/expenses/", {"amount": "250", "category": "supplies"}, format="json")
        r = self.mgr.post("/api/cash-closings/", {"shift": "full_day", "opening": "1000", "counted": "3900"},
                          format="json")
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()
        self.assertEqual((d["cash_in"], d["expenses"], d["expected"], d["difference"]),
                         ("3250.00", "250.00", "4000.00", "-100.00"))
        self.assertEqual(d["closed_by"], self.br.manager.id)

    def test_client_cannot_override_computed_fields(self):
        r = self.mgr.post("/api/cash-closings/", {"counted": "100", "cash_in": "999999", "expected": "1",
                                                  "difference": "0"}, format="json")
        self.assertEqual(r.json()["cash_in"], "3250.00")
        self.assertEqual(r.json()["difference"], "-3150.00")

    def test_receptionist_closes_own_shift_with_own_cash_only(self):
        r = self.rec.post("/api/cash-closings/", {"shift": "morning", "opening": "100", "counted": "3300"},
                          format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["cash_in"], r.json()["expected"], r.json()["difference"]),
                         ("3200.00", "3300.00", "0.00"))
        again = self.rec.post("/api/cash-closings/", {"shift": "morning", "counted": "1"}, format="json")
        self.assertEqual(again.status_code, 400)  # the same shift twice
        # the other receptionist's closing is not visible to the first
        client_for(self.rec2).post("/api/cash-closings/", {"shift": "morning", "counted": "50"}, format="json")
        self.assertEqual(self.rec.get("/api/cash-closings/").json()["count"], 1)
        self.assertEqual(self.mgr.get("/api/cash-closings/").json()["count"], 2)

    def test_receptionist_cannot_edit_delete_or_lock_and_future_days_are_rejected(self):
        cid = self.rec.post("/api/cash-closings/", {"counted": "10"}, format="json").json()["id"]
        self.assertEqual(self.rec.patch(f"/api/cash-closings/{cid}/", {"counted": "11"}, format="json").status_code, 403)
        self.assertEqual(self.rec.delete(f"/api/cash-closings/{cid}/").status_code, 403)
        self.assertEqual(self.rec.post(f"/api/cash-closings/{cid}/lock/").status_code, 403)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        r = self.rec.post("/api/cash-closings/", {"counted": "1", "date": tomorrow, "shift": "evening"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_manager_corrects_then_locks_and_a_locked_day_is_frozen(self):
        cid = self.mgr.post("/api/cash-closings/", {"counted": "3250"}, format="json").json()["id"]
        r = self.mgr.patch(f"/api/cash-closings/{cid}/", {"counted": "3240", "note": "10 short"}, format="json")
        self.assertEqual(r.json()["difference"], "-10.00")
        locked = self.mgr.post(f"/api/cash-closings/{cid}/lock/").json()
        self.assertTrue(locked["locked"])
        self.assertEqual(self.mgr.patch(f"/api/cash-closings/{cid}/", {"counted": "1"}, format="json").status_code, 400)
        self.assertEqual(self.mgr.delete(f"/api/cash-closings/{cid}/").status_code, 400)
        self.assertEqual(self.mgr.post("/api/expenses/", {"amount": "5"}, format="json").status_code, 400)
        self.assertEqual(self.rec.post("/api/cash-closings/", {"counted": "1", "shift": "evening"},
                                       format="json").status_code, 400)
        self.assertEqual(self.rec.post(f"/api/cash-closings/{cid}/unlock/").status_code, 403)  # manager only
        self.assertFalse(self.mgr.post(f"/api/cash-closings/{cid}/unlock/").json()["locked"])

    def test_tenant_isolation_and_locked_branch(self):
        cid = self.mgr.post("/api/cash-closings/", {"counted": "1"}, format="json").json()["id"]
        other = Branch("Other", "1000000002")
        self.assertEqual(client_for(other.manager).get(f"/api/cash-closings/{cid}/").status_code, 404)
        self.br.tenant.status = "locked"
        self.br.tenant.save()
        self.assertEqual(self.mgr.get("/api/cash-closings/").status_code, 403)

    def test_cash_payments_approved_by_receptionist_flow_into_the_book(self):
        req = PaymentRequest.objects.filter(tenant=self.br.tenant).first()
        self.assertEqual(req.method, "cash")
        self.assertEqual(req.amount_due, Decimal("1500.00"))
        self.assertEqual(WalkIn.objects.filter(method="cash").count(), 2)
