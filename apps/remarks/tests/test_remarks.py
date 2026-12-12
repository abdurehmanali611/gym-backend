from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.classes.models import ClassSession, ClassTemplate
from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.notifications.models import Notification
from apps.remarks.models import SessionOutcome
from apps.workouts.models import ProgressEntry


class Base(TestCase):
    def setUp(self):
        self.br = Branch()
        self.br.tenant.modules = ["memberships", "classes"]
        self.br.tenant.save()
        self.t1 = make_user("trainer1", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.t2 = make_user("trainer2", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.m1, _ = make_member(self.br, "0911000001", name="Abel", login=False)
        self.m1.assigned_trainer = self.t1
        self.m1.save()
        self.mgr, self.rec = client_for(self.br.manager), client_for(self.br.receptionist)
        self.tc1, self.tc2 = client_for(self.t1), client_for(self.t2)

    def session(self, trainer, days=-1, template=None, name="Spin", **kw):
        start = timezone.now() + timedelta(days=days)
        return ClassSession.objects.create(tenant=self.br.tenant, name=name, trainer=trainer, template=template,
                                           starts_at=start, ends_at=start + timedelta(hours=1), **kw)

    def span(self):
        today = timezone.localdate()
        return f"from={today - timedelta(days=10)}&to={today + timedelta(days=1)}"


class Outcomes(Base):
    def test_reception_marks_past_events_and_classes(self):
        template = ClassTemplate.objects.create(tenant=self.br.tenant, name="Yoga", weekday=0, start_time="18:00")
        event = self.session(self.t1)
        klass = self.session(self.t2, -2, template, "Yoga")
        self.session(self.t1, 2)  # not over yet
        self.session(None, -3)  # nobody to judge
        self.session(self.t1, -4, status="cancelled")
        got = self.rec.get(f"/api/remarks/outcomes/?{self.span()}").json()
        self.assertEqual([(r["session"], r["kind"]) for r in got["results"]], [(event.id, "event"), (klass.id, "class")])
        self.assertEqual(got["summary"], {"pending": 2, "done": 0, "not_done": 0})

        url = f"/api/remarks/outcomes/{event.id}/"
        self.assertEqual(self.rec.put(url, {"done": False}, format="json").status_code, 400)
        self.assertEqual(self.rec.put(url, {"done": False, "reason": "  "}, format="json").status_code, 400)
        r = self.rec.put(url, {"done": False, "reason": "Trainer was late"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["outcome"]["reason"], "Trainer was late")
        self.assertTrue(Notification.objects.filter(user=self.t1, kind="outcome_marked").exists())
        r = self.rec.put(url, {"done": True}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_marked"), r.content)
        self.assertFalse(SessionOutcome.objects.get(session=event).done)
        r = self.rec.put(f"/api/remarks/outcomes/{klass.id}/", {"done": True, "reason": "ignored"}, format="json")
        self.assertEqual((r.json()["outcome"]["done"], r.json()["outcome"]["reason"]), (True, ""))

    def test_who_may_and_what_may_be_marked(self):
        past, future, nobody = self.session(self.t1), self.session(self.t1, 2), self.session(None, -2)
        for c in (self.mgr, self.tc1):
            self.assertEqual(c.put(f"/api/remarks/outcomes/{past.id}/", {"done": True}, format="json").status_code, 403)
        for s in (future, nobody):
            self.assertEqual(self.rec.put(f"/api/remarks/outcomes/{s.id}/", {"done": True}, format="json").status_code, 400)
        other = Branch("Other", "1000000002")
        r = client_for(other.receptionist).put(f"/api/remarks/outcomes/{past.id}/", {"done": True}, format="json")
        self.assertIn(r.status_code, (403, 404))  # 403: that branch has no classes module
        self.assertEqual(self.mgr.get("/api/remarks/outcomes/").status_code, 200)
        self.assertEqual(self.tc1.get("/api/remarks/outcomes/").status_code, 403)


class Reviews(Base):
    def plan(self):
        r = self.tc1.post("/api/workout-plans/", {"member": self.m1.id, "title": "Strength", "days": [
            {"day": "Monday", "name": "Push", "exercises": [{"name": "Bench"}]}]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_send_back_then_an_edit_returns_it_to_pending(self):
        plan = self.plan()
        self.assertEqual(plan["review_status"], "pending")
        url = f"/api/remarks/reviews/plan/{plan['id']}/"
        self.assertEqual(self.rec.post(url, {"decision": "sent_back"}, format="json").status_code, 400)
        r = self.rec.post(url, {"decision": "sent_back", "comment": "Add a warm-up"}, format="json")
        self.assertEqual((r.status_code, r.json()["status"]), (200, "sent_back"), r.content)
        again = self.rec.post(url, {"decision": "accepted"}, format="json")
        self.assertEqual((again.status_code, again.json()["code"]), (409, "already_reviewed"), again.content)
        mine = f"/api/workout-plans/{plan['id']}/"
        self.assertEqual(self.tc1.get(mine).json()["review_comment"], "Add a warm-up")
        # switching it off is not a revision
        self.assertEqual(self.tc1.patch(mine, {"is_active": False}, format="json").json()["review_status"], "sent_back")
        self.assertEqual(self.tc1.patch(mine, {"notes": "Warm up"}, format="json").json()["review_status"], "pending")
        self.assertEqual(self.rec.post(url, {"decision": "accepted"}, format="json").json()["status"], "accepted")
        r = self.rec.post(url, {"decision": "sent_back", "comment": "No"}, format="json")
        self.assertEqual(r.status_code, 409, r.content)
        got = self.rec.get("/api/remarks/reviews/?kind=plan").json()
        self.assertEqual(got["summary"], {"pending": 0, "accepted": 1, "sent_back": 0})

    def test_progress_by_members_is_not_reviewed_and_manager_only_reads(self):
        own = ProgressEntry.objects.create(tenant=self.br.tenant, member=self.m1, date=timezone.localdate(), weight=80,
                                           recorded_by=None)
        r = self.tc1.post("/api/progress/", {"member": self.m1.id, "weight": "79.0"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        rows = self.mgr.get("/api/remarks/reviews/?kind=progress").json()["results"]
        self.assertEqual([x["id"] for x in rows], [r.json()["id"]])
        url = f"/api/remarks/reviews/progress/{r.json()['id']}/"
        self.assertEqual(self.mgr.post(url, {"decision": "accepted"}, format="json").status_code, 403)
        self.assertEqual(self.tc1.post(url, {"decision": "accepted"}, format="json").status_code, 403)
        r = self.rec.post(f"/api/remarks/reviews/progress/{own.id}/", {"decision": "accepted"}, format="json")
        self.assertEqual(r.status_code, 404)


class FeedbackAndReport(Base):
    def test_feedback_report_activity_and_the_trainers_side(self):
        event = self.session(self.t1)
        self.rec.put(f"/api/remarks/outcomes/{event.id}/", {"done": False, "reason": "Cancelled late"}, format="json")
        r = self.rec.post("/api/remarks/feedback/", {"trainer": self.t1.id, "message": "Well done"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        bad = self.rec.post("/api/remarks/feedback/", {"trainer": self.br.manager.id, "message": "x"}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.mgr.post("/api/remarks/feedback/", {"trainer": self.t1.id, "message": "x"},
                                       format="json").status_code, 403)

        report = self.mgr.get(f"/api/remarks/report/?{self.span()}&trainer={self.t1.id}").json()
        row = report["trainers"][0]
        self.assertEqual((row["events"]["not_done"], row["classes"]["not_done"], row["feedback"]), (1, 0, 1))
        self.assertEqual(report["not_done"][0]["reason"], "Cancelled late")
        activity = self.mgr.get(f"/api/remarks/activity/?{self.span()}").json()["results"]
        self.assertEqual(sorted(a["type"] for a in activity), ["feedback", "outcome"])

        mine = self.tc1.get("/api/trainer/remarks/").json()
        self.assertEqual((mine["unacknowledged"], len(mine["outcomes"]), len(mine["feedback"])), (2, 1, 1))
        fid = mine["feedback"][0]["id"]
        self.assertEqual(self.tc2.post(f"/api/trainer/remarks/feedback/{fid}/acknowledge/").status_code, 404)
        self.assertEqual(self.tc1.post(f"/api/trainer/remarks/feedback/{fid}/acknowledge/").status_code, 200)
        self.assertEqual(self.tc1.get("/api/trainer/remarks/?unacknowledged=1").json()["unacknowledged"], 1)
        self.assertEqual(self.tc2.get("/api/trainer/remarks/").json()["unacknowledged"], 0)
        self.assertEqual(self.rec.get("/api/trainer/remarks/").status_code, 403)

    def test_the_trainers_day(self):
        today = timezone.localdate()
        weekday = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][today.weekday()]
        other = "Monday" if weekday != "Monday" else "Tuesday"
        for title, day in (("Today", weekday), ("Not today", other)):
            r = self.tc1.post("/api/workout-plans/", {"member": self.m1.id, "title": title, "days": [
                {"day": day, "name": "Push", "exercises": [{"name": "Bench"}]}]}, format="json")
            self.assertEqual(r.status_code, 201, r.content)
        start = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        ClassSession.objects.create(tenant=self.br.tenant, name="Spin", trainer=self.t1, starts_at=start,
                                    ends_at=start + timedelta(hours=1))
        got = self.tc1.get(f"/api/trainer/day/?date={today}").json()
        self.assertEqual(got["weekday"], weekday)
        self.assertEqual([(s["name"], s["kind"]) for s in got["sessions"]], [("Spin", "event")])
        self.assertEqual([p["title"] for p in got["plans"]], ["Today"])
        self.assertEqual(self.tc2.get("/api/trainer/day/").json()["plans"], [])
