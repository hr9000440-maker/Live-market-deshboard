import importlib.util
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "signal-auditor.py"
SPEC = importlib.util.spec_from_file_location("signal_auditor", MODULE_PATH)
AUDITOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDITOR)


class MissedMoveAuditRegressionTests(unittest.TestCase):
    def test_large_wick_with_tiny_body_is_not_directional_missed_move(self):
        state = {}
        captured = []
        original_diag = AUDITOR.pro_1h_diagnostics
        original_read = AUDITOR.read_json
        try:
            AUDITOR.pro_1h_diagnostics = lambda rows, expected_side=None: captured.append((rows, expected_side)) or {}
            AUDITOR.read_json = lambda path, default: {"trades": []}
            hourly = [{"t": i * 3600000, "o": 100, "h": 101, "l": 99, "c": 100, "v": 1}
                      for i in range(230)]
            market = {"BTC": {"1h": hourly, "15m": [
                {"t": 230 * 3600000, "o": 100, "h": 102, "l": 98, "c": 100.1, "v": 1}
            ]}}
            alerts = AUDITOR.detect_missed_moves(state, market)
            self.assertEqual(alerts, [])
            self.assertEqual(captured, [])
        finally:
            AUDITOR.pro_1h_diagnostics = original_diag
            AUDITOR.read_json = original_read

    def test_historical_move_uses_only_hourly_candles_closed_by_its_close(self):
        state = {}
        seen = []
        original_diag = AUDITOR.pro_1h_diagnostics
        original_read = AUDITOR.read_json
        try:
            def capture(rows, expected_side=None):
                seen.append((rows[-1]["t"] if rows else None, expected_side))
                return {"ready": True, "buy_core": False, "sell_core": False,
                        "observable_failures": ["test"], "note": ""}
            AUDITOR.pro_1h_diagnostics = capture
            AUDITOR.read_json = lambda path, default: {"trades": []}
            hourly = [{"t": i * 3600000, "o": 100, "h": 101, "l": 99, "c": 100, "v": 1}
                      for i in range(232)]
            candle_time = 230 * 3600000
            market = {"BTC": {"1h": hourly, "15m": [
                {"t": candle_time, "o": 100, "h": 101, "l": 98.5, "c": 99, "v": 1}
            ]}}
            alerts = AUDITOR.detect_missed_moves(state, market)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(seen, [(229 * 3600000, "SELL / SHORT")])
            self.assertIn("15m move: -1.00%", alerts[0])
            self.assertEqual(state["market_moves"]["BTC:" + str(candle_time)]["pro_1h"]["hourly_candle_close_utc"],
                             "1970-01-10T14:00:00+00:00")
        finally:
            AUDITOR.pro_1h_diagnostics = original_diag
            AUDITOR.read_json = original_read

    def test_adx_and_supertrend_are_computed_for_completed_ohlc(self):
        rising = []
        for i in range(260):
            close = 100.0 + i * 0.8
            rising.append({"t": i*3600000, "o": close-0.3, "h": close+0.4,
                           "l": close-0.5, "c": close, "v": 100+i})
        adx = AUDITOR.adx_value(rising,14)
        st = AUDITOR.supertrend_value(rising,10,3.0)
        self.assertIsNotNone(adx)
        self.assertGreater(adx["adx"],25)
        self.assertEqual(st["direction"],"BUY")
        diag = AUDITOR.pro_1h_diagnostics(rising,"BUY / LONG")
        self.assertIsNotNone(diag["adx14"])
        self.assertEqual(diag["supertrend_direction"],"BUY")
        self.assertTrue(diag["expected_core_pass"])

    def test_directional_diagnostics_only_report_blockers_for_requested_side(self):
        rising = [100.0 * (1.005 ** i) for i in range(240)]
        bullish_rows = [{"c": value} for value in rising]
        buy = AUDITOR.pro_1h_diagnostics(bullish_rows, "BUY / LONG")
        sell = AUDITOR.pro_1h_diagnostics(bullish_rows, "SELL / SHORT")
        self.assertTrue(buy["expected_core_pass"])
        self.assertEqual(buy["observable_failures"], [])
        self.assertFalse(sell["expected_core_pass"])
        self.assertTrue(all(item.startswith("SELL ") for item in sell["observable_failures"]))


if __name__ == "__main__":
    unittest.main()
