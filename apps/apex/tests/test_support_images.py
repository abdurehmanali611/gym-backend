from django.test import TestCase
from rest_framework.test import APIClient

from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_user

PIC = "https://res.cloudinary.com/demo/image/upload/a.jpg"


class SupportImages(TestCase):
    def setUp(self):
        self.br = Branch()
        self.c = client_for(self.br.manager)
        self.apex = client_for(make_user("apex1", R.APEX_ADMIN))

    def test_images_travel_both_ways(self):
        r = self.c.post("/api/support/threads/", {"subject": "Door", "images": [PIC] * 5}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        tid = r.json()["id"]
        self.assertEqual(r.json()["last_message"]["body"], "Sent 5 images")
        r = self.apex.post(f"/api/support/threads/{tid}/messages/", {"body": "Try this", "images": [PIC]},
                           format="json")
        self.assertEqual(r.status_code, 201, r.content)
        rows = self.c.get(f"/api/support/threads/{tid}/messages/").json()
        rows = rows if isinstance(rows, list) else rows["results"]
        self.assertEqual([len(m["images"]) for m in rows], [5, 1])

    def test_limits(self):
        tid = self.c.post("/api/support/threads/", {"subject": "Hi", "body": "Hello"}, format="json").json()["id"]
        url = f"/api/support/threads/{tid}/messages/"
        for bad in ({"images": [PIC] * 6}, {"images": ["javascript:alert(1)"]}, {"images": "x"}, {}):
            self.assertEqual(self.c.post(url, bad, format="json").status_code, 400, bad)
