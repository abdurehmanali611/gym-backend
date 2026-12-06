import json
import time
from datetime import date

from django.test import TestCase, override_settings

from apps.core.tests.helpers import Branch, client_for
from apps.door import services as door
from apps.freelancers.models import FreelanceClient, FreelanceTrainer
from apps.link.auth import sign
from apps.link.models import LinkEvent
from apps.payments import services as pay

SECRET = "test-link-secret"


@override_settings(LINK_SHARED_SECRET=SECRET)
class LinkBase(TestCase):
    def setUp(self):
        self.br = Branch()
        self.tin = self.br.tenant.tin

    def call(self, method, path, data=None, secret=SECRET, ts=None):
        body = json.dumps(data).encode() if data is not None else b""
        ts = str(ts or int(time.time()))
        headers = {"HTTP_X_LINK_TIMESTAMP": ts, "HTTP_X_LINK_SIGNATURE": sign(secret, ts, method, path, body)}
        fn = getattr(self.client, method.lower())
        if data is not None:
            return fn(path, data=body, content_type="application/json", **headers)
        return fn(path, **headers)

    def claim(self, ref="T-100", phone="0922000001", name="Kebede"):
        return self.call("POST", "/api/link/freelancers/claim/", {
            "tin": self.tin, "trainer_ref": ref, "full_name": name, "phone": phone})

    def accept(self, trainer, **over):
        body = {"billing_cycle": "monthly", "amount": "2000", "biometric_consent": True}
        body.update(over)
        return client_for(self.br.receptionist).post(f"/api/freelancers/{trainer.id}/accept/", body, format="json")


class LinkAuth(LinkBase):
    def test_unsigned_and_badly_signed_requests_are_rejected(self):
        self.assertEqual(self.client.get(f"/api/link/tenants/by-tin/{self.tin}/").status_code, 401)
        r = self.call("GET", f"/api/link/tenants/by-tin/{self.tin}/", secret="wrong")
        self.assertEqual(r.status_code, 401)

    def test_old_timestamps_are_rejected(self):
        r = self.call("GET", f"/api/link/tenants/by-tin/{self.tin}/", ts=int(time.time()) - 3600)
        self.assertEqual(r.status_code, 401)

    def test_a_signature_for_one_path_does_not_work_for_another(self):
        ts = str(int(time.time()))
        sig = sign(SECRET, ts, "GET", f"/api/link/tenants/by-tin/{self.tin}/", b"")
        r = self.client.get("/api/link/events/", HTTP_X_LINK_TIMESTAMP=ts, HTTP_X_LINK_SIGNATURE=sig)
        self.assertEqual(r.status_code, 401)

    def test_staff_tokens_cannot_use_the_link_api(self):
        r = client_for(self.br.manager).get(f"/api/link/tenants/by-tin/{self.tin}/")
        self.assertIn(r.status_code, (401, 403))

    @override_settings(LINK_SHARED_SECRET="")
    def test_link_api_is_off_without_a_secret(self):
        r = self.call("GET", f"/api/link/tenants/by-tin/{self.tin}/", secret="")
        self.assertEqual(r.status_code, 401)

    def test_tin_lookup_tells_our_gyms_from_strangers(self):
        ok = self.call("GET", f"/api/link/tenants/by-tin/{self.tin}/").json()
        self.assertTrue(ok["found"])
        self.assertEqual(ok["name"], "Alpha Gym")
        self.assertFalse(self.call("GET", "/api/link/tenants/by-tin/9999999999/").json()["found"])


class FreelancerFlow(LinkBase):
    def test_claim_then_receptionist_accepts_and_the_trainer_is_told(self):
        r = self.claim().json()
        self.assertEqual(r["link_status"], "pending")
        self.assertIsNone(r["machine_id"])
        trainer = FreelanceTrainer.objects.get(trainer_ref="T-100")
        # Pending trainers have no door ID and no payment requests.
        pay_state = self.call("GET", f"/api/link/freelancers/T-100/payments/?tin={self.tin}").json()
        self.assertEqual(pay_state["requests"], [])
        ok = self.accept(trainer)
        self.assertEqual(ok.status_code, 200, ok.content)
        trainer.refresh_from_db()
        self.assertEqual(trainer.link_status, "active")
        self.assertEqual(trainer.machine_id, 1)
        events = self.call("GET", "/api/link/events/?trainer_ref=T-100").json()["events"]
        self.assertEqual([e["kind"] for e in events], ["link_activated"])
        self.assertEqual(events[0]["payload"]["tin"], self.tin)

    def test_claiming_twice_does_not_duplicate(self):
        self.claim()
        again = self.claim()
        self.assertEqual(again.status_code, 200)
        self.assertEqual(FreelanceTrainer.objects.count(), 1)

    def test_receptionist_registered_trainer_is_linked_by_phone(self):
        r = client_for(self.br.receptionist).post("/api/freelancers/", {
            "full_name": "Kebede", "phone": "0922000001", "billing_cycle": "monthly", "amount": "2000",
            "biometric_consent": True}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        linked = self.claim().json()
        self.assertEqual(linked["link_status"], "active")
        self.assertEqual(FreelanceTrainer.objects.get(phone="0922000001").trainer_ref, "T-100")
        self.assertEqual(FreelanceTrainer.objects.count(), 1)

    def test_a_number_written_with_the_country_code_still_matches(self):
        r = client_for(self.br.receptionist).post("/api/freelancers/", {
            "full_name": "Kebede", "phone": "+251922000001", "billing_cycle": "monthly", "amount": "2000",
            "biometric_consent": True}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        linked = self.claim().json()
        self.assertEqual(linked["link_status"], "active")
        self.assertEqual(FreelanceTrainer.objects.get(phone="+251922000001").trainer_ref, "T-100")
        self.assertEqual(FreelanceTrainer.objects.count(), 1)

    def test_consent_is_required_to_accept(self):
        self.claim()
        t = FreelanceTrainer.objects.get(trainer_ref="T-100")
        r = self.accept(t, biometric_consent=False)
        self.assertEqual(r.status_code, 400)

    def test_gym_payment_request_is_approved_by_the_receptionist_only(self):
        self.claim()
        t = FreelanceTrainer.objects.get(trainer_ref="T-100")
        self.accept(t)
        t.refresh_from_db()
        _, req = pay.sync_request(t, today=date(2026, 12, 29))
        self.assertIsNotNone(req)
        # The trainer submits a reference through the link API...
        r = self.call("POST", f"/api/link/freelancers/T-100/payments/{req.id}/submit/",
                      {"tin": self.tin, "method": "telebirr", "reference": "TB-77"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "submitted")
        # ...a manager cannot approve it, the receptionist can.
        denied = client_for(self.br.manager).post(f"/api/payment-requests/{req.id}/approve/", format="json")
        self.assertEqual(denied.status_code, 403)
        ok = client_for(self.br.receptionist).post(f"/api/payment-requests/{req.id}/approve/", format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        kinds = [e.kind for e in LinkEvent.objects.filter(trainer_ref="T-100")]
        self.assertIn("payment_approved", kinds)

    def test_freelancer_is_denied_at_the_door_until_the_gym_payment_is_approved(self):
        self.claim()
        t = FreelanceTrainer.objects.get(trainer_ref="T-100")
        self.accept(t)
        t.refresh_from_db()
        t.joined_on = date(2026, 3, 1)
        t.save()
        self.assertTrue(door.compute_access(t, today=date(2026, 3, 20))[0])
        allowed, _, reason = door.compute_access(t, today=date(2026, 4, 3))
        self.assertFalse(allowed)
        self.assertEqual(reason, "payment_overdue")

    def test_removing_a_trainer_closes_the_door_for_them_and_their_clients(self):
        self.claim()
        t = FreelanceTrainer.objects.get(trainer_ref="T-100")
        self.accept(t)
        c = self.call("PUT", "/api/link/freelance-clients/C-1/", {
            "tin": self.tin, "trainer_ref": "T-100", "full_name": "Hana"}).json()
        client_for(self.br.receptionist).post(f"/api/freelancers/{t.id}/remove/", format="json")
        client = FreelanceClient.objects.get(source_ref="C-1")
        self.assertFalse(client.door_identity.allowed)
        self.assertEqual(client.door_identity.reason, "trainer_not_linked")
        self.assertIsNotNone(c["machine_id"])


class FreelanceClients(LinkBase):
    def setUp(self):
        super().setUp()
        self.claim()
        self.trainer = FreelanceTrainer.objects.get(trainer_ref="T-100")

    def put(self, ref="C-1", **over):
        body = {"tin": self.tin, "trainer_ref": "T-100", "full_name": "Hana"}
        body.update(over)
        return self.call("PUT", f"/api/link/freelance-clients/{ref}/", body)

    def test_clients_need_an_active_trainer(self):
        r = self.put()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "not_linked")

    def test_machine_ids_come_from_the_branch_namespace_and_are_stable(self):
        self.accept(self.trainer)  # trainer gets ID 1
        a = self.put("C-1").json()
        b = self.put("C-2", full_name="Dawit").json()
        again = self.put("C-1", full_name="Hana B").json()
        self.assertEqual([a["machine_id"], b["machine_id"], again["machine_id"]], [2, 3, 2])
        self.assertEqual(FreelanceClient.objects.get(source_ref="C-1").full_name, "Hana B")

    def test_client_ids_never_collide_with_members(self):
        member = client_for(self.br.receptionist).post("/api/members/", {
            "full_name": "Abel", "phone": "0911000001", "biometric_consent": True}, format="json").json()
        self.accept(self.trainer)
        client = self.put().json()
        self.assertNotEqual(member["machine_id"], client["machine_id"])

    def test_deactivating_a_client_removes_door_access(self):
        self.accept(self.trainer)
        self.put()
        r = self.call("DELETE", f"/api/link/freelance-clients/C-1/?tin={self.tin}")
        self.assertEqual(r.status_code, 204)
        client = FreelanceClient.objects.get(source_ref="C-1")
        self.assertEqual(client.status, "inactive")
        self.assertFalse(client.door_identity.allowed)

    def test_gym_staff_can_list_clients_with_their_door_status(self):
        self.accept(self.trainer)
        self.put()
        rows = client_for(self.br.receptionist).get("/api/freelance-clients/").json()["results"]
        self.assertEqual(rows[0]["full_name"], "Hana")
        self.assertIn("allowed", rows[0])


class Events(LinkBase):
    def test_events_can_be_pulled_and_acknowledged(self):
        self.claim()
        t = FreelanceTrainer.objects.get(trainer_ref="T-100")
        self.accept(t)
        first = self.call("GET", "/api/link/events/").json()["events"]
        self.assertEqual(len(first), 1)
        after = self.call("GET", f"/api/link/events/?after={first[0]['id']}").json()["events"]
        self.assertEqual(after, [])
        ack = self.call("POST", "/api/link/events/ack/", {"ids": [first[0]["id"]]}).json()
        self.assertEqual(ack["acknowledged"], 1)

    def test_bank_accounts_are_visible_to_the_trainer_system(self):
        client_for(self.br.manager).post("/api/bank-accounts/", {
            "bank": "cbe", "account_name": "Alpha Gym", "account_number": "1000123456789"}, format="json")
        rows = self.call("GET", f"/api/link/tenants/{self.tin}/bank-accounts/").json()
        self.assertEqual(rows[0]["bank"], "cbe")

    def test_an_account_can_be_kept_for_members_or_for_freelancers(self):
        from apps.core.tests.helpers import make_member
        mgr = client_for(self.br.manager)
        for n, who in (("1", "members"), ("2", "freelancers"), ("3", "everyone")):
            r = mgr.post("/api/bank-accounts/", {"bank": "cbe", "account_name": f"A{n}", "account_number": f"100{n}",
                                                 "audience": who}, format="json")
            self.assertEqual(r.status_code, 201, r.content)
        seen = lambda rows: sorted(x["account_name"] for x in rows)
        self.assertEqual(seen(self.call("GET", f"/api/link/tenants/{self.tin}/bank-accounts/").json()), ["A2", "A3"])
        _, user = make_member(self.br)
        self.assertEqual(seen(client_for(user).get("/api/me/bank-accounts/").json()), ["A1", "A3"])
        self.assertEqual(mgr.get("/api/bank-accounts/").json()["count"], 3)
