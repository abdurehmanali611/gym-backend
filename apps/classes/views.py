from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.generics import ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.accounts.models import User
from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission, effective_base_role, ensure_tenant_module, user_can
from apps.core.tenancy import TenantContextMixin
from apps.members.models import Member

from . import runs, services
from .models import Booking, ClassSession, ClassTemplate
from .serializers import (AttendanceSerializer, BookingSerializer, MyBookingSerializer, MySessionSerializer,
                          AssignSerializer, RunSerializer, SessionSerializer, TemplateSerializer)


def _is_trainer(user) -> bool:
    return effective_base_role(user) == R.EMPLOYEE_TRAINER


def _clash_response(clash: services.TrainerClash) -> Response:
    return Response(clash.body(), status=status.HTTP_409_CONFLICT)


class TemplateViewSet(TenantContextMixin, viewsets.ModelViewSet):
    """Weekly recurring classes. `POST .../{id}/generate/ {weeks}` creates the sessions."""

    module = "classes"
    tenant_module = "classes"
    permission_classes = [ModulePermission]
    serializer_class = TemplateSerializer
    queryset = ClassTemplate.objects.select_related("trainer").prefetch_related("co_trainers")
    perm_map = {"generate": "create"}

    def perform_create(self, serializer):
        ahead = serializer.validated_data.pop("generate_weeks", None)
        obj = serializer.save(tenant=self.get_request_tenant())
        if obj.starts_on:
            self._fill(obj)
        elif ahead:
            self._clashes = sum(bool(s.left_off) for s in services.generate_sessions(obj, ahead))
        record(self.request.user, "class_template.created", tenant=obj.tenant, entity="class_template",
               entity_id=obj.id)

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        response.data["clashes"] = getattr(self, "_clashes", 0)
        return response

    def perform_update(self, serializer):
        serializer.validated_data.pop("generate_weeks", None)
        before = self._schedule(serializer.instance)
        obj = serializer.save()
        # New days or a longer run get their sessions; ones already made are left as they are.
        if obj.starts_on and obj.is_active and self._schedule(obj) != before:
            self._fill(obj)

    def update(self, request, *args, **kwargs):
        response = super().update(request, *args, **kwargs)
        response.data["clashes"] = getattr(self, "_clashes", 0)
        return response

    @staticmethod
    def _schedule(t):
        return (t.days, t.starts_on, t.weeks, t.ongoing)

    def _fill(self, t):
        """Make the sessions of the template's own run, or the coming weeks of one with no end."""
        made = (services.top_up(t, again=True) if t.ongoing
                else services.generate_sessions(t, t.weeks, start=t.starts_on))
        self._clashes = sum(bool(s.left_off) for s in made)

    @action(detail=True, methods=["post"])
    def generate(self, request, pk=None):
        template = self.get_object()
        try:
            weeks = int(request.data.get("weeks", 4))
        except (TypeError, ValueError):
            raise ValidationError({"weeks": "Use a number from 1 to 26."})
        if not 1 <= weeks <= 26:
            raise ValidationError({"weeks": "Use a number from 1 to 26."})
        made = services.generate_sessions(template, weeks)
        return Response({"created": len(made), "clashes": sum(bool(s.left_off) for s in made),
                         "sessions": SessionSerializer(
            made, many=True, context=self.get_serializer_context()).data})


class SessionViewSet(TenantContextMixin, viewsets.ModelViewSet):
    """Class sessions. Employee trainers see all of them but only change their own."""

    def list(self, request, *args, **kwargs):
        services.top_up_all(self.get_request_tenant())
        return super().list(request, *args, **kwargs)

    module = "classes"
    tenant_module = "classes"
    permission_classes = [ModulePermission]
    serializer_class = SessionSerializer
    queryset = ClassSession.objects.select_related("trainer").prefetch_related("bookings", "co_trainers")
    perm_map = {"cancel": "edit", "bookings": "view", "attendance": "edit", "book": "edit", "merge": "create",
                "run": "create", "edit_run": "edit", "assign_trainers": "edit"}

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        try:
            if p.get("from"):
                qs = qs.filter(starts_at__date__gte=date.fromisoformat(p["from"]))
            if p.get("to"):
                qs = qs.filter(starts_at__date__lte=date.fromisoformat(p["to"]))
        except ValueError:
            raise ValidationError("Use dates like 2026-03-31.")
        if p.get("trainer"):
            if not p["trainer"].isdigit():
                raise ValidationError({"trainer": "Use a trainer's number."})
            qs = qs.filter(services.led_by([int(p["trainer"])])).distinct()
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        return qs

    def get_object(self):
        obj = super().get_object()
        writing = self.request.method not in ("GET", "HEAD", "OPTIONS")
        if writing and self.action != "book" and _is_trainer(self.request.user) \
                and self.request.user.id not in [u.id for u in obj.all_trainers]:
            raise PermissionDenied("You can only change your own events and classes.")
        return obj

    @transaction.atomic
    def perform_create(self, serializer):
        tenant, data = self.get_request_tenant(), serializer.validated_data
        services.assert_trainers_free(tenant, self._people(data), data["starts_at"], data["ends_at"])
        obj = serializer.save(tenant=tenant)
        record(self.request.user, "class_session.created", tenant=obj.tenant, entity="class_session",
               entity_id=obj.id)

    @staticmethod
    def _people(data, session=None) -> list:
        """The trainers a save would leave on the session."""
        if "trainer" not in data:
            return session.all_trainers if session else []
        return ([data["trainer"]] if data["trainer"] else []) + list(data.get("co_trainers", []))

    @transaction.atomic
    def perform_update(self, serializer):
        old, data = serializer.instance, serializer.validated_data
        people = self._people(data, old)
        starts, ends = data.get("starts_at", old.starts_at), data.get("ends_at") or old.ends_at
        # Only a change of time or trainers can make a clash; other edits never get stuck on an old one.
        moved = (starts, ends) != (old.starts_at, old.ends_at)
        if old.status == ClassSession.Status.SCHEDULED and (
                moved or {u.id for u in people} != {u.id for u in old.all_trainers}):
            services.assert_trainers_free(old.tenant, people, starts, ends, [old.id])
        obj = serializer.save()
        services.promote_waitlist(obj)  # a bigger capacity frees seats for the waitlist

    def create(self, request, *args, **kwargs):
        if _is_trainer(request.user):
            raise PermissionDenied("Trainers cannot create events.")
        try:
            return super().create(request, *args, **kwargs)
        except services.TrainerClash as clash:
            return _clash_response(clash)

    def update(self, request, *args, **kwargs):
        try:
            return super().update(request, *args, **kwargs)
        except services.TrainerClash as clash:
            return _clash_response(clash)

    @action(detail=False, methods=["post"])
    def merge(self, request):
        """Merge a new or edited session with the ones it clashes with. Body: the session's fields,
        `into` [ids to merge with] and, when editing, `session` (its id)."""
        if _is_trainer(request.user):
            raise PermissionDenied("Trainers cannot merge events.")
        tenant = self.get_request_tenant()
        into = request.data.get("into")
        if not isinstance(into, list) or not into or not all(isinstance(i, int) for i in into):
            raise ValidationError({"into": "Choose what to merge with."})
        source = None
        if request.data.get("session"):
            source = ClassSession.objects.filter(tenant=tenant, pk=request.data["session"], status="scheduled").first()
            if source is None:
                raise ValidationError({"session": "That event is no longer scheduled."})
        ser = self.get_serializer(source, data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            kept = services.merge_sessions(tenant, into, ser.validated_data,
                                           self._people(ser.validated_data, source), source)
        except services.TrainerClash as clash:
            return _clash_response(clash)
        record(request.user, "class_session.merged", tenant=tenant, entity="class_session", entity_id=kept.id,
               merged=len(into) + 1)
        return Response(self.get_serializer(self.get_queryset().model.objects.get(pk=kept.pk)).data)

    @action(detail=True, methods=["post"], url_path="assign-trainers")
    def assign_trainers(self, request, pk=None):
        """Put trainers on a class that has none, on every day of its run still to come. The reception does this
        for classes the manager left open; changing trainers already there is the manager's."""
        session = self.get_object()
        if session.all_trainers and not user_can(request.user, "classes", R.CREATE):
            raise ValidationError(f"This {services.label(session)} already has a trainer. The manager changes it.")
        ser = AssignSerializer(data=request.data, context={**self.get_serializer_context(), "tenant": session.tenant})
        ser.is_valid(raise_exception=True)
        try:
            days = self._assign(session, ser.validated_data["trainers"])
        except services.TrainerClash as clash:
            return _clash_response(clash)
        record(request.user, "class_session.trainers_assigned", tenant=session.tenant, entity="class_session",
               entity_id=session.id, days=days)
        return Response(self.get_serializer(self.get_queryset().get(pk=session.pk)).data)

    @transaction.atomic
    def _assign(self, session, people) -> int:
        now = timezone.now()
        days = [s for s in runs.run_of(session) if s.starts_at > now and s.status == ClassSession.Status.SCHEDULED]
        if not days:
            raise ValidationError(f"This {services.label(session)} is over or cancelled, so there is nobody to assign.")
        for day in days:
            services.assert_trainers_free(session.tenant, people, day.starts_at, day.ends_at, [day.id])
        for day in days:
            day.trainer, rest = people[0], people[1:]
            day.save(update_fields=["trainer"])
            day.co_trainers.set(rest)
        return len(days)

    @action(detail=False, methods=["post"], url_path="run")
    def run(self, request):
        """Schedule a class every day from `from_date` to `to_date`. `into` merges with clashing classes."""
        return self._save_run(request, None)

    @action(detail=True, methods=["put"], url_path="run")
    def edit_run(self, request, pk=None):
        """Change the whole run this session belongs to; days that already began stay as they were."""
        return self._save_run(request, self.get_object())

    def _save_run(self, request, source):
        if _is_trainer(request.user):
            raise PermissionDenied("Trainers cannot schedule events.")
        tenant = source.tenant if source else self.get_request_tenant()
        ser = RunSerializer(data=request.data, context={**self.get_serializer_context(), "tenant": tenant})
        ser.is_valid(raise_exception=True)
        data = dict(ser.validated_data)
        dates = {k: data.pop(k) for k in ("from_date", "to_date", "start_time", "end_time")}
        people, into = data.pop("trainers"), data.pop("into")

        def may_delete():
            if not user_can(request.user, "classes", R.DELETE):
                raise PermissionDenied("Your role cannot remove days from an event. Keep all its dates.")

        try:
            done = runs.save_run(tenant, source=source, fields=data, people=people, into=into,
                                 may_delete=may_delete, **dates)
        except services.TrainerClash as clash:
            return _clash_response(clash)
        first = done["sessions"][0] if done["sessions"] else source
        what = "class_session.merged" if done["merged"] else "class_session.updated" if source \
            else "class_session.created"
        record(request.user, what, tenant=tenant, entity="class_session", entity_id=first.id,
               days=done["saved"] + done["merged"], removed=done["removed"])
        return Response({"saved": done["saved"], "merged": done["merged"], "removed": done["removed"]},
                        status=status.HTTP_200_OK if source else status.HTTP_201_CREATED)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        """Delete one day, or with `?scope=run` it and every day of its run still to come."""
        session = self.get_object()
        doomed = [session]
        if request.query_params.get("scope") == "run":
            now = timezone.now()
            doomed += [s for s in runs.run_of(session) if s.id != session.id and s.starts_at > now]
        tenant, entity_id, name = session.tenant, session.id, session.name
        n = runs.delete_sessions(doomed)
        record(request.user, "class_session.deleted", tenant=tenant, entity="class_session", entity_id=entity_id,
               name=name, days=n)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        session = self.get_object()
        if session.status == ClassSession.Status.CANCELLED:
            raise ValidationError(f"This {services.label(session)} is already cancelled.")
        n = services.cancel_session(session, str(request.data.get("reason", ""))[:200])
        record(request.user, "class_session.cancelled", tenant=session.tenant, entity="class_session",
               entity_id=session.id, bookings=n)
        return Response(SessionSerializer(session, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["get"])
    def bookings(self, request, pk=None):
        session = self.get_object()
        qs = session.bookings.select_related("member", "session")
        if request.query_params.get("status"):
            qs = qs.filter(status=request.query_params["status"])
        return Response(BookingSerializer(qs, many=True).data)

    @action(detail=True, methods=["post"])
    def attendance(self, request, pk=None):
        """Body {marks:[{booking, attended}]}."""
        session = self.get_object()
        ser = AttendanceSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        n = services.mark_attendance(session, ser.validated_data["marks"])
        record(request.user, "class_session.attendance", tenant=session.tenant, entity="class_session",
               entity_id=session.id, marked=n)
        return Response({"marked": n, "bookings": BookingSerializer(
            session.bookings.select_related("member", "session"), many=True).data})

    @action(detail=True, methods=["post"])
    def book(self, request, pk=None):
        """The front desk books a member in. Body {member}."""
        session = self.get_object()
        member = Member.objects.filter(pk=request.data.get("member"), tenant=session.tenant).first()
        if member is None:
            raise ValidationError({"member": "Unknown member for this branch."})
        booking = services.book(session, member, by=request.user)
        return Response(BookingSerializer(booking).data, status=status.HTTP_201_CREATED)


class BookingViewSet(TenantContextMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                     viewsets.GenericViewSet):
    module = "classes"
    tenant_module = "classes"
    permission_classes = [ModulePermission]
    serializer_class = BookingSerializer
    queryset = Booking.objects.select_related("member", "session")
    perm_map = {"cancel": "edit"}

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        for key in ("session", "member", "status"):
            if p.get(key):
                qs = qs.filter(**{key if key != "status" else "status": p[key]})
        return qs

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        booking = services.cancel(self.get_object(), by_member=False)
        return Response(BookingSerializer(booking).data)


# --- employee trainer portal ---------------------------------------------------------


class TrainerScheduleView(ListAPIView):
    """`GET /trainer/schedule/?from=&to=` — the signed-in trainer's own classes (default: next 14 days)."""

    permission_classes = [ModulePermission]
    module = "classes"
    tenant_module = "classes"
    serializer_class = SessionSerializer

    def get_queryset(self):
        p = self.request.query_params
        try:
            start = date.fromisoformat(p["from"]) if p.get("from") else timezone.localdate()
            end = date.fromisoformat(p["to"]) if p.get("to") else start + timedelta(days=14)
        except ValueError:
            raise ValidationError("Use dates like 2026-03-31.")
        services.top_up_all(self.request.user.tenant)
        return ClassSession.objects.filter(services.led_by([self.request.user.id]),
                                           tenant_id=self.request.user.tenant_id,
                                           starts_at__date__gte=start, starts_at__date__lte=end) \
            .distinct().select_related("trainer").prefetch_related("bookings", "co_trainers")

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["tenant"] = self.request.user.tenant
        return ctx


# --- gym-client ---------------------------------------------------------------------


def _my_member(request) -> Member:
    user = request.user
    member = getattr(user, "member_profile", None)
    if member is None or user.role != R.MEMBER:
        raise NotFound("No member profile is linked to this login.")
    ensure_tenant_module(user, "classes")
    return member


class MyClassViewSet(viewsets.GenericViewSet):
    """Browse, book and cancel. `{id}` is the session id."""

    permission_classes = [IsAuthenticated]
    serializer_class = MySessionSerializer

    def get_queryset(self):
        member = _my_member(self.request)
        services.top_up_all(member.tenant)
        return ClassSession.objects.filter(tenant=member.tenant).select_related("trainer") \
            .prefetch_related("bookings")

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["member"] = _my_member(self.request)
        return ctx

    def list(self, request):
        p = request.query_params
        try:
            start = date.fromisoformat(p["from"]) if p.get("from") else timezone.localdate()
            end = date.fromisoformat(p["to"]) if p.get("to") else start + timedelta(days=14)
        except ValueError:
            raise ValidationError("Use dates like 2026-03-31.")
        qs = self.get_queryset().filter(status="scheduled", starts_at__gte=timezone.now(),
                                        starts_at__date__gte=start, starts_at__date__lte=end)
        page = self.paginate_queryset(qs)
        ser = self.get_serializer(page, many=True)
        return self.get_paginated_response(ser.data)

    def retrieve(self, request, pk=None):
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=["post"])
    def book(self, request, pk=None):
        member = _my_member(request)
        session = self.get_object()
        booking = services.book(session, member, by=request.user)
        record(request.user, "class_booking.created", tenant=member.tenant, entity="booking",
               entity_id=booking.id, status=booking.status)
        session = self.get_queryset().get(pk=session.pk)
        return Response({"booking": {"id": booking.id, "status": booking.status},
                         "session": self.get_serializer(session).data}, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        member = _my_member(request)
        session = self.get_object()
        booking = Booking.objects.filter(session=session, member=member).exclude(status="cancelled").first()
        if booking is None:
            raise NotFound(f"You have no booking for this {services.label(session)}.")
        services.cancel(booking, by_member=True)
        record(request.user, "class_booking.cancelled", tenant=member.tenant, entity="booking",
               entity_id=booking.id)
        session = self.get_queryset().get(pk=session.pk)
        return Response({"session": self.get_serializer(session).data})


class MyBookingsView(ListAPIView):
    """`GET /me/bookings/?upcoming=1`."""

    permission_classes = [IsAuthenticated]
    serializer_class = MyBookingSerializer

    def get_queryset(self):
        member = _my_member(self.request)
        qs = Booking.objects.filter(member=member).select_related("session__trainer") \
            .prefetch_related("session__bookings").order_by("-session__starts_at")
        if self.request.query_params.get("upcoming") in ("1", "true"):
            qs = qs.filter(session__starts_at__gte=timezone.now()).exclude(status="cancelled") \
                .order_by("session__starts_at")
        return qs

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["member"] = _my_member(self.request)
        return ctx
