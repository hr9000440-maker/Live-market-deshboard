import unittest

from scripts.merge_option_positions import merge


class MergeOptionPositionsTests(unittest.TestCase):
    def test_merges_new_records_from_parallel_scanners(self):
        remote = [{"key": "BTC|A", "status": "PENDING_ENTRY", "created_at": "2026-12-13T10:00:00Z"}]
        local = [{"key": "ETH|B", "status": "PENDING_ENTRY", "created_at": "2026-12-13T10:01:00Z"}]
        result = merge(remote, local)
        self.assertEqual({x["key"] for x in result}, {"BTC|A", "ETH|B"})

    def test_newer_monitor_snapshot_wins_and_peak_stage_are_monotonic(self):
        remote = [{"key": "BTC|A", "status": "ACTIVE", "last_checked": "2026-12-13T10:00:00Z", "peak": 120, "stage": 1}]
        local = [{"key": "BTC|A", "status": "ACTIVE", "last_checked": "2026-12-13T10:05:00Z", "peak": 115, "stage": 2}]
        result = merge(remote, local)[0]
        self.assertEqual(result["last_checked"], "2026-12-13T10:05:00Z")
        self.assertEqual(result["peak"], 120)
        self.assertEqual(result["stage"], 2)

    def test_terminal_outcome_is_not_overwritten_by_stale_active_snapshot(self):
        remote = [{"key": "BTC|A", "status": "STOPPED", "last_checked": "2026-12-13T10:00:00Z", "stage": 1}]
        local = [{"key": "BTC|A", "status": "ACTIVE", "last_checked": "2026-12-13T10:05:00Z", "stage": 0}]
        result = merge(remote, local)[0]
        self.assertEqual(result["status"], "STOPPED")
        self.assertEqual(result["stage"], 1)


if __name__ == "__main__":
    unittest.main()
