import unittest

from options_strong_signals import market_risk_levels


class MarketStructureOptionTargetTests(unittest.TestCase):
    def test_zero_hero_levels_come_from_underlying_market_structure(self):
        structure = {"sl": 95.0, "tp1": 110.0, "tp2": 125.0, "tp3": 150.0}
        levels = market_risk_levels(12.0, 5.0, 0.20, structure, 100.0)
        self.assertIsNotNone(levels)
        self.assertEqual(levels["sl"], 11.0)
        self.assertEqual(levels["tp1"], 14.0)
        self.assertEqual(levels["tp2"], 17.0)
        self.assertEqual(levels["tp3"], 22.0)
        self.assertEqual(levels["risk_model"], "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE")

    def test_no_structure_fails_closed_instead_of_inventing_multiples(self):
        self.assertIsNone(market_risk_levels(12.0, 5.0, 0.20, None, 100.0))


if __name__ == "__main__":
    unittest.main()
