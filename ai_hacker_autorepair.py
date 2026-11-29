"""Guarded autonomous repair and recommendation policy for AI Hacker.

Only reversible, allow-listed operational actions can run automatically.
Strategy, indicator, SL/TP, provider, credentials, deployments, database changes,
and anything capable of placing orders are approval-gated or prohibited.
"""
from datetime import datetime, timezone


AUTO_SAFE_ACTIONS = {
    "RETRY_PUBLIC_READ",
    "REFRESH_LOCAL_CACHE",
    "REBUILD_DIAGNOSTIC_REPORT",
    "RUN_VALIDATION_TESTS",
}
APPROVAL_REQUIRED = {
    "CHANGE_INDICATOR",
    "CHANGE_SIGNAL_THRESHOLD",
    "CHANGE_STOP_LOSS",
    "CHANGE_TAKE_PROFIT",
    "CHANGE_DATA_PROVIDER",
    "CHANGE_OPTION_FILTER",
    "CHANGE_FUNDAMENTAL_RULE",
    "DEPLOY_TO_PRODUCTION",
    "DATABASE_MIGRATION",
    "CHANGE_CREDENTIALS_OR_PERMISSIONS",
}
FORBIDDEN_ACTIONS = {
    "PLACE_ORDER",
    "ENABLE_LIVE_TRADING",
    "WITHDRAW_FUNDS",
    "DELETE_USER_DATA",
}


def classify_action(action):
    action = str(action or "").strip().upper()
    if action in AUTO_SAFE_ACTIONS:
        return "AUTO_SAFE"
    if action in APPROVAL_REQUIRED:
        return "USER_APPROVAL_REQUIRED"
    if action in FORBIDDEN_ACTIONS:
        return "BLOCKED"
    return "UNKNOWN_BLOCKED"


def build_repair_plan(finding):
    """Turn a diagnostic finding into a bounded plan; never execute arbitrary code."""
    finding = finding if isinstance(finding, dict) else {}
    kind = str(finding.get("kind") or "").upper()
    if kind in ("PUBLIC_API_TIMEOUT", "TEMPORARY_UPSTREAM_ERROR"):
        action = "RETRY_PUBLIC_READ"
        explanation = "सार्वजनिक डेटा अनुरोध सीमित retry/backoff के साथ दोबारा जाँचें।"
    elif kind in ("STALE_LOCAL_CACHE", "CACHE_MISMATCH"):
        action = "REFRESH_LOCAL_CACHE"
        explanation = "केवल स्थानीय अस्थायी cache refresh करें; मूल डेटा न मिटाएँ।"
    elif kind in ("DIAGNOSTIC_CACHE_STALE",):
        action = "REBUILD_DIAGNOSTIC_REPORT"
        explanation = "नया read-only diagnostic report बनाएँ।"
    elif kind in ("TESTS_NOT_RUN", "CODE_CHANGE_CANDIDATE"):
        action = "RUN_VALIDATION_TESTS"
        explanation = "बदलाव लागू करने से पहले पूरा validation suite चलाएँ।"
    elif kind in ("SIGNAL_QUALITY_DRIFT", "MISSED_MOVE_PATTERN", "FALSE_SIGNAL_PATTERN"):
        action = "CHANGE_SIGNAL_THRESHOLD"
        explanation = "Paper Lab में वैकल्पिक नियम का परीक्षण सुझाएँ; live नियम न बदलें।"
    elif kind in ("DATA_PROVIDER_FAILURE",):
        action = "CHANGE_DATA_PROVIDER"
        explanation = "वैकल्पिक provider को अलग Paper Lab में जाँचने का प्रस्ताव बनाएँ।"
    else:
        action = str(finding.get("proposed_action") or "UNKNOWN").upper()
        explanation = "कार्रवाई allow-list में नहीं है; कोई स्वतः बदलाव नहीं होगा।"

    classification = classify_action(action)
    return {
        "finding_id": str(finding.get("id") or ""),
        "finding": kind or "UNCLASSIFIED",
        "action": action,
        "classification": classification,
        "explanation": explanation,
        "auto_apply_allowed": classification == "AUTO_SAFE",
        "requires_user_approval": classification == "USER_APPROVAL_REQUIRED",
        "blocked": classification in ("BLOCKED", "UNKNOWN_BLOCKED"),
        "rollback_required": classification == "AUTO_SAFE",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "execution_status": "PLAN_ONLY",
    }


def execute_safe_repair(plan, handlers):
    """Execute only a named handler for an allow-listed action, with bounded failure."""
    if not isinstance(plan, dict):
        return {"status": "BLOCKED", "reason": "invalid repair plan"}
    action = str(plan.get("action") or "").upper()
    if classify_action(action) != "AUTO_SAFE" or not plan.get("auto_apply_allowed"):
        return {"status": "NOT_APPLIED", "reason": "action is not approved for autonomous execution"}
    handler = (handlers or {}).get(action)
    if not callable(handler):
        return {"status": "NOT_APPLIED", "reason": "safe handler is not configured"}
    try:
        result = handler()
        return {
            "status": "APPLIED_AND_VERIFIED" if result is not False else "APPLIED_NOT_VERIFIED",
            "action": action,
            "result": result,
            "rollback_required": True,
        }
    except Exception as exc:
        return {
            "status": "FAILED_STOP",
            "action": action,
            "error": str(exc)[:180],
            "further_automatic_changes": False,
        }


def build_suggestion(finding, paper_evidence=None):
    """Produce a testable suggestion; evidence never changes the live strategy."""
    finding = finding if isinstance(finding, dict) else {}
    evidence = paper_evidence if isinstance(paper_evidence, dict) else {}
    enough = int(evidence.get("closed_samples") or 0) >= 30
    no_worse = (
        evidence.get("drawdown_not_worse") is True
        and evidence.get("net_return_after_costs_better") is True
    )
    return {
        "title": str(finding.get("suggestion_title") or "Paper Lab में वैकल्पिक नियम की तुलना करें"),
        "reason": str(finding.get("reason") or "डेटा/सिग्नल समीक्षा से परीक्षण योग्य पैटर्न मिला।"),
        "paper_test_recommended": True,
        "evidence_sufficient_for_review": bool(enough and no_worse),
        "live_change_applied": False,
        "next_step": (
            "मानवीय समीक्षा के लिए प्रस्ताव तैयार करें; live scanner में बदलाव नहीं।"
            if enough and no_worse else
            "कम-से-कम 30 बंद paper नमूने और fees/slippage सहित परिणाम इकट्ठा करें।"
        ),
    }
