"""The yearly fee, asked of the branch manager: from the top bar while the branch is open, and from a
payment page after sign-in is refused. A locked manager gets no session, only a short-lived token that can
do nothing but read what is owed and send a transfer reference."""
from django.core import signing
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.core import roles as R
from apps.core.permissions import user_can

from . import services

SALT = "apex.renewal"
TOKEN_SECONDS = 60 * 60


class RenewalRequired(APIException):
    status_code = 403
    default_code = "renewal_required"

    def __init__(self, message, token):
        super().__init__({"detail": message, "renewal_token": token}, self.default_code)


def can_pay(user) -> bool:
    return user.role == R.MANAGER and user.tenant_id is not None and user_can(user, "apex", R.CREATE)


def issue_token(user) -> str:
    # The password hash is part of it, so changing the password ends the token.
    return signing.dumps({"u": user.pk, "h": user.password[-12:]}, salt=SALT)


def _holder(token):
    from apps.accounts.models import User

    expired = PermissionDenied("This payment page has expired. Sign in again.")
    try:
        data = signing.loads(token or "", salt=SALT, max_age=TOKEN_SECONDS)
    except signing.BadSignature:
        raise expired
    user = User.objects.filter(pk=data.get("u"), is_active=True).select_related("tenant").first()
    if user is None or user.password[-12:] != data.get("h") or not can_pay(user):
        raise expired
    return user


class TransferSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=["telebirr", "cbe", "other"])
    reference = serializers.CharField(max_length=64)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)


def _pay(user, data):
    ser = TransferSerializer(data=data)
    ser.is_valid(raise_exception=True)
    services.submit_renewal(user, user.tenant, **ser.validated_data)
    return Response(services.renewal_state(user.tenant), status=status.HTTP_201_CREATED)


class RenewalView(APIView):
    """`/apex/renewal/`: what the signed-in manager owes soon, and sending the reference for it."""

    permission_classes = [IsAuthenticated]

    def _manager(self, request):
        if not can_pay(request.user):
            raise PermissionDenied("Only the branch manager pays the yearly fee.")
        return request.user

    def get(self, request):
        return Response(services.renewal_state(self._manager(request).tenant))

    def post(self, request):
        return _pay(self._manager(request), request.data)


class _Blocked(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "public_renewal"


class BlockedRenewalView(_Blocked):
    """`POST /public/renewal/ {token}`: what a locked branch owes."""

    def post(self, request):
        tenant = _holder(request.data.get("token")).tenant
        return Response(services.renewal_state(tenant))


class BlockedRenewalPayView(_Blocked):
    """`POST /public/renewal/pay/ {token, method, reference, amount}`."""

    def post(self, request):
        user = _holder(request.data.get("token"))
        if not services.is_payment_lock(user.tenant):
            raise ValidationError("This branch is not waiting for a payment. Sign in again.")
        return _pay(user, request.data)
