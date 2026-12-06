from rest_framework import serializers

from .models import DoorDevice, DoorEvent, DoorIdentity


class DeviceSerializer(serializers.ModelSerializer):
    class Meta:
        model = DoorDevice
        fields = ["id", "name", "serial", "vendor", "is_active", "last_seen_at", "last_sync_at"]
        read_only_fields = ["id", "last_seen_at", "last_sync_at"]


class IdentitySerializer(serializers.ModelSerializer):
    class Meta:
        model = DoorIdentity
        fields = ["id", "machine_id", "person_type", "display_name", "allowed", "allowed_until",
                  "reason", "changed_at"]


class EventSerializer(serializers.ModelSerializer):
    class Meta:
        model = DoorEvent
        fields = ["id", "machine_id", "person_type", "display_name", "result", "reason", "occurred_at"]
