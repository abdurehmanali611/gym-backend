from datetime import date, timedelta

from django.test import TestCase
from django.utils import timezone

from apps.core import roles as R
from apps.core.audit import record
from apps.core.tests.helpers import Branch, client_for, make_user, walkin_plan
from apps.members.models import Member
from apps.payments import services as pay


class WalkIns(TestCase):
    def setUp(self):
        self.br = Branch()

    def test_receptionist_records_a_cash_walk_in_valid_for_24_hours(self):
        r = client_for(self.br.receptionist).post("/api/walk-ins/", {
            "full_name": "Guest", "plan": walkin_plan(self.br, "150"), "method": "cash"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertTrue(86300 < body["seconds_left"] <= 86400)
        valid = client_for(self.br.receptionist).get("/api/walk-ins/?valid=1").json()
        self.assertEqual(valid["count"], 1)

    def test_the_manager_cannot_record_walk_ins(self):
        r = client_for(self.br.manager).post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "cash"}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_mobile_money_needs_a_unique_reference(self):
        c = client_for(self.br.receptionist)
        self.assertEqual(c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "telebirr"}, format="json").status_code, 400)
        ok = c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "telebirr", "reference": "w-1"}, format="json")
        self.assertEqual(ok.status_code, 201, ok.content)
        dup = c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "cbe", "reference": "W-1"}, format="json")
        self.assertEqual(dup.status_code, 400)

    def test_expired_walk_ins_are_not_listed_as_valid(self):
        c = client_for(self.br.receptionist)
        c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "cash"}, format="json")
        from apps.payments.models import WalkIn
        WalkIn.objects.update(valid_until=timezone.now() - timedelta(minutes=1))
        self.assertEqual(c.get("/api/walk-ins/?valid=1").json()["count"], 0)

    def test_receptionist_corrects_a_pass_that_is_still_valid(self):
        c = client_for(self.br.receptionist)
        first = c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "telebirr", "reference": "e-1"}, format="json").json()
        c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "cbe", "reference": "e-2"}, format="json")
        url = f"/api/walk-ins/{first['id']}/"
        same = c.patch(url, {"amount": "200", "full_name": "Guest", "reference": "E-1"}, format="json")
        self.assertEqual(same.status_code, 200, same.content)
        self.assertEqual((same.json()["amount"], same.json()["reference"]), ("200.00", "E-1"))
        self.assertEqual(same.json()["valid_until"], first["valid_until"])
        self.assertEqual(c.patch(url, {"reference": "e-2"}, format="json").status_code, 400)
        cash = c.patch(url, {"method": "cash"}, format="json")
        self.assertIsNone(cash.json()["reference"])
        self.assertEqual(c.patch(url, {"method": "cbe"}, format="json").status_code, 400)

    def test_receptionist_deletes_a_pass_and_frees_its_reference(self):
        c = client_for(self.br.receptionist)
        body = {"plan": walkin_plan(self.br, "150"), "method": "telebirr", "reference": "d-1"}
        walk = c.post("/api/walk-ins/", body, format="json").json()
        self.assertEqual(c.delete(f"/api/walk-ins/{walk['id']}/").status_code, 204)
        self.assertEqual(c.get("/api/walk-ins/").json()["count"], 0)
        self.assertEqual(c.post("/api/walk-ins/", body, format="json").status_code, 201)

    def test_ended_passes_and_the_manager_cannot_change_walk_ins(self):
        c = client_for(self.br.receptionist)
        walk = c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "cash"}, format="json").json()
        url = f"/api/walk-ins/{walk['id']}/"
        self.assertEqual(client_for(self.br.manager).patch(url, {"amount": "1"}, format="json").status_code, 403)
        self.assertEqual(client_for(self.br.manager).delete(url).status_code, 403)
        from apps.payments.models import WalkIn
        WalkIn.objects.update(valid_until=timezone.now() - timedelta(minutes=1))
        self.assertEqual(c.patch(url, {"amount": "1"}, format="json").status_code, 400)
        self.assertEqual(c.delete(url).status_code, 400)

    def test_walk_ins_are_branch_scoped(self):
        client_for(self.br.receptionist).post("/api/walk-ins/", {"plan": walkin_plan(self.br, "150"), "method": "cash"}, format="json")
        other = Branch("Beta", "1000000002")
        self.assertEqual(client_for(other.receptionist).get("/api/walk-ins/").json()["count"], 0)


class Reports(TestCase):
    def setUp(self):
        self.br = Branch()
        self.today = timezone.localdate().isoformat()
        c = client_for(self.br.receptionist)
        c.post("/api/members/", {"full_name": "Abel", "phone": "0911000001", "biometric_consent": True,
                                 "plan": self.br.plan.id, "joined_on": self.today,
                                 "first_payment": {"method": "cash"}}, format="json")
        c.post("/api/members/", {"full_name": "Sara", "phone": "0911000002", "biometric_consent": True,
                                 "plan": self.br.plan.id, "joined_on": self.today,
                                 "first_payment": {"method": "telebirr", "reference": "R-1"}}, format="json")
        c.post("/api/walk-ins/", {"plan": walkin_plan(self.br, "100"), "method": "cash"}, format="json")

    def test_branch_summary_adds_up_revenue_by_method_and_source(self):
        r = client_for(self.br.manager).get("/api/reports/summary/").json()
        self.assertEqual(r["revenue"]["total"], "3100.00")
        self.assertEqual(r["revenue"]["by_method"], {"cash": "1600.00", "telebirr": "1500.00", "cbe": "0.00"})
        self.assertEqual(r["revenue"]["walk_ins"], "100.00")
        self.assertEqual(r["members"]["new"], 2)

    def test_manager_can_read_but_receptionist_cannot(self):
        self.assertEqual(client_for(self.br.manager).get("/api/reports/summary/").status_code, 200)
        self.assertEqual(client_for(self.br.receptionist).get("/api/reports/summary/").status_code, 403)

    def test_owner_group_report_covers_every_branch(self):
        group = self.br.tenant.owner_group
        b = Branch("Beta", "1000000002", group=group)
        client_for(b.receptionist).post("/api/walk-ins/", {"plan": walkin_plan(b, "200"), "method": "cash"}, format="json")
        owner = make_user("own1", R.OWNER, group=group)
        r = client_for(owner).get("/api/reports/group/").json()
        self.assertEqual(r["revenue_total"], "3300.00")
        self.assertEqual({x["tenant"]["name"] for x in r["branches"]}, {"Alpha Gym", "Beta"})

    def test_a_bad_date_range_is_rejected(self):
        r = client_for(self.br.manager).get("/api/reports/summary/?from=2026-05-02&to=2026-05-01")
        self.assertEqual(r.status_code, 400)


class Audit(TestCase):
    def setUp(self):
        self.br = Branch()

    def test_payment_approval_is_audited_and_visible_to_the_manager(self):
        c = client_for(self.br.receptionist)
        m = c.post("/api/members/", {"full_name": "Abel", "phone": "0911000001", "biometric_consent": True,
                                     "plan": self.br.plan.id, "joined_on": "2026-03-01"}, format="json").json()
        _, req = pay.sync_request(Member.objects.get(pk=m["id"]), today=date(2026, 3, 28))
        c.post(f"/api/payment-requests/{req.id}/approve/", {"method": "cash"}, format="json")
        rows = client_for(self.br.manager).get("/api/audit/?action=payment.approved").json()["results"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor_name"], self.br.receptionist.username)
        self.assertEqual(rows[0]["detail"]["method"], "cash")

    def test_audit_filters_and_summary(self):
        record(self.br.manager, "bank_account.created", entity="bank_account", entity_id=1)
        record(self.br.receptionist, "member.registered", entity="member", entity_id=2)
        record(self.br.manager, "door_device.created", entity="door_device", entity_id=3)
        record(None, "branch.updated", tenant=self.br.tenant)
        c = client_for(self.br.manager)
        get = lambda q: [r["action"] for r in c.get("/api/audit/" + q).json()["results"]]
        self.assertEqual(get("?area=money"), ["bank_account.created"])
        self.assertEqual(sorted(get("?area=setup")), ["branch.updated", "door_device.created"])
        self.assertTrue({"branch.updated", "door_device.created"} <= set(get("?area=system")))
        self.assertNotIn("bank_account.created", get("?area=system"))
        self.assertEqual(get("?actor=-"), ["branch.updated"])
        self.assertEqual(get("?from=2000-01-01&to=2000-01-02"), [])
        self.assertEqual(c.get("/api/audit/?from=nonsense").status_code, 400)
        s = c.get(f"/api/audit/summary/?actor={self.br.manager.username}").json()
        self.assertEqual(s["counts"], {"money": 1, "people": 0, "activity": 0, "setup": 1, "system": 1, "all": 2})
        self.assertIn(self.br.receptionist.username, s["actors"])
        self.assertEqual(s["actions"], ["bank_account.created", "door_device.created"])
        self.assertEqual(client_for(self.br.receptionist).get("/api/audit/summary/").status_code, 403)

    def test_audit_is_branch_scoped_and_hidden_from_receptionists(self):
        client_for(self.br.manager).post("/api/bank-accounts/", {
            "bank": "cbe", "account_name": "A", "account_number": "1"}, format="json")
        other = Branch("Beta", "1000000002")
        self.assertEqual(client_for(other.manager).get("/api/audit/").json()["count"], 0)
        self.assertEqual(client_for(self.br.receptionist).get("/api/audit/").status_code, 403)

    def test_the_branch_trail_leaves_out_what_apex_did(self):
        apex = make_user("apex2", R.APEX_ADMIN)
        record(apex, "tenant.status_changed", tenant=self.br.tenant, entity="tenant", entity_id=self.br.tenant.id)
        record(self.br.manager, "bank_account.created", entity="bank_account", entity_id=1)
        record(None, "link.reconciled", tenant=self.br.tenant)
        c = client_for(self.br.manager)
        self.assertEqual(sorted(r["action"] for r in c.get("/api/audit/").json()["results"]),
                         ["bank_account.created", "link.reconciled"])
        s = c.get("/api/audit/summary/").json()
        self.assertEqual(s["counts"]["all"], 2)
        self.assertNotIn(apex.username, s["actors"])
        seen = client_for(apex).get(f"/api/audit/?tenant={self.br.tenant.id}").json()
        self.assertEqual(seen["count"], 3)

    def test_apex_sees_tenant_creation_across_branches(self):
        apex = make_user("apex1", R.APEX_ADMIN)
        client_for(apex).post("/api/apex/tenants/", {
            "name": "Gold", "tin": "2000000001", "owner": {"username": "goldowner", "password": "Passw0rd!x"}},
            format="json")
        rows = client_for(apex).get("/api/audit/?action=tenant.created").json()["results"]
        self.assertEqual(len(rows), 1)


class WalkInPlans(TestCase):
    def setUp(self):
        self.c = client_for(Branch().manager)

    def test_a_membership_cannot_be_daily_but_a_walk_in_plan_can_be_made(self):
        no = self.c.post("/api/plans/", {"name": "Day", "cycle": "daily", "price": "50"}, format="json")
        self.assertEqual(no.status_code, 400, no.content)
        ok = self.c.post("/api/plans/", {"name": "Half day", "walkin_hours": 8, "price": "250"}, format="json")
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(self.c.post("/api/plans/", {"name": "Odd", "walkin_hours": 5, "price": "1"}, format="json").status_code, 400)
        self.assertEqual(self.c.get("/api/plans/").json()["count"], 1)  # the branch's own membership plan only
        self.assertEqual(self.c.get("/api/plans/?kind=walkin").json()["count"], 1)


class BankAccountDelete(TestCase):
    def test_the_manager_deletes_an_account_and_the_reception_cannot(self):
        br = Branch()
        mgr = client_for(br.manager)
        made = mgr.post("/api/bank-accounts/", {"bank": "cbe", "account_name": "Alpha", "account_number": "1000111"}, format="json").json()
        url = f"/api/bank-accounts/{made['id']}/"
        self.assertEqual(client_for(br.receptionist).delete(url).status_code, 403)
        self.assertEqual(mgr.delete(url).status_code, 204)
        self.assertEqual(mgr.get("/api/bank-accounts/").json()["count"], 0)
        # the number is free to be added again
        again = mgr.post("/api/bank-accounts/", {"bank": "cbe", "account_name": "Alpha", "account_number": "1000111"}, format="json")
        self.assertEqual(again.status_code, 201, again.content)
