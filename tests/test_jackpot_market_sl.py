import unittest

from jackpot_option_signals import market_stop_loss


class MarketStopLossTests(unittest.TestCase):
    def test_stop_uses_underlying_atr_times_absolute_delta(self):
        stop, risk = market_stop_loss(100.0, 10.0, -0.5)
        self.assertAlmostEqual(risk, 5.0)
        self.assertAlmostEqual(stop, 95.0)
        self.assertLess(stop, 100.0)

    def test_rejects_risk_unit_that_consumes_entire_premium(self):
        with self.assertRaises(ValueError):
            market_stop_loss(5.0, 10.0, 0.8)

    def test_rejects_invalid_delta(self):
        with self.assertRaises(ValueError):
            market_stop_loss(100.0, 2.0, 1.2)

    def test_rejects_non_finite_inputs(self):
        with self.assertRaises(ValueError):
            market_stop_loss(100.0, float("nan"), 0.5)


if __name__ == "__main__":
    unittest.main()
