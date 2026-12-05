import unittest

from jackpot_option_signals import jackpot_profit_targets


class JackpotProfitTargetTests(unittest.TestCase):
    def test_targets_are_true_premium_multiples(self):
        targets = jackpot_profit_targets(12.5)
        self.assertEqual(targets, {"tp1": 25.0, "tp2": 62.5, "tp3": 125.0})

    def test_invalid_entry_fails_closed(self):
        for value in (0, -1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    jackpot_profit_targets(value)


if __name__ == "__main__":
    unittest.main()
