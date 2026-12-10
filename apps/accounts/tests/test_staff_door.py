from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.core.tests.helpers import Branch, client_for
from apps.door import services as door
from apps.door.models import DoorDevice, DoorEvent, DoorIdentity


class StaffAtTheDoor(TestCase):
    def setUp(self):
        self.br = Branch()
        self.c = client_for(self.br.manager)

    def create(self, role="employee_trainer", username="coach9", **extra):
        body = {"username": username, "password": "Sturdy-pass-9", "first_name": "Sam", "role": role, **extra}
        return self.c.post("/api/staff/", body, format="json")

    def test_consent_is_required_for_reception_and_trainers(self):
        for role in ("employee_trainer", "receptionist"):
            r = self.create(role=role)
            self.assertEqual(r.status_code, 400, r.content)
            self.assertIn("biometric_consent", r.content.decode())
        self.assertFalse(User.objects.filter(username="coach9").exists())

    def test_consenting_staff_get_a_door_id_and_may_enter(self):
        ids = []
        for role, username in (("employee_trainer", "coach9"), ("receptionist", "desk9")):
            r = self.create(role=role, username=username, biometric_consent=True)
            self.assertEqual(r.status_code, 201, r.content)
            identity = DoorIdentity.objects.get(staff_id=r.json()["id"])
            self.assertEqual((identity.person_type, identity.allowed, identity.machine_id),
                             (role, True, r.json()["machine_id"]))
            ids.append(identity.machine_id)
        self.assertEqual(len(set(ids)), 2)

    def test_switching_off_or_deleting_closes_the_door(self):
        pk = self.create(biometric_consent=True).json()["id"]
        identity = DoorIdentity.objects.get(staff_id=pk)
        self.c.patch(f"/api/staff/{pk}/", {"is_active": False}, format="json")
        identity.refresh_from_db()
        self.assertEqual((identity.allowed, identity.reason), (False, "inactive"))
        self.c.patch(f"/api/staff/{pk}/", {"is_active": True}, format="json")
        identity.refresh_from_db()
        self.assertTrue(identity.allowed)
        self.assertEqual(self.c.delete(f"/api/staff/{pk}/").status_code, 204)
        identity.refresh_from_db()
        self.assertEqual((identity.allowed, identity.reason, identity.staff_id), (False, "deleted", None))
        listed = self.c.get("/api/door/identities/").json()
        self.assertNotIn(identity.id, [i["id"] for i in listed.get("results", listed)])

    def test_an_older_account_is_enrolled_when_consent_is_added(self):
        old = User.objects.create(username="old1", role="employee_trainer", tenant=self.br.tenant)
        self.assertIsNone(old.machine_id)
        r = self.c.patch(f"/api/staff/{old.id}/", {"biometric_consent": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsNotNone(r.json()["machine_id"])
        self.assertTrue(DoorIdentity.objects.get(staff=old).allowed)

    def test_a_manager_consents_for_themselves_and_gets_a_door_id(self):
        me = self.br.manager
        r = self.c.patch(f"/api/staff/{me.id}/", {"biometric_consent": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        identity = DoorIdentity.objects.get(staff=me)
        self.assertEqual((identity.person_type, identity.allowed, identity.machine_id),
                         ("manager", True, r.json()["machine_id"]))
        today = timezone.localdate().isoformat()
        report = self.c.get(f"/api/reports/detail/attendance/?from={today}&to={today}").json()
        tables = {t["title"]: t["rows"] for t in report["tables"]}
        self.assertIn(identity.machine_id, [x["machine"] for x in tables["Manager attendance"]])

    def test_nobody_else_in_the_branch_can_consent_for_a_manager(self):
        other = User.objects.create(username="mgr2", role="manager", tenant=self.br.tenant)
        r = self.c.patch(f"/api/staff/{other.id}/", {"biometric_consent": True}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        other.refresh_from_db()
        self.assertIsNone(other.machine_id)

    def test_the_daily_refresh_includes_staff(self):
        pk = self.create(biometric_consent=True).json()["id"]
        DoorIdentity.objects.filter(staff_id=pk).update(allowed=False)
        door.refresh_all(self.br.tenant)
        self.assertTrue(DoorIdentity.objects.get(staff_id=pk).allowed)

    def test_attendance_is_reported_per_trainer(self):
        made = self.create(biometric_consent=True).json()
        device = DoorDevice(tenant=self.br.tenant, name="Front", serial="S-staff")
        device.set_token()
        device.save()
        now = timezone.now()
        for at in (now, now - timedelta(minutes=5)):  # two scans on one day count once
            DoorEvent.objects.create(tenant=self.br.tenant, device=device, machine_id=made["machine_id"],
                                     person_type="employee_trainer", display_name="Sam", result="allow", occurred_at=at)
        today = timezone.localdate().isoformat()
        r = self.c.get(f"/api/reports/detail/attendance/?from={today}&to={today}")
        self.assertEqual(r.status_code, 200, r.content)
        tables = {t["title"]: t["rows"] for t in r.json()["tables"]}
        row = next(x for x in tables["Trainer attendance"] if x["machine"] == made["machine_id"])
        self.assertEqual((row["days"], row["rate"]), (1, "100%"))
        self.assertIn("Reception attendance", tables)
