from django.test import TestCase

from apps.accounts.models import Role, User
from apps.core import roles as R
from apps.core.models import AuditLog
from apps.core.tests.helpers import Branch, client_for, make_member, make_user


class DeleteStaffAndRoles(TestCase):
    def setUp(self):
        self.br = Branch()
        self.c = client_for(self.br.manager)
        self.trainer = make_user("coach1", R.EMPLOYEE_TRAINER, self.br.tenant)

    def test_manager_deletes_a_trainer_and_the_records_stay(self):
        member, _ = make_member(self.br, login=False)
        member.assigned_trainer = self.trainer
        member.save(update_fields=["assigned_trainer"])
        r = self.c.delete(f"/api/staff/{self.trainer.id}/")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(User.objects.filter(pk=self.trainer.pk).exists())
        member.refresh_from_db()
        self.assertIsNone(member.assigned_trainer)
        self.assertTrue(AuditLog.objects.filter(action="staff.deleted", tenant=self.br.tenant).exists())

    def test_no_deleting_yourself_or_another_manager(self):
        other = make_user("mgr2", R.MANAGER, self.br.tenant)
        for target in (self.br.manager, other):
            self.assertEqual(self.c.delete(f"/api/staff/{target.id}/").status_code, 403)
            self.assertTrue(User.objects.filter(pk=target.pk).exists())

    def test_no_deleting_across_branches_or_without_permission(self):
        beta = Branch("Beta Gym", "1000000002")
        self.assertEqual(self.c.delete(f"/api/staff/{beta.receptionist.id}/").status_code, 404)
        desk = client_for(self.br.receptionist)
        self.assertEqual(desk.delete(f"/api/staff/{self.trainer.id}/").status_code, 403)
        self.assertEqual(User.objects.filter(pk__in=[beta.receptionist.pk, self.trainer.pk]).count(), 2)

    def test_deleting_a_role_keeps_its_people(self):
        role = Role.objects.create(tenant=self.br.tenant, name="Junior desk", base_role=R.RECEPTIONIST)
        self.br.receptionist.custom_role = role
        self.br.receptionist.save(update_fields=["custom_role"])
        self.assertEqual(self.c.delete(f"/api/roles/{role.id}/").status_code, 204)
        self.br.receptionist.refresh_from_db()
        self.assertIsNone(self.br.receptionist.custom_role)
        row = AuditLog.objects.get(action="role.deleted")
        self.assertEqual(row.detail["people"], 1)
