from datetime import timedelta

from django.utils import timezone

from apps.classes.models import Booking, ClassSession, ClassTemplate
from apps.core import roles as R
from apps.core.tests.helpers import client_for, make_member, make_user
from apps.notifications.models import Notification

from .test_classes import Base


class Trainers(Base):
    def setUp(self):
        super().setUp()
        self.other = make_user("trainer2", R.EMPLOYEE_TRAINER, self.br.tenant)
        # Ten in the morning two days ahead, so every offset stays on one day.
        self.at = timezone.localtime(timezone.now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)

    def body(self, start=0, minutes=60, **over):
        starts = self.at + timedelta(minutes=start)
        body = {"name": "Yoga", "starts_at": starts.isoformat(), "ends_at": (starts + timedelta(minutes=minutes)).isoformat(),
                "capacity": 5, "trainers": [self.trainer.id]}
        body.update(over)
        return body

    def make(self, *a, **kw):
        r = self.mgr.post("/api/class-sessions/", self.body(*a, **kw), format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_a_session_takes_several_trainers_and_each_sees_it(self):
        made = self.make(trainers=[self.trainer.id, self.other.id])
        self.assertEqual(made["trainers"], [self.trainer.id, self.other.id])
        self.assertEqual(made["trainer"], self.trainer.id)
        for who in (self.trainer, self.other):
            c = client_for(who)
            self.assertEqual([s["id"] for s in c.get("/api/trainer/schedule/").json()["results"]], [made["id"]])
            self.assertEqual(c.patch(f"/api/class-sessions/{made['id']}/", {"room": "B"}, format="json").status_code, 200)
        self.assertEqual(self.mgr.get(f"/api/class-sessions/?trainer={self.other.id}").json()["count"], 1)

    def test_same_or_overlapping_time_is_refused_for_a_shared_trainer(self):
        first = self.make()
        for start, minutes in ((0, 60), (30, 60), (-30, 60), (15, 15), (-30, 180)):
            r = self.mgr.post("/api/class-sessions/", self.body(start, minutes, trainers=[self.other.id, self.trainer.id]),
                              format="json")
            self.assertEqual(r.status_code, 409, (start, minutes, r.content))
            self.assertEqual(r.json()["code"], "trainer_conflict")
            self.assertEqual([c["id"] for c in r.json()["conflicts"]], [first["id"]])
        self.assertEqual(ClassSession.objects.count(), 1)
        self.make(60)      # back to back
        self.make(-60)
        self.make(0, trainers=[self.other.id])  # someone else at the same time

    def test_the_next_free_time_skips_every_busy_slot(self):
        self.make()
        self.make(60)
        r = self.mgr.post("/api/class-sessions/", self.body(30), format="json")
        self.assertEqual(r.json()["next_free"]["starts_at"], timezone.localtime(self.at + timedelta(minutes=120)).isoformat())

    def test_editing_checks_only_when_time_or_trainers_change(self):
        self.make()
        later = self.make(120)
        url = f"/api/class-sessions/{later['id']}/"
        self.assertEqual(self.mgr.patch(url, {"room": "A"}, format="json").status_code, 200)
        moved = self.body(30)
        r = self.mgr.patch(url, {"starts_at": moved["starts_at"], "ends_at": moved["ends_at"]}, format="json")
        self.assertEqual(r.status_code, 409)
        ClassSession.objects.filter(pk=later["id"]).update(starts_at=self.at, ends_at=self.at + timedelta(hours=1))
        self.assertEqual(self.mgr.patch(url, {"room": "C"}, format="json").status_code, 200)

    def test_cancelled_sessions_do_not_block(self):
        first = self.make()
        self.mgr.post(f"/api/class-sessions/{first['id']}/cancel/", {}, format="json")
        self.make()

    def test_merging_a_new_session_widens_the_first_and_joins_trainers(self):
        first = self.make(trainers=[self.trainer.id])
        draft = self.body(30, 60, name="Spin", capacity=8, trainers=[self.trainer.id, self.other.id])
        r = self.mgr.post("/api/class-sessions/merge/", {**draft, "into": [first["id"]]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        got = r.json()
        self.assertEqual((got["id"], got["name"], got["capacity"]), (first["id"], "Yoga + Spin", 8))
        self.assertEqual(got["trainers"], [self.trainer.id, self.other.id])
        s = ClassSession.objects.get()
        self.assertEqual(s.ends_at - s.starts_at, timedelta(minutes=90))

    def test_merging_an_edited_session_moves_its_bookings(self):
        first = self.make(capacity=1)
        later = self.make(120, name="Spin", capacity=2)
        (a, ua), (b, _u) = make_member(self.br, "0911000001"), make_member(self.br, "0911000002")
        for sid, who in ((first["id"], a), (later["id"], b), (later["id"], a)):
            r = self.mgr.post(f"/api/class-sessions/{sid}/book/", {"member": who.id}, format="json")
            self.assertEqual(r.status_code, 201, r.content)
        draft = self.body(30, name="Spin", capacity=2)
        r = self.mgr.post("/api/class-sessions/merge/", {**draft, "into": [first["id"]], "session": later["id"]},
                          format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(list(ClassSession.objects.values_list("id", flat=True)), [first["id"]])
        live = Booking.objects.exclude(status="cancelled")
        self.assertEqual(sorted(live.values_list("member", "status")), sorted([(a.id, "booked"), (b.id, "booked")]))
        self.assertTrue(Notification.objects.filter(user=ua, kind="class_changed").exists())

    def test_merge_is_refused_when_the_wider_time_hits_another_class(self):
        first = self.make()
        self.make(90, trainers=[self.other.id])
        draft = self.body(30, 90, trainers=[self.trainer.id, self.other.id])
        r = self.mgr.post("/api/class-sessions/merge/", {**draft, "into": [first["id"]]}, format="json")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(ClassSession.objects.count(), 2)

    def test_trainers_cannot_merge(self):
        first = self.make()
        r = client_for(self.trainer).post("/api/class-sessions/merge/", {**self.body(), "into": [first["id"]]}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_weekly_generation_leaves_a_busy_trainer_off(self):
        self.make()
        r = self.mgr.post("/api/class-templates/", {
            "name": "Boxing", "weekday": self.at.weekday(), "start_time": "10:30", "duration_minutes": 60,
            "capacity": 10, "room": "Studio A", "trainers": [self.trainer.id, self.other.id], "generate_weeks": 2}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["clashes"], 1)
        made = ClassSession.objects.filter(template_id=r.json()["id"]).order_by("starts_at")
        self.assertEqual([[u.id for u in s.all_trainers] for s in made],
                         [[self.other.id], [self.trainer.id, self.other.id]])
        self.assertEqual(ClassTemplate.objects.get().all_trainers, [self.trainer, self.other])
