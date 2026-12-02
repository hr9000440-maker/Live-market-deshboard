import unittest

from options_strong_signals import market_risk_levels


class OptionPremiumRiskLevelTests(unittest.TestCase):
    def test_configured_levels_use_same_contract_premium_unit(self):
        levels = market_risk_levels(100.0, 12.0, 0.50)
        self.assertIsNotNone(levels)
        self.assertAlmostEqual(levels["sl"], 75.0)
        self.assertAlmostEqual(levels["tp1"], 125.0)
        self.assertAlmostEqual(levels["tp2"], 150.0)
        self.assertAlmostEqual(levels["tp3"], 175.0)
        self.assertLess(levels["sl"], 100.0)
        self.assertLess(100.0, levels["tp1"])
        self.assertLess(levels["tp1"], levels["tp2"])
        self.assertLess(levels["tp2"], levels["tp3"])

    def test_buy_call_and_buy_put_share_premium_math(self):
        # Direction selects the contract; premium risk levels are identical
        # for BUY CALL and BUY PUT once the selected contract's entry is known.
        call = market_risk_levels(240.0, 18.0, 0.42)
        put = market_risk_levels(240.0, 18.0, 0.61)
        for levels in (call, put):
            self.assertEqual(
                [levels["sl"], levels["tp1"], levels["tp2"], levels["tp3"]],
                [180.0, 300.0, 360.0, 420.0],
            )

    def test_invalid_inputs_fail_closed(self):
        for args in ((0, 10, 0.5), (100, 0, 0.5), (100, 10, 0), (100, 10, 1.1)):
            self.assertIsNone(market_risk_levels(*args))


if __name__ == "__main__":
    unittest.main()
