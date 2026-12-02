import unittest

from options_strong_signals import market_risk_levels
from option_risk import resolve_option_delta
from datetime import datetime, timezone


class MarketRiskLevelsTests(unittest.TestCase):
    def test_option_premium_percentage_levels(self):
        levels = market_risk_levels(100.0, 20.0, -0.5)
        self.assertEqual(levels["risk_unit"], 25.0)
        self.assertEqual(levels["sl"], 75.0)
        self.assertEqual(levels["tp1"], 125.0)
        self.assertEqual(levels["tp2"], 150.0)
        self.assertEqual(levels["tp3"], 175.0)
        self.assertLess(levels["sl"], 100.0)
        self.assertLess(100.0, levels["tp1"])
        self.assertLess(levels["tp1"], levels["tp2"])
        self.assertLess(levels["tp2"], levels["tp3"])

    def test_missing_or_invalid_inputs_fail_closed(self):
        for args in ((100, 0, 0.5), (100, 20, None), (10, 20, 0.5),
                     (100, float("nan"), 0.5), (100, 20, 1.5)):
            with self.subTest(args=args):
                self.assertIsNone(market_risk_levels(*args))

    def test_iv_fallback_estimates_call_and_put_delta(self):
        now = datetime(2026, 11, 29, tzinfo=timezone.utc)
        call = resolve_option_delta({
            "instrument_name": "BTC-01JAN27-90000-C",
            "option_type": "C", "expiry": "01JAN27",
            "strike": 90000, "mark_iv": 50,
        }, 90000, now=now)
        put = resolve_option_delta({
            "instrument_name": "BTC-01JAN27-90000-P",
            "option_type": "P", "expiry": "01JAN27",
            "strike": 90000, "mark_iv": 0.5,
        }, 90000, now=now)
        self.assertIsNotNone(call)
        self.assertIsNotNone(put)
        self.assertEqual(call["source"], "IV_BLACK_SCHOLES_ESTIMATE")
        self.assertEqual(put["source"], "IV_BLACK_SCHOLES_ESTIMATE")
        self.assertAlmostEqual(call["delta"] + put["delta"], 1.0, places=5)

    def test_live_delta_takes_precedence_over_iv(self):
        result = resolve_option_delta({
            "instrument_name": "BTC-01JAN27-90000-P",
            "option_type": "P", "expiry": "01JAN27",
            "strike": 90000, "delta": -0.42, "mark_iv": 50,
        }, 90000, now=datetime(2026, 11, 29, tzinfo=timezone.utc))
        self.assertEqual(result, {"delta": 0.42, "source": "LIVE_GREEKS"})


if __name__ == "__main__":
    unittest.main()
