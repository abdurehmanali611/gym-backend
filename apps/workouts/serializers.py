from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from .models import ProgressEntry, WorkoutPlan


def validate_days(value):
    if not isinstance(value, list):
        raise serializers.ValidationError("Send a list of days.")
    if len(value) > 14:
        raise serializers.ValidationError("At most 14 days per plan.")
    for d in value:
        if not isinstance(d, dict) or not str(d.get("name") or d.get("day") or "").strip():
            raise serializers.ValidationError("Each day needs a name or a weekday.")
        ex = d.get("exercises", [])
        if not isinstance(ex, list) or len(ex) > 60:
            raise serializers.ValidationError("Each day needs a list of exercises (at most 60).")
        for e in ex:
            if not isinstance(e, dict) or not str(e.get("name", "")).strip():
                raise serializers.ValidationError("Each exercise needs a name.")
    return value


class PlanSerializer(serializers.ModelSerializer):
    member_name = serializers.CharField(source="member.full_name", read_only=True)
    trainer_name = serializers.CharField(source="trainer.display_name", read_only=True, default=None)

    class Meta:
        model = WorkoutPlan
        fields = ["id", "member", "member_name", "trainer", "trainer_name", "title", "notes", "days",
                  "is_active", "created_at", "updated_at", "review_status", "review_comment", "reviewed_at"]
        read_only_fields = ["id", "trainer", "created_at", "updated_at", "review_status", "review_comment",
                            "reviewed_at"]

    def validate_days(self, value):
        return validate_days(value)

    def validate_member(self, member):
        if member.tenant_id != self.context["tenant"].id:
            raise serializers.ValidationError("Unknown member for this branch.")
        if self.instance and member.id != self.instance.member_id:
            raise serializers.ValidationError("A plan cannot be moved to another member.")
        return member


class MyPlanSerializer(serializers.ModelSerializer):
    trainer_name = serializers.CharField(source="trainer.display_name", read_only=True, default=None)

    class Meta:
        model = WorkoutPlan
        fields = ["id", "title", "notes", "days", "is_active", "trainer_name", "updated_at"]


class ProgressSerializer(serializers.ModelSerializer):
    member_name = serializers.CharField(source="member.full_name", read_only=True)
    recorded_by_name = serializers.CharField(source="recorded_by.display_name", read_only=True, default=None)

    class Meta:
        model = ProgressEntry
        fields = ["id", "member", "member_name", "date", "weight", "body_fat", "measurements", "note",
                  "recorded_by", "recorded_by_name", "created_at", "review_status", "review_comment", "reviewed_at"]
        read_only_fields = ["id", "recorded_by", "created_at", "review_status", "review_comment", "reviewed_at"]
        extra_kwargs = {"date": {"required": False}}

    def validate_member(self, member):
        if member.tenant_id != self.context["tenant"].id:
            raise serializers.ValidationError("Unknown member for this branch.")
        return member

    def validate_measurements(self, value):
        if not isinstance(value, dict) or len(value) > 30:
            raise serializers.ValidationError("Send an object like {\"waist\": 82}.")
        for k, v in value.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise serializers.ValidationError(f"{k} must be a number.")
        return value

    def validate(self, attrs):
        if attrs.get("date") and attrs["date"] > timezone.localdate() + timedelta(days=366):
            raise serializers.ValidationError({"date": "That date is too far ahead."})
        if self.instance is None and not any(
                attrs.get(k) not in (None, "", {}) for k in ("weight", "body_fat", "measurements", "note")):
            raise serializers.ValidationError("Record at least one value.")
        return attrs


class MyProgressSerializer(ProgressSerializer):
    class Meta(ProgressSerializer.Meta):
        fields = ["id", "date", "weight", "body_fat", "measurements", "note", "recorded_by_name", "created_at"]
        read_only_fields = ["id", "created_at"]
