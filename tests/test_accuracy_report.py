import json
import tempfile
import unittest
from pathlib import Path

from accuracy_report import build_accuracy_report


class DailyOptionAccuracyTests(unittest.TestCase):
    def test_legacy_target_hit_counts_as_resolved_win(self):
        records = [
            {"created_at": "2026-12-08T05:00:00+00:00", "status": "TARGET_HIT", "stage": 0},
            {"created_at": "2026-12-08T05:05:00+00:00", "status": "TRAIL_STOPPED", "stage": 1},
            {"created_at": "2026-12-08T05:10:00+00:00", "status": "STOPPED", "stage": 0},
            {"created_at": "2026-12-08T05:15:00+00:00", "status": "EXPIRED", "stage": 0},
            {"created_at": "2026-12-08T05:20:00+00:00", "status": "EXPIRED_BEFORE_ENTRY", "stage": 0},
            {"created_at": "2026-12-08T05:25:00+00:00", "status": "STOPPED", "stage": 0,
             "entry": 16.48, "paper_entry_price": 11.99, "sl": 12.45, "signal_type": "JACKPOT"},
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "option_positions.json"
            path.write_text(json.dumps(records), encoding="utf-8")
            report = build_accuracy_report(str(path), day="2026-12-08")

        self.assertEqual(report["total_signals"], 6)
        self.assertEqual(report["entry_confirmed"], 5)
        self.assertEqual(report["resolved"], 4)
        self.assertEqual(report["wins"], 3)
        self.assertEqual(report["losses"], 1)
        self.assertEqual(report["legacy_target_hits"], 1)
        self.assertEqual(report["accuracy_pct"], 75.0)
        self.assertEqual(report["unresolved_expiry"], 1)


if __name__ == "__main__":
    unittest.main()
