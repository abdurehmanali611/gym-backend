from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.billing import services as billing
from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.notifications import services
from apps.notifications.models import Announcement, Notification, PushToken
from apps.payments import services as pay
from apps.payments.models import PaymentRequest


class Announcements(TestCase):
    def setUp(self):
        self.br = Branch()
        self.member, self.muser = make_member(self.br)
        self.other = Branch("Other", "1000000002")
        self.omember, self.ouser = make_member(self.other, "0922000001")

    def post(self, user, **over):
        body = {"title": "Closed Sunday", "body": "Holiday.", "audience": "member"}
        body.update(over)
        return client_for(user).post("/api/announcements/", body, format="json")

    def test_only_the_manager_can_create_edit_delete(self):
        r = self.post(self.br.manager)
        self.assertEqual(r.status_code, 201, r.content)
        aid = r.json()["id"]
        c = client_for(self.br.manager)
        self.assertEqual(c.patch(f"/api/announcements/{aid}/", {"title": "New"}, format="json").status_code, 200)
        self.assertEqual(c.delete(f"/api/announcements/{aid}/").status_code, 204)

    def test_receptionist_and_trainer_cannot_write(self):
        aid = self.post(self.br.manager).json()["id"]
        trainer = make_user("trn1", R.EMPLOYEE_TRAINER, self.br.tenant)
        for user in (self.br.receptionist, trainer):
            c = client_for(user)
            self.assertEqual(self.post(user).status_code, 403)
            self.assertEqual(c.patch(f"/api/announcements/{aid}/", {"title": "x"}, format="json").status_code, 403)
            self.assertEqual(c.delete(f"/api/announcements/{aid}/").status_code, 403)

    def test_feed_per_role_and_audience(self):
        m = self.br.manager
        self.post(m, title="M", audience="member")
        self.post(m, title="S", audience="staff")
        self.post(m, title="A", audience="all")
        self.post(m, title="Old", audience="all")
        self.post(m, title="Later", audience="all", published_at=(timezone.now() + timedelta(hours=3)).isoformat())
        self.post(self.other.manager, title="Other branch", audience="all")
        Announcement.objects.filter(title="Old").update(expires_at=timezone.now() - timedelta(hours=1))
        trainer = make_user("trn2", R.EMPLOYEE_TRAINER, self.br.tenant)

        def feed(user):
            r = client_for(user).get("/api/announcements/feed/")
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()["results"]

        self.assertEqual(sorted(a["title"] for a in feed(self.muser)), ["A", "M", "Old"])
        for staff in (self.br.receptionist, trainer):
            self.assertEqual(sorted(a["title"] for a in feed(staff)), ["A", "Old", "S"])
        self.assertEqual(sorted(a["title"] for a in feed(m)), ["A", "M", "Old", "S"])
        rows = {a["title"]: a for a in feed(m)}
        self.assertTrue(rows["Old"]["is_expired"])
        self.assertFalse(rows["A"]["is_expired"])
        for key in ("id", "title", "body", "audience", "published_at", "expires_at", "updated_at",
                    "created_by_name"):
            self.assertIn(key, rows["A"])
        self.assertEqual(client_for(self.muser).post("/api/announcements/feed/", {}).status_code, 405)

    def test_feed_needs_sign_in(self):
        from rest_framework.test import APIClient
        self.assertEqual(APIClient().get("/api/announcements/feed/").status_code, 401)

    def test_editing_bumps_updated_at(self):
        aid = self.post(self.br.manager).json()["id"]
        c = client_for(self.br.manager)
        before = c.get("/api/announcements/feed/").json()["results"][0]["updated_at"]
        c.patch(f"/api/announcements/{aid}/", {"body": "changed"}, format="json")
        after = c.get("/api/announcements/feed/").json()["results"][0]["updated_at"]
        self.assertNotEqual(before, after)

    def test_members_cannot_write(self):
        self.assertEqual(self.post(self.muser).status_code, 403)

    def test_members_read_only_their_branch_and_audience(self):
        self.post(self.br.manager, title="For members")
        self.post(self.br.manager, title="For staff", audience="staff")
        self.post(self.br.manager, title="For all", audience="all")
        self.post(self.other.manager, title="Other branch")
        self.post(self.br.manager, title="Expired")
        Announcement.objects.filter(title="Expired").update(expires_at=timezone.now() - timedelta(hours=1))
        r = client_for(self.muser).get("/api/me/announcements/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sorted(a["title"] for a in r.json()["results"]), ["For all", "For members"])

    def test_new_announcement_notifies_members_not_staff_when_audience_is_member(self):
        self.post(self.br.manager)
        self.assertEqual(Notification.objects.filter(user=self.muser, kind="announcement").count(), 1)
        self.assertEqual(Notification.objects.filter(user=self.br.receptionist).count(), 0)
        self.assertEqual(Notification.objects.filter(user=self.ouser).count(), 0)

    def test_scheduled_announcement_is_fanned_out_once_when_published(self):
        later = timezone.now() + timedelta(hours=2)
        self.post(self.br.manager, published_at=later.isoformat())
        self.assertEqual(Notification.objects.filter(kind="announcement").count(), 0)
        a = Announcement.objects.get()
        Announcement.objects.filter(pk=a.pk).update(published_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(services.generate_announcement_notifications(), 1)
        self.assertEqual(services.generate_announcement_notifications(), 0)

    def test_expiry_must_follow_publish(self):
        now = timezone.now()
        r = self.post(self.br.manager, published_at=now.isoformat(), expires_at=(now - timedelta(days=1)).isoformat())
        self.assertEqual(r.status_code, 400)


class NotificationApi(TestCase):
    def setUp(self):
        self.br = Branch()
        self.member, self.muser = make_member(self.br)
        for i in range(3):
            services.notify(self.muser, "test", f"n{i}")
        services.notify(self.br.manager, "test", "mgr")

    def test_list_unread_read_and_read_all_for_member(self):
        c = client_for(self.muser)
        self.assertEqual(c.get("/api/me/notifications/unread-count/").json(), {"unread": 3})
        first = c.get("/api/me/notifications/").json()["results"][0]
        self.assertFalse(first["is_read"])
        self.assertEqual(c.post(f"/api/me/notifications/{first['id']}/read/").status_code, 200)
        self.assertEqual(c.get("/api/me/notifications/?unread=1").json()["count"], 2)
        r = c.post("/api/me/notifications/read-all/")
        self.assertEqual(r.json()["marked"], 2)
        self.assertEqual(c.get("/api/me/notifications/unread-count/").json(), {"unread": 0})

    def test_users_only_see_their_own(self):
        c = client_for(self.br.manager)
        self.assertEqual(c.get("/api/notifications/").json()["count"], 1)
        mine = Notification.objects.get(user=self.muser, title="n0")
        self.assertEqual(c.post(f"/api/notifications/{mine.id}/read/").status_code, 404)

    def test_staff_endpoint_is_permission_gated_but_members_use_me(self):
        self.assertEqual(client_for(self.muser).get("/api/notifications/").status_code, 403)
        self.assertEqual(client_for(self.br.manager).get("/api/notifications/").status_code, 200)

    def test_locked_branch_can_still_read_notifications(self):
        self.br.tenant.status = "locked"
        self.br.tenant.save()
        self.assertEqual(client_for(self.br.manager).get("/api/notifications/").status_code, 200)

    def test_dedupe_key_blocks_duplicates(self):
        a = services.notify(self.muser, "k", "t", dedupe_key="x")
        b = services.notify(self.muser, "k", "t", dedupe_key="x")
        self.assertIsNotNone(a)
        self.assertIsNone(b)


class PushTokens(TestCase):
    def setUp(self):
        self.br = Branch()
        _m, self.user = make_member(self.br)

    def test_register_move_and_delete(self):
        c = client_for(self.user)
        r = c.post("/api/push-tokens/", {"token": "ExponentPushToken[abc]", "platform": "ios"}, format="json")
        self.assertEqual(r.status_code, 201)
        c.post("/api/push-tokens/", {"token": "ExponentPushToken[abc]", "platform": "ios"}, format="json")
        self.assertEqual(PushToken.objects.count(), 1)
        # the same device signs in as someone else: the token moves to them
        client_for(self.br.manager).post("/api/push-tokens/", {"token": "ExponentPushToken[abc]"}, format="json")
        self.assertEqual(PushToken.objects.get().user, self.br.manager)
        # a user cannot delete someone else's token
        self.assertEqual(c.delete("/api/push-tokens/?token=ExponentPushToken[abc]").status_code, 204)
        self.assertEqual(PushToken.objects.count(), 1)
        client_for(self.br.manager).delete("/api/push-tokens/", {"token": "ExponentPushToken[abc]"}, format="json")
        self.assertEqual(PushToken.objects.count(), 0)

    def test_bad_platform_and_empty_token_are_rejected(self):
        c = client_for(self.user)
        self.assertEqual(c.post("/api/push-tokens/", {"token": ""}, format="json").status_code, 400)
        self.assertEqual(c.post("/api/push-tokens/", {"token": "t", "platform": "tv"}, format="json").status_code, 400)

    def test_push_is_a_noop_in_tests_and_never_touches_the_network(self):
        PushToken.objects.create(user=self.user, token="T1")
        with mock.patch("urllib.request.urlopen") as urlopen:
            services.notify(self.user, "k", "hello")
            urlopen.assert_not_called()

    @override_settings(EXPO_PUSH_ENABLED=True, EXPO_PUSH_URL="https://push.invalid/send")
    def test_enabled_push_posts_to_expo_and_failures_are_swallowed(self):
        PushToken.objects.create(user=self.user, token="T1")
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertEqual(services.send_push([self.user], "t", "b"), 1)
            self.assertEqual(urlopen.call_count, 1)
        with mock.patch("urllib.request.urlopen", side_effect=OSError("no network")),                 self.assertLogs("apps.notifications.services", "WARNING"):
            self.assertEqual(services.send_push([self.user], "t", "b"), 0)


class Triggers(TestCase):
    def setUp(self):
        self.br = Branch()
        self.member, self.muser = make_member(self.br, paid=False)

    def test_payment_approved_and_rejected_notify_the_member(self):
        _ev, req = pay.sync_request(self.member, timezone.localdate() + timedelta(days=40))
        self.assertIsNotNone(req)
        rec = client_for(self.br.receptionist)
        r = rec.post(f"/api/payment-requests/{req.id}/approve/", {"method": "cash"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(Notification.objects.filter(user=self.muser, kind="payment_approved").exists())
        req2 = PaymentRequest.objects.create(
            tenant=self.br.tenant, member=self.member, instruction=self.member.instruction,
            period_start=req.period_end + timedelta(days=1), period_end=req.period_end + timedelta(days=30),
            due_date=req.period_end + timedelta(days=1), amount_due=Decimal("1500"))
        rec.post(f"/api/payment-requests/{req2.id}/reject/", {"note": "wrong ref"}, format="json")
        n = Notification.objects.get(user=self.muser, kind="payment_rejected")
        self.assertIn("wrong ref", n.body)

    def test_branch_request_decisions_notify_the_owner(self):
        apex = make_user("apex1", R.APEX_ADMIN)
        owner = make_user("own1", R.OWNER, group=self.br.tenant.owner_group)
        rid = client_for(owner).post("/api/branch-requests/", {"name": "Bole"}, format="json").json()["id"]
        client_for(apex).post(f"/api/branch-requests/{rid}/approve/", {"tin": "3000000001"}, format="json")
        self.assertTrue(Notification.objects.filter(user=owner, kind="branch_request_approved").exists())
        rid2 = client_for(owner).post("/api/branch-requests/", {"name": "Piassa"}, format="json").json()["id"]
        client_for(apex).post(f"/api/branch-requests/{rid2}/reject/", {"note": "not now"}, format="json")
        self.assertTrue(Notification.objects.filter(user=owner, kind="branch_request_rejected").exists())

    def test_apex_lock_with_reason_notifies_owner_and_manager(self):
        apex = make_user("apex1", R.APEX_ADMIN)
        owner = make_user("own1", R.OWNER, group=self.br.tenant.owner_group)
        client_for(apex).post(f"/api/apex/tenants/{self.br.tenant.id}/lock/", {"reason": "unpaid"}, format="json")
        for u in (owner, self.br.manager):
            self.assertTrue(Notification.objects.filter(user=u, kind="apex_locked", body__contains="unpaid").exists())


def days(n):
    return timezone.localdate() + timedelta(days=n)


class DailyGenerator(TestCase):
    """An unpaid first cycle covers the member for the month; the deadline passes 30 days after joining."""

    def setUp(self):
        self.br = Branch()

    def test_blocked_member_is_told_once_per_day(self):
        _m, user = make_member(self.br, paid=False)
        self.assertEqual(services.generate_member_notifications(days(40)), 1)
        self.assertEqual(services.generate_member_notifications(days(40)), 0)  # idempotent for the day
        n = Notification.objects.get(user=user)
        self.assertEqual(n.kind, "payment_blocked")
        self.assertEqual(services.generate_member_notifications(days(41)), 1)

    def test_paid_member_gets_nothing_until_the_membership_is_expiring(self):
        _m, user = make_member(self.br)
        self.assertEqual(services.generate_member_notifications(), 0)
        services.generate_member_notifications(days(24))
        self.assertEqual(Notification.objects.get(user=user).kind, "membership_expiring")
        services.generate_member_notifications(days(28))
        self.assertTrue(Notification.objects.filter(user=user, kind="payment_due").exists())

    def test_member_without_login_or_inactive_is_skipped(self):
        make_member(self.br, "0911000002", paid=False, login=False)
        m, _u = make_member(self.br, "0911000003", paid=False)
        m.status = "frozen"
        m.save()
        self.assertEqual(services.generate_member_notifications(), 0)

    def test_apex_due_overdue_and_locked_go_to_owner_and_manager(self):
        self.br.tenant.yearly_fee = Decimal("12000")
        self.br.tenant.save()
        today = timezone.localdate()
        billing.ensure_initial_invoices(self.br.tenant, start=today + timedelta(days=3))
        owner = make_user("own1", R.OWNER, group=self.br.tenant.owner_group)
        self.assertEqual(services.generate_apex_notifications(), 2)
        self.assertEqual(services.generate_apex_notifications(), 0)
        self.assertTrue(Notification.objects.filter(user=owner, kind="apex_invoice_due").exists())
        late = today + timedelta(days=10)
        services.generate_apex_notifications(late)
        self.assertTrue(Notification.objects.filter(user=self.br.manager, kind="apex_invoice_overdue").exists())
        self.br.tenant.status = "locked"
        self.br.tenant.save()
        services.generate_apex_notifications(late)
        self.assertTrue(Notification.objects.filter(user=owner, kind="apex_locked").exists())

    def test_management_command_runs_and_is_idempotent(self):
        make_member(self.br, paid=False)
        out = StringIO()
        late = days(40).isoformat()
        call_command("generate_notifications", "--date", late, stdout=out)
        self.assertIn("1 members", out.getvalue())
        out = StringIO()
        call_command("generate_notifications", "--date", late, stdout=out)
        self.assertIn("0 members", out.getvalue())
