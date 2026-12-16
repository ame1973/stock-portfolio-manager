"""Money-weighted returns require complete flows, a terminal NAV, and an unambiguous root."""

import unittest
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any

from spm_api.finance import FinanceError, money_weighted_return

D = Decimal


class TestMoneyWeightedReturn(unittest.TestCase):
    def calculate(
        self,
        flows: list[tuple[date, Decimal]] | None,
        nav: Decimal | None,
        *,
        day: date = date(2026, 1, 1),
        completeness: Any = "COMPLETE",
    ) -> tuple[Decimal | None, str]:
        result = money_weighted_return(flows, day, nav, completeness)
        return result.value, result.quality

    def assert_return(self, actual: Decimal | None, expected: Decimal) -> None:
        self.assertIsNotNone(actual)
        assert actual is not None
        self.assertLessEqual(abs(actual - expected), D("0.000000000000000000000001"))

    def test_one_year_gain_loss_and_zero_return(self) -> None:
        flows = [(date(2025, 1, 1), D("100"))]
        cases = [(D("110"), D("0.1")), (D("50"), D("-0.5")), (D("100"), D("0"))]
        for nav, expected in cases:
            with self.subTest(nav=nav):
                value, quality = self.calculate(flows, nav)
                self.assertEqual(quality, "OK")
                self.assert_return(value, expected)

    def test_multiple_dated_deposits_and_withdrawal_before_zero_terminal_nav(self) -> None:
        value, quality = self.calculate(
            [(date(2024, 1, 2), D("100")), (date(2025, 1, 1), D("100"))], D("231")
        )
        self.assertEqual(quality, "OK")
        self.assert_return(value, D("0.1"))
        value, quality = self.calculate(
            [(date(2024, 1, 2), D("100")), (date(2025, 1, 1), D("-110"))], D("0")
        )
        self.assertEqual(quality, "OK")
        self.assert_return(value, D("0.1"))

    def test_multiple_years_and_unordered_flows_have_a_reproducible_unique_rate(self) -> None:
        flows = [
            (date(2025, 1, 1), D("40")),
            (date(2023, 1, 2), D("100")),
            (date(2024, 1, 2), D("60")),
        ]
        value, quality = self.calculate(flows, D("339.062500"))
        self.assertEqual(quality, "OK")
        self.assert_return(value, D("0.25"))
        self.assertEqual(self.calculate(list(reversed(flows)), D("339.062500")), (value, quality))

    def test_large_finite_return_is_not_clipped_to_an_arbitrary_percentage(self) -> None:
        value, quality = self.calculate([(date(2025, 12, 31), D("100"))], D("200"))
        self.assertEqual(quality, "OK")
        assert value is not None
        with localcontext(prec=150):
            expected = D(2) ** 365 - 1
            self.assertLess(abs((value - expected) / expected), D("1e-40"))

    def test_date_netting_does_not_overflow_sqlite_sums(self) -> None:
        amount = D("9223372036854.775807")
        value, quality = self.calculate(
            [
                (date(2025, 1, 1), amount),
                (date(2025, 1, 1), -amount),
                (date(2025, 1, 1), D("100")),
            ],
            D("110"),
        )
        self.assertEqual(quality, "OK")
        self.assert_return(value, D("0.1"))

    def test_equal_dates_are_netted_before_deciding_whether_the_root_is_unique(self) -> None:
        value, quality = self.calculate(
            [(date(2025, 1, 1), D("200")), (date(2025, 1, 1), D("-100"))], D("110")
        )
        self.assertEqual(quality, "OK")
        self.assert_return(value, D("0.1"))

    def test_incomplete_and_missing_evidence_never_yields_a_rate(self) -> None:
        flow = [(date(2025, 1, 1), D("100"))]
        cases: list[tuple[list[tuple[date, Decimal]] | None, Decimal | None, str]] = [
            (None, D("110"), "COMPLETE"),
            (flow, None, "COMPLETE"),
        ]
        cases.extend((flow, D("110"), state) for state in ("UNKNOWN", "PARTIAL"))
        for flows, nav, state in cases:
            with self.subTest(flows=flows, nav=nav, state=state):
                self.assertEqual(
                    self.calculate(flows, nav, completeness=state), (None, "NOT_COMPUTABLE")
                )

    def test_ambiguous_or_insufficient_cash_flows_do_not_select_an_arbitrary_root(self) -> None:
        cases = [
            ([], D("100")),
            ([(date(2025, 1, 1), D("100"))], D("0")),
            ([(date(2025, 1, 1), D("-100"))], D("100")),
            ([(date(2026, 1, 1), D("100"))], D("110")),
            ([(date(2026, 1, 2), D("100"))], D("110")),
            (
                [
                    (date(2023, 1, 2), D("100")),
                    (date(2024, 1, 2), D("-230")),
                    (date(2025, 1, 1), D("132")),
                ],
                D("0"),
            ),
        ]
        for flows, nav in cases:
            with self.subTest(flows=flows, nav=nav):
                self.assertEqual(self.calculate(flows, nav), (None, "NOT_COMPUTABLE"))

    def test_invalid_financial_inputs_are_rejected_without_float_conversion(self) -> None:
        invalid: tuple[Any, ...] = (0.1, D("NaN"), D("Infinity"), D("0.0000001"))
        for amount in invalid:
            with self.subTest(amount=amount), self.assertRaises(FinanceError):
                self.calculate([(date(2025, 1, 1), amount)], D("1"))
        with self.assertRaises(FinanceError):
            self.calculate([(date(2025, 1, 1), D("100"))], D("-1"))
        with self.assertRaises(FinanceError):
            self.calculate([(datetime(2025, 1, 1), D("100"))], D("110"))
        with self.assertRaises(FinanceError):
            self.calculate([(date(2025, 1, 1), D("100"))], D("110"), completeness="BAD")

    def test_decimal_context_does_not_change_the_result(self) -> None:
        flow = [(date(2025, 1, 1), D("100"))]
        expected = self.calculate(flow, D("110"))
        with localcontext(prec=5, rounding=ROUND_DOWN):
            actual = self.calculate(flow, D("110"))
        self.assertEqual(actual, expected)

    def test_does_not_treat_unrepresentably_close_to_minus_one_as_exact_total_loss(self) -> None:
        self.assertEqual(
            self.calculate([(date(2025, 12, 31), D("100"))], D("1")),
            (None, "NOT_COMPUTABLE"),
        )


if __name__ == "__main__":
    unittest.main()
