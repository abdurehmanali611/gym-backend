"""HMAC-signed server-to-server auth for the trainer system.

Headers:
  X-Link-Timestamp  unix seconds
  X-Link-Signature  hex HMAC-SHA256 of
                    "<timestamp>\\n<METHOD>\\n<path?query>\\n<sha256(body) hex>"
                    keyed with LINK_SHARED_SECRET
"""
import hashlib
import hmac
import time

from django.conf import settings
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission


class LinkPrincipal:
    is_authenticated = True
    is_active = True
    role = "link"
    tenant_id = None
    pk = None
    username = "trainer-system"


def sign(secret: str, timestamp: str, method: str, path: str, body: bytes) -> str:
    msg = "\n".join([timestamp, method.upper(), path, hashlib.sha256(body).hexdigest()])
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


class LinkAuthentication(BaseAuthentication):
    def authenticate_header(self, request):
        return "Link"

    def authenticate(self, request):
        secret = settings.LINK_SHARED_SECRET
        ts = request.META.get("HTTP_X_LINK_TIMESTAMP")
        sig = request.META.get("HTTP_X_LINK_SIGNATURE")
        if not secret:
            raise AuthenticationFailed("The link API is not configured.")
        if not ts or not sig:
            raise AuthenticationFailed("Missing link signature.")
        try:
            age = abs(time.time() - int(ts))
        except ValueError:
            raise AuthenticationFailed("Bad timestamp.")
        if age > settings.LINK_MAX_SKEW_SECONDS:
            raise AuthenticationFailed("The request is too old.")
        expected = sign(secret, ts, request.method, request.get_full_path(), request.body)
        if not hmac.compare_digest(expected, sig):
            raise AuthenticationFailed("Bad link signature.")
        return LinkPrincipal(), None


class IsLink(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, LinkPrincipal)
