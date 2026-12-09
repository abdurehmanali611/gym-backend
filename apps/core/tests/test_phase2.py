"""Phase 2: role templates for the new modules, and the small backend gaps."""
import json
import os
import subprocess
import sys
import time
from decimal import Decimal

from django.conf import settings
from django.test import TestCase, override_settings

from apps.core import roles as R
from apps.core.permissions import permitted_actions
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.link.auth import sign
from apps.link.models import LinkEvent
from apps.tenants.models import Tenant

SECRET = "test-link-secret"


class RoleTemplates(TestCase):
    """Who can do what, per module. The login `permissions` map is built from these."""

    def setUp(self):
        self.br = Branch()
        self.trainer = make_user("tr1", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.owner = make_user("own1", R.OWNER, group=self.br.tenant.owner_group)

    def acts(self, user, module):
        return permitted_actions(user, module)

    def test_matrix(self):
        full = {"view", "create", "edit", "delete"}
        m, r, t, o = (self.br.manager, self.br.receptionist, self.trainer, self.owner)
        self.assertEqual(self.acts(m, "classes"), full)
        self.assertEqual(self.acts(r, "classes"), {"view", "edit"})
        self.assertEqual(self.acts(t, "classes"), {"view", "edit"})
        self.assertEqual(self.acts(m, "announcements"), full)
        self.assertEqual(self.acts(r, "announcements"), {"view"})
        self.assertEqual(self.acts(t, "announcements"), {"view"})
        self.assertEqual(self.acts(t, "workouts"), full)
        self.assertEqual(self.acts(m, "workouts"), {"view"})
        self.assertEqual(self.acts(r, "workouts"), {"view"})
        self.assertEqual(self.acts(m, "cashbook"), full | {"approve"})
        self.assertEqual(self.acts(r, "cashbook"), {"view", "create"})
        self.assertEqual(self.acts(t, "cashbook"), set())
        self.assertEqual(self.acts(o, "cashbook"), {"view"})
        for user in (m, r, t, o):
            self.assertEqual(self.acts(user, "notifications"), {"view", "edit"})
        self.assertEqual(self.acts(o, "group"), {"view", "edit"})
        self.assertEqual(self.acts(m, "group"), set())
        self.assertEqual(self.acts(o, "support"), {"view", "create"})
        self.assertEqual(self.acts(r, "support"), set())
        self.assertEqual(self.acts(make_user("ag", R.SALES_AGENT), "leads"), {"view", "create", "edit"})
        self.assertEqual(self.acts(make_user("ag2", R.SALES_AGENT), "platform"), set())

    def test_login_permissions_map_includes_new_modules(self):
        r = self.client.post("/api/auth/login/", {"username": self.br.manager.username, "password": "Passw0rd!x"},
                             content_type="application/json")
        perms = r.json()["user"]["permissions"]
        for module in ("classes", "workouts", "announcements", "cashbook", "notifications"):
            self.assertIn(module, perms)
        self.assertNotIn("platform", perms)
        r = self.client.post("/api/auth/login/", {"username": "tr1", "password": "Passw0rd!x"},
                             content_type="application/json")
        self.assertEqual(r.json()["user"]["permissions"]["workouts"], ["create", "delete", "edit", "view"])

    def test_payment_approval_is_still_receptionist_only(self):
        self.assertFalse("approve" in self.acts(self.br.manager, "payments"))
        self.assertIn("approve", self.acts(self.br.receptionist, "payments"))

    def test_apex_has_every_module(self):
        apex = make_user("apex1", R.APEX_ADMIN)
        for module in R.MODULES:
            self.assertEqual(self.acts(apex, module), set(R.ACTIONS), module)

    def test_custom_role_based_on_receptionist_gets_only_granted_new_permissions(self):
        c = client_for(self.br.manager)
        r = c.post("/api/roles/", {"name": "Desk", "base_role": "receptionist",
                                   "permissions": ["announcements:view", "classes:view"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        from apps.accounts.models import Role
        staff = make_user("desk1", R.RECEPTIONIST, self.br.tenant)
        staff.custom_role = Role.objects.get(name="Desk")
        staff.save()
        d = client_for(staff)
        self.assertEqual(d.get("/api/announcements/").status_code, 200)
        self.assertEqual(d.post("/api/announcements/", {"title": "t", "body": "b"}, format="json").status_code, 403)

    def test_unknown_module_is_rejected_when_building_a_role(self):
        r = client_for(self.br.manager).post("/api/roles/", {"name": "X", "base_role": "receptionist",
                                                             "permissions": ["cashbook:view", "bogus:view"]}, format="json")
        self.assertEqual(r.status_code, 400)


class MemberProfile(TestCase):
    def test_me_member_includes_branch_address_phone_city(self):
        br = Branch()
        br.tenant.address, br.tenant.phone, br.tenant.city = "Bole Road 12", "0116000000", "Addis Ababa"
        br.tenant.save()
        _m, user = make_member(br)
        b = client_for(user).get("/api/me/member/").json()["branch"]
        self.assertEqual((b["address"], b["phone"], b["city"]), ("Bole Road 12", "0116000000", "Addis Ababa"))
        self.assertEqual(b["tin"], br.tenant.tin)


class BranchInfo(TestCase):
    def setUp(self):
        self.br = Branch()

    def test_manager_reads_and_updates_but_limits_and_modules_are_read_only(self):
        c = client_for(self.br.manager)
        got = c.get("/api/branch/").json()
        self.assertEqual(got["tin"], self.br.tenant.tin)
        r = c.patch("/api/branch/", {"name": "Alpha Gym Bole", "city": "Addis", "address": "Bole", "phone": "0911",
                                     "logo_url": "https://cdn.example.com/l.png", "modules": ["classes"],
                                     "member_limit": 99999, "tin": "9999999999", "status": "locked"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.br.tenant.refresh_from_db()
        self.assertEqual((self.br.tenant.name, self.br.tenant.city), ("Alpha Gym Bole", "Addis"))
        self.assertEqual(self.br.tenant.member_limit, 500)
        self.assertEqual(self.br.tenant.modules, [])
        self.assertEqual(self.br.tenant.tin, "1000000001")
        self.assertEqual(self.br.tenant.status, "active")

    def test_other_roles_cannot_edit(self):
        self.assertEqual(client_for(self.br.receptionist).patch("/api/branch/", {"name": "x"}, format="json").status_code, 403)
        self.assertEqual(client_for(make_user("tr7", R.EMPLOYEE_TRAINER, self.br.tenant)).get("/api/branch/").status_code, 403)

    def test_manager_only_reaches_own_branch(self):
        other = Branch("Other", "1000000002")
        c = client_for(self.br.manager)
        c.patch("/api/branch/?tenant=%d" % other.tenant.id, {"name": "Hacked"}, format="json")
        other.tenant.refresh_from_db()
        self.assertEqual(other.tenant.name, "Other")


class OwnerGroupAndManagers(TestCase):
    def setUp(self):
        self.a = Branch("Alpha", "1000000001")
        self.b = Branch("Beta", "1000000002", group=self.a.tenant.owner_group)
        self.stranger = Branch("Stranger", "1000000003")
        self.owner = make_user("own1", R.OWNER, group=self.a.tenant.owner_group)

    def test_owner_reads_and_edits_company_profile(self):
        c = client_for(self.owner)
        self.assertEqual(c.get("/api/my/group/").json()["branch_count"], 2)
        r = c.patch("/api/my/group/", {"name": "Tesfaye Holdings", "contact_name": "Tesfaye", "contact_phone": "0911",
                                       "contact_email": "t@example.com"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["name"], "Tesfaye Holdings")
        self.assertEqual(c.patch("/api/my/group/", {"contact_email": "nope"}, format="json").status_code, 400)

    def test_group_endpoint_is_owner_only(self):
        self.assertEqual(client_for(self.a.manager).get("/api/my/group/").status_code, 403)
        self.assertEqual(client_for(make_user("apex1", R.APEX_ADMIN)).get("/api/my/group/").status_code, 404)

    def test_managers_of_the_group_only(self):
        r = client_for(self.owner).get("/api/my/managers/").json()
        self.assertEqual([m["branch"]["name"] for m in r["results"]], ["Alpha", "Beta"])
        self.assertNotIn(self.stranger.manager.username, [m["username"] for m in r["results"]])
        self.assertEqual(client_for(self.a.manager).get("/api/my/managers/").status_code, 200)  # staff view, but empty
        self.assertEqual(client_for(self.a.manager).get("/api/my/managers/").json()["count"], 0)


class ReservedTin(TestCase):
    def setUp(self):
        self.apex = make_user("apex1", R.APEX_ADMIN)

    def test_000_prefix_is_rejected_everywhere(self):
        body = {"name": "G", "tin": "0001234567", "owner": {"username": "o1", "password": "Passw0rd!x"}}
        r = client_for(self.apex).post("/api/apex/tenants/", body, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("tin", r.json()["errors"])
        br = Branch()
        owner = make_user("own1", R.OWNER, group=br.tenant.owner_group)
        rid = client_for(owner).post("/api/branch-requests/", {"name": "B", "tin": "0009999999"}, format="json")
        self.assertEqual(rid.status_code, 400)
        rid = client_for(owner).post("/api/branch-requests/", {"name": "B"}, format="json").json()["id"]
        r = client_for(self.apex).post(f"/api/branch-requests/{rid}/approve/", {"tin": "0001111111"}, format="json")
        self.assertEqual(r.status_code, 400)
        ok = client_for(self.apex).post(f"/api/branch-requests/{rid}/approve/", {"tin": "1001111111"}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_other_leading_zeros_are_fine(self):
        body = {"name": "G", "tin": "0101234567", "setup_fee": 0, "yearly_fee": 0,
                "owner": {"username": "o1", "password": "Passw0rd!x"}}
        self.assertEqual(client_for(self.apex).post("/api/apex/tenants/", body, format="json").status_code, 201)


@override_settings(LINK_SHARED_SECRET=SECRET)
class LinkGaps(TestCase):
    def setUp(self):
        self.br = Branch()

    def call(self, method, path, data=None):
        body = json.dumps(data).encode() if data is not None else b""
        ts = str(int(time.time()))
        h = {"HTTP_X_LINK_TIMESTAMP": ts, "HTTP_X_LINK_SIGNATURE": sign(SECRET, ts, method, path, body)}
        fn = getattr(self.client, method.lower())
        return fn(path, data=body, content_type="application/json", **h) if data is not None else fn(path, **h)

    def test_pending_tenant_gives_tenant_pending_not_a_404(self):
        self.br.tenant.status = "pending"
        self.br.tenant.save()
        tin = self.br.tenant.tin
        r = self.call("POST", "/api/link/freelancers/claim/", {"tin": tin, "trainer_ref": "T1", "full_name": "K",
                                                               "phone": "0911"})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "tenant_pending"))
        r = self.call("GET", f"/api/link/freelancers/T1/payments/?tin={tin}")
        self.assertEqual(r.json()["code"], "tenant_pending")
        r = self.call("GET", f"/api/link/tenants/{tin}/bank-accounts/")
        self.assertEqual(r.json()["code"], "tenant_pending")
        # by-tin still tells the truth about the status
        self.assertEqual(self.call("GET", f"/api/link/tenants/by-tin/{tin}/").json()["status"], "pending")

    def test_unknown_tin_is_still_a_404(self):
        r = self.call("POST", "/api/link/freelancers/claim/", {"tin": "9999999999", "trainer_ref": "T1",
                                                               "full_name": "K", "phone": "0911"})
        self.assertEqual(r.status_code, 404)

    def test_payment_decisions_emit_exactly_payment_approved_and_payment_rejected(self):
        tin = self.br.tenant.tin
        self.call("POST", "/api/link/freelancers/claim/", {"tin": tin, "trainer_ref": "T1", "full_name": "K",
                                                           "phone": "0922000001"})
        from apps.freelancers.models import FreelanceTrainer
        t = FreelanceTrainer.objects.get(trainer_ref="T1")
        rec = client_for(self.br.receptionist)
        rec.post(f"/api/freelancers/{t.id}/accept/", {"billing_cycle": "monthly", "amount": "2000",
                                                      "biometric_consent": True}, format="json")
        from apps.payments import services as pay
        from datetime import timedelta
        from django.utils import timezone
        t.refresh_from_db()
        _ev, req = pay.sync_request(t, timezone.localdate() + timedelta(days=28))
        self.assertIsNotNone(req)
        rec.post(f"/api/payment-requests/{req.id}/approve/", {"method": "cash"}, format="json")
        from apps.payments.models import PaymentRequest
        req2 = PaymentRequest.objects.create(
            tenant=self.br.tenant, freelancer=t, instruction=t.instruction, period_start=req.period_end,
            period_end=req.period_end, due_date=req.period_end, amount_due=Decimal("2000"))
        rec.post(f"/api/payment-requests/{req2.id}/reject/", {"note": "no"}, format="json")
        kinds = set(LinkEvent.objects.filter(trainer_ref="T1").values_list("kind", flat=True))
        self.assertTrue({"payment_approved", "payment_rejected"} <= kinds, kinds)
        self.assertFalse({k for k in kinds if k.startswith("payment_")} - {"payment_approved", "payment_rejected"})


class Cors(TestCase):
    EXPECTED = {f"http://{h}:{p}" for p in (3000, 3001, 3002, 8081, 8082, 19006) for h in ("localhost", "127.0.0.1")}

    def run_settings(self, **env):
        e = {**os.environ, **env, "PYTHONUTF8": "1", "DJANGO_SETTINGS_MODULE": "config.settings"}
        e.pop("CORS_ALLOWED_ORIGINS", None) if "CORS_ALLOWED_ORIGINS" not in env else None
        code = "import json,sys; sys.argv=['x','test']; from django.conf import settings; " \
               "print(json.dumps(settings.CORS_ALLOWED_ORIGINS))"
        out = subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR, env=e, capture_output=True, text=True)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_default_allows_all_local_front_end_ports(self):
        # the .env of a developer may set its own list, so the default is checked with no env value and no .env
        from config import settings as s
        self.assertTrue(self.EXPECTED <= set(s._DEFAULT_CORS))
        self.assertEqual(set(s._DEFAULT_CORS), self.EXPECTED)

    def test_env_list_overrides_default(self):
        origins = self.run_settings(CORS_ALLOWED_ORIGINS="https://a.example.com, https://b.example.com")
        self.assertEqual(origins, ["https://a.example.com", "https://b.example.com"])

    def test_preflight_from_expo_web_is_answered(self):
        r = self.client.options("/api/auth/login/", HTTP_ORIGIN="http://localhost:8081",
                                HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST")
        if "http://localhost:8081" in settings.CORS_ALLOWED_ORIGINS:
            self.assertEqual(r["Access-Control-Allow-Origin"], "http://localhost:8081")
