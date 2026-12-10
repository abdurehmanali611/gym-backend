from datetime import timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.audit import record
from apps.core.permissions import ModulePermission
from apps.core.tenancy import TenantContextMixin

from .bridge_auth import BridgeAuthentication, IsBridgeDevice
from .models import DoorDevice, DoorEvent, DoorIdentity
from .serializers import DeviceSerializer, EventSerializer, IdentitySerializer


class DeviceViewSet(TenantContextMixin, viewsets.ModelViewSet):
    """Door devices. The token is shown once, on creation or rotation. Deleting one
    refuses its bridge for good; the scans it reported stay in the door log."""

    module = "door"
    permission_classes = [ModulePermission]
    serializer_class = DeviceSerializer
    queryset = DoorDevice.objects.all()
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    action_map = {"rotate_token": "edit"}

    def create(self, request, *args, **kwargs):
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        device = DoorDevice(tenant=self.get_request_tenant(), **ser.validated_data)
        token = device.set_token()
        try:
            device.save()
        except IntegrityError:
            raise ValidationError({"serial": "A device with this serial number already exists."})
        record(request.user, "door_device.created", entity="door_device", entity_id=device.id,
               tenant=device.tenant, serial=device.serial)
        return Response({**DeviceSerializer(device).data, "token": token}, status=status.HTTP_201_CREATED)

    def perform_destroy(self, device):
        with transaction.atomic():
            record(self.request.user, "door_device.deleted", entity="door_device", entity_id=device.id,
                   tenant=device.tenant, serial=device.serial, name=device.name)
            device.delete()

    @action(detail=True, methods=["post"], url_path="rotate-token")
    def rotate_token(self, request, pk=None):
        device = self.get_object()
        token = device.set_token()
        device.save(update_fields=["token_hash", "updated_at"])
        record(request.user, "door_device.token_rotated", entity="door_device", entity_id=device.id,
               tenant=device.tenant)
        return Response({**DeviceSerializer(device).data, "token": token})


class IdentityViewSet(TenantContextMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """Who holds which machine ID and whether the door lets them in (sync status)."""

    module = "door"
    permission_classes = [ModulePermission]
    serializer_class = IdentitySerializer
    queryset = DoorIdentity.objects.all()

    def get_queryset(self):
        # A deleted person's identity is kept only so that the bridge learns to refuse them.
        qs = (super().get_queryset().exclude(member__deleted_at__isnull=False)
              .exclude(freelancer__deleted_at__isnull=False).exclude(client__trainer__deleted_at__isnull=False)
              .exclude(person_type__in=DoorIdentity.STAFF_TYPES, staff__isnull=True))
        p = self.request.query_params
        if p.get("person_type"):
            qs = qs.filter(person_type=p["person_type"])
        if p.get("allowed") in ("0", "1"):
            qs = qs.filter(allowed=p["allowed"] == "1")
        if p.get("q"):
            qs = qs.filter(display_name__icontains=p["q"])
        return qs


class EventViewSet(TenantContextMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """The door log, including denials for unpaid people."""

    module = "door"
    permission_classes = [ModulePermission]
    serializer_class = EventSerializer
    queryset = DoorEvent.objects.all()

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("result"):
            qs = qs.filter(result=p["result"])
        if p.get("machine_id"):
            qs = qs.filter(machine_id=p["machine_id"])
        if p.get("from"):
            qs = qs.filter(occurred_at__date__gte=p["from"])
        if p.get("to"):
            qs = qs.filter(occurred_at__date__lte=p["to"])
        return qs


# --- bridge endpoints (device token, not a person) ---------------------------------


class BridgeView(APIView):
    authentication_classes = [BridgeAuthentication]
    permission_classes = [IsBridgeDevice]


def _cursor(dt) -> str:
    return dt.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class BridgeAllowListView(BridgeView):
    """GET ?since=<cursor> returns identities whose decision changed after the
    cursor (or all with ?full=1). A locked or suspended branch is frozen: nothing
    changes and the door keeps its last synced list."""

    def get(self, request):
        device: DoorDevice = request.auth
        tenant = device.tenant
        now = timezone.now()
        DoorDevice.objects.filter(pk=device.pk).update(last_sync_at=now)
        # A "+" in a query string arrives as a space; cursors are issued with "Z" so
        # they survive a URL, but accept the old spelling too.
        since_raw = (request.query_params.get("since") or "").replace(" ", "+") or None
        since = parse_datetime(since_raw) if since_raw else None
        if since_raw and since is None:
            raise ValidationError({"since": "Use the cursor returned by the previous call."})
        if tenant.status in ("locked", "suspended") or tenant.billing_hold:
            return Response({"frozen": True, "cursor": since_raw or "", "identities": []})
        qs = DoorIdentity.objects.filter(tenant=tenant)
        if since and request.query_params.get("full") != "1":
            qs = qs.filter(changed_at__gt=since)
        rows = list(qs.order_by("changed_at")[:2000])
        cursor = _cursor(rows[-1].changed_at) if rows else (since_raw or "")
        return Response({
            "frozen": False, "cursor": cursor, "more": len(rows) == 2000,
            "identities": [{
                "machine_id": r.machine_id, "person_type": r.person_type, "name": r.display_name,
                "allowed": r.allowed, "valid_until": r.allowed_until.isoformat() if r.allowed_until else None,
            } for r in rows],
        })


class BridgeEventsView(BridgeView):
    """POST {"events": [{"machine_id": 7, "result": "allow", "at": "<iso>", "reason": ""}]}"""

    def post(self, request):
        device: DoorDevice = request.auth
        events = request.data.get("events")
        if not isinstance(events, list) or len(events) > 500:
            raise ValidationError({"events": "Send a list of at most 500 events."})
        ids = {e.get("machine_id") for e in events if isinstance(e, dict)}
        by_id = {i.machine_id: i for i in DoorIdentity.objects.filter(tenant=device.tenant, machine_id__in=ids)}
        stored = 0
        for e in events:
            if not isinstance(e, dict):
                continue
            at = parse_datetime(str(e.get("at", "")))
            result = e.get("result")
            if at is None or result not in ("allow", "deny") or not isinstance(e.get("machine_id"), int):
                continue
            if timezone.is_naive(at):
                at = timezone.make_aware(at)
            ident = by_id.get(e["machine_id"])
            try:
                with transaction.atomic():
                    _, created = DoorEvent.objects.get_or_create(
                        device=device, machine_id=e["machine_id"], occurred_at=at,
                        defaults=dict(tenant=device.tenant, identity=ident, result=result,
                                      reason=str(e.get("reason", ""))[:40],
                                      person_type=ident.person_type if ident else "",
                                      display_name=ident.display_name if ident else ""))
            except IntegrityError:
                created = False
            stored += int(created)
        return Response({"stored": stored})


class BridgeHeartbeatView(BridgeView):
    def post(self, request):
        return Response({"status": "ok", "time": timezone.now().isoformat(),
                         "tenant_status": request.auth.tenant.status})
