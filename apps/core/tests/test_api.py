from datetime import date

from django.test import TestCase

from apps.accounts.models import User
from apps.core import roles as R
from apps.members.models import Member
from apps.payments import services
from apps.payments.models import PaymentRequest
from apps.tenants.models import Tenant

from .helpers import Branch, client_for, make_user, member_payload


class TenantIsolation(TestCase):
    def setUp(self):
        self.a = Branch("Alpha", "1000000001")
        self.b = Branch("Beta", "1000000002")

    def _register(self, branch, phone):
        c = client_for(branch.receptionist)
        r = c.post("/api/members/", member_payload(phone=phone, plan=branch.plan.id), format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_staff_only_see_their_own_branch(self):
        self._register(self.a, "0911000001")
        self._register(self.b, "0911000002")
        ra = client_for(self.manager_of(self.a)).get("/api/members/").json()
        self.assertEqual([m["phone"] for m in ra["results"]], ["0911000001"])

    def manager_of(self, branch):
        return branch.manager

    def test_tenant_param_is_ignored_for_branch_staff(self):
        self._register(self.b, "0911000002")
        r = client_for(self.a.manager).get(f"/api/members/?tenant={self.b.tenant.id}").json()
        self.assertEqual(r["count"], 0)

    def test_cannot_read_other_branch_member_by_id(self):
        m = self._register(self.b, "0911000002")
        r = client_for(self.a.manager).get(f"/api/members/{m['id']}/")
        self.assertEqual(r.status_code, 404)

    def test_member_phone_can_repeat_across_branches(self):
        self._register(self.a, "0911000009")
        self._register(self.b, "0911000009")

    def test_machine_ids_are_sequential_per_branch(self):
        ids_a = [self._register(self.a, f"09110001{i:02d}")["machine_id"] for i in range(3)]
        ids_b = [self._register(self.b, f"09110002{i:02d}")["machine_id"] for i in range(2)]
        self.assertEqual(ids_a, [1, 2, 3])
        self.assertEqual(ids_b, [1, 2])

    def test_owner_needs_to_choose_a_branch_in_their_group(self):
        group = self.a.tenant.owner_group
        owner = make_user("own1", R.OWNER, group=group)
        c = client_for(owner)
        self.assertEqual(c.get("/api/members/").status_code, 400)
        self.assertEqual(c.get(f"/api/members/?tenant={self.a.tenant.id}").status_code, 200)
        # Another group's branch is off limits.
        self.assertEqual(c.get(f"/api/members/?tenant={self.b.tenant.id}").status_code, 403)


class Permissions(TestCase):
    def setUp(self):
        self.br = Branch()
        c = client_for(self.br.receptionist)
        r = c.post("/api/members/", member_payload(plan=self.br.plan.id), format="json")
        self.member = Member.objects.get(pk=r.json()["id"])
        self.ev, self.req = services.sync_request(self.member, today=date(2026, 3, 6))

    def test_request_is_opened_before_the_deadline_with_the_plan_price(self):
        # Monthly prepaid: asked 5 days before 31 March end of cycle 0... here the cycle 0 deadline is 1 March,
        # cycle 1 deadline is 31 March; on 28 March the request is open.
        ev, req = services.sync_request(self.member, today=date(2026, 3, 28))
        self.assertTrue(ev.required)
        self.assertIsNotNone(req)
        self.assertEqual(str(req.amount_due), "1500.00")

    def _open_request(self):
        _, req = services.sync_request(self.member, today=date(2026, 3, 28))
        return req

    def test_manager_cannot_approve(self):
        req = self._open_request()
        r = client_for(self.br.manager).post(f"/api/payment-requests/{req.id}/approve/",
                                             {"method": "cash"}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_manager_cannot_approve(self):
        req = self._open_request()
        r = client_for(self.br.manager).post(f"/api/payment-requests/{req.id}/approve/",
                                                {"method": "cash"}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_receptionist_approves_cash_without_reference(self):
        req = self._open_request()
        r = client_for(self.br.receptionist).post(f"/api/payment-requests/{req.id}/approve/",
                                                  {"method": "cash"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        req.refresh_from_db()
        self.assertEqual(req.status, "approved")
        self.assertEqual(req.decided_by, self.br.receptionist)
        ev = services.evaluate_member(self.member, today=date(2026, 3, 28))
        self.assertEqual(ev.phase, "covered")

    def test_telebirr_needs_a_reference(self):
        req = self._open_request()
        r = client_for(self.br.receptionist).post(f"/api/payment-requests/{req.id}/approve/",
                                                  {"method": "telebirr"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_custom_role_cannot_gain_approval_unless_built_on_receptionist(self):
        c = client_for(self.br.manager)
        r = c.post("/api/roles/", {"name": "Cashier", "base_role": "employee_trainer",
                                   "permissions": ["payments:view", "payments:approve"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertNotIn("payments:approve", r.json()["granted"])

    def test_manager_creates_staff_but_not_other_managers(self):
        c = client_for(self.br.manager)
        ok = c.post("/api/staff/", {"username": "newrec", "password": "Passw0rd!x", "role": "receptionist",
                                      "biometric_consent": True},
                    format="json")
        self.assertEqual(ok.status_code, 201, ok.content)
        bad = c.post("/api/staff/", {"username": "newmgr", "password": "Passw0rd!x", "role": "manager"},
                     format="json")
        self.assertEqual(bad.status_code, 400)


class References(TestCase):
    def setUp(self):
        self.a = Branch("Alpha", "1000000001")
        self.b = Branch("Beta", "1000000002")

    def _due_request(self, branch, phone):
        c = client_for(branch.receptionist)
        r = c.post("/api/members/", member_payload(phone=phone, plan=branch.plan.id), format="json")
        member = Member.objects.get(pk=r.json()["id"])
        _, req = services.sync_request(member, today=date(2026, 3, 28))
        return req

    def test_a_reference_is_unique_across_branches(self):
        r1 = self._due_request(self.a, "0911000001")
        r2 = self._due_request(self.b, "0911000002")
        body = {"method": "telebirr", "reference": "ftt123abc"}
        ok = client_for(self.a.receptionist).post(f"/api/payment-requests/{r1.id}/approve/", body, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        dup = client_for(self.b.receptionist).post(f"/api/payment-requests/{r2.id}/approve/",
                                                   {"method": "telebirr", "reference": " FTT123ABC "}, format="json")
        self.assertEqual(dup.status_code, 400)

    def test_rejecting_frees_the_reference(self):
        r1 = self._due_request(self.a, "0911000001")
        r2 = self._due_request(self.a, "0911000003")
        c = client_for(self.a.receptionist)
        c.post(f"/api/payment-requests/{r1.id}/submit/", {"method": "cbe", "reference": "ABC999"}, format="json")
        c.post(f"/api/payment-requests/{r1.id}/reject/", {"note": "wrong amount"}, format="json")
        ok = c.post(f"/api/payment-requests/{r2.id}/approve/", {"method": "cbe", "reference": "abc999"}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)


class MemberRegistration(TestCase):
    def setUp(self):
        self.br = Branch()
        self.c = client_for(self.br.receptionist)

    def test_consent_is_required(self):
        r = self.c.post("/api/members/", member_payload(biometric_consent=False), format="json")
        self.assertEqual(r.status_code, 400)

    def test_first_payment_is_recorded_and_covers_first_cycle(self):
        body = member_payload(plan=self.br.plan.id, first_payment={"method": "cash"})
        r = self.c.post("/api/members/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        req = PaymentRequest.objects.get(member_id=r.json()["id"])
        self.assertEqual(req.status, "approved")
        self.assertEqual(req.decided_by, self.br.receptionist)

    def test_member_limit_is_enforced(self):
        self.br.tenant.member_limit = 1
        self.br.tenant.save()
        self.assertEqual(self.c.post("/api/members/", member_payload(), format="json").status_code, 201)
        r = self.c.post("/api/members/", member_payload(phone="0911000999"), format="json")
        self.assertEqual(r.status_code, 400)

    def test_reset_member_password(self):
        mid = self.c.post("/api/members/", member_payload(plan=self.br.plan.id), format="json").json()["id"]
        url = f"/api/members/{mid}/reset-password/"
        self.assertEqual(self.c.post(url).status_code, 400)  # no login yet
        old = self.c.post(f"/api/members/{mid}/issue-credentials/", {}, format="json").json()
        new = self.c.post(url).json()
        self.assertNotEqual(new["temporary_password"], old["temporary_password"])
        bad = self.client.post("/api/auth/login/", {"username": old["username"],
                                                    "password": old["temporary_password"]}, format="json")
        self.assertEqual(bad.status_code, 401)
        ok = self.client.post("/api/auth/login/", {"username": new["username"],
                                                   "password": new["temporary_password"]}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertTrue(User.objects.get(username=new["username"]).must_change_password)

    def test_issue_credentials_and_member_login_flow(self):
        r = self.c.post("/api/members/", member_payload(plan=self.br.plan.id), format="json")
        mid = r.json()["id"]
        cred = self.c.post(f"/api/members/{mid}/issue-credentials/", {}, format="json").json()
        login = self.client.post("/api/auth/login/", {"username": cred["username"],
                                                      "password": cred["temporary_password"]}, format="json")
        self.assertEqual(login.status_code, 200, login.content)
        self.assertEqual(login.json()["user"]["role"], "member")
        token = login.json()["access"]
        me = self.client.get("/api/me/member/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(me.status_code, 200, me.content)
        self.assertEqual(me.json()["machine_id"], 1)

    def test_member_cannot_use_staff_endpoints(self):
        r = self.c.post("/api/members/", member_payload(plan=self.br.plan.id), format="json")
        cred = self.c.post(f"/api/members/{r.json()['id']}/issue-credentials/", {}, format="json").json()
        user = User.objects.get(username=cred["username"])
        self.assertEqual(client_for(user).get("/api/members/").status_code, 403)


class LockedTenant(TestCase):
    def test_locked_branch_staff_are_blocked_with_a_clear_code(self):
        br = Branch()
        br.tenant.status = Tenant.Status.LOCKED
        br.tenant.save()
        r = client_for(br.manager).get("/api/members/")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "tenant_locked")


class ApexAndOwners(TestCase):
    def setUp(self):
        self.apex = make_user("apex1", R.APEX_ADMIN)

    def test_create_tenant_sheet_creates_owner_and_group(self):
        body = {"name": "Gold Gym", "tin": "2000000001", "city": "Addis Ababa", "modules": ["classes"],
                "setup_fee": "5000", "yearly_fee": "12000",
                "owner": {"username": "goldowner", "password": "Passw0rd!x", "first_name": "Sara"}}
        r = client_for(self.apex).post("/api/apex/tenants/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        tenant = Tenant.objects.get(tin="2000000001")
        self.assertEqual(tenant.status, "active")
        self.assertIn("memberships", tenant.modules)  # always required
        owner = User.objects.get(username="goldowner")
        self.assertEqual(owner.owner_group_id, tenant.owner_group_id)

    def test_tin_must_be_ten_digits_and_unique(self):
        body = {"name": "X", "tin": "123", "owner": {"username": "x1", "password": "Passw0rd!x"}}
        self.assertEqual(client_for(self.apex).post("/api/apex/tenants/", body, format="json").status_code, 400)
        Branch("Alpha", "1000000001")
        body = {"name": "Y", "tin": "1000000001", "owner": {"username": "x2", "password": "Passw0rd!x"}}
        self.assertEqual(client_for(self.apex).post("/api/apex/tenants/", body, format="json").status_code, 400)

    def test_branch_staff_cannot_use_apex_endpoints(self):
        br = Branch()
        self.assertEqual(client_for(br.manager).get("/api/apex/tenants/").status_code, 403)

    def test_lock_and_unlock(self):
        br = Branch()
        c = client_for(self.apex)
        self.assertEqual(c.post(f"/api/apex/tenants/{br.tenant.id}/lock/").status_code, 200)
        br.tenant.refresh_from_db()
        self.assertEqual(br.tenant.status, "locked")
        c.post(f"/api/apex/tenants/{br.tenant.id}/unlock/")
        br.tenant.refresh_from_db()
        self.assertEqual(br.tenant.status, "active")

    def test_branch_request_flow_makes_a_standalone_tenant_in_the_group(self):
        br = Branch()
        group = br.tenant.owner_group
        owner = make_user("own1", R.OWNER, group=group)
        r = client_for(owner).post("/api/branch-requests/", {"name": "Alpha Bole", "city": "Addis"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        rid = r.json()["id"]
        # Owners cannot approve their own request.
        self.assertEqual(client_for(owner).post(f"/api/branch-requests/{rid}/approve/",
                                                {"tin": "3000000001"}, format="json").status_code, 403)
        ok = client_for(self.apex).post(f"/api/branch-requests/{rid}/approve/",
                                        {"tin": "3000000001", "yearly_fee": "9000", "setup_fee": "3000"},
                                        format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        new = Tenant.objects.get(tin="3000000001")
        self.assertEqual(new.owner_group_id, group.id)
        mine = client_for(owner).get("/api/my/branches/").json()["results"]
        self.assertEqual(len(mine), 2)

    def test_login_returns_role_tenant_and_permissions(self):
        br = Branch()
        r = self.client.post("/api/auth/login/", {"username": br.receptionist.username,
                                                  "password": "Passw0rd!x"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        u = r.json()["user"]
        self.assertEqual(u["role"], "receptionist")
        self.assertEqual(u["tenant"]["tin"], "1000000001")
        self.assertIn("approve", u["permissions"]["payments"])
        # A manager's permissions never include approval.
        m = self.client.post("/api/auth/login/", {"username": br.manager.username,
                                                  "password": "Passw0rd!x"}, format="json").json()["user"]
        self.assertNotIn("approve", m["permissions"]["payments"])
