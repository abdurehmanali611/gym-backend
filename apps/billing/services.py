from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.audit import record
from apps.payments.engine import add_months
from apps.payments.services import check_reference_free, normalize_reference
from apps.tenants.models import Tenant

from .models import ApexInvoice, ApexPayment, ApexPaymentLine

APEX_GRACE_DAYS = 15  # days after the due date before an unpaid setup fee locks a branch
RENEWAL_WINDOW_DAYS = 10  # the manager is asked for the yearly fee this long before its deadline
TRIAL_WINDOW_DAYS = 7  # and this long before a free trial ends
RENEW_AHEAD_DAYS = 30  # next yearly invoice is created this long before the period ends
OVERDUE_REASON = "The yearly fee is overdue"
TRIAL_REASON = "The free trial has ended and the setup fee is unpaid"


def _is_unpaid(inv):
    return inv.status in (ApexInvoice.Status.DUE, ApexInvoice.Status.OVERDUE, ApexInvoice.Status.SUBMITTED)


def ensure_initial_invoices(tenant: Tenant, start: date | None = None):
    """Setup fee and the first yearly fee, due on activation. Safe to call twice."""
    start = start or timezone.localdate()
    created = []
    if tenant.setup_fee > 0 and not tenant.apex_invoices.filter(kind="setup").exists():
        created.append(ApexInvoice.objects.create(
            tenant=tenant, kind="setup", amount=tenant.setup_fee, due_date=start))
    if tenant.yearly_fee > 0 and not tenant.apex_invoices.filter(kind="yearly").exists():
        end = add_months(start, 12) - timedelta(days=1)
        created.append(ApexInvoice.objects.create(
            tenant=tenant, kind="yearly", amount=tenant.yearly_fee, period_start=start, period_end=end,
            due_date=start))
    return created


def renew_tenant(tenant: Tenant, today: date | None = None):
    """Next year's invoice once the latest period is ending, or None. A branch billed at the end of each
    year (gym sign-up) stays billed at the end; one billed in advance stays billed in advance."""
    today = today or timezone.localdate()
    latest = tenant.apex_invoices.filter(kind="yearly").order_by("-period_end").first()
    if latest is None or latest.period_end is None or tenant.yearly_fee <= 0:
        return None
    if latest.period_end - today > timedelta(days=RENEW_AHEAD_DAYS):
        return None
    start = latest.period_end + timedelta(days=1)
    if tenant.apex_invoices.filter(kind="yearly", period_start=start).exists():
        return None
    end = add_months(start, 12) - timedelta(days=1)
    in_arrears = latest.due_date >= latest.period_end
    return ApexInvoice.objects.create(
        tenant=tenant, kind="yearly", amount=tenant.yearly_fee, period_start=start,
        period_end=end, due_date=end if in_arrears else start)


def create_renewals(today: date | None = None):
    """Create next year's invoice for branches whose paid period is ending."""
    today = today or timezone.localdate()
    tenants = Tenant.objects.filter(status__in=["active", "locked"], yearly_fee__gt=0, is_illustration=False)
    return [inv for inv in (renew_tenant(t, today) for t in tenants) if inv]


def is_billing_exempt(tenant: Tenant, today: date | None = None) -> bool:
    """Illustration branches, branches on hold and branches on a free trial are not chased for payment."""
    today = today or timezone.localdate()
    if tenant.is_illustration or tenant.billing_hold:
        return True
    return tenant.free_trial_ends_at is not None and today <= tenant.free_trial_ends_at


def _own_deadline(inv) -> date:
    """The deadline without any free trial. A branch's very first yearly fee that was due the day it opened
    still gets the full renewal window."""
    due = inv.due_date
    if (inv.kind == "yearly" and inv.period_start and due <= inv.period_start
            and not inv.tenant.apex_invoices.filter(kind="yearly", period_start__lt=inv.period_start).exists()):
        due = inv.period_start + timedelta(days=RENEWAL_WINDOW_DAYS)
    return due


def trial_bound(inv) -> bool:
    """The end of the free trial is what this invoice has to be paid by."""
    trial_end = inv.tenant.free_trial_ends_at
    return trial_end is not None and trial_end >= _own_deadline(inv)


def deadline(inv) -> date:
    """The last day an invoice can be paid. A free trial moves earlier deadlines to its last day."""
    return inv.tenant.free_trial_ends_at if trial_bound(inv) else _own_deadline(inv)


def _expired(inv, today) -> bool:
    """Past the point where the branch may keep working without having paid it. Only a setup fee that is not
    tied to a free trial has grace days."""
    extra = APEX_GRACE_DAYS if inv.kind == "setup" and not trial_bound(inv) else 0
    return deadline(inv) + timedelta(days=extra) < today


def apply_trial(tenant: Tenant):
    """A free trial ends with the setup fee. The first yearly fee then falls due at the end of that year,
    as it does for a gym that signed up itself."""
    trial_end = tenant.free_trial_ends_at
    if trial_end is None or not tenant.apex_invoices.filter(kind="setup").exists():
        return
    first = tenant.apex_invoices.filter(kind="yearly").order_by("period_start", "id").first()
    if (first and first.status in (ApexInvoice.Status.DUE, ApexInvoice.Status.OVERDUE) and first.period_start
            and first.period_end and first.due_date <= first.period_start <= trial_end):
        first.due_date, first.status = first.period_end, ApexInvoice.Status.DUE
        first.save(update_fields=["due_date", "status", "updated_at"])


def start_trial(tenant: Tenant, today: date | None = None):
    """Apex gave or changed a free trial: make sure there is a setup fee waiting at the end of it."""
    today = today or timezone.localdate()
    if tenant.status == Tenant.Status.ACTIVE and tenant.free_trial_ends_at and tenant.free_trial_ends_at >= today:
        ensure_initial_invoices(tenant)
        apply_trial(tenant)


def _past_grace(inv, today):
    # A payment that is waiting for apex keeps the branch open.
    return _is_unpaid(inv) and inv.status != ApexInvoice.Status.SUBMITTED and _expired(inv, today)


def _lock_if_expired(tenant: Tenant, today: date) -> bool:
    apply_trial(tenant)
    late = [i for i in tenant.apex_invoices.exclude(status="paid") if _past_grace(i, today)]
    if not late:
        return False
    tenant.status = Tenant.Status.LOCKED
    tenant.status_reason = TRIAL_REASON if any(i.kind == "setup" and trial_bound(i) for i in late) else OVERDUE_REASON
    tenant.save(update_fields=["status", "status_reason", "updated_at"])
    tenant.apex_invoices.filter(status="due", due_date__lt=today).update(status="overdue")
    return True


def enforce(tenant: Tenant, today: date | None = None):
    """Called whenever a branch's staff sign in or make a request, so the block does not wait for the
    daily billing job: issues the renewal invoice when it is time and locks an unpaid branch."""
    today = today or timezone.localdate()
    if tenant.status != Tenant.Status.ACTIVE or is_billing_exempt(tenant, today):
        return
    renew_tenant(tenant, today)
    _lock_if_expired(tenant, today)


def refresh_overdue_and_locks(today: date | None = None):
    """Mark overdue invoices and lock branches that are past their deadline.
    Returns the tenants locked in this run."""
    today = today or timezone.localdate()
    ApexInvoice.objects.filter(status="due", due_date__lt=today).exclude(tenant__is_illustration=True).exclude(tenant__billing_hold=True).exclude(
        tenant__free_trial_ends_at__gte=today).update(status="overdue")
    return [t for t in Tenant.objects.filter(status="active")
            if not is_billing_exempt(t, today) and _lock_if_expired(t, today)]


def extend_after_unlock(tenant: Tenant, today: date | None = None):
    """Apex reopened a branch that still owes: give it a fresh window instead of locking it again at once."""
    today = today or timezone.localdate()
    owing = list(tenant.apex_invoices.filter(status__in=["due", "overdue"]))
    if any(i.kind == "setup" and trial_bound(i) and _expired(i, today) for i in owing):
        tenant.free_trial_ends_at = today + timedelta(days=TRIAL_WINDOW_DAYS)
        tenant.save(update_fields=["free_trial_ends_at", "updated_at"])
    for inv in owing:
        inv.tenant = tenant
        if _expired(inv, today):
            inv.due_date = today + timedelta(days=RENEWAL_WINDOW_DAYS if inv.kind == "yearly" else 0)
            inv.status = ApexInvoice.Status.DUE
            inv.save(update_fields=["due_date", "status", "updated_at"])


def is_payment_lock(tenant: Tenant, today: date | None = None) -> bool:
    """Locked, and paying what is owed is the way back in."""
    today = today or timezone.localdate()
    if tenant.status != Tenant.Status.LOCKED or tenant.billing_hold:
        return False
    return any(_expired(i, today) for i in tenant.apex_invoices.exclude(status="paid"))


def sync_amounts(tenant: Tenant):
    """Unpaid invoices ask for the branch's current fees: the catalog price, or the amount apex set for this
    branch in its billing tab."""
    for kind, fee in (("setup", tenant.setup_fee), ("yearly", tenant.yearly_fee)):
        if fee > 0:
            tenant.apex_invoices.filter(kind=kind, status__in=["due", "overdue"]).exclude(amount=fee).update(amount=fee)


def _wanted(tenant: Tenant, today: date):
    """The invoices the manager is asked about now: yearly fees in their last ten days, whatever a free
    trial ends with in its last seven, and, once locked, everything that keeps the branch shut."""
    locked = tenant.status == Tenant.Status.LOCKED
    out = []
    for inv in tenant.apex_invoices.exclude(status="paid").order_by("due_date", "id"):
        days = (deadline(inv) - today).days
        if trial_bound(inv):
            near = days <= TRIAL_WINDOW_DAYS
        else:
            near = inv.kind == "yearly" and days <= RENEWAL_WINDOW_DAYS
        if near or (locked and _expired(inv, today)):
            out.append(inv)
    return out


def renewal_state(tenant: Tenant, today: date | None = None) -> dict:
    today = today or timezone.localdate()
    locked = tenant.status == Tenant.Status.LOCKED
    base = {"tenant_name": tenant.name, "locked": locked, "show": False, "days_left": None, "due_date": None,
            "amount": "0.00", "items": [], "pending": None, "rejected_note": None, "trial": False}
    if tenant.is_illustration or tenant.billing_hold:
        return base
    if tenant.status == Tenant.Status.ACTIVE:
        renew_tenant(tenant, today)
    apply_trial(tenant)
    sync_amounts(tenant)
    invoices = _wanted(tenant, today)
    if not invoices:
        return base
    payable = [i for i in invoices if i.status != ApexInvoice.Status.SUBMITTED]
    shown = payable or invoices
    due = min(deadline(i) for i in shown)
    lines = ApexPaymentLine.objects.filter(invoice__in=invoices).select_related("payment").order_by("-payment__id")
    waiting = next((x.payment for x in lines if x.payment.status == ApexPayment.Status.SUBMITTED), None)
    rejected = None
    if payable:
        last = next((x.payment for x in lines if x.invoice_id in {i.id for i in payable}), None)
        if last is not None and last.status == ApexPayment.Status.REJECTED:
            rejected = last.decision_note or "The payment could not be confirmed."
    base.update(
        show=True, days_left=(due - today).days, due_date=due.isoformat(), trial=any(trial_bound(i) for i in shown),
        amount=f"{sum((i.amount for i in payable), Decimal('0')):.2f}",
        items=[{"id": i.id, "kind": i.kind, "amount": f"{i.amount:.2f}", "status": i.status,
                "period_start": i.period_start, "period_end": i.period_end} for i in shown],
        pending=({"method": waiting.method, "reference": waiting.reference,
                  "amount": f"{waiting.total_amount:.2f}", "submitted_at": waiting.created_at}
                 if waiting and not payable else None),
        rejected_note=rejected)
    return base


@transaction.atomic
def submit_renewal(user, tenant: Tenant, method: str, reference: str, amount: Decimal,
                   today: date | None = None):
    """One transfer for everything the manager is asked about. Apex still has to approve it."""
    today = today or timezone.localdate()
    Tenant.objects.select_for_update().get(pk=tenant.pk)
    sync_amounts(tenant)
    invoices = [i for i in _wanted(tenant, today) if i.status != ApexInvoice.Status.SUBMITTED]
    if not invoices:
        raise ValidationError("There is nothing to pay right now.")
    total = sum((i.amount for i in invoices), Decimal("0"))
    if amount != total:
        raise ValidationError({"amount": f"The amount is now {total:.2f} ETB. Check it and send again."})
    ref = normalize_reference(reference)
    if not ref:
        raise ValidationError({"reference": "Enter the transaction or reference number."})
    check_reference_free(ref)
    try:
        payment = ApexPayment.objects.create(
            paid_by=user, owner_group=tenant.owner_group, method=method, reference=ref, total_amount=total)
    except IntegrityError:
        raise ValidationError({"reference": "This reference number was already used."})
    for inv in invoices:
        ApexPaymentLine.objects.create(payment=payment, invoice=inv, amount=inv.amount)
        inv.status = ApexInvoice.Status.SUBMITTED
        inv.save(update_fields=["status", "updated_at"])
    record(user, "apex_payment.submitted", entity="apex_payment", entity_id=payment.id, tenant=tenant,
           total=total, invoices=[i.id for i in invoices])
    return payment


def settle_payment(payment, today: date | None = None):
    """An approved apex payment marks its invoices paid and unlocks branches that
    no longer have anything past grace."""
    today = today or timezone.localdate()
    now = timezone.now()
    tenants = set()
    for line in payment.lines.select_related("invoice__tenant"):
        inv = line.invoice
        inv.status = ApexInvoice.Status.PAID
        inv.paid_at = now
        inv.save(update_fields=["status", "paid_at", "updated_at"])
        tenants.add(inv.tenant)
    for tenant in tenants:
        if tenant.status == Tenant.Status.LOCKED and not any(
                _past_grace(i, today) for i in tenant.apex_invoices.exclude(status="paid")):
            tenant.status = Tenant.Status.ACTIVE
            tenant.status_reason = ""
            tenant.save(update_fields=["status", "status_reason", "updated_at"])


def release_payment(payment, today: date | None = None):
    """A rejected payment puts its invoices back to due (or overdue)."""
    today = today or timezone.localdate()
    for line in payment.lines.select_related("invoice"):
        inv = line.invoice
        inv.status = ApexInvoice.Status.OVERDUE if inv.due_date < today else ApexInvoice.Status.DUE
        inv.save(update_fields=["status", "updated_at"])
