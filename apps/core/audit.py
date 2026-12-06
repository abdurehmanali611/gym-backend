"""One call to record an audit row. Never raises: auditing must not break a request."""
import logging

from . import roles as R
from .models import AuditLog

log_ = logging.getLogger(__name__)


def record(actor, action: str, *, tenant=None, entity: str = "", entity_id="", **detail):
    try:
        tenant = tenant or getattr(actor, "tenant", None)
        AuditLog.objects.create(
            tenant=tenant,
            actor=actor if getattr(actor, "pk", None) else None,
            actor_name=getattr(actor, "username", "") or "",
            action=action,
            entity=entity,
            entity_id=str(entity_id or ""),
            detail={k: (str(v) if not isinstance(v, (int, float, bool, str, type(None), list, dict)) else v)
                    for k, v in detail.items()},
        )
    except Exception:  # pragma: no cover - audit must never block the action
        log_.exception("audit write failed for %s", action)


def branch_trail(tenant):
    """What a branch may read: its own rows, written by its gym or by the system.
    What Apex staff did to the branch is the platform's trail, not the branch's."""
    return AuditLog.objects.filter(tenant=tenant).exclude(actor__role__in=R.PLATFORM_ROLES)


def reference_in_use(reference: str | None, *, exclude=None) -> bool:
    """A bank reference number may be used once across the whole system: gym
    payments, walk-ins and apex payments. Rejected payments free theirs."""
    if not reference:
        return False
    from apps.apex.models import GymSignup
    from apps.billing.models import ApexPayment
    from apps.payments.models import PaymentRequest, WalkIn

    checks = [
        PaymentRequest.objects.filter(reference=reference),
        WalkIn.objects.filter(reference=reference),
        ApexPayment.objects.filter(reference=reference).exclude(status="rejected"),
        # A gym sign-up holds its reference while apex is checking it.
        GymSignup.objects.filter(reference=reference, status="pending"),
    ]
    for qs in checks:
        if exclude is not None and qs.model is type(exclude):
            qs = qs.exclude(pk=exclude.pk)
        if qs.exists():
            return True
    return False
