import unittest

from options_strong_signals import market_risk_levels


class DeltaAtrRiskLevelTests(unittest.TestCase):
    def test_configured_levels_use_underlying_atr_times_delta(self):
        levels = market_risk_levels(100.0, 12.0, 0.50)
        self.assertIsNotNone(levels)
        self.assertAlmostEqual(levels["sl"], 94.0)
        self.assertAlmostEqual(levels["tp1"], 109.0)
        self.assertAlmostEqual(levels["tp2"], 115.0)
        self.assertAlmostEqual(levels["tp3"], 124.0)
        self.assertLess(levels["sl"], 100.0)
        self.assertLess(100.0, levels["tp1"])
        self.assertLess(levels["tp1"], levels["tp2"])
        self.assertLess(levels["tp2"], levels["tp3"])

    def test_call_and_put_use_their_own_delta_for_risk(self):
        # Direction selects the contract; premium risk levels are identical
        # for BUY CALL and BUY PUT once the selected contract's entry is known.
        call = market_risk_levels(240.0, 18.0, 0.42)
        put = market_risk_levels(240.0, 18.0, 0.61)
        self.assertEqual([call["sl"], call["tp1"], call["tp2"], call["tp3"]],
                         [232.44, 251.34, 258.9, 270.24])
        self.assertEqual([put["sl"], put["tp1"], put["tp2"], put["tp3"]],
                         [229.02, 256.47, 267.45, 283.92])
        self.assertNotEqual(call["risk_unit"], put["risk_unit"])

    def test_invalid_inputs_fail_closed(self):
        for args in ((0, 10, 0.5), (100, 0, 0.5), (100, 10, 0), (100, 10, 1.1)):
            self.assertIsNone(market_risk_levels(*args))


if __name__ == "__main__":
    unittest.main()
