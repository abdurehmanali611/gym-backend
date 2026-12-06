from datetime import date
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission, effective_base_role
from apps.core.tenancy import TenantContextMixin, resolve_tenant

from . import services
from .models import CashClosing, Expense


def _is_receptionist(user) -> bool:
    return effective_base_role(user) == R.RECEPTIONIST


def _parse_date(value, default=None) -> date:
    if not value:
        return default or timezone.localdate()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({"date": "Use a date like 2026-03-31."})


def _day_locked(tenant, day) -> bool:
    return CashClosing.objects.filter(tenant=tenant, date=day, locked=True).exists()


class ExpenseSerializer(serializers.ModelSerializer):
    recorded_by_name = serializers.CharField(source="recorded_by.display_name", read_only=True, default=None)

    class Meta:
        model = Expense
        fields = ["id", "category", "amount", "note", "spent_on", "recorded_by", "recorded_by_name", "created_at"]
        read_only_fields = ["id", "recorded_by", "created_at"]
        extra_kwargs = {"spent_on": {"required": False}}

    def validate_amount(self, v):
        if v <= 0:
            raise serializers.ValidationError("Amount must be more than zero.")
        return v


class ExpenseViewSet(TenantContextMixin, viewsets.ModelViewSet):
    """The manager records expenses. The receptionist can only read them."""

    module = "cashbook"
    permission_classes = [ModulePermission]
    serializer_class = ExpenseSerializer
    queryset = Expense.objects.select_related("recorded_by")

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("from"):
            qs = qs.filter(spent_on__gte=_parse_date(p["from"]))
        if p.get("to"):
            qs = qs.filter(spent_on__lte=_parse_date(p["to"]))
        if p.get("category"):
            qs = qs.filter(category=p["category"])
        return qs

    def _guard(self, day):
        if _is_receptionist(self.request.user):
            raise PermissionDenied("Receptionists cannot record expenses.")
        if _day_locked(self.get_request_tenant(), day):
            raise ValidationError({"spent_on": "This day is closed and locked."})

    def perform_create(self, serializer):
        day = serializer.validated_data.get("spent_on") or timezone.localdate()
        self._guard(day)
        obj = serializer.save(tenant=self.get_request_tenant(), recorded_by=self.request.user, spent_on=day)
        record(self.request.user, "expense.created", tenant=obj.tenant, entity="expense", entity_id=obj.id,
               amount=obj.amount, category=obj.category)

    def perform_update(self, serializer):
        self._guard(serializer.instance.spent_on)
        self._guard(serializer.validated_data.get("spent_on") or serializer.instance.spent_on)
        obj = serializer.save()
        record(self.request.user, "expense.updated", tenant=obj.tenant, entity="expense", entity_id=obj.id,
               amount=obj.amount)

    def perform_destroy(self, instance):
        self._guard(instance.spent_on)
        record(self.request.user, "expense.deleted", tenant=instance.tenant, entity="expense",
               entity_id=instance.id, amount=instance.amount)
        instance.delete()


class ClosingSerializer(serializers.ModelSerializer):
    closed_by_name = serializers.CharField(source="closed_by.display_name", read_only=True, default=None)

    class Meta:
        model = CashClosing
        fields = ["id", "date", "shift", "opening", "cash_in", "expenses", "expected", "counted", "difference",
                  "note", "closed_by", "closed_by_name", "locked", "locked_at", "created_at"]
        read_only_fields = ["id", "cash_in", "expenses", "expected", "difference", "closed_by", "locked",
                            "locked_at", "created_at"]
        extra_kwargs = {"date": {"required": False}, "opening": {"required": False}}

    def validate(self, attrs):
        for f in ("opening", "counted"):
            if attrs.get(f) is not None and attrs[f] < 0:
                raise serializers.ValidationError({f: "Cannot be negative."})
        if attrs.get("date") and attrs["date"] > timezone.localdate():
            raise serializers.ValidationError({"date": "You cannot close a future day."})
        return attrs


class ClosingViewSet(TenantContextMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                     mixins.CreateModelMixin, mixins.UpdateModelMixin, mixins.DestroyModelMixin,
                     viewsets.GenericViewSet):
    """Cash closing. The receptionist closes their own shift (their own cash only); the
    manager closes the whole branch day, correct unlocked closings and lock them."""

    module = "cashbook"
    permission_classes = [ModulePermission]
    serializer_class = ClosingSerializer
    queryset = CashClosing.objects.select_related("closed_by")
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    perm_map = {"lock": "approve", "unlock": "approve"}

    def get_queryset(self):
        qs = super().get_queryset()
        if _is_receptionist(self.request.user):
            qs = qs.filter(closed_by=self.request.user)
        p = self.request.query_params
        if p.get("from"):
            qs = qs.filter(date__gte=_parse_date(p["from"]))
        if p.get("to"):
            qs = qs.filter(date__lte=_parse_date(p["to"]))
        return qs

    @staticmethod
    def _scope(closing):
        return closing.closed_by if closing.closed_by and _is_receptionist(closing.closed_by) else None

    def create(self, request, *args, **kwargs):
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        tenant = self.get_request_tenant()
        day = d.get("date") or timezone.localdate()
        if _day_locked(tenant, day):
            raise ValidationError({"date": "This day is closed and locked."})
        closing = CashClosing(tenant=tenant, date=day, shift=d.get("shift", "full_day"),
                              opening=d.get("opening", Decimal("0")), counted=d["counted"], note=d.get("note", ""),
                              closed_by=request.user)
        services.fill_closing(closing, self._scope(closing))
        try:
            with transaction.atomic():
                closing.save()
        except IntegrityError:
            raise ValidationError({"shift": "You already closed this shift."})
        record(request.user, "cash_closing.created", tenant=tenant, entity="cash_closing", entity_id=closing.id,
               date=day, expected=closing.expected, counted=closing.counted, difference=closing.difference)
        return Response(ClosingSerializer(closing).data, status=status.HTTP_201_CREATED)

    def _editable(self, closing):
        if _is_receptionist(self.request.user):
            raise PermissionDenied("Ask the manager to correct a closing.")
        if closing.locked:
            raise ValidationError("This closing is locked.")

    def partial_update(self, request, *args, **kwargs):
        closing = self.get_object()
        self._editable(closing)
        ser = self.get_serializer(closing, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        if "date" in d and d["date"] != closing.date:
            raise ValidationError({"date": "Create a new closing for another day."})
        for f in ("shift", "opening", "counted", "note"):
            if f in d:
                setattr(closing, f, d[f])
        services.fill_closing(closing, self._scope(closing))
        try:
            closing.save()
        except IntegrityError:
            raise ValidationError({"shift": "That shift is already closed."})
        record(request.user, "cash_closing.updated", tenant=closing.tenant, entity="cash_closing",
               entity_id=closing.id, counted=closing.counted, difference=closing.difference)
        return Response(ClosingSerializer(closing).data)

    def destroy(self, request, *args, **kwargs):
        closing = self.get_object()
        self._editable(closing)
        record(request.user, "cash_closing.deleted", tenant=closing.tenant, entity="cash_closing",
               entity_id=closing.id)
        closing.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def lock(self, request, pk=None):
        closing = self.get_object()
        if not closing.locked:
            services.fill_closing(closing, self._scope(closing))
            closing.locked, closing.locked_by, closing.locked_at = True, request.user, timezone.now()
            closing.save()
            record(request.user, "cash_closing.locked", tenant=closing.tenant, entity="cash_closing",
                   entity_id=closing.id)
        return Response(ClosingSerializer(closing).data)

    @action(detail=True, methods=["post"])
    def unlock(self, request, pk=None):
        if request.user.role not in (R.MANAGER, R.APEX_ADMIN):
            raise PermissionDenied("Only the manager can unlock a closing.")
        closing = self.get_object()
        closing.locked, closing.locked_by, closing.locked_at = False, None, None
        closing.save()
        record(request.user, "cash_closing.unlocked", tenant=closing.tenant, entity="cash_closing",
               entity_id=closing.id)
        return Response(ClosingSerializer(closing).data)


class DailyView(APIView):
    """`GET /cashbook/daily/?date=` — what the drawer should hold: cash from approved
    cash payments and walk-ins, minus expenses, with the day's closings."""

    permission_classes = [ModulePermission]
    module = "cashbook"

    def get(self, request):
        tenant = resolve_tenant(request)
        day = _parse_date(request.query_params.get("date"))
        mine = _is_receptionist(request.user)
        f = services.daily_figures(tenant, day, request.user if mine else None)
        closings = CashClosing.objects.filter(tenant=tenant, date=day).select_related("closed_by")
        if mine:
            closings = closings.filter(closed_by=request.user)
        return Response({
            "date": day.isoformat(), "scope": "own_shift" if mine else "branch",
            "cash_in": {"payments": str(f["payments"]), "walk_ins": str(f["walk_ins"]),
                        "total": str(f["cash_in"]), "payment_count": f["payment_count"],
                        "walk_in_count": f["walk_in_count"]},
            "expenses": str(f["expenses"]),
            "net_cash": str(f["cash_in"] - f["expenses"]),
            "non_cash": {k: str(v) for k, v in services.non_cash_totals(tenant, day).items()},
            "closings": ClosingSerializer(closings, many=True).data,
            "locked": _day_locked(tenant, day),
        })
