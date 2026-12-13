import unittest

from options_strong_signals import market_risk_levels


class MarketStructureOptionRiskTests(unittest.TestCase):
    def test_levels_map_underlying_pivots_by_live_delta(self):
        structure = {"sl": 90.0, "tp1": 110.0, "tp2": 120.0, "tp3": 140.0}
        levels = market_risk_levels(100.0, 12.0, 0.50, structure, 100.0)
        self.assertIsNotNone(levels)
        self.assertEqual(levels["sl"], 95.0)
        self.assertEqual(levels["tp1"], 105.0)
        self.assertEqual(levels["tp2"], 110.0)
        self.assertEqual(levels["tp3"], 120.0)
        self.assertEqual(levels["risk_unit"], 5.0)

    def test_call_and_put_map_their_underlying_structure_separately(self):
        call = market_risk_levels(240.0, 18.0, 0.42,
            {"sl": 100.0, "tp1": 300.0, "tp2": 340.0, "tp3": 400.0}, 200.0)
        put = market_risk_levels(240.0, 18.0, 0.61,
            {"sl": 300.0, "tp1": 150.0, "tp2": 120.0, "tp3": 80.0}, 200.0)
        self.assertEqual(call["sl"], 198.0)
        self.assertEqual(call["tp1"], 282.0)
        self.assertEqual(put["sl"], 179.0)
        self.assertEqual(put["tp1"], 270.5)

    def test_missing_or_invalid_structure_fails_closed(self):
        for args in ((100, 12, 0.5, None, 100), (100, 12, 0.5, {}, 100),
                     (100, 12, 0, {"sl":90,"tp1":110,"tp2":120,"tp3":130}, 100)):
            self.assertIsNone(market_risk_levels(*args))


if __name__ == "__main__":
    unittest.main()
