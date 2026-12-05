import unittest

from gamma_blast_early_detector import market_movement_sl


class GammaBlastMarketStopTests(unittest.TestCase):
    def test_delta_atr_stop_in_usd_premium_units(self):
        self.assertAlmostEqual(market_movement_sl(100.0, 10.0, -0.5), 95.0)

    def test_coin_denominated_option_premium_converts_entry_only(self):
        # 0.001 coin premium × $65,000 spot = $65 USD entry.
        # $100 underlying ATR × 0.5 Delta = $50 USD risk.
        entry_usd = 0.001 * 65000.0
        self.assertAlmostEqual(market_movement_sl(entry_usd, 100.0, 0.5), 15.0)

    def test_invalid_or_unusable_risk_inputs_fail_closed(self):
        invalid = (
            (0, 10, 0.5),
            (100, 0, 0.5),
            (100, 10, 0),
            (100, 10, 1.1),
            (5, 20, 0.5),
            (100, float("nan"), 0.5),
            (100, 10, float("inf")),
        )
        for args in invalid:
            with self.subTest(args=args):
                self.assertIsNone(market_movement_sl(*args))

    def test_stop_is_below_entry_and_positive(self):
        stop = market_movement_sl(20.0, 2.0, 0.5)
        self.assertIsNotNone(stop)
        self.assertGreater(stop, 0)
        self.assertLess(stop, 20.0)


if __name__ == "__main__":
    unittest.main()
