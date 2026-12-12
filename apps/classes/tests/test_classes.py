from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.core import roles as R
from apps.core.tests.helpers import Branch, client_for, make_member, make_user
from apps.classes import services
from apps.classes.models import Booking, ClassSession, ClassTemplate
from apps.notifications.models import Notification


def when(hours=48):
    return timezone.now() + timedelta(hours=hours)


class Base(TestCase):
    def setUp(self):
        self.br = Branch()
        self.br.tenant.modules = ["memberships", "classes"]
        self.br.tenant.save()
        self.trainer = make_user("trainer1", R.EMPLOYEE_TRAINER, self.br.tenant)
        self.mgr = client_for(self.br.manager)

    def session(self, capacity=2, hours=48, **over):
        body = {"name": "Yoga", "starts_at": when(hours).isoformat(), "capacity": capacity,
                "trainer": self.trainer.id}
        body.update(over)
        r = self.mgr.post("/api/class-sessions/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return ClassSession.objects.get(pk=r.json()["id"])


class StaffCrud(Base):
    def test_only_the_manager_creates_classes(self):
        self.session()
        r = client_for(self.br.receptionist).post("/api/class-sessions/", {
            "name": "Spin", "starts_at": when().isoformat(), "capacity": 5}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        r = client_for(self.trainer).post("/api/class-sessions/", {
            "name": "X", "starts_at": when().isoformat()}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_module_must_be_subscribed(self):
        self.br.tenant.modules = ["memberships"]
        self.br.tenant.save()
        r = self.mgr.get("/api/class-sessions/")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "module_disabled")
        _m, user = make_member(self.br)
        r = client_for(user).get("/api/me/classes/")
        self.assertEqual(r.json()["code"], "module_disabled")

    def test_trainer_must_belong_to_the_branch(self):
        other = Branch("Other", "1000000002")
        stranger = make_user("tr2", R.EMPLOYEE_TRAINER, other.tenant)
        r = self.mgr.post("/api/class-sessions/", {"name": "Y", "starts_at": when().isoformat(),
                                                   "trainer": stranger.id}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_tenant_isolation(self):
        s = self.session()
        other = Branch("Other", "1000000002")
        other.tenant.modules = ["memberships", "classes"]
        other.tenant.save()
        self.assertEqual(client_for(other.manager).get(f"/api/class-sessions/{s.id}/").status_code, 404)

    def test_template_generates_weekly_sessions_idempotently(self):
        r = self.mgr.post("/api/class-templates/", {
            "name": "Boxing", "weekday": 2, "start_time": "18:00", "duration_minutes": 45, "capacity": 10, "room": "Studio A",
            "trainer": self.trainer.id}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        tid = r.json()["id"]
        g = self.mgr.post(f"/api/class-templates/{tid}/generate/", {"weeks": 4}, format="json")
        self.assertEqual(g.status_code, 200)
        self.assertGreaterEqual(g.json()["created"], 3)
        again = self.mgr.post(f"/api/class-templates/{tid}/generate/", {"weeks": 4}, format="json")
        self.assertEqual(again.json()["created"], 0)
        s = ClassTemplate.objects.get(pk=tid).sessions.first()
        self.assertEqual(s.starts_at.astimezone(timezone.get_current_timezone()).weekday(), 2)
        self.assertEqual(s.ends_at - s.starts_at, timedelta(minutes=45))
        self.assertEqual(self.mgr.post(f"/api/class-templates/{tid}/generate/", {"weeks": 99},
                                       format="json").status_code, 400)

    def test_template_runs_on_several_days_from_a_start_date_for_some_weeks(self):
        start = timezone.localdate() + timedelta(days=3)
        r = self.mgr.post("/api/class-templates/", {
            "name": "Spin", "weekdays": [4, 0, 2], "start_time": "07:00", "duration_minutes": 60, "capacity": 10,
            "room": "Studio A", "starts_on": start.isoformat(), "weeks": 3}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["weekdays"], r.json()["weekday"]), ([0, 2, 4], 0))
        t = ClassTemplate.objects.get(pk=r.json()["id"])
        tz = timezone.get_current_timezone()
        days = [s.starts_at.astimezone(tz).date() for s in t.sessions.all()]
        self.assertEqual(len(days), 9)
        self.assertEqual({d.weekday() for d in days}, {0, 2, 4})
        self.assertTrue(all(start <= d < start + timedelta(weeks=3) for d in days))
        # A longer run adds only what is missing, even if the time moved too.
        longer = self.mgr.patch(f"/api/class-templates/{t.id}/", {"weeks": 4, "start_time": "08:00"}, format="json")
        self.assertEqual(longer.status_code, 200, longer.content)
        self.assertEqual(t.sessions.count(), 12)

    def ongoing(self, **extra):
        return self.mgr.post("/api/class-templates/", {
            "name": "Daily Burn", "weekdays": [0, 3], "start_time": "07:00", "duration_minutes": 60, "capacity": 10,
            "room": "Studio A", "starts_on": timezone.localdate().isoformat(), "ongoing": True, **extra}, format="json")

    def test_a_template_with_no_end_keeps_eight_weeks_of_sessions(self):
        r = self.ongoing(weeks=4)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["ongoing"], r.json()["weeks"]), (True, None))
        t = ClassTemplate.objects.get(pk=r.json()["id"])
        made = t.sessions.count()
        self.assertIn(made, (15, 16))  # today's class may already have started
        # Time passes: opening the schedule adds the days that came into reach.
        last = t.sessions.order_by("-starts_at").first().starts_at
        ClassTemplate.objects.filter(pk=t.pk).update(filled_until=t.filled_until or timezone.localdate())
        later = timezone.now() + timedelta(weeks=2)
        with mock.patch("django.utils.timezone.now", return_value=later):
            services.top_up_all(t.tenant)
        self.assertEqual(t.sessions.count(), made + 4)
        self.assertGreater(t.sessions.order_by("-starts_at").first().starts_at, last)

    def test_a_deleted_session_of_an_ongoing_class_stays_deleted(self):
        t = ClassTemplate.objects.get(pk=self.ongoing().json()["id"])
        made = t.sessions.count()
        t.sessions.order_by("-starts_at").first().delete()
        self.assertEqual(self.mgr.get("/api/class-sessions/").status_code, 200)
        self.assertEqual(t.sessions.count(), made - 1)

    def test_switching_an_ongoing_class_off_stops_new_sessions(self):
        t = ClassTemplate.objects.get(pk=self.ongoing().json()["id"])
        self.mgr.patch(f"/api/class-templates/{t.id}/", {"is_active": False}, format="json")
        made = t.sessions.count()
        with mock.patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(weeks=3)):
            services.top_up_all(t.tenant)
        self.assertEqual(t.sessions.count(), made)

    def test_template_needs_a_day_and_a_whole_run(self):
        base = {"name": "Spin", "start_time": "07:00", "duration_minutes": 60, "capacity": 10, "room": "Studio A"}
        for extra in ({}, {"weekdays": []}, {"weekdays": [7]}, {"weekdays": [1], "weeks": 2},
                      {"weekdays": [1], "starts_on": timezone.localdate().isoformat()}):
            r = self.mgr.post("/api/class-templates/", {**base, **extra}, format="json")
            self.assertEqual(r.status_code, 400, (extra, r.content))

    def test_trainer_changes_only_own_sessions_and_sees_own_schedule(self):
        mine = self.session()
        theirs = self.session(trainer=None)
        c = client_for(self.trainer)
        self.assertEqual(c.patch(f"/api/class-sessions/{mine.id}/", {"room": "A"}, format="json").status_code, 200)
        self.assertEqual(c.patch(f"/api/class-sessions/{theirs.id}/", {"room": "A"}, format="json").status_code, 403)
        r = c.get("/api/trainer/schedule/")
        self.assertEqual([s["id"] for s in r.json()["results"]], [mine.id])


class Booking_(Base):
    def setUp(self):
        super().setUp()
        self.m1, self.u1 = make_member(self.br, "0911000001")
        self.m2, self.u2 = make_member(self.br, "0911000002")
        self.m3, self.u3 = make_member(self.br, "0911000003")

    def book(self, user, session):
        return client_for(user).post(f"/api/me/classes/{session.id}/book/", {}, format="json")

    def test_member_browses_books_and_sees_booking(self):
        s = self.session()
        r = client_for(self.u1).get("/api/me/classes/")
        self.assertEqual(r.json()["results"][0]["seats_left"], 2)
        b = self.book(self.u1, s)
        self.assertEqual(b.status_code, 201, b.content)
        self.assertEqual(b.json()["booking"]["status"], "booked")
        self.assertEqual(b.json()["session"]["seats_left"], 1)
        mine = client_for(self.u1).get("/api/me/bookings/?upcoming=1").json()["results"]
        self.assertEqual([x["status"] for x in mine], ["booked"])

    def test_member_rows_say_whether_they_are_an_event_or_a_class(self):
        template = ClassTemplate.objects.create(tenant=self.br.tenant, name="Boxing", weekday=2, start_time="18:00")
        event, made = self.session(), self.session(hours=72)
        ClassSession.objects.filter(pk=made.pk).update(template=template)
        self.book(self.u1, event)
        self.book(self.u1, made)
        member = client_for(self.u1)
        want = {event.id: (None, "event"), made.id: (template.id, "class")}
        rows = member.get("/api/me/classes/").json()["results"]
        self.assertEqual({x["id"]: (x["template"], x["kind"]) for x in rows}, want)
        mine = [x["session"] for x in member.get("/api/me/bookings/?upcoming=1").json()["results"]]
        self.assertEqual({x["id"]: (x["template"], x["kind"]) for x in mine}, want)

    def test_one_booking_per_member_per_session(self):
        s = self.session()
        self.book(self.u1, s)
        r = self.book(self.u1, s)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "already_booked")
        self.assertEqual(Booking.objects.filter(session=s, member=self.m1).count(), 1)

    def test_full_class_goes_to_waitlist_and_cancel_promotes_the_oldest(self):
        s = self.session(capacity=1)
        self.book(self.u1, s)
        w2 = self.book(self.u2, s).json()["booking"]
        w3 = self.book(self.u3, s).json()["booking"]
        self.assertEqual((w2["status"], w3["status"]), ("waitlist", "waitlist"))
        pos = client_for(self.u3).get("/api/me/classes/").json()["results"][0]["my_booking"]
        self.assertEqual(pos["waitlist_position"], 2)
        r = client_for(self.u1).post(f"/api/me/classes/{s.id}/cancel/", {}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Booking.objects.get(member=self.m2, session=s).status, "booked")
        self.assertEqual(Booking.objects.get(member=self.m3, session=s).status, "waitlist")
        self.assertTrue(Notification.objects.filter(user=self.u2, kind="class_waitlist_promoted").exists())

    def test_cancel_cutoff_applies_to_members_but_not_staff(self):
        s = self.session(hours=1)  # starts in 1 hour; cutoff is 2 hours
        self.book(self.u1, s)
        r = client_for(self.u1).post(f"/api/me/classes/{s.id}/cancel/", {}, format="json")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "cancel_cutoff")
        b = Booking.objects.get(member=self.m1)
        self.assertEqual(self.mgr.post(f"/api/class-bookings/{b.id}/cancel/").status_code, 200)

    def test_waitlisted_member_can_always_leave(self):
        s = self.session(capacity=1, hours=1)
        self.book(self.u1, s)
        self.book(self.u2, s)
        r = client_for(self.u2).post(f"/api/me/classes/{s.id}/cancel/", {}, format="json")
        self.assertEqual(r.status_code, 200)

    def test_rebooking_after_cancel_reuses_the_row(self):
        s = self.session()
        self.book(self.u1, s)
        client_for(self.u1).post(f"/api/me/classes/{s.id}/cancel/", {}, format="json")
        self.assertEqual(self.book(self.u1, s).status_code, 201)
        self.assertEqual(Booking.objects.filter(session=s, member=self.m1).count(), 1)

    def test_only_active_paid_up_members_can_book(self):
        s = self.session()
        self.m1.status = "frozen"
        self.m1.save()
        self.assertEqual(self.book(self.u1, s).json()["code"], "member_not_active")
        # unpaid for two months: blocked
        self.m2.joined_on = timezone.localdate() - timedelta(days=90)
        self.m2.save()
        self.m2.payment_requests.all().delete()
        r = self.book(self.u2, s)
        self.assertEqual(r.status_code, 403, r.content)
        self.assertEqual(r.json()["code"], "payment_overdue")
        # no plan at all
        m4, u4 = make_member(self.br, "0911000004")
        m4.instruction.delete()
        self.assertEqual(self.book(u4, s).json()["code"], "no_payment_plan")

    def test_cannot_book_started_or_cancelled_class_or_other_branch(self):
        s = self.session()
        ClassSession.objects.filter(pk=s.pk).update(starts_at=timezone.now() - timedelta(minutes=5),
                                                    ends_at=timezone.now() + timedelta(minutes=55))
        self.assertEqual(self.book(self.u1, s).json()["code"], "session_started")
        s2 = self.session()
        self.mgr.post(f"/api/class-sessions/{s2.id}/cancel/", {"reason": "sick"}, format="json")
        self.assertEqual(self.book(self.u1, s2).json()["code"], "session_cancelled")
        other = Branch("Other", "1000000002")
        other.tenant.modules = ["memberships", "classes"]
        other.tenant.save()
        _om, ou = make_member(other, "0933000001")
        self.assertEqual(self.book(ou, self.session()).status_code, 404)

    def test_cancelling_a_session_cancels_bookings_and_tells_members(self):
        s = self.session()
        self.book(self.u1, s)
        r = self.mgr.post(f"/api/class-sessions/{s.id}/cancel/", {"reason": "coach ill"}, format="json")
        self.assertEqual(r.json()["status"], "cancelled")
        self.assertEqual(Booking.objects.get(member=self.m1).status, "cancelled")
        self.assertTrue(Notification.objects.filter(user=self.u1, kind="class_cancelled").exists())
        listed = client_for(self.u2).get("/api/me/classes/").json()["results"]
        self.assertEqual(listed, [])

    def test_attendance_marking_by_trainer_and_front_desk(self):
        s = self.session()
        self.book(self.u1, s)
        self.book(self.u2, s)
        bookings = {b.member_id: b for b in Booking.objects.filter(session=s)}
        r = client_for(self.trainer).post(f"/api/class-sessions/{s.id}/attendance/", {
            "marks": [{"booking": bookings[self.m1.id].id, "attended": True}]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Booking.objects.get(member=self.m1).status, "attended")
        r = client_for(self.br.receptionist).post(f"/api/class-sessions/{s.id}/attendance/", {
            "marks": [{"booking": bookings[self.m1.id].id, "attended": False}]}, format="json")
        self.assertEqual(Booking.objects.get(member=self.m1).status, "booked")
        bad = self.mgr.post(f"/api/class-sessions/{s.id}/attendance/", {"marks": [{"booking": 99999, "attended": True}]},
                            format="json")
        self.assertEqual(bad.status_code, 400)
        # another trainer cannot mark someone else's class
        t2 = make_user("trainer2", R.EMPLOYEE_TRAINER, self.br.tenant)
        r = client_for(t2).post(f"/api/class-sessions/{s.id}/attendance/", {"marks": []}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_front_desk_books_a_member_in(self):
        s = self.session()
        r = client_for(self.br.receptionist).post(f"/api/class-sessions/{s.id}/book/", {"member": self.m1.id},
                                                  format="json")
        self.assertEqual(r.status_code, 201, r.content)
        listing = self.mgr.get(f"/api/class-sessions/{s.id}/bookings/").json()
        self.assertEqual(listing[0]["member"], self.m1.id)

    def test_capacity_cannot_drop_below_taken(self):
        s = self.session()
        self.book(self.u1, s)
        self.book(self.u2, s)
        r = self.mgr.patch(f"/api/class-sessions/{s.id}/", {"capacity": 1}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_promotion_fills_all_free_seats_when_capacity_grows(self):
        s = self.session(capacity=1)
        self.book(self.u1, s)
        self.book(self.u2, s)
        self.mgr.patch(f"/api/class-sessions/{s.id}/", {"capacity": 2}, format="json")
        self.assertEqual(Booking.objects.get(member=self.m2).status, "booked")

    def test_staff_cannot_use_member_class_endpoints(self):
        self.assertEqual(client_for(self.br.manager).get("/api/me/classes/").status_code, 404)
