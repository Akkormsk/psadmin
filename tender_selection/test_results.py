from decimal import Decimal
from django.test import SimpleTestCase
from .results import winner_scenario


class ResultScenarioTests(SimpleTestCase):
    def test_winner_required_cost_is_not_competitor_fact(self):
        values = winner_scenario(750000, 600000, 10000, 5, 30)
        self.assertEqual(values["cost"], Decimal("539423.08"))
        self.assertEqual(values["profit"], Decimal("173076.92"))
        self.assertEqual(values["our_profit"], Decimal("102500.00"))

    def test_unknown_cost_does_not_make_profit_zero(self):
        values = winner_scenario(750000, None, 0, 5, 30)
        self.assertIsNone(values["our_profit"])
        self.assertIsNone(values["our_roi"])
        self.assertIsNone(winner_scenario(None, None, 0, 5, 30))
