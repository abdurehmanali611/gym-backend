"""gym-admin platform extras: sales leads and agents, owners, summary, feedback, support."""
import secrets
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.contrib.auth import password_validation
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.billing.models import ApexInvoice, ApexPayment, ApexPaymentLine
from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission
from apps.notifications import services as notifications
from apps.tenants.models import BranchRequest, OwnerGroup, Tenant

from .models import AgentCommissionRule, AgentProfile, FeedbackItem, SignupLead, SupportMessage, SupportThread


def _money(v) -> str:
    return str(Decimal(v or 0).quantize(Decimal("0.01")))


def _date_range(request):
    p = request.query_params
    today = timezone.localdate()
    try:
        start = date.fromisoformat(p["from"]) if p.get("from") else today.replace(day=1)
        end = date.fromisoformat(p["to"]) if p.get("to") else today
    except ValueError:
        raise ValidationError("Use dates like 2026-03-31.")
    if end < start:
        raise ValidationError("The end date is before the start date.")
    return start, end


# --- sign-up leads ---------------------------------------------------------------------


class PublicSignupSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=160)
    phone = serializers.CharField(max_length=32)
    gym_name = serializers.CharField(max_length=160)
    city = serializers.CharField(max_length=80, required=False, allow_blank=True)
    source = serializers.ChoiceField(choices=["web", "referral", "other"], required=False, default="web")
    website = serializers.CharField(required=False, allow_blank=True)  # honeypot: humans leave it empty


class PublicSignupView(APIView):
    """`POST /public/signups/` — no sign-in, rate limited, and nothing about any tenant is returned."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "public_signup"

    def post(self, request):
        ser = PublicSignupSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        thanks = Response({"detail": "Thank you. We will call you soon."}, status=status.HTTP_201_CREATED)
        if d.get("website"):
            return thanks  # a bot filled the honeypot: pretend it worked
        since = timezone.now() - timedelta(hours=24)
        if SignupLead.objects.filter(phone=d["phone"], gym_name__iexact=d["gym_name"], created_at__gte=since).exists():
            return thanks  # the same request twice in a day is one lead
        SignupLead.objects.create(name=d["name"], phone=d["phone"], gym_name=d["gym_name"],
                                  city=d.get("city", ""), source=d["source"])
        notifications.notify_many(notifications.apex_staff(), "new_lead", "New sign-up",
                                  f"{d['gym_name']} ({d['name']}) asked to join.", dedupe_key=None)
        return thanks


class LeadSerializer(serializers.ModelSerializer):
    assigned_agent_name = serializers.CharField(source="assigned_agent.display_name", read_only=True, default=None)
    created_tenant_name = serializers.CharField(source="created_tenant.name", read_only=True, default=None)

    class Meta:
        model = SignupLead
        fields = ["id", "name", "phone", "gym_name", "city", "source", "status", "note", "assigned_agent",
                  "assigned_agent_name", "created_tenant", "created_tenant_name", "created_at"]
        read_only_fields = ["id", "created_tenant", "created_at"]

    def validate_assigned_agent(self, user):
        if user is not None and user.role != R.SALES_AGENT:
            raise serializers.ValidationError("Choose a sales agent.")
        return user


class LeadViewSet(viewsets.ModelViewSet):
    """Apex sees and assigns every lead; a sales agent sees and works their own."""

    module = "leads"
    permission_classes = [ModulePermission]
    serializer_class = LeadSerializer
    queryset = SignupLead.objects.select_related("assigned_agent", "created_tenant")
    http_method_names = ["get", "post", "patch", "head", "options"]
    perm_map = {"convert": "edit"}

    def get_queryset(self):
        qs = super().get_queryset()
        user, p = self.request.user, self.request.query_params
        if user.role == R.SALES_AGENT:
            qs = qs.filter(assigned_agent=user)
        elif p.get("agent"):
            qs = qs.filter(assigned_agent_id=p["agent"])
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("q"):
            qs = qs.filter(Q(gym_name__icontains=p["q"]) | Q(name__icontains=p["q"]) | Q(phone__icontains=p["q"]))
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        if user.role == R.SALES_AGENT:
            obj = serializer.save(assigned_agent=user, source="agent")
        else:
            obj = serializer.save()
        record(user, "lead.created", entity="lead", entity_id=obj.id, source=obj.source)

    def perform_update(self, serializer):
        user = self.request.user
        if user.role == R.SALES_AGENT and "assigned_agent" in serializer.validated_data \
                and serializer.validated_data["assigned_agent"] != user:
            raise PermissionDenied("Only apex can assign a lead to another agent.")
        old = serializer.instance.assigned_agent_id
        obj = serializer.save()
        if obj.assigned_agent_id and obj.assigned_agent_id != old:
            notifications.notify(obj.assigned_agent, "lead_assigned", "New lead assigned",
                                 f"{obj.gym_name} ({obj.name}, {obj.phone})", data={"lead_id": obj.id})
        record(user, "lead.updated", entity="lead", entity_id=obj.id, status=obj.status)

    @action(detail=True, methods=["post"])
    def convert(self, request, pk=None):
        """Apex links the lead to the tenant it created: `{tenant: id}`. Marks the lead won and,
        when the tenant has no sales agent yet, credits the lead's agent."""
        if request.user.role != R.APEX_ADMIN:
            raise PermissionDenied("Only apex can convert a lead.")
        lead = self.get_object()
        tenant = Tenant.objects.filter(pk=request.data.get("tenant")).first()
        if tenant is None:
            raise ValidationError({"tenant": "Unknown tenant."})
        lead.created_tenant, lead.status = tenant, SignupLead.Status.WON
        lead.save(update_fields=["created_tenant", "status", "updated_at"])
        if lead.assigned_agent_id and tenant.sales_agent_id is None:
            tenant.sales_agent_id = lead.assigned_agent_id
            tenant.save(update_fields=["sales_agent", "updated_at"])
        record(request.user, "lead.converted", tenant=tenant, entity="lead", entity_id=lead.id)
        return Response(LeadSerializer(lead).data)


# --- sales agents and commission -----------------------------------------------------------


class AgentSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    setup_percent = serializers.SerializerMethodField()
    yearly_percent = serializers.SerializerMethodField()
    tenants = serializers.SerializerMethodField()
    leads = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()
    city = serializers.SerializerMethodField()
    notes = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(source="date_joined", read_only=True)

    class Meta:
        model = User
        fields = ["id", "username", "name", "first_name", "last_name", "phone", "is_active", "setup_percent",
                  "yearly_percent", "tenants", "leads", "email", "city", "notes", "created_at"]
        read_only_fields = ["id", "username"]

    def get_name(self, u):
        return u.display_name

    def _profile(self, u):
        return getattr(u, "agent_profile", None)

    def get_email(self, u):
        p = self._profile(u)
        return p.email if p else ""

    def get_city(self, u):
        p = self._profile(u)
        return p.city if p else ""

    def get_notes(self, u):
        p = self._profile(u)
        return p.notes if p else ""

    def _rule(self, u):
        return getattr(u, "commission_rule", None)

    def get_setup_percent(self, u):
        r = self._rule(u)
        return _money(r.setup_percent if r else 0)

    def get_yearly_percent(self, u):
        r = self._rule(u)
        return _money(r.yearly_percent if r else 0)

    def get_tenants(self, u):
        return u.referred_tenants.count()

    def get_leads(self, u):
        out = {s: 0 for s, _ in SignupLead.Status.choices}
        for row in u.leads.values("status").annotate(n=Count("id")):
            out[row["status"]] = row["n"]
        return out


class AgentWriteSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150, required=False)
    password = serializers.CharField(write_only=True, min_length=8, required=False)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    full_name = serializers.CharField(max_length=300, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=32, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    city = serializers.CharField(max_length=120, required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    is_active = serializers.BooleanField(required=False)
    setup_percent = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, min_value=0,
                                             max_value=100)
    yearly_percent = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, min_value=0,
                                              max_value=100)

    def validate_username(self, v):
        if User.objects.filter(username__iexact=v).exists():
            raise serializers.ValidationError("This username is taken.")
        return v


def _split_name(full):
    parts = (full or "").strip().split(None, 1)
    return (parts[0] if parts else "", parts[1] if len(parts) > 1 else "")


def _free_username(base):
    base = "".join(ch for ch in base.lower() if ch.isalnum()) or "agent"
    name, n = base, 1
    while User.objects.filter(username__iexact=name).exists():
        n += 1
        name = f"{base}{n}"
    return name


def _save_profile(user, d):
    fields = {k: d[k] for k in ("email", "city", "notes") if k in d}
    if fields:
        AgentProfile.objects.update_or_create(agent=user, defaults=fields)


class AgentViewSet(viewsets.GenericViewSet):
    """`/apex/agents/` — apex lists, creates and edits agents and their commission rule; an agent sees only themself."""

    module = "agents"
    permission_classes = [ModulePermission]
    serializer_class = AgentSerializer
    perm_map = {"create": "create", "partial_update": "edit", "destroy": "edit", "commission": "view"}
    queryset = User.objects.filter(role=R.SALES_AGENT).select_related("commission_rule", "agent_profile").order_by("username")

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.user.role == R.SALES_AGENT:
            qs = qs.filter(pk=self.request.user.pk)
        return qs

    def list(self, request):
        return Response({"count": self.get_queryset().count(),
                         "results": AgentSerializer(self.get_queryset(), many=True).data})

    def retrieve(self, request, pk=None):
        return Response(AgentSerializer(self.get_object()).data)

    @transaction.atomic
    def create(self, request):
        if request.user.role != R.APEX_ADMIN:
            raise PermissionDenied()
        ser = AgentWriteSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        first, last = d.get("first_name", ""), d.get("last_name", "")
        if d.get("full_name"):
            first, last = _split_name(d["full_name"])
        if not (first or last):
            raise ValidationError({"full_name": "Enter the agent's full name."})
        phone = d.get("phone", "")
        username = d.get("username") or _free_username("".join(ch for ch in phone if ch.isdigit()) or first)
        user = User(username=username, role=R.SALES_AGENT, first_name=first, last_name=last, phone=phone,
                    must_change_password=True, is_active=d.get("is_active", True))
        if d.get("password"):
            password_validation.validate_password(d["password"], user)
            user.set_password(d["password"])
        else:
            user.set_unusable_password()  # no sign-in until apex sets a password
        user.save()
        _save_profile(user, d)
        AgentCommissionRule.objects.create(agent=user, setup_percent=d.get("setup_percent", 0),
                                           yearly_percent=d.get("yearly_percent", 0))
        record(request.user, "agent.created", entity="user", entity_id=user.id)
        return Response(AgentSerializer(User.objects.get(pk=user.pk)).data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def partial_update(self, request, pk=None):
        if request.user.role != R.APEX_ADMIN:
            raise PermissionDenied()
        user = self.get_object()
        ser = AgentWriteSerializer(data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        if "full_name" in d:
            d["first_name"], d["last_name"] = _split_name(d["full_name"])
        for f in ("first_name", "last_name", "phone", "is_active"):
            if f in d:
                setattr(user, f, d[f])
        user.save()
        _save_profile(user, d)
        if "setup_percent" in d or "yearly_percent" in d:
            rule, _ = AgentCommissionRule.objects.get_or_create(agent=user)
            for f in ("setup_percent", "yearly_percent"):
                if f in d:
                    setattr(rule, f, d[f])
            rule.save()
        record(request.user, "agent.updated", entity="user", entity_id=user.id,
               **{k: str(v) for k, v in d.items() if k not in ("password", "notes")})
        return Response(AgentSerializer(User.objects.get(pk=user.pk)).data)

    @transaction.atomic
    def destroy(self, request, pk=None):
        """Delete an agent who has not brought in any gym (otherwise set them inactive)."""
        if request.user.role != R.APEX_ADMIN:
            raise PermissionDenied()
        agent = self.get_object()
        n = agent.referred_tenants.count()
        if n:
            raise ValidationError(f"This agent brought in {n} gym{'s' if n != 1 else ''}. Set them inactive instead of deleting.")
        record(request.user, "agent.deleted", entity="user", entity_id=agent.id, username=agent.username)
        agent.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["get"])
    def commission(self, request, pk=None):
        """`?from=&to=` — commission on approved apex payments decided in the range, for tenants credited to the agent."""
        agent = self.get_object()
        start, end = _date_range(request)
        rule = getattr(agent, "commission_rule", None)
        pct = {"setup": Decimal(rule.setup_percent if rule else 0), "yearly": Decimal(rule.yearly_percent if rule else 0)}
        lines = ApexPaymentLine.objects.filter(
            payment__status="approved", payment__decided_at__date__gte=start, payment__decided_at__date__lte=end,
            invoice__tenant__sales_agent=agent).select_related("invoice__tenant", "payment").order_by("payment__decided_at")
        rows, totals = [], {"setup": Decimal("0"), "yearly": Decimal("0")}
        base = {"setup": Decimal("0"), "yearly": Decimal("0")}
        for ln in lines:
            kind = ln.invoice.kind
            commission = (ln.amount * pct[kind] / Decimal("100")).quantize(Decimal("0.01"))
            base[kind] += ln.amount
            totals[kind] += commission
            rows.append({"payment_id": ln.payment_id, "decided_at": ln.payment.decided_at,
                         "tenant": {"id": ln.invoice.tenant_id, "name": ln.invoice.tenant.name},
                         "kind": kind, "amount": _money(ln.amount), "percent": _money(pct[kind]),
                         "commission": _money(commission)})
        return Response({
            "agent": {"id": agent.id, "name": agent.display_name},
            "range": {"from": start.isoformat(), "to": end.isoformat()},
            "rule": {"setup_percent": _money(pct["setup"]), "yearly_percent": _money(pct["yearly"])},
            "base": {"setup": _money(base["setup"]), "yearly": _money(base["yearly"])},
            "commission": {"setup": _money(totals["setup"]), "yearly": _money(totals["yearly"]),
                           "total": _money(totals["setup"] + totals["yearly"])},
            "lines": rows,
        })


# --- owners and owner groups -----------------------------------------------------------------


def _branches(group_id):
    return [{"id": t.id, "name": t.name, "tin": t.tin, "status": t.status}
            for t in Tenant.objects.filter(owner_group_id=group_id).order_by("name")]


class OwnerViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """`/apex/owners/` — owner logins with their branches. Apex only."""

    module = "platform"
    permission_classes = [ModulePermission]
    queryset = User.objects.filter(role=R.OWNER).select_related("owner_group").order_by("username")
    perm_map = {"reset_password": "edit"}

    def get_queryset(self):
        qs = super().get_queryset()
        q = self.request.query_params.get("q")
        if q:
            qs = qs.filter(Q(username__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q)
                           | Q(owner_group__name__icontains=q))
        return qs

    @staticmethod
    def _row(u):
        g = u.owner_group
        return {"id": u.id, "username": u.username, "name": u.display_name, "phone": u.phone,
                "is_active": u.is_active, "must_change_password": u.must_change_password,
                "last_login": u.last_login, "owner_group": {"id": g.id, "name": g.name} if g else None,
                "branches": _branches(u.owner_group_id) if g else []}

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        return self.get_paginated_response([self._row(u) for u in page])

    def retrieve(self, request, *args, **kwargs):
        return Response(self._row(self.get_object()))

    @action(detail=True, methods=["post"], url_path="reset-password")
    def reset_password(self, request, pk=None):
        """Sets a new temporary password (shown once) and forces a change at the next sign-in."""
        owner = self.get_object()
        password = secrets.token_urlsafe(9)
        owner.set_password(password)
        owner.must_change_password = True
        owner.save(update_fields=["password", "must_change_password"])
        record(request.user, "owner.password_reset", tenant=None, entity="user", entity_id=owner.id)
        return Response({"username": owner.username, "temporary_password": password})


class OwnerGroupViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """`/apex/owner-groups/` — every owner group with its owners and branches. Apex only."""

    module = "platform"
    permission_classes = [ModulePermission]
    queryset = OwnerGroup.objects.order_by("name")

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        rows = []
        for g in page:
            owners = User.objects.filter(role=R.OWNER, owner_group=g)
            rows.append({"id": g.id, "name": g.name, "contact_name": g.contact_name,
                         "contact_phone": g.contact_phone, "contact_email": g.contact_email,
                         "owners": [{"id": o.id, "username": o.username, "name": o.display_name} for o in owners],
                         "branches": _branches(g.id)})
        return self.get_paginated_response(rows)


class SummaryView(APIView):
    """`GET /apex/summary/?year=` — the gym-admin dashboard numbers."""

    module = "platform"
    permission_classes = [ModulePermission]

    def get(self, request):
        today = timezone.localdate()
        try:
            year = int(request.query_params.get("year") or today.year)
        except ValueError:
            raise ValidationError({"year": "Use a year like 2026."})
        by_status = {s: 0 for s, _ in Tenant.Status.choices}
        for r in Tenant.objects.values("status").annotate(n=Count("id")):
            by_status[r["status"]] = r["n"]
        overdue = ApexInvoice.objects.filter(status="overdue", tenant__is_illustration=False)
        yearly = ApexPaymentLine.objects.filter(payment__status="approved", payment__decided_at__year=year,
                                                invoice__kind="yearly")
        setup = ApexPaymentLine.objects.filter(payment__status="approved", payment__decided_at__year=year,
                                               invoice__kind="setup")
        return Response({
            "tenants": {"total": sum(by_status.values()), "by_status": by_status},
            "overdue_invoices": {"count": overdue.count(), "amount": _money(overdue.aggregate(t=Sum("amount"))["t"])},
            "payments_waiting": ApexPayment.objects.filter(status="submitted").count(),
            "pending_branch_requests": BranchRequest.objects.filter(status="pending").count(),
            "new_leads": SignupLead.objects.filter(status="new").count(),
            "open_support_threads": SupportThread.objects.filter(status="open").count(),
            "revenue": {"year": year, "yearly_fees": _money(yearly.aggregate(t=Sum("amount"))["t"]),
                        "setup_fees": _money(setup.aggregate(t=Sum("amount"))["t"]),
                        "total": _money((yearly.aggregate(t=Sum("amount"))["t"] or 0)
                                        + (setup.aggregate(t=Sum("amount"))["t"] or 0))},
        })


# --- feedback --------------------------------------------------------------------------------


class FeedbackSerializer(serializers.ModelSerializer):
    from_name = serializers.CharField(source="from_user.display_name", read_only=True, default=None)
    from_role = serializers.CharField(source="from_user.role", read_only=True, default=None)
    tenant_name = serializers.CharField(source="tenant.name", read_only=True, default=None)

    class Meta:
        model = FeedbackItem
        fields = ["id", "kind", "body", "status", "admin_note", "from_name", "from_role", "tenant",
                  "tenant_name", "created_at"]
        read_only_fields = ["id", "tenant", "created_at"]


class FeedbackViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                      mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """Gym users send feedback, bugs and ideas to apex; apex triages them (status and a note)."""

    module = "feedback"
    permission_classes = [ModulePermission]
    serializer_class = FeedbackSerializer
    queryset = FeedbackItem.objects.select_related("from_user", "tenant")
    http_method_names = ["get", "post", "patch", "head", "options"]
    allow_when_locked = True

    def get_queryset(self):
        qs = super().get_queryset()
        user, p = self.request.user, self.request.query_params
        if user.role != R.APEX_ADMIN:
            return qs.filter(from_user=user)
        for key in ("status", "kind", "tenant"):
            if p.get(key):
                qs = qs.filter(**{key: p[key]})
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        obj = serializer.save(from_user=user, tenant=user.tenant, status="new", admin_note="")
        notifications.notify_many(notifications.apex_staff(), "feedback_received", f"New {obj.kind}",
                                  obj.body[:200], data={"feedback_id": obj.id})

    def partial_update(self, request, *args, **kwargs):
        if request.user.role != R.APEX_ADMIN:
            raise PermissionDenied("Only apex can triage feedback.")
        item = self.get_object()
        allowed = {k: v for k, v in request.data.items() if k in ("status", "admin_note")}
        ser = self.get_serializer(item, data=allowed, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        record(request.user, "feedback.updated", tenant=item.tenant, entity="feedback", entity_id=item.id,
               status=item.status)
        return Response(ser.data)


# --- support chat ----------------------------------------------------------------------------

TENANT_SIDE_ROLES = {R.OWNER, R.MANAGER}


def _message_input(data) -> tuple[str, list[str]]:
    """`{body, images}` of a chat message: text, pictures, or both."""
    body = str(data.get("body", "")).strip()
    images = data.get("images") or []
    if not isinstance(images, list):
        raise ValidationError({"images": "Send a list of image links."})
    if len(images) > SupportMessage.MAX_IMAGES:
        raise ValidationError({"images": f"Attach up to {SupportMessage.MAX_IMAGES} images."})
    check = URLValidator(schemes=["http", "https"])
    for url in images:
        try:
            if not isinstance(url, str) or len(url) > 500:
                raise DjangoValidationError("bad link")
            check(url)
        except DjangoValidationError:
            raise ValidationError({"images": "One of the image links is not valid."})
    if len(body) > 4000:
        raise ValidationError({"body": "Too long."})
    return body, images


def _preview(body: str, images) -> str:
    if body:
        return body
    return "Sent an image" if len(images) == 1 else f"Sent {len(images)} images"


def _side(user) -> str:
    return SupportMessage.Side.APEX if user.role == R.APEX_ADMIN else SupportMessage.Side.TENANT


def _unread_qs(side):
    """Threads annotated with how many messages the given side has not read."""
    other = SupportMessage.Side.TENANT if side == SupportMessage.Side.APEX else SupportMessage.Side.APEX
    read_field = "apex_read_at" if side == SupportMessage.Side.APEX else "tenant_read_at"
    cond = Q(messages__side=other) & (Q(**{f"{read_field}__isnull": True}) | Q(messages__created_at__gt=F(read_field)))
    return SupportThread.objects.annotate(unread=Count("messages", filter=cond))


class MessageSerializer(serializers.ModelSerializer):
    sender_name = serializers.CharField(source="sender.display_name", read_only=True, default=None)

    class Meta:
        model = SupportMessage
        fields = ["id", "side", "sender", "sender_name", "body", "images", "created_at"]


class ThreadSerializer(serializers.ModelSerializer):
    opened_by_name = serializers.CharField(source="opened_by.display_name", read_only=True, default=None)
    opened_by_role = serializers.CharField(source="opened_by.role", read_only=True, default=None)
    tenant_name = serializers.CharField(source="tenant.name", read_only=True, default=None)
    unread = serializers.IntegerField(read_only=True, default=0)
    last_message = serializers.SerializerMethodField()

    class Meta:
        model = SupportThread
        fields = ["id", "subject", "status", "tenant", "tenant_name", "opened_by", "opened_by_name",
                  "opened_by_role", "unread", "last_message", "last_message_at", "created_at"]
        read_only_fields = fields

    def get_last_message(self, t):
        m = t.messages.order_by("-created_at", "-id").first()
        return {"side": m.side, "body": _preview(m.body, m.images)[:160], "created_at": m.created_at} if m else None


class SupportThreadViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                           viewsets.GenericViewSet):
    """Support chat. A tenant user (owner or manager) sees the threads they opened; apex staff see all."""

    module = "support"
    permission_classes = [ModulePermission]
    serializer_class = ThreadSerializer
    allow_when_locked = True  # a locked branch must still be able to reach support
    perm_map = {"messages": "view", "read": "view", "close": "view", "reopen": "view",
                  "unread_count": "view", "broadcast": "create"}

    def get_queryset(self):
        user = self.request.user
        qs = _unread_qs(_side(user)).select_related("tenant", "opened_by")
        if user.role != R.APEX_ADMIN:
            mine = Q(opened_by=user)
            if user.role == R.OWNER and user.owner_group_id:
                mine |= Q(started_by_apex=True, tenant__owner_group_id=user.owner_group_id)
            elif user.tenant_id:
                mine |= Q(started_by_apex=True, tenant_id=user.tenant_id)
            qs = qs.filter(mine)
        p = self.request.query_params
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("tenant") and user.role == R.APEX_ADMIN:
            qs = qs.filter(tenant_id=p["tenant"])
        if p.get("unread") in ("1", "true"):
            qs = qs.filter(unread__gt=0)
        return qs.order_by("-last_message_at", "-id")

    @staticmethod
    def _recipients(tenant):
        """Owners of the gym's group and managers of the gym: who hears from apex."""
        q = Q(role=R.MANAGER, tenant=tenant)
        if tenant.owner_group_id:
            q |= Q(role=R.OWNER, owner_group_id=tenant.owner_group_id)
        return User.objects.filter(q, is_active=True)

    def _start_as_apex(self, user, tenant, subject, body, images=()):
        now = timezone.now()
        thread = SupportThread.objects.create(tenant=tenant, opened_by=user, subject=subject[:160], started_by_apex=True,
                                              last_message_at=now, apex_read_at=now)
        msg = SupportMessage.objects.create(thread=thread, sender=user, side=SupportMessage.Side.APEX, body=body,
                                            images=list(images))
        thread.last_message_at = msg.created_at
        thread.save(update_fields=["last_message_at", "updated_at"])
        for u in self._recipients(tenant):
            notifications.notify(u, "support_reply", f"Support: {thread.subject}", _preview(body, images)[:200],
                                 data={"thread_id": thread.id}, tenant=tenant)
        return thread

    def create(self, request, *args, **kwargs):
        user = request.user
        if user.role == R.APEX_ADMIN:
            subject = str(request.data.get("subject", "")).strip()
            body, images = _message_input(request.data)
            errors = {}
            if not subject:
                errors["subject"] = "This field is required."
            if not body and not images:
                errors["body"] = "This field is required."
            tenant = Tenant.objects.filter(pk=request.data.get("tenant")).first() if request.data.get("tenant") else None
            if tenant is None:
                errors["tenant"] = "Choose a gym."
            if errors:
                raise ValidationError(errors)
            thread = self._start_as_apex(user, tenant, subject, body, images)
            return Response(ThreadSerializer(self.get_queryset().get(pk=thread.pk)).data, status=status.HTTP_201_CREATED)
        if user.role not in TENANT_SIDE_ROLES:
            raise PermissionDenied("Only owners and managers can open a support thread.")
        subject = str(request.data.get("subject", "")).strip()
        body, images = _message_input(request.data)
        errors = {}
        if not subject:
            errors["subject"] = "This field is required."
        if not body and not images:
            errors["body"] = "This field is required."
        if errors:
            raise ValidationError(errors)
        tenant = user.tenant
        if tenant is None and user.role == R.OWNER and request.data.get("tenant"):
            tenant = Tenant.objects.filter(pk=request.data["tenant"], owner_group_id=user.owner_group_id).first()
            if tenant is None:
                raise ValidationError({"tenant": "That branch is not in your group."})
        now = timezone.now()
        thread = SupportThread.objects.create(tenant=tenant, opened_by=user, subject=subject[:160],
                                              last_message_at=now, tenant_read_at=now)
        self._add_message(thread, user, body, images)
        return Response(ThreadSerializer(self.get_queryset().get(pk=thread.pk)).data, status=status.HTTP_201_CREATED)

    def _add_message(self, thread, user, body, images=()):
        side = _side(user)
        msg = SupportMessage.objects.create(thread=thread, sender=user, side=side, body=body, images=list(images))
        preview = _preview(body, images)[:200]
        thread.last_message_at = msg.created_at
        thread.status = SupportThread.Status.OPEN
        field = "apex_read_at" if side == SupportMessage.Side.APEX else "tenant_read_at"
        setattr(thread, field, msg.created_at)
        thread.save(update_fields=["last_message_at", "status", field, "updated_at"])
        if side == SupportMessage.Side.TENANT:
            notifications.notify_many(notifications.apex_staff(), "support_message", f"Support: {thread.subject}",
                                      preview, data={"thread_id": thread.id}, tenant=thread.tenant)
        elif thread.started_by_apex and thread.tenant_id:
            for u in self._recipients(thread.tenant):
                notifications.notify(u, "support_reply", f"Support replied: {thread.subject}", preview,
                                     data={"thread_id": thread.id}, tenant=thread.tenant)
        elif thread.opened_by_id:
            notifications.notify(thread.opened_by, "support_reply", f"Support replied: {thread.subject}", preview,
                                 data={"thread_id": thread.id}, tenant=thread.tenant)
        return msg

    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        thread = self.get_object()
        if request.method == "POST":
            body, images = _message_input(request.data)
            if not body and not images:
                raise ValidationError({"body": "Write a message or attach an image."})
            msg = self._add_message(thread, request.user, body, images)
            return Response(MessageSerializer(msg).data, status=status.HTTP_201_CREATED)
        return Response(MessageSerializer(thread.messages.select_related("sender"), many=True).data)

    @action(detail=True, methods=["post"])
    def read(self, request, pk=None):
        thread = self.get_object()
        field = "apex_read_at" if _side(request.user) == SupportMessage.Side.APEX else "tenant_read_at"
        setattr(thread, field, timezone.now())
        thread.save(update_fields=[field])
        return Response({"unread": 0})

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        thread = self.get_object()
        thread.status = SupportThread.Status.CLOSED
        thread.save(update_fields=["status", "updated_at"])
        return Response(ThreadSerializer(self.get_queryset().get(pk=thread.pk)).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        thread = self.get_object()
        thread.status = SupportThread.Status.OPEN
        thread.save(update_fields=["status", "updated_at"])
        return Response(ThreadSerializer(self.get_queryset().get(pk=thread.pk)).data)

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def broadcast(self, request):
        """Apex writes the same message to several gyms: `{subject, body, tenants:[ids] | all:true}`."""
        if request.user.role != R.APEX_ADMIN:
            raise PermissionDenied("Only apex can broadcast.")
        subject = str(request.data.get("subject", "")).strip()
        body = str(request.data.get("body", "")).strip()
        errors = {}
        if not subject:
            errors["subject"] = "This field is required."
        if not body:
            errors["body"] = "This field is required."
        qs = Tenant.objects.filter(status=Tenant.Status.ACTIVE)
        if not request.data.get("all"):
            ids = request.data.get("tenants") or []
            if not isinstance(ids, list) or not ids:
                errors["tenants"] = "Choose at least one gym, or send all."
            else:
                qs = qs.filter(pk__in=ids)
        if errors:
            raise ValidationError(errors)
        sent = 0
        for tenant in qs:
            self._start_as_apex(request.user, tenant, subject, body)
            sent += 1
        return Response({"sent": sent}, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"], url_path="unread-count")
    def unread_count(self, request):
        rows = list(self.get_queryset().filter(unread__gt=0).values_list("unread", flat=True))
        return Response({"threads": len(rows), "messages": sum(rows)})
