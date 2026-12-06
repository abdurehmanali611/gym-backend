from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.db.models import Sum

from apps.payments.models import PaymentRequest, WalkIn

from .models import Expense

ZERO = Decimal("0.00")


def _q(v) -> Decimal:
    return Decimal(v or 0).quantize(Decimal("0.01"))


def daily_figures(tenant, day: date, user=None) -> dict:
    """Cash taken and spent on `day`. With `user`, only what that person handled
    (the receptionist's own shift); without, the whole branch."""
    pay = PaymentRequest.objects.filter(tenant=tenant, status="approved", method="cash", decided_at__date=day)
    walk = WalkIn.objects.filter(tenant=tenant, method="cash", valid_from__date=day)
    spent = Expense.objects.filter(tenant=tenant, spent_on=day)
    if user is not None:
        pay, walk = pay.filter(decided_by=user), walk.filter(approved_by=user)
        spent = spent.filter(recorded_by=user)
    payments = _q(pay.aggregate(t=Sum("amount_due"))["t"])
    walk_ins = _q(walk.aggregate(t=Sum("amount"))["t"])
    expenses = _q(spent.aggregate(t=Sum("amount"))["t"])
    return {"payments": payments, "walk_ins": walk_ins, "cash_in": payments + walk_ins, "expenses": expenses,
            "payment_count": pay.count(), "walk_in_count": walk.count()}


def non_cash_totals(tenant, day: date) -> dict:
    out = {}
    for method in ("telebirr", "cbe"):
        a = PaymentRequest.objects.filter(tenant=tenant, status="approved", method=method,
                                          decided_at__date=day).aggregate(t=Sum("amount_due"))["t"]
        b = WalkIn.objects.filter(tenant=tenant, method=method, valid_from__date=day).aggregate(t=Sum("amount"))["t"]
        out[method] = _q(_q(a) + _q(b))
    return out


def fill_closing(closing, user_scope) -> None:
    """Recompute cash_in, expenses, expected and difference from the books."""
    f = daily_figures(closing.tenant, closing.date, user_scope)
    closing.cash_in, closing.expenses = f["cash_in"], f["expenses"]
    closing.expected = _q(closing.opening) + closing.cash_in - closing.expenses
    closing.difference = _q(closing.counted) - closing.expected
