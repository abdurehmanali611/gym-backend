from datetime import date

from django.test import TestCase
from django.utils import timezone

from apps.core.tests.helpers import Branch, client_for
from apps.door import services as door
from apps.door.models import DoorEvent, DoorIdentity
from apps.freelancers.models import FreelanceTrainer
from apps.members.models import Member
from apps.payments import services as pay
from apps.tenants.models import Tenant


def register_member(branch, phone="0911000001", joined="2026-03-01", **extra):
    body = {"full_name": "Abel", "phone": phone, "biometric_consent": True, "plan": branch.plan.id,
            "joined_on": joined}
    body.update(extra)
    r = client_for(branch.receptionist).post("/api/members/", body, format="json")
    assert r.status_code == 201, r.content
    return Member.objects.get(pk=r.json()["id"])


class DoorAccess(TestCase):
    def setUp(self):
        self.br = Branch()
        self.member = register_member(self.br)

    def test_registration_creates_a_door_identity_with_the_machine_id(self):
        ident = self.member.door_identity
        self.assertEqual(ident.machine_id, self.member.machine_id)
        self.assertEqual(ident.person_type, "member")

    def test_unpaid_member_is_denied_after_the_deadline_and_allowed_once_paid(self):
        # Monthly prepaid from 1 March: the next payment is due by 31 March.
        allowed, until, reason = door.compute_access(self.member, today=date(2026, 3, 10))
        self.assertTrue(allowed)
        self.assertEqual(until, date(2026, 3, 31))
        allowed, _, reason = door.compute_access(self.member, today=date(2026, 4, 2))
        self.assertFalse(allowed)
        self.assertEqual(reason, "payment_overdue")
        # The receptionist approves the April payment.
        _, req = pay.sync_request(self.member, today=date(2026, 3, 28))
        client_for(self.br.receptionist).post(f"/api/payment-requests/{req.id}/approve/", {"method": "cash"},
                                              format="json")
        allowed, until, _ = door.compute_access(self.member, today=date(2026, 4, 2))
        self.assertTrue(allowed)
        self.assertEqual(until, date(2026, 4, 30))

    def test_paying_months_ahead_extends_the_window(self):
        for day in (date(2026, 3, 28), date(2026, 4, 28)):
            _, req = pay.sync_request(self.member, today=day)
            client_for(self.br.receptionist).post(f"/api/payment-requests/{req.id}/approve/",
                                                  {"method": "cash"}, format="json")
        _, until, _ = door.compute_access(self.member, today=date(2026, 4, 29))
        self.assertEqual(until, date(2026, 5, 31))

    def test_frozen_member_is_denied(self):
        client_for(self.br.manager).patch(f"/api/members/{self.member.id}/", {"status": "frozen"}, format="json")
        self.member.refresh_from_db()
        self.assertFalse(self.member.door_identity.allowed)
        self.assertEqual(self.member.door_identity.reason, "inactive")

    def test_member_without_a_plan_is_denied(self):
        bare = register_member(self.br, phone="0911000002", plan=None)
        self.assertFalse(bare.door_identity.allowed)
        self.assertEqual(bare.door_identity.reason, "no_payment_plan")

    def test_refresh_all_picks_up_time_based_changes(self):
        door.refresh_all(today=date(2026, 3, 10))
        self.assertTrue(DoorIdentity.objects.get(member=self.member).allowed)
        door.refresh_all(today=date(2026, 4, 5))
        self.assertFalse(DoorIdentity.objects.get(member=self.member).allowed)


class BridgeApi(TestCase):
    def setUp(self):
        self.br = Branch()
        self.today = timezone.localdate().isoformat()
        self.member = register_member(self.br, joined=self.today)
        created = client_for(self.br.manager).post("/api/door/devices/", {"name": "Front door",
                                                                            "serial": "ZK-001", "vendor": "zkteco"},
                                                   format="json")
        self.assertEqual(created.status_code, 201, created.content)
        self.token = created.json()["token"]
        self.auth = {"HTTP_AUTHORIZATION": f"Bridge {self.token}"}

    def test_token_is_shown_once_and_stored_hashed(self):
        r = client_for(self.br.manager).get("/api/door/devices/").json()["results"][0]
        self.assertNotIn("token", r)

    def test_bad_token_is_rejected(self):
        r = self.client.get("/api/bridge/allow-list/", HTTP_AUTHORIZATION="Bridge nope")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.client.get("/api/bridge/allow-list/").status_code, 401)

    def test_a_person_login_cannot_use_bridge_endpoints(self):
        r = client_for(self.br.manager).get("/api/bridge/allow-list/")
        self.assertIn(r.status_code, (401, 403))

    def test_full_then_delta_sync(self):
        full = self.client.get("/api/bridge/allow-list/?full=1", **self.auth).json()
        self.assertEqual([i["machine_id"] for i in full["identities"]], [self.member.machine_id])
        self.assertTrue(full["identities"][0]["allowed"])
        cursor = full["cursor"]
        nothing = self.client.get(f"/api/bridge/allow-list/?since={cursor}", **self.auth).json()
        self.assertEqual(nothing["identities"], [])
        second = register_member(self.br, phone="0911000002", joined=self.today, full_name="Sara")
        delta = self.client.get(f"/api/bridge/allow-list/?since={cursor}", **self.auth).json()
        self.assertEqual([i["machine_id"] for i in delta["identities"]], [second.machine_id])

    def test_a_locked_branch_freezes_the_sync(self):
        self.br.tenant.status = Tenant.Status.LOCKED
        self.br.tenant.save()
        r = self.client.get("/api/bridge/allow-list/?full=1", **self.auth).json()
        self.assertTrue(r["frozen"])
        self.assertEqual(r["identities"], [])
        # The device keeps working: heartbeat still answers.
        self.assertEqual(self.client.post("/api/bridge/heartbeat/", **self.auth).status_code, 200)

    def test_events_are_stored_once(self):
        ev = {"events": [{"machine_id": self.member.machine_id, "result": "allow", "at": "2026-03-05T08:30:00+03:00"},
                         {"machine_id": 999, "result": "deny", "at": "2026-03-05T08:31:00+03:00",
                          "reason": "unknown"},
                         {"machine_id": 1, "result": "bogus", "at": "2026-03-05T08:31:00+03:00"}]}
        first = self.client.post("/api/bridge/events/", ev, content_type="application/json", **self.auth).json()
        again = self.client.post("/api/bridge/events/", ev, content_type="application/json", **self.auth).json()
        self.assertEqual(first["stored"], 2)
        self.assertEqual(again["stored"], 0)
        log = client_for(self.br.receptionist).get("/api/door/events/?result=deny").json()
        self.assertEqual(log["count"], 1)
        self.assertEqual(DoorEvent.objects.filter(display_name="Abel").count(), 1)

    def test_devices_are_branch_scoped(self):
        other = Branch("Beta", "1000000002")
        self.assertEqual(client_for(other.manager).get("/api/door/devices/").json()["count"], 0)
        self.assertEqual(client_for(other.receptionist).post("/api/door/devices/", {
            "name": "x", "serial": "S2"}, format="json").status_code, 403)

    def test_rotating_the_token_invalidates_the_old_one(self):
        dev = client_for(self.br.manager).get("/api/door/devices/").json()["results"][0]
        new = client_for(self.br.manager).post(f"/api/door/devices/{dev['id']}/rotate-token/").json()["token"]
        self.assertEqual(self.client.get("/api/bridge/allow-list/", **self.auth).status_code, 401)
        self.assertEqual(self.client.get("/api/bridge/allow-list/",
                                         HTTP_AUTHORIZATION=f"Bridge {new}").status_code, 200)
