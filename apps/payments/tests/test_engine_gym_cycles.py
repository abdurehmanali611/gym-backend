"""Gym additions to the engine: daily and weekly cycles."""
import unittest
from datetime import date

from apps.payments import engine as pe

D = date
I = pe.InstructionRule
V = pe.InvoiceRow


def run(today, instruction, created=D(2026, 3, 1), invoices=()):
    return pe.evaluate(today, mode="paid", is_active=True, created_on=created, instruction=instruction,
                       periods=[], invoices=list(invoices))


class DayCycles(unittest.TestCase):
    def test_weekly_cycle_bounds(self):
        rule = I(billing_cycle="weekly")
        self.assertEqual(pe.cycle_bounds(D(2026, 3, 2), rule, 0), (D(2026, 3, 2), D(2026, 3, 8)))
        self.assertEqual(pe.cycle_bounds(D(2026, 3, 2), rule, 2), (D(2026, 3, 16), D(2026, 3, 22)))

    def test_daily_cycle_bounds_and_index(self):
        rule = I(billing_cycle="daily")
        self.assertEqual(pe.cycle_bounds(D(2026, 3, 2), rule, 3), (D(2026, 3, 5), D(2026, 3, 5)))
        self.assertEqual(pe.cycle_index(D(2026, 3, 2), rule, D(2026, 3, 2)), 0)
        self.assertEqual(pe.cycle_index(D(2026, 3, 2), rule, D(2026, 3, 9)), 7)

    def test_weekly_cycle_index_matches_bounds(self):
        rule = I(billing_cycle="weekly")
        anchor = D(2026, 3, 2)
        for offset in range(0, 60):
            today = anchor + (D(2026, 3, 3) - D(2026, 3, 2)) * offset
            k = pe.cycle_index(anchor, rule, today)
            start, end = pe.cycle_bounds(anchor, rule, k)
            self.assertLessEqual(start, today)
            self.assertLessEqual(today, end)

    def test_prepaid_weekly_first_week_is_covered_then_asked(self):
        rule = I(billing_cycle="weekly", is_prepayment=True, start_ask_days=2, amount=300)
        first = run(D(2026, 3, 3), rule, created=D(2026, 3, 1))
        self.assertEqual(first.kind, "paid")
        self.assertEqual(first.phase, "covered")
        # Week 1 is 1-7 March. Week 2 must be paid by 7 March (prepaid deadline),
        # and the request opens 2 days earlier.
        ask = run(D(2026, 3, 5), rule, created=D(2026, 3, 1))
        self.assertEqual(ask.phase, "ask")
        self.assertEqual(ask.due_on, D(2026, 3, 7))

    def test_prepaid_daily_blocked_after_deadline_without_payment(self):
        rule = I(billing_cycle="daily", is_prepayment=True, start_ask_days=0, grace_days=0, amount=50)
        ev = run(D(2026, 3, 3), rule, created=D(2026, 3, 1))
        self.assertEqual(ev.phase, "blocked")

    def test_paid_invoice_covers_the_cycle(self):
        rule = I(billing_cycle="weekly", is_prepayment=True, start_ask_days=2, amount=300)
        paid = V(id=1, period_id=None, due_date=D(2026, 3, 8), status="paid", amount=300)
        ev = run(D(2026, 3, 5), rule, created=D(2026, 3, 1), invoices=[paid])
        self.assertEqual(ev.phase, "covered")


if __name__ == "__main__":
    unittest.main()
