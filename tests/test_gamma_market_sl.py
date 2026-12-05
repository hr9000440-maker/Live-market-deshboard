import math
import unittest

from gamma_blast_early_detector import market_movement_sl


class GammaBlastMarketStopTests(unittest.TestCase):
    def test_delta_atr_stop_in_usd_premium_units(self):
        self.assertAlmostEqual(market_movement_sl(100.0, 10.0, -0.5), 90.0)

    def test_delta_atr_stop_without_quote_conversion(self):
        self.assertAlmostEqual(market_movement_sl(100.0, 10.0, 0.5), 95.0)

    def test_coin_denominated_option_premium_converts_entry_only(self):
        # Example: 0.001 coin premium × $65,000 spot = $65 USD entry.
        # Underlying ATR is already $100; Delta 0.5 gives $50 risk, not $3.25m.
        entry_usd = 0.001 * 65000.0
        stop = market_movement_sl(entry_usd, 100.0, 0.5)
        self.assertAlmostEqual(stop, 15.0)

    def test_invalid_or_unusable_risk_inputs_fail_closed(self):
        invalid = (
            (0, 10, 0.5, 1),
            (100, 0, 0.5, 1),
            (100, 10, 0, 1),
            (100, 10, 1.1, 1),
            (5, 20, 0.5, 1),
            (100, float("nan"), 0.5, 1),
            (100, 10, 0.5, float("inf")),
        )
        for args in invalid:
            with self.subTest(args=args):
                self.assertIsNone(market_movement_sl(*args))

    def test_stop_is_below_entry_and_positive(self):
        stop = market_movement_sl(20.0, 2.0, 0.5, 1.0)
        self.assertIsNotNone(stop)
        self.assertGreater(stop, 0)
        self.assertLess(stop, 20.0)


if __name__ == "__main__":
    unittest.main()
