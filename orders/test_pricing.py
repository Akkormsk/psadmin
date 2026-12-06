from decimal import Decimal as D
from unittest import TestCase

from .pricing import LinePrice, apply_to_all, calculate_order


class OrderPricingTests(TestCase):
    def test_coefficient_keeps_manual_prices(self):
        lines = [LinePrice(100, 100), LinePrice(100, 50, 80)]
        rows, _ = calculate_order(lines, 3)
        self.assertEqual([r["sale_unit"] for r in rows], [D("300"), D("80")])

    def test_single_and_bulk_reset(self):
        lines = [LinePrice(1, 100, 150), LinePrice(1, 50, 80)]
        self.assertEqual(lines[0].reset().sale_unit(2), D("200"))
        self.assertEqual([r.sale_unit(2) for r in apply_to_all(lines)], [D("200"), D("100")])

    def test_unknown_cost_retains_manual_price(self):
        line = LinePrice(1, None, 150)
        self.assertEqual(apply_to_all([line])[0], line)
        rows, totals = calculate_order([line], 2)
        self.assertEqual(rows[0]["sale_unit"], D("150"))
        self.assertIsNone(totals["profit"])
        self.assertIsNone(totals["total_cost"])

    def test_zero_is_known_and_manual_zero_is_not_auto(self):
        self.assertEqual(LinePrice(1, 0).sale_unit(2), D("0"))
        self.assertEqual(LinePrice(1, 100, 0).sale_unit(2), D("0"))

    def test_vat_and_shared_expenses(self):
        _, totals = calculate_order([LinePrice(1, 100, 210), LinePrice(1, 50, 105)], 2, 5, 20, 10)
        self.assertEqual(totals["sale_total"], D("315"))
        self.assertEqual(totals["vat"], D("15"))
        self.assertEqual(totals["revenue_ex_vat"], D("300"))
        self.assertEqual(totals["total_cost"], D("180"))
        self.assertEqual(totals["profit"], D("120"))
        _, no_vat = calculate_order([LinePrice(1, 100, 210)], 2, 0)
        self.assertEqual(no_vat["vat"], D("0"))

    def test_unit_rounding_precedes_total(self):
        rows, totals = calculate_order([LinePrice(3, D("1.01"))], D("1.5"))
        self.assertEqual(rows[0]["sale_unit"], D("1.52"))
        self.assertEqual(totals["sale_total"], D("4.56"))

    def test_invalid_numbers(self):
        for value in ("NaN", "Infinity", -1, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                LinePrice(1, value)
        with self.assertRaises(ValueError):
            calculate_order([], 2, 101)

    def test_empty_and_unpriced_are_unknown(self):
        _, totals = calculate_order([], 2)
        self.assertIsNone(totals["sale_total"])
        _, totals = calculate_order([LinePrice(1, None)], 2)
        self.assertIsNone(totals["sale_total"])
        self.assertIsNone(totals["profit"])
