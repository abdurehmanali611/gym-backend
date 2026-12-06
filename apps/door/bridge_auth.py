"""Authentication for the door bridge: `Authorization: Bridge <device token>`."""
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission

from .models import DoorDevice, hash_token


class BridgePrincipal:
    """Stands in for request.user on bridge calls. Never a person."""

    is_authenticated = True
    is_active = True
    role = "bridge"
    tenant_id = None

    def __init__(self, device: DoorDevice):
        self.device = device
        self.tenant = device.tenant
        self.tenant_id = device.tenant_id
        self.pk = None
        self.username = f"bridge:{device.serial}"


class BridgeAuthentication(BaseAuthentication):
    keyword = b"bridge"

    def authenticate_header(self, request):
        return "Bridge"

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != self.keyword:
            return None
        if len(parts) != 2:
            raise AuthenticationFailed("Invalid bridge credentials.")
        device = (DoorDevice.objects.select_related("tenant")
                  .filter(token_hash=hash_token(parts[1].decode()), is_active=True).first())
        if device is None:
            raise AuthenticationFailed("Unknown or disabled device.")
        DoorDevice.objects.filter(pk=device.pk).update(last_seen_at=timezone.now())
        return BridgePrincipal(device), device


class IsBridgeDevice(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, BridgePrincipal)
