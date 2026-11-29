import unittest

from ai_hacker_autorepair import (
    build_repair_plan, classify_action, execute_safe_repair, build_suggestion
)


class GuardedAutoRepairTests(unittest.TestCase):
    def test_safe_retry_can_be_auto_applied(self):
        plan = build_repair_plan({"id": "a1", "kind": "PUBLIC_API_TIMEOUT"})
        result = execute_safe_repair(plan, {"RETRY_PUBLIC_READ": lambda: {"ok": True}})
        self.assertEqual(result["status"], "APPLIED_AND_VERIFIED")

    def test_strategy_change_needs_user_approval(self):
        plan = build_repair_plan({"kind": "SIGNAL_QUALITY_DRIFT"})
        self.assertEqual(plan["classification"], "USER_APPROVAL_REQUIRED")
        called = []
        result = execute_safe_repair(plan, {"CHANGE_SIGNAL_THRESHOLD": lambda: called.append(1)})
        self.assertEqual(result["status"], "NOT_APPLIED")
        self.assertEqual(called, [])

    def test_live_orders_are_blocked(self):
        self.assertEqual(classify_action("PLACE_ORDER"), "BLOCKED")

    def test_unknown_action_is_blocked(self):
        plan = build_repair_plan({"proposed_action": "RUN_SHELL_COMMAND"})
        self.assertTrue(plan["blocked"])

    def test_failed_safe_repair_stops(self):
        plan = build_repair_plan({"kind": "STALE_LOCAL_CACHE"})
        result = execute_safe_repair(plan, {"REFRESH_LOCAL_CACHE": lambda: 1 / 0})
        self.assertEqual(result["status"], "FAILED_STOP")
        self.assertFalse(result["further_automatic_changes"])

    def test_suggestion_never_changes_live_strategy(self):
        suggestion = build_suggestion(
            {"reason": "false signals"},
            {"closed_samples": 40, "drawdown_not_worse": True,
             "net_return_after_costs_better": True}
        )
        self.assertTrue(suggestion["evidence_sufficient_for_review"])
        self.assertFalse(suggestion["live_change_applied"])


if __name__ == "__main__":
    unittest.main()
