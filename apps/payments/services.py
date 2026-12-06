"""Glue between the pure engine and the database. Works for any payment subject:
a Member or a FreelanceTrainer (both expose .instruction, .payment_requests,
.joined_on and .status)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.audit import reference_in_use

from . import engine as pe
from .models import PaymentInstruction, PaymentPeriod, PaymentRequest

_ENGINE_STATUS = {
    PaymentRequest.Status.APPROVED: "paid",
    PaymentRequest.Status.DUE: "pending",
    PaymentRequest.Status.SUBMITTED: "pending",
    PaymentRequest.Status.REJECTED: "pending",
}


def normalize_reference(value) -> str | None:
    ref = (value or "").strip().upper()
    return ref or None


def check_reference_free(ref: str | None, *, exclude=None):
    if ref and reference_in_use(ref, exclude=exclude):
        raise ValidationError({"reference": "This reference number was already used."})


def get_instruction(subject) -> PaymentInstruction | None:
    try:
        return subject.instruction
    except PaymentInstruction.DoesNotExist:
        return None


def _subject_kwargs(subject) -> dict:
    return {"member": subject} if hasattr(subject, "plan") else {"freelancer": subject}


def load_inputs(subject) -> dict | None:
    """Everything the engine needs for `subject`, read once so it can be evaluated
    at several dates."""
    if subject.status != "active":
        return None
    instr = get_instruction(subject)
    rule = None
    periods: list[pe.PeriodRow] = []
    if instr is not None and instr.is_active:
        rule = pe.InstructionRule(
            billing_cycle=instr.billing_cycle, is_prepayment=instr.is_prepayment,
            start_ask_days=instr.start_ask_days, grace_days=instr.grace_days, amount=float(instr.amount))
        periods = [pe.PeriodRow(p.id, p.start_date, p.end_date, float(p.amount), p.is_trial)
                   for p in instr.periods.all()]
    reqs = list(subject.payment_requests.all())
    invoices = [pe.InvoiceRow(r.id, r.period_id, r.due_date, _ENGINE_STATUS[r.status], float(r.amount_due))
                for r in reqs]
    pending = {r.id for r in reqs if r.status == PaymentRequest.Status.SUBMITTED}
    return dict(mode="paid", is_active=True, created_on=subject.joined_on, instruction=rule,
                periods=periods, invoices=invoices, pending_invoice_ids=pending)


def evaluate_inputs(inputs: dict | None, today: date) -> pe.Evaluation:
    if inputs is None:
        # Frozen and inactive subjects are never asked and never blocked.
        return pe.Evaluation(kind="inactive", phase="none", source="subject_status")
    return pe.evaluate(today, **inputs)


def evaluate_subject(subject, today: date | None = None) -> pe.Evaluation:
    return evaluate_inputs(load_inputs(subject), today or timezone.localdate())


evaluate_member = evaluate_subject  # older name, kept for callers


def sync_request(subject, today: date | None = None):
    """Create the due payment request the engine says is open, if there is none yet.
    Returns (evaluation, request-or-None)."""
    ev = evaluate_subject(subject, today)
    if not ev.required or ev.amount is None:
        return ev, None
    instr = get_instruction(subject)
    if instr is None:
        return ev, None
    if ev.invoice_id:
        return ev, subject.payment_requests.filter(pk=ev.invoice_id).first()
    period = PaymentPeriod.objects.filter(pk=ev.pay_period_id).first() if ev.pay_period_id else None
    start = ev.pay_start or (period.start_date if period else None)
    end = ev.pay_end or (period.end_date if period else None)
    if start is None or end is None:
        return ev, None
    req, _ = PaymentRequest.objects.get_or_create(
        due_date=start, period=period, **_subject_kwargs(subject),
        defaults=dict(tenant=subject.tenant, instruction=instr, period_start=start, period_end=end,
                      amount_due=Decimal(str(ev.amount)).quantize(Decimal("0.01"))),
    )
    return ev, req


def record_first_payment(subject, *, method: str, reference, user, amount=None):
    """The receptionist took the first cycle's payment at registration. Record it
    as an approved request so revenue is tracked from day one."""
    instr = get_instruction(subject)
    if instr is None:
        raise ValidationError({"first_payment": "Set a plan or payment instruction first."})
    start = subject.joined_on
    _, end = pe.cycle_bounds(start, pe.InstructionRule(billing_cycle=instr.billing_cycle), 0)
    ref = normalize_reference(reference)
    if method != "cash" and not ref:
        raise ValidationError({"reference": "A reference number is required for Telebirr and CBE."})
    check_reference_free(ref)
    try:
        with transaction.atomic():
            return PaymentRequest.objects.create(
                tenant=subject.tenant, instruction=instr, period_start=start, period_end=end,
                due_date=start, amount_due=amount or instr.amount, status=PaymentRequest.Status.APPROVED,
                method=method, reference=ref, submitted_at=timezone.now(), decided_by=user,
                decided_at=timezone.now(), **_subject_kwargs(subject),
            )
    except IntegrityError:
        raise ValidationError({"reference": "This reference number was already used."})
