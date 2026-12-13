import unittest

from market_movement_engine import analyze_rows, multi_timeframe_signal, market_structure_levels


def trend_rows(direction="up", n=100):
    rows = []
    price = 100.0
    for i in range(n):
        drift = 0.8 if direction == "up" else -0.8
        op = price
        close = price + drift
        high = max(op, close) + 0.35 + (i % 3) * 0.05
        low = min(op, close) - 0.35 - (i % 4) * 0.04
        rows.append([i * 900000, str(op), str(high), str(low), str(close), str(100 + i % 7), (i+1)*900000-1])
        price = close
    return rows


class MarketMovementEngineTests(unittest.TestCase):
    def test_indicators_are_weighted_evidence_not_all_mandatory(self):
        state = analyze_rows(trend_rows("up"))
        self.assertEqual(state["side"], "BUY")
        self.assertGreater(state["bull_score"], state["bear_score"])
        self.assertIn("adx", state)
        self.assertIn("plus_di", state)
        self.assertIn("vwap", state)

    def test_four_timeframe_alignment_can_produce_strong_signal(self):
        rows = trend_rows("up")
        result = multi_timeframe_signal({"15m": rows, "1h": rows, "2h": rows, "4h": rows})
        self.assertEqual(result["side"], "BUY")
        self.assertEqual(result["signal_class"], "STRONG")
        self.assertIn("4h", result["timeframes"])

    def test_opposing_higher_timeframe_does_not_turn_15m_into_false_strong(self):
        rows_up = trend_rows("up")
        rows_down = trend_rows("down")
        result = multi_timeframe_signal({"15m": rows_up, "1h": rows_down, "2h": rows_down, "4h": rows_down})
        self.assertNotEqual(result["signal_class"], "STRONG")

    def test_one_opposing_higher_timeframe_keeps_signal_early_not_strong(self):
        rows_up = trend_rows("up")
        rows_down = trend_rows("down")
        result = multi_timeframe_signal({"15m": rows_up, "1h": rows_up, "2h": rows_up, "4h": rows_down})
        self.assertEqual(result["signal_class"], "EARLY")
        self.assertEqual(result["side"], "BUY")

    def test_market_structure_returns_protective_stop_and_four_distinct_targets(self):
        rows = trend_rows("up")
        levels = market_structure_levels(rows, "BUY", float(rows[-1][4]))
        self.assertLess(levels["sl"], float(rows[-1][4]))
        self.assertLess(levels["tp1"], levels["tp2"])
        self.assertLess(levels["tp2"], levels["tp3"])
        self.assertLess(levels["tp3"], levels["tp4"])

    def test_sell_structure_returns_protective_stop_and_descending_targets(self):
        rows = trend_rows("down")
        price = float(rows[-1][4])
        levels = market_structure_levels(rows, "SELL", price)
        self.assertGreater(levels["sl"], price)
        self.assertGreater(levels["tp1"], levels["tp2"])
        self.assertGreater(levels["tp2"], levels["tp3"])
        self.assertGreater(levels["tp3"], levels["tp4"])


if __name__ == "__main__":
    unittest.main()
