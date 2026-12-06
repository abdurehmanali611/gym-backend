from django.test import TestCase

from apps.core.tests.helpers import Branch, client_for
from apps.freelancers.models import FreelanceTrainer
from apps.payments.models import PaymentInstruction

BODY = {"full_name": "Kebede", "phone": "+251922000001", "billing_cycle": "monthly", "amount": "2000",
        "biometric_consent": True}


class EditAndDelete(TestCase):
    def setUp(self):
        self.br = Branch()
        self.desk = client_for(self.br.receptionist)
        self.trainer = self.desk.post("/api/freelancers/", BODY, format="json").json()
        self.url = f"/api/freelancers/{self.trainer['id']}/"

    def test_name_phone_and_fee_can_be_corrected(self):
        r = self.desk.patch(self.url, {"full_name": "Kebede A", "phone": "+251922000009", "amount": "2500"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual((body["full_name"], body["phone"], body["instruction"]["amount"]),
                         ("Kebede A", "+251922000009", "2500.00"))

    def test_the_phone_of_another_trainer_is_refused(self):
        self.desk.post("/api/freelancers/", {**BODY, "full_name": "Abel", "phone": "0933000001"}, format="json")
        r = self.desk.patch(self.url, {"phone": "+251933000001"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_a_frozen_trainer_is_refused_and_asked_nothing_until_reactivated(self):
        frozen = self.desk.patch(self.url, {"status": "inactive"}, format="json")
        self.assertEqual(frozen.status_code, 200, frozen.content)
        row = FreelanceTrainer.objects.get(pk=self.trainer["id"])
        self.assertEqual((row.link_status, row.status), ("active", "inactive"))
        self.assertFalse(row.door_identity.allowed)
        self.assertIsNone(self.desk.get(self.url + "payment-status/").json()["request_id"])
        listed = lambda s: self.desk.get(f"/api/freelancers/?link_status=active&status={s}").json()["count"]
        self.assertEqual((listed("active"), listed("inactive")), (0, 1))
        self.desk.patch(self.url, {"status": "active"}, format="json")
        row = FreelanceTrainer.objects.get(pk=row.pk)
        self.assertEqual(row.status, "active")
        self.assertNotEqual(row.door_identity.reason, "inactive")

    def test_a_removed_trainer_cannot_be_reactivated_by_status(self):
        self.desk.post(self.url + "remove/", {}, format="json")
        r = self.desk.patch(self.url, {"status": "active"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_a_deleted_trainer_leaves_the_lists_and_frees_the_number(self):
        self.assertEqual(self.desk.delete(self.url).status_code, 204)
        self.assertEqual(self.desk.get("/api/freelancers/").json()["count"], 0)
        self.assertEqual(self.desk.get(self.url).status_code, 404)
        gone = FreelanceTrainer.everyone.get(pk=self.trainer["id"])
        self.assertFalse(gone.door_identity.allowed)
        self.assertFalse(PaymentInstruction.objects.filter(freelancer=gone).exists())
        again = self.desk.post("/api/freelancers/", BODY, format="json")
        self.assertEqual(again.status_code, 201, again.content)
        self.assertNotEqual(again.json()["machine_id"], self.trainer["machine_id"])
