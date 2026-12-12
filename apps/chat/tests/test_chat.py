from django.test import TestCase

from apps.accounts.models import User
from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.notifications.models import Notification


class Chat(TestCase):
    def setUp(self):
        self.br = Branch()
        self.t1 = make_user("trainer1", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.t2 = make_user("trainer2", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.m1, self.u1 = make_member(self.br, "0911000001", name="Abel")
        self.m2, self.u2 = make_member(self.br, "0911000002", name="Beza")
        self.assign(self.m1, self.t1)
        self.trainer, self.member = client_for(self.t1), client_for(self.u1)

    def assign(self, member, trainer):
        member.assigned_trainer = trainer
        member.save(update_fields=["assigned_trainer"])

    def send(self, client, url, body="Hello"):
        return client.post(url, {"body": body}, format="json")

    def mine(self):
        return f"/api/trainer/chats/{self.m1.id}/messages/"

    def test_both_sides_talk_and_read(self):
        self.assertEqual(self.send(self.trainer, self.mine(), "Ready for today?").status_code, 201)
        self.assertEqual(self.member.get("/api/me/chat/").json()["unread"], 1)
        self.assertEqual(self.member.post("/api/me/chat/read/").status_code, 204)
        self.assertEqual(self.member.get("/api/me/chat/").json()["unread"], 0)
        self.assertEqual(self.send(self.member, "/api/me/chat/messages/", "Yes").status_code, 201)

        row = self.trainer.get("/api/trainer/chats/").json()[0]
        self.assertEqual((row["member"], row["unread"], row["last_message"]["body"]), (self.m1.id, 1, "Yes"))
        lines = self.trainer.get(self.mine()).json()
        self.assertEqual([(x["body"], x["from_member"]) for x in lines], [("Ready for today?", False), ("Yes", True)])
        self.trainer.post(f"/api/trainer/chats/{self.m1.id}/read/")
        self.assertEqual(self.trainer.get("/api/trainer/chats/").json()[0]["unread"], 0)
        self.assertTrue(Notification.objects.filter(user=self.t1, kind="chat_message").exists())
        self.assertTrue(Notification.objects.filter(user=self.u1, kind="chat_message").exists())

    def test_only_the_assigned_trainer_reaches_a_member(self):
        other = client_for(self.t2)
        self.assertEqual(other.get(self.mine()).status_code, 403)
        self.assertEqual(self.send(other, self.mine()).status_code, 403)
        self.assertEqual(client_for(self.br.manager).get("/api/trainer/chats/").status_code, 403)
        stranger = make_user("tr9", R.EMPLOYEE_TRAINER, Branch("Other", "1000000002").tenant)
        self.assertEqual(client_for(stranger).get(self.mine()).status_code, 404)

    def test_a_new_trainer_does_not_see_the_old_conversation(self):
        self.send(self.member, "/api/me/chat/messages/", "Private")
        self.assign(self.m1, self.t2)
        self.assertEqual(client_for(self.t2).get(self.mine()).json(), [])
        fresh = client_for(User.objects.get(pk=self.u1.pk))  # a new request reads the profile again
        self.assertEqual(fresh.get("/api/me/chat/messages/").json(), [])
        self.assertEqual(self.trainer.get("/api/trainer/chats/").json(), [])

    def test_no_trainer_no_chat(self):
        lonely = client_for(self.u2)
        self.assertIsNone(lonely.get("/api/me/chat/").json()["trainer"])
        self.assertEqual(self.send(lonely, "/api/me/chat/messages/").status_code, 403)

    def test_broadcast_reaches_only_my_members(self):
        response = self.send(self.trainer, "/api/trainer/chats/broadcast/", "Class moved")
        self.assertEqual((response.status_code, response.json()["sent"]), (201, 1))
        self.assertEqual(self.trainer.get(self.mine()).json()[0]["body"], "Class moved")
        self.assertFalse(Notification.objects.filter(user=self.u2, kind="chat_message").exists())

    def test_broadcast_to_chosen_members_only(self):
        self.assign(self.m2, self.t1)
        url = "/api/trainer/chats/broadcast/"
        response = self.trainer.post(url, {"body": "Just you", "members": [self.m2.id]}, format="json")
        self.assertEqual((response.status_code, response.json()["sent"]), (201, 1))
        self.assertEqual(self.trainer.get(self.mine()).json(), [])
        self.assign(self.m2, self.t2)
        refused = self.trainer.post(url, {"body": "No", "members": [self.m1.id, self.m2.id]}, format="json")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.trainer.get(self.mine()).json(), [])
        nobody = self.trainer.post(url, {"body": "No", "members": []}, format="json")
        self.assertEqual(nobody.status_code, 400)

    def test_empty_and_oversized_messages_are_refused(self):
        self.assertEqual(self.send(self.trainer, self.mine(), "   ").status_code, 400)
        self.assertEqual(self.send(self.trainer, self.mine(), "x" * 2001).status_code, 400)

    def test_pictures_travel_with_or_without_words(self):
        shots = [f"https://res.cloudinary.com/demo/image/upload/{n}.jpg" for n in range(5)]
        r = self.trainer.post(self.mine(), {"images": shots}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual((r.json()["body"], r.json()["images"]), ("", shots))
        self.assertEqual(self.trainer.get("/api/trainer/chats/").json()[0]["last_message"]["body"], "Sent 5 images")
        self.assertEqual(self.member.get("/api/me/chat/messages/").json()[0]["images"], shots)
        self.assertEqual(self.member.post("/api/me/chat/messages/", {"images": shots[:1]}, format="json").status_code, 201)

        sent = self.trainer.post("/api/trainer/chats/broadcast/", {"body": "Look", "images": shots[:2]}, format="json")
        self.assertEqual(sent.status_code, 201)

    def test_bad_pictures_are_refused(self):
        six = [f"https://example.com/{n}.jpg" for n in range(6)]
        for payload in ({"images": six}, {"images": ["not a link"]}, {"images": []}, {"body": "  "}):
            self.assertEqual(self.trainer.post(self.mine(), payload, format="json").status_code, 400, payload)
