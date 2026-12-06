from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import AuditLog
from apps.core.tests.helpers import Branch, client_for
from apps.door.models import DoorDevice, DoorEvent


class DeleteDevice(TestCase):
    def setUp(self):
        self.br = Branch()
        r = client_for(self.br.manager).post("/api/door/devices/", {"name": "Front", "serial": "SN-1"},
                                             format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.device = DoorDevice.objects.get(pk=r.json()["id"])
        self.token = r.json()["token"]
        self.url = f"/api/door/devices/{self.device.id}/"

    def bridge(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bridge {self.token}")
        return client

    def test_manager_deletes_it_and_the_scans_stay(self):
        DoorEvent.objects.create(tenant=self.br.tenant, device=self.device, machine_id=7, result="allow",
                                 occurred_at=timezone.now())
        self.assertEqual(self.bridge().post("/api/bridge/heartbeat/").status_code, 200)
        self.assertEqual(client_for(self.br.manager).delete(self.url).status_code, 204)
        self.assertFalse(DoorDevice.objects.exists())
        self.assertIsNone(DoorEvent.objects.get().device)
        self.assertEqual(self.bridge().post("/api/bridge/heartbeat/").status_code, 401)
        self.assertTrue(AuditLog.objects.filter(action="door_device.deleted").exists())
        again = client_for(self.br.manager).post("/api/door/devices/", {"name": "Front", "serial": "SN-1"},
                                                 format="json")
        self.assertEqual(again.status_code, 201, again.content)

    def test_receptionist_cannot_delete(self):
        self.assertEqual(client_for(self.br.receptionist).delete(self.url).status_code, 403)
        self.assertTrue(DoorDevice.objects.exists())

    def test_another_branch_cannot_delete(self):
        other = Branch(name="Other", tin="1000000002")
        self.assertEqual(client_for(other.manager).delete(self.url).status_code, 404)
        self.assertTrue(DoorDevice.objects.exists())
