from datetime import date, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.apex.models import AgentCommissionRule, FeedbackItem, SignupLead, SupportThread
from apps.billing import services as billing
from apps.core import roles as R
from apps.core.audit import record  # noqa: F401
from apps.core.models import AuditLog
from apps.core.tests.helpers import Branch, client_for, make_user
from apps.notifications.models import Notification


class Signups(TestCase):
    def setUp(self):
        cache.clear()
        self.apex = make_user("apex1", R.APEX_ADMIN)
        self.body = {"name": "Dawit", "phone": "0911223344", "gym_name": "Iron House", "city": "Hawassa"}

    def test_public_signup_needs_no_auth_and_returns_no_tenant_data(self):
        r = self.client.post("/api/public/signups/", self.body, content_type="application/json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(set(r.json()), {"detail"})
        lead = SignupLead.objects.get()
        self.assertEqual((lead.status, lead.source), ("new", "web"))
        self.assertTrue(Notification.objects.filter(user=self.apex, kind="new_lead").exists())

    def test_duplicates_and_honeypot_do_not_create_leads(self):
        self.client.post("/api/public/signups/", self.body, content_type="application/json")
        self.client.post("/api/public/signups/", self.body, content_type="application/json")
        self.client.post("/api/public/signups/", {**self.body, "gym_name": "Bot", "website": "http://spam"},
                         content_type="application/json")
        self.assertEqual(SignupLead.objects.count(), 1)

    def test_validation_and_source_cannot_be_forged(self):
        r = self.client.post("/api/public/signups/", {"name": "x"}, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/public/signups/", {**self.body, "source": "agent"}, content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_rate_limited(self):
        codes = [self.client.post("/api/public/signups/", {**self.body, "gym_name": f"G{i}"},
                                  content_type="application/json").status_code for i in range(7)]
        self.assertEqual(codes[:5], [201] * 5)
        self.assertEqual(codes[5], 429)

    def test_agents_see_only_their_leads_and_apex_assigns(self):
        a1 = make_user("agent1", R.SALES_AGENT)
        a2 = make_user("agent2", R.SALES_AGENT)
        for i in range(2):
            self.client.post("/api/public/signups/", {**self.body, "gym_name": f"G{i}"}, content_type="application/json")
        l1, l2 = SignupLead.objects.order_by("id")
        c = client_for(self.apex)
        self.assertEqual(c.get("/api/apex/leads/").json()["count"], 2)
        self.assertEqual(c.patch(f"/api/apex/leads/{l1.id}/", {"assigned_agent": a1.id}, format="json").status_code, 200)
        self.assertTrue(Notification.objects.filter(user=a1, kind="lead_assigned").exists())
        self.assertEqual(client_for(a1).get("/api/apex/leads/").json()["count"], 1)
        self.assertEqual(client_for(a2).get("/api/apex/leads/").json()["count"], 0)
        self.assertEqual(client_for(a2).get(f"/api/apex/leads/{l1.id}/").status_code, 404)
        r = client_for(a1).patch(f"/api/apex/leads/{l1.id}/", {"status": "contacted", "note": "called"}, format="json")
        self.assertEqual(r.json()["status"], "contacted")
        r = client_for(a1).patch(f"/api/apex/leads/{l1.id}/", {"assigned_agent": a2.id}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_agent_creates_own_lead_and_branch_staff_are_locked_out(self):
        a1 = make_user("agent1", R.SALES_AGENT)
        r = client_for(a1).post("/api/apex/leads/", {**self.body, "source": "web"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["assigned_agent"], r.json()["source"]), (a1.id, "agent"))
        self.assertEqual(client_for(Branch().manager).get("/api/apex/leads/").status_code, 403)

    def test_convert_credits_the_agent_and_marks_won(self):
        a1 = make_user("agent1", R.SALES_AGENT)
        br = Branch()
        lead = SignupLead.objects.create(name="A", phone="1", gym_name="G", assigned_agent=a1)
        self.assertEqual(client_for(a1).post(f"/api/apex/leads/{lead.id}/convert/", {"tenant": br.tenant.id},
                                             format="json").status_code, 403)
        r = client_for(self.apex).post(f"/api/apex/leads/{lead.id}/convert/", {"tenant": br.tenant.id}, format="json")
        self.assertEqual(r.json()["status"], "won")
        br.tenant.refresh_from_db()
        self.assertEqual(br.tenant.sales_agent, a1)


class AgentsAndCommission(TestCase):
    def setUp(self):
        self.apex = make_user("apex1", R.APEX_ADMIN)
        self.c = client_for(self.apex)

    def test_apex_creates_agent_with_rule_and_agent_cannot_edit(self):
        r = self.c.post("/api/apex/agents/", {"username": "sam", "password": "Passw0rd!x", "first_name": "Sam",
                                              "setup_percent": "10", "yearly_percent": "5.5"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["setup_percent"], r.json()["yearly_percent"]), ("10.00", "5.50"))
        agent = User.objects.get(username="sam")
        self.assertTrue(agent.must_change_password)
        ca = client_for(agent)
        self.assertEqual(ca.patch(f"/api/apex/agents/{agent.id}/", {"setup_percent": "99"}, format="json").status_code, 403)
        self.assertEqual(ca.post("/api/apex/agents/", {"username": "x", "password": "Passw0rd!x"}, format="json").status_code, 403)
        ok = self.c.patch(f"/api/apex/agents/{agent.id}/", {"yearly_percent": "7"}, format="json")
        self.assertEqual(ok.json()["yearly_percent"], "7.00")

    def test_agent_list_scope(self):
        a1, a2 = make_user("a1", R.SALES_AGENT), make_user("a2", R.SALES_AGENT)
        self.assertEqual(self.c.get("/api/apex/agents/").json()["count"], 2)
        rows = client_for(a1).get("/api/apex/agents/").json()["results"]
        self.assertEqual([r["id"] for r in rows], [a1.id])
        self.assertEqual(client_for(a1).get(f"/api/apex/agents/{a2.id}/commission/").status_code, 404)

    def test_commission_is_percent_of_approved_setup_and_yearly_payments_in_range(self):
        agent = make_user("agent1", R.SALES_AGENT)
        AgentCommissionRule.objects.create(agent=agent, setup_percent=10, yearly_percent=5)
        br = Branch()
        br.tenant.sales_agent = agent
        br.tenant.setup_fee, br.tenant.yearly_fee = Decimal("3000"), Decimal("12000")
        br.tenant.save()
        billing.ensure_initial_invoices(br.tenant)
        owner = make_user("own1", R.OWNER, group=br.tenant.owner_group)
        ids = list(br.tenant.apex_invoices.values_list("id", flat=True))
        pay = client_for(owner).post("/api/apex/payments/", {"invoice_ids": ids, "method": "cash", "amount": "15000"},
                                     format="json")
        self.assertEqual(pay.status_code, 201, pay.content)
        today = timezone.localdate().isoformat()
        url = f"/api/apex/agents/{agent.id}/commission/?from={today}&to={today}"
        self.assertEqual(self.c.get(url).json()["commission"]["total"], "0.00")  # not approved yet
        self.c.post(f"/api/apex/payments/{pay.json()['id']}/approve/")
        d = self.c.get(url).json()
        self.assertEqual((d["commission"]["setup"], d["commission"]["yearly"], d["commission"]["total"]),
                         ("300.00", "600.00", "900.00"))
        self.assertEqual(len(d["lines"]), 2)
        self.assertEqual(client_for(agent).get(url).json()["commission"]["total"], "900.00")
        # a tenant of another agent is not counted
        old = (timezone.localdate() - timedelta(days=60)).isoformat()
        self.assertEqual(self.c.get(f"/api/apex/agents/{agent.id}/commission/?from={old}&to={old}").json()
                         ["commission"]["total"], "0.00")

    def test_only_sales_agents_can_be_attributed_to_a_tenant(self):
        br = Branch()
        r = self.c.patch(f"/api/apex/tenants/{br.tenant.id}/", {"sales_agent": br.manager.id}, format="json")
        self.assertEqual(r.status_code, 400)
        agent = make_user("agent1", R.SALES_AGENT)
        r = self.c.patch(f"/api/apex/tenants/{br.tenant.id}/", {"sales_agent": agent.id}, format="json")
        self.assertEqual(r.status_code, 200, r.content)


class Feedback(TestCase):
    def setUp(self):
        self.br = Branch()
        self.apex = make_user("apex1", R.APEX_ADMIN)
        self.owner = make_user("own1", R.OWNER, group=self.br.tenant.owner_group)

    def test_users_send_and_see_only_their_own_apex_triages(self):
        r = client_for(self.br.manager).post("/api/feedback/", {"kind": "bug", "body": "Export fails"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        client_for(self.owner).post("/api/feedback/", {"kind": "idea", "body": "Dark mode"}, format="json")
        self.assertEqual(client_for(self.br.manager).get("/api/feedback/").json()["count"], 1)
        rows = client_for(self.apex).get("/api/feedback/?kind=bug").json()["results"]
        self.assertEqual(rows[0]["from_role"], "manager")
        self.assertEqual(rows[0]["tenant_name"], self.br.tenant.name)
        self.assertTrue(Notification.objects.filter(user=self.apex, kind="feedback_received").exists())
        fid = rows[0]["id"]
        r = client_for(self.apex).patch(f"/api/feedback/{fid}/", {"status": "planned", "admin_note": "Next sprint",
                                                                  "body": "tampered"}, format="json")
        self.assertEqual((r.json()["status"], r.json()["body"]), ("planned", "Export fails"))
        self.assertEqual(client_for(self.br.manager).patch(f"/api/feedback/{fid}/", {"status": "done"},
                                                            format="json").status_code, 403)

    def test_receptionist_and_members_and_agents(self):
        self.assertEqual(client_for(self.br.receptionist).post("/api/feedback/", {"body": "hi"}, format="json").status_code, 201)
        self.assertEqual(client_for(make_user("tr9", R.EMPLOYEE_TRAINER, self.br.tenant)).post("/api/feedback/", {"body": "hi"}, format="json").status_code, 403)
        self.assertEqual(client_for(make_user("ag", R.SALES_AGENT)).get("/api/feedback/").status_code, 403)

    def test_locked_branch_can_still_send_feedback(self):
        self.br.tenant.status = "locked"
        self.br.tenant.save()
        r = client_for(self.br.manager).post("/api/feedback/", {"body": "please unlock"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(FeedbackItem.objects.count(), 1)


class Support(TestCase):
    def setUp(self):
        self.br = Branch()
        self.apex = make_user("apex1", R.APEX_ADMIN)
        self.apex2 = make_user("apex2", R.APEX_ADMIN)
        self.owner = make_user("own1", R.OWNER, group=self.br.tenant.owner_group)

    def open(self, user, subject="Payment question", body="Where is my invoice?"):
        r = client_for(user).post("/api/support/threads/", {"subject": subject, "body": body}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_conversation_with_unread_counts_on_both_sides(self):
        t = self.open(self.br.manager)
        self.assertEqual(t["unread"], 0)  # the opener wrote it
        self.assertTrue(Notification.objects.filter(user=self.apex, kind="support_message").exists())
        ca, cm = client_for(self.apex), client_for(self.br.manager)
        self.assertEqual(ca.get("/api/support/threads/unread-count/").json(), {"threads": 1, "messages": 1})
        self.assertEqual(ca.get(f"/api/support/threads/{t['id']}/").json()["unread"], 1)
        r = ca.post(f"/api/support/threads/{t['id']}/messages/", {"body": "Sent by email."}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["side"], "apex")
        self.assertEqual(cm.get("/api/support/threads/unread-count/").json(), {"threads": 1, "messages": 1})
        self.assertTrue(Notification.objects.filter(user=self.br.manager, kind="support_reply").exists())
        self.assertEqual(ca.get("/api/support/threads/unread-count/").json()["threads"], 0)  # own reply read
        msgs = cm.get(f"/api/support/threads/{t['id']}/messages/").json()
        self.assertEqual([m["side"] for m in msgs], ["tenant", "apex"])
        cm.post(f"/api/support/threads/{t['id']}/read/")
        self.assertEqual(cm.get("/api/support/threads/unread-count/").json()["threads"], 0)
        self.assertEqual(cm.get("/api/support/threads/?unread=1").json()["count"], 0)

    def test_visibility(self):
        t_mgr = self.open(self.br.manager)
        t_own = self.open(self.owner, "Owner question")
        other = Branch("Other", "1000000002")
        self.assertEqual(client_for(other.manager).get("/api/support/threads/").json()["count"], 0)
        self.assertEqual(client_for(other.manager).get(f"/api/support/threads/{t_mgr['id']}/").status_code, 404)
        self.assertEqual(client_for(self.owner).get("/api/support/threads/").json()["count"], 1)
        self.assertEqual(client_for(self.apex2).get("/api/support/threads/").json()["count"], 2)
        self.assertEqual(client_for(self.br.receptionist).post("/api/support/threads/", {"subject": "s", "body": "b"},
                                                               format="json").status_code, 403)
        # apex may start a chat now, but must say which gym it is for
        self.assertEqual(client_for(self.apex).post("/api/support/threads/", {"subject": "s", "body": "b"},
                                                    format="json").status_code, 400)
        self.assertIsNotNone(t_own)

    def test_close_reopen_and_reply_reopens(self):
        t = self.open(self.br.manager)
        cm = client_for(self.br.manager)
        self.assertEqual(cm.post(f"/api/support/threads/{t['id']}/close/").json()["status"], "closed")
        cm.post(f"/api/support/threads/{t['id']}/messages/", {"body": "still broken"}, format="json")
        self.assertEqual(SupportThread.objects.get().status, "open")

    def test_validation_and_locked_branch(self):
        cm = client_for(self.br.manager)
        self.assertEqual(cm.post("/api/support/threads/", {"subject": "", "body": ""}, format="json").status_code, 400)
        t = self.open(self.br.manager)
        self.assertEqual(cm.post(f"/api/support/threads/{t['id']}/messages/", {"body": "  "}, format="json").status_code, 400)
        self.br.tenant.status = "locked"
        self.br.tenant.save()
        r = cm.post(f"/api/support/threads/{t['id']}/messages/", {"body": "we are locked"}, format="json")
        self.assertEqual(r.status_code, 201)


class OwnersAndSummary(TestCase):
    def setUp(self):
        self.br = Branch()
        self.apex = make_user("apex1", R.APEX_ADMIN)
        self.owner = make_user("own1", R.OWNER, group=self.br.tenant.owner_group)
        self.c = client_for(self.apex)

    def test_owner_list_with_branches_and_group_list(self):
        r = self.c.get("/api/apex/owners/").json()
        self.assertEqual(r["count"], 1)
        row = r["results"][0]
        self.assertEqual(row["username"], "own1")
        self.assertEqual(row["branches"][0]["tin"], self.br.tenant.tin)
        groups = self.c.get("/api/apex/owner-groups/").json()["results"]
        self.assertEqual(groups[0]["owners"][0]["username"], "own1")
        self.assertEqual(len(groups[0]["branches"]), 1)

    def test_only_apex_reaches_owner_endpoints(self):
        for u in (self.owner, self.br.manager, make_user("ag", R.SALES_AGENT)):
            self.assertEqual(client_for(u).get("/api/apex/owners/").status_code, 403)
            self.assertEqual(client_for(u).get("/api/apex/owner-groups/").status_code, 403)
            self.assertEqual(client_for(u).get("/api/apex/summary/").status_code, 403)

    def test_reset_password_returns_a_one_time_password_that_works_and_forces_change(self):
        old = self.owner.password
        r = self.c.post(f"/api/apex/owners/{self.owner.id}/reset-password/")
        self.assertEqual(r.status_code, 200, r.content)
        pw = r.json()["temporary_password"]
        self.assertGreaterEqual(len(pw), 8)
        self.owner.refresh_from_db()
        self.assertNotEqual(self.owner.password, old)
        self.assertTrue(self.owner.must_change_password)
        login = self.client.post("/api/auth/login/", {"username": "own1", "password": pw}, content_type="application/json")
        self.assertEqual(login.status_code, 200)
        self.assertFalse(login.json()["user"]["must_change_password"])
        self.assertFalse(AuditLog.objects.filter(action="owner.password_reset", detail__icontains=pw).exists())
        self.assertTrue(AuditLog.objects.filter(action="owner.password_reset").exists())
        self.assertEqual(self.c.post(f"/api/apex/owners/{self.br.manager.id}/reset-password/").status_code, 404)

    def test_summary_numbers(self):
        pending = Branch("Pending", "1000000002")
        pending.tenant.status = "pending"
        pending.tenant.save()
        locked = Branch("Locked", "1000000003")
        locked.tenant.status = "locked"
        locked.tenant.yearly_fee = Decimal("9000")
        locked.tenant.save()
        billing.ensure_initial_invoices(locked.tenant, start=date(2025, 1, 1))
        billing.refresh_overdue_and_locks()
        client_for(self.owner).post("/api/branch-requests/", {"name": "Bole"}, format="json")
        s = self.c.get("/api/apex/summary/").json()
        self.assertEqual(s["tenants"]["by_status"]["active"], 1)
        self.assertEqual(s["tenants"]["by_status"]["pending"], 1)
        self.assertEqual(s["tenants"]["by_status"]["locked"], 1)
        self.assertEqual(s["overdue_invoices"], {"count": 1, "amount": "9000.00"})
        self.assertEqual(s["pending_branch_requests"], 1)
        self.assertEqual(s["payments_waiting"], 0)
        self.assertEqual(s["revenue"]["total"], "0.00")


class StatusReason(TestCase):
    def test_reason_is_stored_audited_and_cleared_on_unlock(self):
        br = Branch()
        apex = make_user("apex1", R.APEX_ADMIN)
        c = client_for(apex)
        r = c.post(f"/api/apex/tenants/{br.tenant.id}/suspend/", {"reason": "Chargeback dispute"}, format="json")
        self.assertEqual((r.json()["status"], r.json()["status_reason"]), ("suspended", "Chargeback dispute"))
        log = AuditLog.objects.filter(action="tenant.status_changed").latest("id")
        self.assertEqual(log.detail["reason"], "Chargeback dispute")
        r = c.post(f"/api/apex/tenants/{br.tenant.id}/activate/")  # no body at all
        self.assertEqual((r.json()["status"], r.json()["status_reason"]), ("active", ""))
        long = c.post(f"/api/apex/tenants/{br.tenant.id}/lock/", {"reason": "x" * 500}, format="json")
        self.assertEqual(len(long.json()["status_reason"]), 240)


class AgentProfiles(TestCase):
    def setUp(self):
        self.apex = make_user("apex_ap", R.APEX_ADMIN)
        self.api = client_for(self.apex)

    def test_create_with_only_contact_fields_then_edit(self):
        r = self.api.post("/api/apex/agents/", {"full_name": "Sara Bekele", "phone": "+251911223344",
                                                "email": "sara@example.com", "city": "Hawassa", "notes": "Covers the south"},
                          format="json")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((body["name"], body["email"], body["city"], body["notes"]), ("Sara Bekele", "sara@example.com", "Hawassa", "Covers the south"))
        agent = User.objects.get(pk=body["id"])
        self.assertEqual(agent.role, R.SALES_AGENT)
        self.assertFalse(agent.has_usable_password())
        r = self.api.patch(f"/api/apex/agents/{body['id']}/", {"full_name": "Sara B. Bekele", "city": "Adama", "is_active": False},
                           format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["name"], r.json()["city"], r.json()["is_active"]), ("Sara B. Bekele", "Adama", False))

    def test_full_name_is_required_and_username_is_generated_uniquely(self):
        self.assertEqual(self.api.post("/api/apex/agents/", {"phone": "+251911000000"}, format="json").status_code, 400)
        a = self.api.post("/api/apex/agents/", {"full_name": "A One", "phone": "+251911000000"}, format="json").json()
        b = self.api.post("/api/apex/agents/", {"full_name": "B Two", "phone": "+251911000000"}, format="json").json()
        self.assertNotEqual(a["username"], b["username"])

    def test_agent_without_gyms_can_be_deleted_but_not_one_with_gyms(self):
        a = self.api.post("/api/apex/agents/", {"full_name": "Del Me", "phone": "+251922000001"}, format="json").json()
        self.assertEqual(self.api.delete(f"/api/apex/agents/{a['id']}/").status_code, 204)
        self.assertFalse(User.objects.filter(pk=a["id"]).exists())
        b = self.api.post("/api/apex/agents/", {"full_name": "Keep Me", "phone": "+251922000002"}, format="json").json()
        from apps.tenants.models import Tenant
        Tenant.objects.create(name="Referred", tin="1234500099", sales_agent_id=b["id"])
        r = self.api.delete(f"/api/apex/agents/{b['id']}/")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertTrue(User.objects.filter(pk=b["id"]).exists())


class ApexStartedChats(TestCase):
    def setUp(self):
        self.apex = make_user("apex_chat", R.APEX_ADMIN)
        self.branch = Branch(name="Chat Gym", tin="1000000777")
        self.other = Branch(name="Other Gym", tin="1000000778")
        self.owner = make_user("own_chat", R.OWNER, group=self.branch.tenant.owner_group)

    def test_apex_starts_a_chat_that_the_gyms_people_can_read_and_answer(self):
        api = client_for(self.apex)
        r = api.post("/api/support/threads/", {"tenant": self.branch.tenant.id, "subject": "Hello", "body": "Please renew."}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        tid = r.json()["id"]
        for user in (self.branch.manager, self.owner):
            rows = client_for(user).get("/api/support/threads/").json()["results"]
            self.assertEqual([t["id"] for t in rows], [tid])
            self.assertEqual(rows[0]["unread"], 1)
        self.assertEqual(client_for(self.other.manager).get("/api/support/threads/").json()["count"], 0)
        reply = client_for(self.branch.manager).post(f"/api/support/threads/{tid}/messages/", {"body": "Will do."}, format="json")
        self.assertEqual(reply.status_code, 201, reply.content)
        self.assertTrue(Notification.objects.filter(user=self.apex, kind="support_message").exists())
        self.assertTrue(Notification.objects.filter(user=self.owner, kind="support_reply").exists())

    def test_broadcast_reaches_chosen_active_gyms_and_only_apex_may_use_it(self):
        api = client_for(self.apex)
        r = api.post("/api/support/threads/broadcast/", {"subject": "Notice", "body": "Maintenance tonight.", "all": True}, format="json")
        self.assertEqual((r.status_code, r.json()["sent"]), (201, 2), r.content)
        r = api.post("/api/support/threads/broadcast/", {"subject": "Notice", "body": "Hi", "tenants": [self.branch.tenant.id]}, format="json")
        self.assertEqual(r.json()["sent"], 1)
        self.assertEqual(api.post("/api/support/threads/broadcast/", {"subject": "x", "body": "y"}, format="json").status_code, 400)
        self.assertEqual(client_for(self.branch.manager).post("/api/support/threads/broadcast/", {"subject": "x", "body": "y", "all": True}, format="json").status_code, 403)
