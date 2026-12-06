from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Role, RolePermission
from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.reports.detail import SECTIONS


class DetailReports(TestCase):
    def setUp(self):
        self.branch = Branch()
        self.branch.tenant.modules = ["memberships", "payments", "classes"]
        self.branch.tenant.save()
        self.member, _ = make_member(self.branch, name="Hana Mulu")
        make_member(self.branch, phone="0911000002", paid=False, login=False)

    def get(self, user, section, **params):
        return client_for(user).get(f"/api/reports/detail/{section}/", params)

    def test_manager_opens_every_section(self):
        today = timezone.localdate().isoformat()
        year = f"{today[:4]}-01-01"
        listed = client_for(self.branch.manager).get("/api/reports/detail/").json()["sections"]
        self.assertEqual(listed, list(SECTIONS))
        for section in SECTIONS:
            for start in (today, year):
                r = self.get(self.branch.manager, section, **{"from": start, "to": today})
                self.assertEqual(r.status_code, 200, (section, r.content))
                body = r.json()
                self.assertTrue(body["kpis"] and body["tables"], section)
                for t in body["tables"]:
                    keys = {c["key"] for c in t["columns"]}
                    for row in t["rows"]:
                        self.assertTrue(keys <= set(row), (section, t["title"], keys - set(row)))

    def test_member_and_payment_figures(self):
        body = self.get(self.branch.manager, "members").json()
        everyone = next(t for t in body["tables"] if t["title"] == "All members")
        hana = next(r for r in everyone["rows"] if r["name"] == "Hana Mulu")
        self.assertEqual(everyone["total"], 2)
        self.assertGreater(hana["paid"], 0)
        paid = self.get(self.branch.manager, "payments").json()
        self.assertEqual(paid["kpis"][0]["value"], hana["paid"])

    def test_daily_revenue_and_expenses(self):
        today = timezone.localdate().isoformat()
        spent = client_for(self.branch.manager).post("/api/expenses/", {"category": "rent", "amount": "100"}, format="json")
        self.assertEqual(spent.status_code, 201, spent.content)
        body = self.get(self.branch.manager, "cashbook").json()
        day = next(t for t in body["tables"] if t["title"] == "Daily revenue")["rows"][0]
        paid = self.get(self.branch.manager, "payments").json()["kpis"][0]["value"]
        self.assertEqual((day["date"], day["revenue"], day["expenses"]), (today, paid, 100))
        self.assertEqual(day["net"], paid - 100)
        self.assertEqual([t["title"] for t in body["tables"]], ["Daily revenue", "Expenses"])

    def test_sections_follow_permissions(self):
        role = Role.objects.create(tenant=self.branch.tenant, name="Money desk", base_role=R.RECEPTIONIST)
        for module in ("reports", "payments"):
            RolePermission.objects.create(role=role, module=module, action=R.VIEW)
        money = make_user("money1", R.RECEPTIONIST, self.branch.tenant)
        money.custom_role = role
        money.save()
        listed = client_for(money).get("/api/reports/detail/").json()["sections"]
        self.assertIn("payments", listed)
        self.assertNotIn("staff", listed)
        self.assertEqual(self.get(money, "staff").status_code, 403)
        self.assertEqual(self.get(self.branch.receptionist, "payments").status_code, 403)
        self.assertEqual(self.get(self.branch.manager, "nothing").status_code, 404)

    def test_classes_need_the_branch_feature(self):
        self.branch.tenant.modules = ["memberships"]
        self.branch.tenant.save()
        self.assertEqual(self.get(self.branch.manager, "classes").status_code, 403)

    def test_another_branch_is_not_counted(self):
        other = Branch("Beta Gym", "2000000002")
        body = self.get(other.manager, "members").json()
        self.assertEqual(body["kpis"][0]["value"], 0)
