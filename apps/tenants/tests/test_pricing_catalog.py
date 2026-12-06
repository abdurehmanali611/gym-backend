from decimal import Decimal

from django.test import TestCase

from apps.accounts.models import User
from apps.core import roles as R
from apps.core.tests.helpers import client_for, make_user
from apps.tenants.models import PricingRule, Tenant


class PricingCatalogAndCreate(TestCase):
    def setUp(self):
        self.apex = make_user("apex_pc", R.APEX_ADMIN)
        self.api = client_for(self.apex)
        self.api.post("/api/apex/pricing-rules/", {"modules": ["classes"], "max_members": 200, "setup_fee": "3000",
                                                    "yearly_fee": "8000"}, format="json")
        self.api.post("/api/apex/pricing-rules/", {"modules": ["classes"], "max_members": 500, "setup_fee": "5000",
                                                    "yearly_fee": "12000"}, format="json")

    def test_quote_picks_smallest_cap_that_covers_the_limit(self):
        r = self.api.get("/api/apex/pricing-rules/quote/?modules=classes&member_limit=150")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Decimal(r.json()["yearly_fee"]), Decimal("8000"))
        r = self.api.get("/api/apex/pricing-rules/quote/?modules=classes&member_limit=300")
        self.assertEqual(Decimal(r.json()["yearly_fee"]), Decimal("12000"))
        self.assertEqual(self.api.get("/api/apex/pricing-rules/quote/?modules=hr&member_limit=10").status_code, 404)

    def test_duplicate_active_rule_is_rejected_and_agents_are_blocked(self):
        r = self.api.post("/api/apex/pricing-rules/", {"modules": ["classes"], "max_members": 200, "setup_fee": "1",
                                                       "yearly_fee": "1"}, format="json")
        self.assertEqual(r.status_code, 400)
        agent = client_for(make_user("agent_pc", R.SALES_AGENT))
        self.assertEqual(agent.get("/api/apex/pricing-rules/").status_code, 403)

    def test_create_uses_catalog_fees_makes_manager_and_needs_no_owner(self):
        body = {"name": "Catalog Gym", "tin": "1234500001", "modules": ["classes"], "member_limit": 150,
                "manager": {"username": "mgr_pc", "password": "Str0ng-pass-1", "first_name": "Mia"}}
        r = self.api.post("/api/apex/tenants/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        t = Tenant.objects.get(tin="1234500001")
        self.assertEqual((t.setup_fee, t.yearly_fee), (Decimal("3000"), Decimal("8000")))
        self.assertIsNotNone(t.owner_group_id)
        mgr = User.objects.get(username="mgr_pc")
        self.assertEqual((mgr.role, mgr.tenant_id, mgr.must_change_password), (R.MANAGER, t.id, False))

    def test_create_without_a_matching_rule_is_a_clear_error(self):
        body = {"name": "No Rule", "tin": "1234500002", "modules": ["hr"], "member_limit": 50}
        r = self.api.post("/api/apex/tenants/", body, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Tenant.objects.filter(tin="1234500002").exists())

    def test_owner_can_be_added_later(self):
        body = {"name": "Later Owner", "tin": "1234500003", "modules": ["classes"], "member_limit": 100}
        t_id = self.api.post("/api/apex/tenants/", body, format="json").json()["id"]
        r = self.api.post(f"/api/apex/tenants/{t_id}/owner/",
                          {"username": "own_later", "password": "Str0ng-pass-2", "first_name": "Sam"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        owner = User.objects.get(username="own_later")
        self.assertEqual((owner.role, owner.owner_group_id), (R.OWNER, Tenant.objects.get(pk=t_id).owner_group_id))
        self.assertEqual(PricingRule.objects.count(), 2)


class BranchCrud(TestCase):
    def setUp(self):
        self.apex = make_user("apex_bc", R.APEX_ADMIN)
        self.api = client_for(self.apex)
        self.api.post("/api/apex/pricing-rules/", {"modules": ["classes"], "max_members": 500, "setup_fee": "5000", "yearly_fee": "12000"}, format="json")
        r = self.api.post("/api/apex/tenants/", {"name": "Bole branch", "tin": "1234500010", "new_owner_group_name": "Apex Gym",
                                                 "modules": ["classes"], "member_limit": 100}, format="json")
        self.first = r.json()

    def _add(self, name, tin, main=False):
        return self.api.post("/api/apex/tenants/", {"name": name, "tin": tin, "owner_group": self.first["owner_group"], "modules": ["classes"],
                                                    "member_limit": 100, "is_main": main}, format="json")

    def test_first_branch_is_main_and_a_new_main_revokes_the_old_one(self):
        self.assertTrue(self.first["is_main"])
        r = self._add("Piassa branch", "1234500011")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertFalse(r.json()["is_main"])
        r = self._add("CMC branch", "1234500012", main=True)
        self.assertTrue(r.json()["is_main"])
        self.assertFalse(Tenant.objects.get(tin="1234500010").is_main)
        self.assertEqual(Tenant.objects.filter(owner_group_id=self.first["owner_group"], is_main=True).count(), 1)

    def test_edit_name_tin_and_switch_main(self):
        b = self._add("Piassa branch", "1234500011").json()
        r = self.api.patch(f"/api/apex/tenants/{b['id']}/", {"name": "Piassa 2", "is_main": True}, format="json")
        self.assertEqual((r.status_code, r.json()["is_main"], r.json()["name"]), (200, True, "Piassa 2"), r.content)
        self.assertFalse(Tenant.objects.get(tin="1234500010").is_main)
        # the current main cannot simply be un-mained
        r = self.api.patch(f"/api/apex/tenants/{b['id']}/", {"is_main": False}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_delete_rules(self):
        b = self._add("Piassa branch", "1234500011").json()
        self.assertEqual(self.api.delete(f"/api/apex/tenants/{b['id']}/").status_code, 204)
        self.assertFalse(Tenant.objects.filter(pk=b["id"]).exists())
        c = self._add("CMC branch", "1234500012").json()
        # main branch with siblings cannot be deleted
        self.assertEqual(self.api.delete(f"/api/apex/tenants/{self.first['id']}/").status_code, 400)
        self.assertTrue(Tenant.objects.filter(pk=c["id"]).exists())
