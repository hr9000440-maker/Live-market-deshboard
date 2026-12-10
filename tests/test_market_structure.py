import unittest
from hybrid_advisor import _market_structure


def candles_for_bullish_break():
    rows = []
    for i in range(20):
        op = 100.0
        high = 104.0
        low = 96.0
        close = 100.0
        if i == 15:
            high = 110.0
            low = 98.0
            close = 105.0
        elif i == 18:
            op, high, low, close = 108.0, 109.0, 103.0, 104.0
        elif i == 19:
            op, high, low, close = 109.0, 113.0, 111.0, 112.0
        rows.append([i * 900000, str(op), str(high), str(low), str(close), "10", (i + 1) * 900000 - 1, "0"])
    return rows


class MarketStructureTests(unittest.TestCase):
    def test_bullish_break_and_context(self):
        result = _market_structure(candles_for_bullish_break())
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(result["structure"], "BOS")
        self.assertEqual(result["direction"], "UP")
        self.assertEqual(result["broken_level"], 110.0)
        self.assertEqual(result["fair_value_gap"]["type"], "BULLISH")
        self.assertEqual(result["order_block"]["type"], "BULLISH")

    def test_insufficient_candles(self):
        result = _market_structure(candles_for_bullish_break()[:8])
        self.assertEqual(result["status"], "DATA INCOMPLETE")


if __name__ == "__main__":
    unittest.main()
