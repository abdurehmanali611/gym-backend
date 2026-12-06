from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.door.models import DoorIdentity
from apps.freelancers.models import FreelanceClient, FreelanceTrainer
from apps.link import services
from apps.link.models import LinkEvent
from apps.link.tests.test_link import SECRET, LinkBase

PUSH = dict(TRAINER_LINK_URL="https://trainer.invalid/api/gym-events/", LINK_SHARED_SECRET=SECRET,
            LINK_MAX_ATTEMPTS=3)


class Delivery(LinkBase):
    def event(self):
        return LinkEvent.objects.create(tenant=self.br.tenant, kind="payment_approved", trainer_ref="T-1", payload={})

    def test_pull_mode_pushes_nothing(self):
        ev = self.event()
        with override_settings(TRAINER_LINK_URL="", LINK_SHARED_SECRET=SECRET):
            out = services.retry_undelivered()
        self.assertFalse(out["configured"])
        ev.refresh_from_db()
        self.assertEqual(ev.attempts, 0)

    @override_settings(**PUSH)
    def test_success_marks_delivered(self):
        ev = self.event()
        with mock.patch.object(services, "send_event") as send:
            out = services.retry_undelivered()
        self.assertEqual(out["sent"], 1)
        send.assert_called_once()
        ev.refresh_from_db()
        self.assertIsNotNone(ev.delivered_at)

    @override_settings(**PUSH)
    def test_failures_back_off_exponentially_then_dead_letter(self):
        ev = self.event()
        now = timezone.now()
        with mock.patch.object(services, "send_event", side_effect=OSError("down")) as send:
            services.retry_undelivered(now)
            ev.refresh_from_db()
            self.assertEqual((ev.attempts, ev.last_error), (1, "down"))
            self.assertEqual(ev.next_attempt_at, now + timedelta(seconds=60))
            # still inside the backoff window: not tried again
            out = services.retry_undelivered(now + timedelta(seconds=30))
            self.assertEqual((out["waiting"], send.call_count), (1, 1))
            services.retry_undelivered(now + timedelta(seconds=61))
            ev.refresh_from_db()
            self.assertEqual(ev.next_attempt_at, now + timedelta(seconds=61 + 120))
            out = services.retry_undelivered(now + timedelta(hours=1))
        self.assertEqual(out["dead"], 1)
        ev.refresh_from_db()
        self.assertIsNotNone(ev.dead_at)
        self.assertEqual(ev.attempts, 3)
        # dead events are not retried until revived
        with mock.patch.object(services, "send_event") as send:
            services.retry_undelivered(now + timedelta(days=1))
            send.assert_not_called()
            self.assertEqual(services.revive_dead_events(), 1)
            services.retry_undelivered(now + timedelta(days=1))
            send.assert_called_once()

    def test_backoff_is_capped(self):
        self.assertEqual(services.backoff_seconds(1), 60)
        self.assertEqual(services.backoff_seconds(30), 6 * 3600)

    @override_settings(**PUSH)
    def test_dead_events_show_in_the_drift_report_and_pull_still_works(self):
        ev = self.event()
        LinkEvent.objects.filter(pk=ev.pk).update(dead_at=timezone.now(), attempts=3, last_error="down")
        codes = [d["code"] for d in services.find_drift()]
        self.assertIn("dead_event", codes)
        r = self.call("GET", "/api/link/events/")
        self.assertEqual(len(r.json()["events"]), 1)


class Drift(LinkBase):
    def active_trainer(self, ref="T-100", phone="0922000001"):
        self.claim(ref=ref, phone=phone)
        trainer = FreelanceTrainer.objects.get(trainer_ref=ref)
        self.accept(trainer)
        return FreelanceTrainer.objects.get(pk=trainer.pk)

    def add_client(self, trainer, ref="C-1"):
        r = self.call("PUT", f"/api/link/freelance-clients/{ref}/", {
            "tin": self.tin, "trainer_ref": trainer.trainer_ref, "full_name": "Client", "status": "active"})
        self.assertEqual(r.status_code, 200, r.content)
        return FreelanceClient.objects.get(source_ref=ref)

    def test_clean_state_has_no_drift(self):
        t = self.active_trainer()
        self.add_client(t)
        report = services.reconcile(retry=False)
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["summary"], {"found": 0, "repaired": 0, "needs_attention": 0})

    def test_client_allowed_in_gym_but_trainer_removed_is_repaired(self):
        t = self.active_trainer()
        client = self.add_client(t)
        # drift: the trainer link was removed behind the service's back (e.g. a failed partial update)
        FreelanceTrainer.objects.filter(pk=t.pk).update(link_status="removed", status="inactive")
        report = services.reconcile(retry=False)
        codes = {d["code"]: d for d in report["drift"]}
        self.assertTrue(codes["client_active_trainer_not_linked"]["repaired"])
        client.refresh_from_db()
        self.assertEqual(client.status, "inactive")
        self.assertFalse(DoorIdentity.objects.get(client=client).allowed)
        # and the trainer system is told about the removal it never received
        self.assertTrue(LinkEvent.objects.filter(kind="link_removed", trainer_ref="T-100").exists())

    def test_repair_is_idempotent(self):
        t = self.active_trainer()
        self.add_client(t)
        FreelanceTrainer.objects.filter(pk=t.pk).update(link_status="removed", status="inactive")
        first = services.reconcile(retry=False)
        self.assertGreater(first["summary"]["repaired"], 0)
        events = LinkEvent.objects.count()
        second = services.reconcile(retry=False)
        self.assertEqual(second["drift"], [])
        self.assertEqual(LinkEvent.objects.count(), events)

    def test_missing_activation_event_is_re_emitted_once(self):
        t = self.active_trainer()
        LinkEvent.objects.filter(trainer_ref=t.trainer_ref).delete()
        r1 = services.reconcile(retry=False)
        self.assertEqual([d["code"] for d in r1["drift"]], ["link_event_missing"])
        self.assertTrue(r1["drift"][0]["repaired"])
        self.assertEqual(LinkEvent.objects.filter(kind="link_activated", trainer_ref=t.trainer_ref).count(), 1)
        self.assertEqual(services.reconcile(retry=False)["drift"], [])

    def test_stale_door_identity_is_resynced(self):
        t = self.active_trainer()
        ident = DoorIdentity.objects.get(freelancer=t)
        DoorIdentity.objects.filter(pk=ident.pk).update(allowed=not ident.allowed)
        report = services.reconcile(retry=False)
        self.assertEqual(report["drift"][0]["code"], "door_identity_stale")
        self.assertEqual(DoorIdentity.objects.get(pk=ident.pk).allowed, ident.allowed)

    def test_unfixable_cases_are_reported_not_changed(self):
        t = self.active_trainer()
        FreelanceTrainer.objects.filter(pk=t.pk).update(trainer_ref=None)
        self.claim(ref="T-200", phone="0933000001")  # a pending claim, fresh
        old = FreelanceTrainer.objects.get(trainer_ref="T-200")
        FreelanceTrainer.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=30))
        report = services.reconcile(retry=False)
        found = {d["code"]: d for d in report["drift"]}
        self.assertFalse(found["active_without_trainer_ref"]["repaired"])
        self.assertFalse(found["stale_pending_claim"]["repaired"])
        self.assertEqual(report["summary"]["needs_attention"], 2)

    def test_dry_run_changes_nothing_and_scopes_by_tin(self):
        t = self.active_trainer()
        client = self.add_client(t)
        FreelanceTrainer.objects.filter(pk=t.pk).update(link_status="removed", status="inactive")
        out = StringIO()
        call_command("reconcile_link", "--dry-run", stdout=out)
        self.assertIn("OPEN", out.getvalue())
        client.refresh_from_db()
        self.assertEqual(client.status, "active")
        out = StringIO()
        call_command("reconcile_link", "--no-retry", stdout=out)
        self.assertIn("FIXED", out.getvalue())
        client.refresh_from_db()
        self.assertEqual(client.status, "inactive")
        out = StringIO()
        call_command("reconcile_link", "--no-retry", "--json", stdout=out)
        self.assertIn('"found": 0', out.getvalue())
