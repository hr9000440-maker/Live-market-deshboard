import math
import unittest

from track_option_positions import tighten_buy_option_stop
from signal_audit_checker import count_resolved_signals


class RiskStopGuardTests(unittest.TestCase):
    def test_discards_legacy_stop_at_or_above_entry(self):
        self.assertEqual(tighten_buy_option_stop(100.0, 110.0, 90.0), 90.0)
        self.assertEqual(tighten_buy_option_stop(100.0, 100.0, 90.0), 90.0)

    def test_keeps_only_valid_tighter_existing_stop(self):
        self.assertEqual(tighten_buy_option_stop(100.0, 95.0, 90.0), 95.0)
        self.assertEqual(tighten_buy_option_stop(100.0, 85.0, 90.0), 90.0)

    def test_rejects_invalid_candidate_stop(self):
        for candidate in (0.0, -1.0, 100.0, 101.0, math.nan, math.inf):
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    tighten_buy_option_stop(100.0, 0.0, candidate)

    def test_buy_option_levels_must_be_strictly_ordered(self):
        from track_option_positions import buy_option_levels_valid
        self.assertTrue(buy_option_levels_valid(100, 75, 125, 150, 175))
        self.assertFalse(buy_option_levels_valid(100, 105, 125, 150, 175))
        self.assertFalse(buy_option_levels_valid(100, 75, 100, 150, 175))
        self.assertFalse(buy_option_levels_valid(100, 75, 125, 150, 150))
        self.assertFalse(buy_option_levels_valid(100, None, 125, 150, 175))


class SignalAuditCountTests(unittest.TestCase):
    def test_pending_and_blocked_records_are_not_resolved(self):
        statuses = {
            "ACTIVE": 1,
            "PENDING_ENTRY": 2,
            "RISK_LEVELS_UNAVAILABLE": 1,
            "STOPPED": 3,
            "TRAIL_STOPPED": 1,
            "TARGET_HIT": 2,
            "EXPIRED": 1,
            "EXPIRED_BEFORE_ENTRY": 1,
        }
        self.assertEqual(count_resolved_signals(statuses), 8)


class PaperStrategyImportTests(unittest.TestCase):
    def test_paper_strategy_imports_shared_candle_provider(self):
        import freqtrade_paper_strategy
        from options_strong_signals import candles
        self.assertTrue(callable(candles))
        self.assertTrue(callable(freqtrade_paper_strategy.build_candidate))


if __name__ == "__main__":
    unittest.main()
