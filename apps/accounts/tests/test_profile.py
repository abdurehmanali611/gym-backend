from django.test import TestCase

from apps.accounts.models import User
from apps.core.tests.helpers import Branch, client_for, make_member
from apps.workouts.models import ProgressEntry, WorkoutPlan

PHOTO = "https://res.cloudinary.com/demo/image/upload/staff/a.jpg"
CERT = "https://res.cloudinary.com/demo/image/upload/certifications/c.jpg"


class StaffProfile(TestCase):
    def setUp(self):
        self.br = Branch()
        self.c = client_for(self.br.manager)

    def create(self, **extra):
        body = {"username": "coach9", "password": "Sturdy-pass-9", "first_name": "Sam",
                "role": "employee_trainer", "biometric_consent": True, **extra}
        return self.c.post("/api/staff/", body, format="json")

    def test_profile_is_saved_and_shown_on_the_trainer_list(self):
        r = self.create(gender="female", specialty="Strength", years_experience=4, photo_url=PHOTO,
                        certifications=[CERT], email="sam@example.com")
        self.assertEqual(r.status_code, 201, r.content)
        row = next(t for t in client_for(self.br.receptionist).get("/api/trainers/").json() if t["id"] == r.json()["id"])
        self.assertEqual(
            (row["gender"], row["specialty"], row["years_experience"], row["photo_url"], row["certifications"], row["email"]),
            ("female", "Strength", 4, PHOTO, [CERT], "sam@example.com"))

    def test_profile_is_optional_and_can_be_added_later(self):
        r = self.create()
        self.assertEqual(r.status_code, 201, r.content)
        r = self.c.patch(f"/api/staff/{r.json()['id']}/", {"specialty": "Yoga", "years_experience": 0}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["specialty"], r.json()["years_experience"], r.json()["certifications"]), ("Yoga", 0, []))

    def test_bad_values_are_refused(self):
        r = self.create(gender="x", years_experience=99, certifications=["not a link"], email="nope")
        self.assertEqual(r.status_code, 400)
        text = r.content.decode()
        for field in ("gender", "years_experience", "certifications", "email"):
            self.assertIn(field, text)
        self.assertFalse(User.objects.filter(username="coach9").exists())

    def test_plans_and_progress_can_be_listed_per_trainer(self):
        trainer = User.objects.get(pk=self.create().json()["id"])
        mine, _ = make_member(self.br, login=False)
        mine.assigned_trainer = trainer
        mine.save(update_fields=["assigned_trainer"])
        WorkoutPlan.objects.create(tenant=self.br.tenant, member=mine, trainer=trainer, title="Base")
        WorkoutPlan.objects.create(tenant=self.br.tenant, member=mine, trainer=self.br.manager, title="Other")
        ProgressEntry.objects.create(tenant=self.br.tenant, member=mine, date="2026-01-05", weight=80)
        plans = self.c.get(f"/api/workout-plans/?trainer={trainer.id}").json()
        self.assertEqual([p["title"] for p in plans.get("results", plans) if isinstance(p, dict)], ["Base"])
        for who, count in ((trainer.id, 1), (self.br.manager.id, 0)):
            rows = self.c.get(f"/api/progress/?trainer={who}").json()
            self.assertEqual(len(rows.get("results", rows) if isinstance(rows, dict) else rows), count)
