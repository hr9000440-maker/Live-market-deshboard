import unittest

from options_strong_signals import market_risk_levels


class MarketRiskLevelsTests(unittest.TestCase):
    def test_delta_atr_levels_are_market_derived(self):
        levels = market_risk_levels(100.0, 20.0, -0.5)
        self.assertEqual(levels["risk_unit"], 10.0)
        self.assertEqual(levels["sl"], 90.0)
        self.assertEqual(levels["tp1"], 115.0)
        self.assertEqual(levels["tp2"], 125.0)
        self.assertEqual(levels["tp3"], 140.0)

    def test_missing_or_invalid_inputs_fail_closed(self):
        for args in ((100, 0, 0.5), (100, 20, None), (10, 20, 0.5),
                     (100, float("nan"), 0.5), (100, 20, 1.5)):
            with self.subTest(args=args):
                self.assertIsNone(market_risk_levels(*args))


if __name__ == "__main__":
    unittest.main()
