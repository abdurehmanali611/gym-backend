from datetime import datetime, timedelta

from django.db.models import Count, Max, Min
from django.utils import timezone
from rest_framework import serializers

from apps.accounts.models import User
from apps.core import roles as R

from . import runs, services
from .models import Booking, ClassSession, ClassTemplate

TRAINER_ROLES = {R.EMPLOYEE_TRAINER, R.MANAGER}


class _TrainerCheck:
    """`trainers` is the whole list, the first one leading. Writing only `trainer` replaces them all."""

    def get_trainer_name(self, obj):
        return ", ".join(u.display_name for u in obj.all_trainers) or None

    def validate_trainers(self, ids):
        ids = list(dict.fromkeys(ids))
        found = {u.id: u for u in User.objects.filter(pk__in=ids, tenant=self.context["tenant"], role__in=TRAINER_ROLES)}
        if len(found) != len(ids):
            raise serializers.ValidationError("Choose employee trainers of this branch.")
        return [found[i] for i in ids]

    def _take_trainers(self, attrs):
        if "trainers" in attrs:
            people = attrs.pop("trainers")
        elif "trainer" in attrs:
            people = [attrs["trainer"]] if attrs["trainer"] else []
        else:
            return attrs
        attrs["trainer"] = people[0] if people else None
        attrs["co_trainers"] = people[1:]
        return attrs

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["trainers"] = [u.id for u in obj.all_trainers]
        return data

    def validate_trainer(self, user):
        tenant = self.context["tenant"]
        if user is not None and (user.tenant_id != tenant.id or user.role not in TRAINER_ROLES):
            raise serializers.ValidationError("Choose an employee trainer of this branch.")
        return user


class TemplateSerializer(_TrainerCheck, serializers.ModelSerializer):
    room = serializers.CharField(max_length=80)
    trainer_name = serializers.SerializerMethodField()
    trainers = serializers.ListField(child=serializers.IntegerField(), required=False, write_only=True)
    generate_weeks = serializers.IntegerField(write_only=True, required=False, min_value=1, max_value=26)
    weekday = serializers.IntegerField(required=False)
    weekdays = serializers.ListField(child=serializers.IntegerField(min_value=0, max_value=6), required=False,
                                     allow_empty=False)
    weeks = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=52)

    class Meta:
        model = ClassTemplate
        fields = ["id", "name", "description", "trainer", "trainers", "trainer_name", "weekday", "start_time",
                  "duration_minutes", "capacity", "room", "cancel_cutoff_minutes", "is_active",
                  "generate_weeks", "weekdays", "starts_on", "weeks", "ongoing"]

    def validate(self, attrs):
        # Several days may be picked; writing only `weekday` still means that one day.
        if "weekdays" in attrs:
            attrs["weekdays"] = sorted(set(attrs["weekdays"]))
            attrs["weekday"] = attrs["weekdays"][0]
        elif "weekday" in attrs:
            attrs["weekdays"] = [attrs["weekday"]]
        elif self.instance is None:
            raise serializers.ValidationError({"weekdays": "Pick at least one day."})
        starts_on = attrs.get("starts_on", getattr(self.instance, "starts_on", None))
        weeks = attrs.get("weeks", getattr(self.instance, "weeks", None))
        if attrs.get("ongoing", getattr(self.instance, "ongoing", False)):
            if not starts_on:
                raise serializers.ValidationError({"starts_on": "Give the starting date."})
            attrs["weeks"] = None
        elif bool(starts_on) != bool(weeks):
            missing = "weeks" if starts_on else "starts_on"
            raise serializers.ValidationError({missing: "Give both a starting date and a number of weeks."})
        return self._take_trainers(attrs)

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["weekdays"] = obj.days
        return data

    def validate_weekday(self, v):
        if not 0 <= v <= 6:
            raise serializers.ValidationError("Use 0 (Monday) to 6 (Sunday).")
        return v

    def validate_capacity(self, v):
        if v < 1:
            raise serializers.ValidationError("Capacity must be at least 1.")
        return v


class SessionSerializer(_TrainerCheck, serializers.ModelSerializer):
    trainer_name = serializers.SerializerMethodField()
    trainers = serializers.ListField(child=serializers.IntegerField(), required=False, write_only=True)
    booked_count = serializers.SerializerMethodField()
    waitlist_count = serializers.SerializerMethodField()
    seats_left = serializers.SerializerMethodField()
    run = serializers.SerializerMethodField()
    kind = serializers.SerializerMethodField()

    class Meta:
        model = ClassSession
        fields = ["id", "template", "name", "description", "trainer", "trainers", "trainer_name", "starts_at", "ends_at",
                  "capacity", "room", "cancel_cutoff_minutes", "status", "booked_count", "waitlist_count",
                  "seats_left", "run", "kind"]
        read_only_fields = ["id", "template", "status"]
        extra_kwargs = {"ends_at": {"required": False}}

    def get_kind(self, obj):
        """A template makes classes; anything scheduled on its own is an event."""
        return "class" if obj.template_id else "event"

    def get_run(self, obj):
        """The dates this daily class runs over, or null for a single class."""
        if not obj.series:
            return None
        seen = self.context.setdefault("_runs", {})
        if obj.series not in seen:
            got = ClassSession.objects.filter(tenant_id=obj.tenant_id, series=obj.series) \
                .aggregate(first=Min("starts_at"), last=Max("starts_at"), days=Count("id"))
            seen[obj.series] = {"from": timezone.localtime(got["first"]).date().isoformat(),
                                "to": timezone.localtime(got["last"]).date().isoformat(), "days": got["days"]}
        return seen[obj.series]

    def _counts(self, obj):
        if not hasattr(obj, "_counts_cache"):
            rows = list(obj.bookings.all())
            obj._counts_cache = (
                sum(b.status in (Booking.Status.BOOKED, Booking.Status.ATTENDED) for b in rows),
                sum(b.status == Booking.Status.WAITLIST for b in rows))
        return obj._counts_cache

    def get_booked_count(self, obj):
        return self._counts(obj)[0]

    def get_waitlist_count(self, obj):
        return self._counts(obj)[1]

    def get_seats_left(self, obj):
        return max(obj.capacity - self._counts(obj)[0], 0)

    def validate(self, attrs):
        starts = attrs.get("starts_at") or getattr(self.instance, "starts_at", None)
        ends = attrs.get("ends_at") or getattr(self.instance, "ends_at", None)
        if ends is None and starts is not None:
            attrs["ends_at"] = starts + timedelta(hours=1)
        elif starts and ends and ends <= starts:
            raise serializers.ValidationError({"ends_at": "Must be after the start."})
        if attrs.get("capacity") is not None and attrs["capacity"] < 1:
            raise serializers.ValidationError({"capacity": "Capacity must be at least 1."})
        if self.instance and attrs.get("capacity") is not None:
            if attrs["capacity"] < services.taken_seats(self.instance):
                raise serializers.ValidationError({"capacity": "Fewer seats than members already booked."})
        return self._take_trainers(attrs)


class RunSerializer(_TrainerCheck, serializers.Serializer):
    """A class held every day from `from_date` to `to_date`, between `start_time` and `end_time`."""

    name = serializers.CharField(max_length=120)
    description = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    from_date = serializers.DateField()
    to_date = serializers.DateField()
    start_time = serializers.TimeField()
    end_time = serializers.TimeField()
    # Only the trainers may be left out: the reception can assign them later.
    trainers = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    capacity = serializers.IntegerField(min_value=1, default=20)
    room = serializers.CharField(max_length=80)
    cancel_cutoff_minutes = serializers.IntegerField(min_value=0, default=120)
    into = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)

    def validate(self, attrs):
        first, start = attrs["from_date"], attrs["start_time"]
        last = attrs["to_date"]
        if last < first:
            raise serializers.ValidationError({"to_date": "Must be on or after the start date."})
        if (last - first).days >= runs.MAX_DAYS:
            raise serializers.ValidationError({"to_date": "An event can run for one year at most."})
        if attrs["end_time"] <= start:
            raise serializers.ValidationError({"end_time": "Must be after the start time."})
        attrs.setdefault("trainers", [])
        return attrs


class AssignSerializer(_TrainerCheck, serializers.Serializer):
    """Who leads a class that has no trainer yet."""

    trainers = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)


class BookingSerializer(serializers.ModelSerializer):
    member_name = serializers.CharField(source="member.full_name", read_only=True)
    member_phone = serializers.CharField(source="member.phone", read_only=True)
    session_name = serializers.CharField(source="session.name", read_only=True)
    starts_at = serializers.DateTimeField(source="session.starts_at", read_only=True)

    class Meta:
        model = Booking
        fields = ["id", "session", "session_name", "starts_at", "member", "member_name", "member_phone",
                  "status", "waitlisted_at", "cancelled_at", "created_at"]


class AttendanceSerializer(serializers.Serializer):
    class Mark(serializers.Serializer):
        booking = serializers.IntegerField()
        attended = serializers.BooleanField()

    marks = Mark(many=True)


class MySessionSerializer(serializers.ModelSerializer):
    trainer_name = serializers.SerializerMethodField()
    seats_left = serializers.SerializerMethodField()
    my_booking = serializers.SerializerMethodField()
    kind = serializers.SerializerMethodField()

    def get_kind(self, obj):
        return "class" if obj.template_id else "event"

    class Meta:
        model = ClassSession
        fields = ["id", "name", "description", "trainer_name", "starts_at", "ends_at", "capacity", "room",
                  "cancel_cutoff_minutes", "status", "seats_left", "my_booking", "template", "kind"]

    def get_trainer_name(self, obj):
        return ", ".join(u.display_name for u in obj.all_trainers) or None

    def get_seats_left(self, obj):
        return services.seats_left(obj)

    def get_my_booking(self, obj):
        member = self.context["member"]
        b = next((x for x in obj.bookings.all() if x.member_id == member.id and x.status != "cancelled"), None)
        if b is None:
            return None
        pos = None
        if b.status == Booking.Status.WAITLIST:
            pos = 1 + sum(1 for x in obj.bookings.all() if x.status == Booking.Status.WAITLIST
                          and (x.waitlisted_at, x.id) < (b.waitlisted_at, b.id))
        return {"id": b.id, "status": b.status, "waitlist_position": pos}


class MyBookingSerializer(serializers.ModelSerializer):
    session = MySessionSerializer(read_only=True)

    class Meta:
        model = Booking
        fields = ["id", "status", "session", "created_at"]
