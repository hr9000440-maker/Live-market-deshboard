import unittest

from options_strong_signals import market_risk_levels
from option_risk import resolve_option_delta
from track_option_positions import runner_trailing_floor
from datetime import datetime, timezone


class MarketRiskLevelsTests(unittest.TestCase):
    def test_runner_trailing_floor_never_widens_and_tracks_peak(self):
        # At TP3, retain at least TP2 and 85% of the peak.
        first = runner_trailing_floor(100, 115, 125, 200, 100, stage=3)
        self.assertEqual(first, 170)
        # A later lower peak cannot lower the already-established stop.
        later = runner_trailing_floor(100, 115, 125, 180, first, stage=3)
        self.assertEqual(later, first)
        # A higher peak ratchets the stop upward.
        higher = runner_trailing_floor(100, 115, 125, 240, later, stage=3)
        self.assertEqual(higher, 204)
        self.assertGreaterEqual(higher, later)

    def test_runner_stage_floors(self):
        self.assertEqual(runner_trailing_floor(100,115,125,120,0,stage=1), 102)
        self.assertEqual(runner_trailing_floor(100,115,125,140,0,stage=2), 119)
        self.assertEqual(runner_trailing_floor(100,115,125,140,0,stage=3), 125)
    def test_delta_atr_levels(self):
        levels = market_risk_levels(100.0, 20.0, -0.5)
        self.assertEqual(levels["risk_unit"], 10.0)
        self.assertEqual(levels["sl"], 90.0)
        self.assertEqual(levels["tp1"], 115.0)
        self.assertEqual(levels["tp2"], 125.0)
        self.assertEqual(levels["tp3"], 140.0)
        self.assertLess(levels["sl"], 100.0)
        self.assertLess(100.0, levels["tp1"])
        self.assertLess(levels["tp1"], levels["tp2"])
        self.assertLess(levels["tp2"], levels["tp3"])

    def test_missing_or_invalid_inputs_fail_closed(self):
        for args in ((100, 0, 0.5), (100, 20, None),
                     (100, float("nan"), 0.5), (100, 20, 1.5), (5, 20, 0.5)):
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
