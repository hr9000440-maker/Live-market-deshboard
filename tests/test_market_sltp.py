import unittest

from options_strong_signals import market_risk_levels
from track_option_positions import runner_trailing_floor


class MarketMovementRiskTests(unittest.TestCase):
    def test_runner_trailing_floor_never_widens_and_tracks_market_volatility(self):
        first = runner_trailing_floor(100, 115, 125, 200, 100, stage=3, risk_unit=12)
        self.assertEqual(first, 188)
        later = runner_trailing_floor(100, 115, 125, 180, first, stage=3, risk_unit=12)
        self.assertEqual(later, first)
        higher = runner_trailing_floor(100, 115, 125, 240, later, stage=3, risk_unit=12)
        self.assertEqual(higher, 228)
        self.assertGreaterEqual(higher, later)

    def test_runner_stage_floors(self):
        self.assertEqual(runner_trailing_floor(100,115,125,120,0,stage=1,risk_unit=10), 110)
        self.assertEqual(runner_trailing_floor(100,115,125,140,0,stage=2,risk_unit=10), 130)
        self.assertEqual(runner_trailing_floor(100,115,125,140,0,stage=3,risk_unit=10), 130)

    def test_market_structure_levels_map_to_option_premium(self):
        structure = {"sl": 80.0, "tp1": 110.0, "tp2": 130.0, "tp3": 160.0}
        levels = market_risk_levels(100.0, 15.0, 0.5, structure, 100.0)
        self.assertEqual(levels["sl"], 90.0)
        self.assertEqual(levels["tp1"], 105.0)
        self.assertEqual(levels["tp2"], 115.0)
        self.assertEqual(levels["tp3"], 130.0)

    def test_invalid_market_structure_fails_closed(self):
        self.assertIsNone(market_risk_levels(100, 15, 0.5, None, 100))


if __name__ == "__main__":
    unittest.main()
