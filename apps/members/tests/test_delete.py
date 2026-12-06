from django.test import TestCase

from apps.accounts.models import User
from apps.core import roles as R
from apps.core.models import AuditLog
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.door.models import DoorIdentity
from apps.members.models import Member
from apps.payments.models import PaymentInstruction, PaymentRequest


class DeleteMember(TestCase):
    def setUp(self):
        self.br = Branch()
        self.member, self.login = make_member(self.br, name="Abel Tesfaye")
        self.url = f"/api/members/{self.member.id}/"
        self.desk = client_for(self.br.receptionist)

    def test_gone_from_the_lists_but_the_money_stays(self):
        paid = PaymentRequest.objects.get(member=self.member, status="approved")
        r = self.desk.delete(self.url)
        self.assertEqual(r.status_code, 204, r.content)
        self.assertEqual(self.desk.get("/api/members/").json()["count"], 0)
        self.assertEqual(self.desk.get(self.url).status_code, 404)
        paid.refresh_from_db()
        self.assertEqual(paid.member.full_name, "Abel Tesfaye")
        self.assertFalse(PaymentInstruction.objects.exists())
        self.assertFalse(User.objects.filter(pk=self.login.pk).exists())
        identity = DoorIdentity.objects.get(machine_id=self.member.machine_id)
        self.assertEqual((identity.allowed, identity.reason), (False, "deleted"))
        self.assertEqual(self.desk.get("/api/door/identities/").json()["count"], 0)
        self.assertTrue(AuditLog.objects.filter(action="member.deleted").exists())

    def test_phone_is_free_again_and_the_machine_id_is_not(self):
        self.assertEqual(self.desk.delete(self.url).status_code, 204)
        again, _ = make_member(self.br)
        self.assertGreater(again.machine_id, self.member.machine_id)
        self.assertEqual(Member.everyone.count(), 2)

    def test_manager_may_delete_and_a_trainer_may_not(self):
        trainer = make_user("coach1", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.assertEqual(client_for(trainer).delete(self.url).status_code, 403)
        self.assertEqual(client_for(self.br.manager).delete(self.url).status_code, 204)

    def test_another_branch_cannot_delete(self):
        other = Branch(name="Other", tin="1000000002")
        self.assertEqual(client_for(other.receptionist).delete(self.url).status_code, 404)
        self.assertTrue(Member.objects.filter(pk=self.member.pk).exists())

    def test_one_number_written_two_ways_is_still_one_member(self):
        r = self.desk.post("/api/members/", {"full_name": "Twin", "phone": "+251911000001",
                                             "biometric_consent": True}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("phone", r.content.decode())
