"""Create notifications and push them. Triggers call these helpers; none of them
may break the flow that called them, so every trigger swallows its own errors."""
from __future__ import annotations

import functools
import json
import logging
import urllib.request
from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.core import roles as R

from .models import Announcement, Notification, PushToken

log = logging.getLogger(__name__)


# --- push -------------------------------------------------------------------------


def send_push(users, title: str, body: str = "", data: dict | None = None) -> int:
    """Send through the Expo push HTTP API. A no-op (logged) unless EXPO_PUSH_ENABLED
    is set, and always a no-op in tests. Returns the number of messages sent."""
    tokens = list(PushToken.objects.filter(user__in=list(users)).values_list("token", flat=True))
    if not tokens:
        return 0
    if not settings.EXPO_PUSH_ENABLED:
        log.info("push skipped (disabled): %s -> %d token(s)", title, len(tokens))
        return 0
    messages = [{"to": t, "title": title, "body": body, "data": data or {}, "sound": "default"} for t in tokens]
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if settings.EXPO_ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {settings.EXPO_ACCESS_TOKEN}"
    sent = 0
    try:
        for i in range(0, len(messages), 100):  # Expo accepts at most 100 per request
            chunk = messages[i:i + 100]
            req = urllib.request.Request(settings.EXPO_PUSH_URL, data=json.dumps(chunk).encode(),
                                         headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=10):
                sent += len(chunk)
    except Exception:
        log.warning("push delivery failed", exc_info=True)
    return sent


# --- core -------------------------------------------------------------------------


def notify(user, kind: str, title: str, body: str = "", *, data: dict | None = None, tenant=None,
           dedupe_key: str | None = None, push: bool = True):
    """One notification for one user. Returns it, or None when the dedupe key was
    already used (or on error)."""
    try:
        with transaction.atomic():
            n = Notification.objects.create(
                user=user, tenant=tenant or getattr(user, "tenant", None), kind=kind, title=title[:160],
                body=body[:500], data=data or {}, dedupe_key=dedupe_key)
    except IntegrityError:
        return None
    except Exception:
        log.exception("notification failed: %s", kind)
        return None
    if push:
        send_push([user], title, body, {"kind": kind, **(data or {})})
    return n


def notify_many(users, kind: str, title: str, body: str = "", *, data: dict | None = None, tenant=None,
                dedupe_key: str | None = None) -> int:
    made = [u for u in users
            if notify(u, kind, title, body, data=data, tenant=tenant, dedupe_key=dedupe_key, push=False)]
    if made:
        send_push(made, title, body, {"kind": kind, **(data or {})})
    return len(made)


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception:
            log.exception("notification trigger %s failed", fn.__name__)
            return None
    return wrapper


def apex_staff():
    from apps.accounts.models import User
    return User.objects.filter(role=R.APEX_ADMIN, is_active=True)


def tenant_leaders(tenant):
    """The owners of the branch's group and the branch's managers."""
    from apps.accounts.models import User
    q = Q(role=R.MANAGER, tenant=tenant)
    if tenant.owner_group_id:
        q |= Q(role=R.OWNER, owner_group_id=tenant.owner_group_id)
    return User.objects.filter(q, is_active=True)


# --- triggers ---------------------------------------------------------------------


@_safe
def payment_decided(req):
    """A receptionist approved or rejected a member's payment request."""
    member = req.member
    if member is None or member.user_id is None:
        return
    if req.status == "approved":
        notify(member.user, "payment_approved", "Payment approved",
               f"Your payment of {req.amount_due} ETB was approved.",
               data={"request_id": req.id}, tenant=req.tenant, dedupe_key=f"payment:{req.id}:approved")
    elif req.status == "rejected":
        note = f" Reason: {req.decision_note}" if req.decision_note else ""
        notify(member.user, "payment_rejected", "Payment rejected",
               f"Your payment of {req.amount_due} ETB was rejected.{note}",
               data={"request_id": req.id}, tenant=req.tenant, dedupe_key=f"payment:{req.id}:rejected")


@_safe
def branch_request_decided(req):
    """Tell the owner who asked for the branch."""
    from apps.accounts.models import User
    users = [req.requested_by] if req.requested_by_id else list(
        User.objects.filter(role=R.OWNER, owner_group_id=req.owner_group_id, is_active=True))
    if req.status == "approved":
        kind, title, body = "branch_request_approved", "Branch approved", f"{req.name} was approved and is ready to use."
    else:
        note = f" Reason: {req.decision_note}" if req.decision_note else ""
        kind, title, body = "branch_request_rejected", "Branch request rejected", f"{req.name} was not approved.{note}"
    for u in users:
        notify(u, kind, title, body, data={"branch_request_id": req.id, "tenant_id": req.tenant_id},
               dedupe_key=f"branch_request:{req.id}:{req.status}")


@_safe
def tenant_status_changed(tenant, new_status: str, reason: str = ""):
    if new_status not in ("locked", "suspended"):
        return
    why = f" Reason: {reason}" if reason else ""
    notify_many(tenant_leaders(tenant), "apex_locked", f"{tenant.name} is {new_status}",
                f"This branch was {new_status} by the platform.{why}", data={"tenant_id": tenant.id},
                tenant=tenant)


@_safe
def announce(announcement: Announcement) -> int:
    """In-app notifications for a published announcement (members and/or staff).
    Idempotent: stamps `notified_at`."""
    from apps.accounts.models import User
    if announcement.notified_at or announcement.published_at > timezone.now():
        return 0
    aud = announcement.audience
    roles = []
    if aud in ("member", "all"):
        roles.append(R.MEMBER)
    if aud in ("staff", "all"):
        roles += sorted(R.STAFF_ROLES)
    users = list(User.objects.filter(tenant=announcement.tenant, is_active=True, role__in=roles))
    n = notify_many(users, "announcement", announcement.title, announcement.body,
                    data={"announcement_id": announcement.id}, tenant=announcement.tenant,
                    dedupe_key=f"announcement:{announcement.id}")
    Announcement.objects.filter(pk=announcement.pk).update(notified_at=timezone.now())
    return n


# --- daily generators (also run by `manage.py generate_notifications`) ---------------

EXPIRY_WARNING_DAYS = 7
APEX_DUE_WARNING_DAYS = 30


def generate_member_notifications(today: date | None = None) -> int:
    """Payment due / in grace / blocked, and membership expiring, for members with a login.
    One notification per member, kind and day."""
    from apps.members.models import Member
    from apps.payments import services as pay

    today = today or timezone.localdate()
    made = 0
    members = Member.objects.filter(status="active", user__isnull=False, tenant__status="active") \
        .select_related("user", "tenant")
    for m in members:
        try:
            ev = pay.evaluate_subject(m, today)
        except Exception:
            log.exception("evaluation failed for member %s", m.id)
            continue
        when = ev.due_on.isoformat() if ev.due_on else ""
        amount = f"{ev.amount:g} ETB" if ev.amount is not None else "your fee"
        if ev.phase == "ask":
            kind, title = "payment_due", "Payment due"
            body = f"Your payment of {amount} is due on {when}." if when else f"Your payment of {amount} is due."
        elif ev.phase == "grace":
            kind, title = "payment_grace", "Payment overdue: grace period"
            body = f"Your payment of {amount} is overdue. Pay by {ev.grace_ends_on} to keep entry."
        elif ev.phase == "blocked":
            kind, title = "payment_blocked", "Entry blocked until you pay"
            body = f"Your payment of {amount} is overdue and entry is blocked."
        elif ev.phase in ("covered", "upcoming") and ev.next_due_on and \
                0 <= (ev.next_due_on - today).days <= EXPIRY_WARNING_DAYS:
            kind, title = "membership_expiring", "Membership expiring soon"
            body = f"Your membership runs out on {ev.next_due_on.isoformat()}."
        else:
            continue
        if notify(m.user, kind, title, body, data={"phase": ev.phase, "due_on": when}, tenant=m.tenant,
                  dedupe_key=f"{kind}:{today.isoformat()}"):
            made += 1
    return made


def generate_apex_notifications(today: date | None = None) -> int:
    """Apex invoice due soon / overdue, and locked branches, to the owner and manager."""
    from apps.billing.models import ApexInvoice
    from apps.billing.services import APEX_GRACE_DAYS
    from apps.tenants.models import Tenant

    today = today or timezone.localdate()
    made = 0
    soon = today + timedelta(days=APEX_DUE_WARNING_DAYS)
    for inv in ApexInvoice.objects.filter(status__in=["due", "overdue"],
                                          tenant__is_illustration=False).select_related("tenant"):
        t = inv.tenant
        if t.status == "pending":
            continue
        if inv.due_date < today:
            kind, title = "apex_invoice_overdue", "Fee to Apex Solution is overdue"
            body = (f"{t.name}: the {inv.kind} fee of {inv.amount} ETB was due on {inv.due_date}. Pay within "
                    f"{APEX_GRACE_DAYS} days of that date to keep the branch open.")
        elif inv.due_date <= soon:
            kind, title = "apex_invoice_due", "Fee to Apex Solution is due soon"
            body = f"{t.name}: the {inv.kind} fee of {inv.amount} ETB is due on {inv.due_date}."
        else:
            continue
        made += notify_many(tenant_leaders(t), kind, title, body, tenant=t,
                            data={"invoice_id": inv.id, "tenant_id": t.id},
                            dedupe_key=f"{kind}:{inv.id}:{today.isoformat()}")
    for t in Tenant.objects.filter(status="locked"):
        made += notify_many(tenant_leaders(t), "apex_locked", f"{t.name} is locked",
                            t.status_reason or "Contact Apex Solution to unlock this branch.", tenant=t,
                            data={"tenant_id": t.id}, dedupe_key=f"apex_locked:{t.id}:{today.isoformat()}")
    return made


def generate_announcement_notifications(now=None) -> int:
    """Fan out announcements whose publish time arrived after they were created."""
    now = now or timezone.now()
    made = 0
    for a in Announcement.objects.filter(notified_at__isnull=True, published_at__lte=now).select_related("tenant"):
        if a.expires_at and a.expires_at <= now:
            Announcement.objects.filter(pk=a.pk).update(notified_at=now)
            continue
        made += announce(a) or 0
    return made


def generate_all(today: date | None = None) -> dict:
    return {"members": generate_member_notifications(today), "apex": generate_apex_notifications(today),
            "announcements": generate_announcement_notifications()}


def register_push_token(user, token: str, platform: str) -> PushToken:
    obj, _ = PushToken.objects.update_or_create(token=token, defaults={"user": user, "platform": platform})
    return obj
