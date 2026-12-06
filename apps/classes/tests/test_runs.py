from datetime import timedelta

from django.utils import timezone

from apps.classes.models import Booking, ClassSession
from apps.core import roles as R
from apps.core.tests.helpers import client_for, make_member, make_user
from apps.notifications.models import Notification

from .test_classes import Base


class Runs(Base):
    def setUp(self):
        super().setUp()
        self.day = timezone.localdate() + timedelta(days=3)

    def body(self, first=0, last=4, start="10:00", end="11:00", **over):
        body = {"name": "Yoga", "from_date": (self.day + timedelta(days=first)).isoformat(),
                "to_date": (self.day + timedelta(days=last)).isoformat(), "start_time": start, "end_time": end,
                "capacity": 5, "room": "Studio A", "trainers": [self.trainer.id]}
        body.update(over)
        return body

    def make(self, *a, **kw):
        r = self.mgr.post("/api/class-sessions/run/", self.body(*a, **kw), format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def days(self, **where):
        return list(ClassSession.objects.filter(**where).order_by("starts_at"))

    def local(self, s):
        a, b = timezone.localtime(s.starts_at), timezone.localtime(s.ends_at)
        return ((a.date() - self.day).days, a.strftime("%H:%M"), b.strftime("%H:%M"))

    def test_every_day_between_the_dates_gets_the_same_hours(self):
        self.assertEqual(self.make()["saved"], 5)
        rows = self.days()
        self.assertEqual([self.local(s) for s in rows], [(i, "10:00", "11:00") for i in range(5)])
        self.assertEqual(len({s.series for s in rows}), 1)
        got = self.mgr.get(f"/api/class-sessions/{rows[2].id}/").json()["run"]
        self.assertEqual(got, {"from": self.day.isoformat(), "to": (self.day + timedelta(days=4)).isoformat(), "days": 5})

    def test_one_day_is_a_single_class_and_everything_but_trainers_is_required(self):
        self.make(0, 0)
        (s,) = self.days()
        self.assertIsNone(s.series)
        self.assertEqual(self.local(s), (0, "10:00", "11:00"))
        for missing in ("name", "from_date", "to_date", "start_time", "end_time", "room"):
            body = self.body(2, 2)
            body.pop(missing)
            r = self.mgr.post("/api/class-sessions/run/", body, format="json")
            self.assertEqual(r.status_code, 400, missing)
        self.assertEqual(self.mgr.post("/api/class-sessions/run/", self.body(3, 3, room=""), format="json").status_code, 400)
        no_trainer = self.body(4, 4)
        no_trainer.pop("trainers")
        self.assertEqual(self.mgr.post("/api/class-sessions/run/", no_trainer, format="json").status_code, 201)

    def test_the_reception_assigns_trainers_to_an_open_class_but_not_to_one_that_has_them(self):
        open_class = self.make(0, 2, trainers=[])
        first = self.days()[0]
        desk = client_for(self.br.receptionist)
        self.assertEqual(desk.post("/api/class-sessions/run/", self.body(6, 6), format="json").status_code, 403)
        r = desk.post(f"/api/class-sessions/{first.id}/assign-trainers/", {"trainers": [self.trainer.id]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([s.trainer_id for s in self.days()], [self.trainer.id] * 3)
        again = desk.post(f"/api/class-sessions/{first.id}/assign-trainers/", {"trainers": [self.trainer.id]}, format="json")
        self.assertEqual(again.status_code, 400)
        self.assertEqual(desk.post(f"/api/class-sessions/{first.id}/assign-trainers/", {"trainers": []}, format="json").status_code, 400)
        self.assertEqual(open_class["saved"], 3)

    def test_assigning_a_busy_trainer_is_refused(self):
        self.make(0, 0)
        self.make(0, 0, name="Spin", trainers=[])
        spin = [s for s in self.days() if s.name == "Spin"][0]
        r = client_for(self.br.receptionist).post(f"/api/class-sessions/{spin.id}/assign-trainers/", {"trainers": [self.trainer.id]}, format="json")
        self.assertEqual(r.status_code, 409, r.content)

    def test_dates_and_times_are_checked(self):
        for bad in (self.body(2, 1), self.body(end="09:00"), self.body(0, 400)):
            self.assertEqual(self.mgr.post("/api/class-sessions/run/", bad, format="json").status_code, 400)
        self.assertEqual(client_for(self.trainer).post("/api/class-sessions/run/", self.body(),
                                                       format="json").status_code, 403)

    def test_editing_changes_hours_extends_and_shortens(self):
        self.make(0, 3)
        first = self.days()[0]
        member, user = make_member(self.br)
        self.mgr.post(f"/api/class-sessions/{first.id}/book/", {"member": member.id}, format="json")
        r = self.mgr.put(f"/api/class-sessions/{first.id}/run/", self.body(0, 5, "12:00", "13:30"), format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([self.local(s) for s in self.days()], [(i, "12:00", "13:30") for i in range(6)])
        self.assertEqual(Booking.objects.get().session_id, first.id)
        self.assertTrue(Notification.objects.filter(user=user, kind="class_changed").exists())
        r = self.mgr.put(f"/api/class-sessions/{first.id}/run/", self.body(0, 1, "12:00", "13:30"), format="json")
        self.assertEqual(r.json()["removed"], 4)
        self.assertEqual(len(self.days()), 2)

    def test_a_deleted_day_stays_out_when_the_run_is_edited(self):
        self.make(0, 2)
        middle = self.days()[1]
        self.assertEqual(self.mgr.delete(f"/api/class-sessions/{middle.id}/").status_code, 204)
        first = self.days()[0]
        self.mgr.put(f"/api/class-sessions/{first.id}/run/", self.body(0, 3), format="json")
        self.assertEqual([self.local(s)[0] for s in self.days()], [0, 2, 3])

    def test_days_already_held_are_left_alone(self):
        self.make(0, 2)
        past = self.days()[0]
        gone = timezone.now() - timedelta(days=5)
        ClassSession.objects.filter(pk=past.pk).update(starts_at=gone, ends_at=gone + timedelta(hours=1))
        upcoming = self.days()[1]
        since = (timezone.localtime(gone).date() - self.day).days
        r = self.mgr.put(f"/api/class-sessions/{upcoming.id}/run/", self.body(since, 2, "15:00", "16:00"), format="json")
        self.assertEqual(r.status_code, 200, r.content)
        past.refresh_from_db()
        self.assertEqual(past.starts_at, gone)
        self.assertEqual(len(self.days()), 3)

    def test_a_single_class_can_move_and_become_a_run(self):
        s = self.session()
        r = self.mgr.put(f"/api/class-sessions/{s.id}/run/", self.body(5, 7), format="json")
        self.assertEqual(r.status_code, 200, r.content)
        rows = self.days()
        self.assertEqual([self.local(x)[0] for x in rows], [5, 6, 7])
        self.assertEqual(rows[0].id, s.id)

    def test_clashes_are_listed_for_every_day_with_a_time_free_on_all_of_them(self):
        self.make(1, 1, "10:30", "11:30")
        self.make(3, 3, "11:30", "12:00")
        r = self.mgr.post("/api/class-sessions/run/", self.body(0, 4, "10:00", "11:00"), format="json")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(r.json()["conflicts"]), 1)
        self.assertEqual(r.json()["next_free"]["starts_at"][11:16], "12:00")
        self.assertEqual(len(self.days()), 2)

    def test_no_free_time_is_said_so(self):
        self.make(0, 0, "23:00", "23:59")
        r = self.mgr.post("/api/class-sessions/run/", self.body(0, 1, "22:30", "23:30"), format="json")
        self.assertEqual(r.status_code, 409)
        self.assertIsNone(r.json()["next_free"])

    def test_merging_a_run_folds_in_only_the_clashing_days(self):
        other = make_user("trainer2", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.make(1, 1, "10:30", "11:30", name="Spin", trainers=[self.trainer.id, other.id])
        busy = self.days()[0]
        r = self.mgr.post("/api/class-sessions/run/", {**self.body(0, 2), "into": [busy.id]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["saved"], r.json()["merged"]), (2, 1))
        rows = self.days()
        self.assertEqual([self.local(s) for s in rows],
                         [(0, "10:00", "11:00"), (1, "10:00", "11:30"), (2, "10:00", "11:00")])
        self.assertEqual(rows[1].name, "Spin + Yoga")

    def test_delete_one_day_or_all_that_are_left(self):
        self.make(0, 3)
        rows = self.days()
        member, user = make_member(self.br)
        self.mgr.post(f"/api/class-sessions/{rows[2].id}/book/", {"member": member.id}, format="json")
        self.assertEqual(client_for(self.br.receptionist).delete(f"/api/class-sessions/{rows[0].id}/").status_code, 403)
        self.assertEqual(self.mgr.delete(f"/api/class-sessions/{rows[0].id}/").status_code, 204)
        self.assertEqual(len(self.days()), 3)
        self.assertEqual(self.mgr.delete(f"/api/class-sessions/{rows[1].id}/?scope=run").status_code, 204)
        self.assertEqual(self.days(), [])
        self.assertTrue(Notification.objects.filter(user=user, kind="class_cancelled").exists())

    def test_removing_days_needs_the_delete_permission(self):
        self.make(0, 3)
        first = self.days()[0]
        desk = client_for(self.br.receptionist)
        r = desk.put(f"/api/class-sessions/{first.id}/run/", self.body(0, 1), format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(len(self.days()), 4)
        self.assertEqual(desk.put(f"/api/class-sessions/{first.id}/run/", self.body(0, 4), format="json").status_code, 200)
