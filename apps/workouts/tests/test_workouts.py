from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.workouts.models import ProgressEntry, WorkoutPlan

DAYS = [{"day": "Monday", "name": "Push", "exercises": [{"name": "Bench press", "sets": 4, "reps": "8-10"}]}]


class Base(TestCase):
    def setUp(self):
        self.br = Branch()
        self.t1 = make_user("trainer1", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.t2 = make_user("trainer2", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.m1, self.u1 = make_member(self.br, "0911000001", name="Abel")
        self.m2, self.u2 = make_member(self.br, "0911000002", name="Beza")
        self.mgr, self.rec = client_for(self.br.manager), client_for(self.br.receptionist)

    def assign(self, member, trainer, client=None):
        return (client or self.rec).post(f"/api/members/{member.id}/assign-trainer/", {"trainer": trainer.id if trainer else None},
                                         format="json")


class Assignment(Base):
    def test_manager_and_receptionist_assign_others_cannot(self):
        self.assertEqual(self.assign(self.m1, self.t1).status_code, 200)
        self.assertEqual(self.assign(self.m1, self.t2, self.mgr).json()["assigned_trainer"], self.t2.id)
        self.assertEqual(self.assign(self.m1, self.t1, client_for(self.t1)).status_code, 403)

    def test_only_employee_trainers_of_the_branch_can_be_assigned(self):
        other = Branch("Other", "1000000002")
        stranger = make_user("tr9", R.EMPLOYEE_TRAINER, other.tenant)
        self.assertEqual(self.assign(self.m1, stranger).status_code, 400)
        self.assertEqual(self.assign(self.m1, self.br.receptionist).status_code, 400)
        self.assign(self.m1, self.t1)
        self.assertIsNone(self.assign(self.m1, None).json()["assigned_trainer"])

    def test_trainers_list_for_the_dropdown(self):
        self.assign(self.m1, self.t1)
        rows = self.rec.get("/api/trainers/").json()
        self.assertEqual({r["id"]: r["clients"] for r in rows}, {self.t1.id: 1, self.t2.id: 0})

    def test_members_can_be_listed_by_trainer(self):
        self.assign(self.m1, self.t1)
        rows = self.rec.get(f"/api/members/?assigned_trainer={self.t1.id}").json()["results"]
        self.assertEqual([r["id"] for r in rows], [self.m1.id])
        self.assertEqual(self.rec.get(f"/api/members/?assigned_trainer={self.t2.id}").json()["count"], 0)


class Plans(Base):
    def setUp(self):
        super().setUp()
        self.assign(self.m1, self.t1)

    def create(self, trainer, member):
        return client_for(trainer).post("/api/workout-plans/", {"member": member.id, "title": "Hypertrophy",
                                                                 "days": DAYS}, format="json")

    def test_trainer_manages_plans_for_assigned_members_only(self):
        r = self.create(self.t1, self.m1)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["trainer"], self.t1.id)
        self.assertEqual(self.create(self.t1, self.m2).status_code, 403)
        self.assertEqual(self.create(self.t2, self.m1).status_code, 403)
        pid = r.json()["id"]
        self.assertEqual(client_for(self.t2).get(f"/api/workout-plans/{pid}/").status_code, 404)
        self.assertEqual(client_for(self.t2).get("/api/workout-plans/").json()["count"], 0)
        ok = client_for(self.t1).patch(f"/api/workout-plans/{pid}/", {"is_active": False}, format="json")
        self.assertEqual(ok.status_code, 200)

    def test_manager_and_receptionist_can_read_but_not_write(self):
        self.create(self.t1, self.m1)
        self.assertEqual(self.mgr.get("/api/workout-plans/").json()["count"], 1)
        self.assertEqual(self.rec.get("/api/workout-plans/").json()["count"], 1)
        r = self.mgr.post("/api/workout-plans/", {"member": self.m1.id, "title": "x", "days": []}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_structure_is_validated(self):
        c = client_for(self.t1)
        bad = c.post("/api/workout-plans/", {"member": self.m1.id, "title": "x", "days": [{"exercises": []}]},
                     format="json")
        self.assertEqual(bad.status_code, 400)
        bad = c.post("/api/workout-plans/", {"member": self.m1.id, "title": "x",
                                             "days": [{"name": "A", "exercises": [{"sets": 3}]}]}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_member_reads_own_plans_only(self):
        self.create(self.t1, self.m1)
        r = client_for(self.u1).get("/api/me/workout-plans/")
        self.assertEqual(r.json()["count"], 1)
        self.assertEqual(r.json()["results"][0]["days"][0]["exercises"][0]["name"], "Bench press")
        self.assertEqual(client_for(self.u2).get("/api/me/workout-plans/").json()["count"], 0)
        self.assertEqual(client_for(self.u1).post("/api/me/workout-plans/", {}, format="json").status_code, 405)

    def test_reassigning_removes_the_old_trainers_access(self):
        pid = self.create(self.t1, self.m1).json()["id"]
        self.assign(self.m1, self.t2)
        self.assertEqual(client_for(self.t1).get(f"/api/workout-plans/{pid}/").status_code, 404)
        self.assertEqual(client_for(self.t2).get(f"/api/workout-plans/{pid}/").status_code, 200)

    def test_tenant_isolation(self):
        pid = self.create(self.t1, self.m1).json()["id"]
        other = Branch("Other", "1000000002")
        self.assertEqual(client_for(other.manager).get(f"/api/workout-plans/{pid}/").status_code, 404)


class Progress(Base):
    def setUp(self):
        super().setUp()
        self.assign(self.m1, self.t1)

    def test_trainer_records_progress_for_assigned_member(self):
        c = client_for(self.t1)
        r = c.post("/api/progress/", {"member": self.m1.id, "weight": "72.5", "body_fat": "18.2",
                                      "measurements": {"waist": 82, "chest": 98.5}}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["date"], timezone.localdate().isoformat())
        self.assertEqual(r.json()["recorded_by"], self.t1.id)
        self.assertEqual(c.post("/api/progress/", {"member": self.m2.id, "weight": "70"}, format="json").status_code, 403)
        self.assertEqual(c.get(f"/api/progress/?member={self.m1.id}").json()["count"], 1)
        self.assertEqual(client_for(self.t2).get("/api/progress/").json()["count"], 0)

    def test_validation(self):
        c = client_for(self.t1)
        self.assertEqual(c.post("/api/progress/", {"member": self.m1.id}, format="json").status_code, 400)
        r = c.post("/api/progress/", {"member": self.m1.id, "measurements": {"waist": "wide"}}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_member_logs_and_reads_own_progress(self):
        c = client_for(self.u1)
        r = c.post("/api/me/progress/", {"weight": "80.0", "date": (timezone.localdate() - timedelta(days=3)).isoformat(),
                                         "note": "morning"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        entry = ProgressEntry.objects.get()
        self.assertEqual(entry.member, self.m1)
        self.assertEqual(entry.recorded_by, self.u1)
        # a member cannot write for another member through the body
        c.post("/api/me/progress/", {"weight": "81", "member": self.m2.id}, format="json")
        self.assertEqual(ProgressEntry.objects.filter(member=self.m2).count(), 0)
        self.assertEqual(c.get("/api/me/progress/").json()["count"], 2)
        self.assertEqual(client_for(self.u2).get("/api/me/progress/").json()["count"], 0)

    def test_member_deletes_only_entries_they_logged(self):
        trainer_entry = ProgressEntry.objects.create(tenant=self.br.tenant, member=self.m1,
                                                     date=timezone.localdate(), weight=70, recorded_by=self.t1)
        c = client_for(self.u1)
        self.assertEqual(c.delete(f"/api/me/progress/{trainer_entry.id}/").status_code, 403)
        mine = c.post("/api/me/progress/", {"weight": "71"}, format="json").json()["id"]
        self.assertEqual(c.delete(f"/api/me/progress/{mine}/").status_code, 204)


class TrainerPortal(Base):
    def test_clients_list_is_only_my_assigned_members(self):
        self.assign(self.m1, self.t1)
        self.assign(self.m2, self.t2)
        WorkoutPlan.objects.create(tenant=self.br.tenant, member=self.m1, trainer=self.t1, title="Plan A", days=DAYS)
        ProgressEntry.objects.create(tenant=self.br.tenant, member=self.m1, date=timezone.localdate(), weight=70)
        r = client_for(self.t1).get("/api/trainer/clients/")
        self.assertEqual(r.status_code, 200)
        rows = r.json()["results"]
        self.assertEqual([x["id"] for x in rows], [self.m1.id])
        self.assertEqual(rows[0]["active_workout_plan"]["title"], "Plan A")
        self.assertEqual(rows[0]["last_progress_on"], timezone.localdate().isoformat())
        self.assertEqual(client_for(self.u1).get("/api/trainer/clients/").status_code, 403)
