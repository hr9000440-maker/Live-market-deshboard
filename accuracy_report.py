"""Daily paper-option accuracy reporting from the shared option position ledger.
No exchange orders are placed. Unknown/expired-without-settlement records are not guessed.
"""
import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
CLOSED_WIN = {"TRAIL_STOPPED", "TARGET_HIT"}  # TARGET_HIT is a terminal status from the legacy tracker.
CLOSED_LOSS = {"STOPPED"}
EXPIRED = {"EXPIRED", "EXPIRED_BEFORE_ENTRY"}


def _date_ist(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def build_accuracy_report(path="state/option_positions.json", day=None, coin=None):
    if not os.path.exists(path):
        return {
            "status": "NO_LEDGER", "date": day or datetime.now(IST).date().isoformat(),
            "message": "अभी पेपर ट्रेड ledger उपलब्ध नहीं है; कोई Accuracy अनुमान से नहीं बनाई गई।",
            "total_signals": 0, "entry_confirmed": 0, "pending_entry": 0,
            "resolved": 0, "wins": 0, "losses": 0, "accuracy_pct": None,
            "tp1_reached": 0, "tp2_reached": 0, "tp3_reached": 0,
            "unresolved_expiry": 0, "legacy_target_hits": 0, "strategies": {},
        }
    try:
        with open(path, "r", encoding="utf-8") as handle:
            records = json.load(handle)
        if not isinstance(records, list):
            raise ValueError("ledger must be a list")
    except (OSError, ValueError, TypeError) as exc:
        return {"status": "LEDGER_ERROR", "message": str(exc)[:180]}

    target_day = day or datetime.now(IST).date().isoformat()
    requested_coin = str(coin or "").strip().upper()
    rows = []
    for p in records:
        if not isinstance(p, dict):
            continue
        if requested_coin and str(p.get("coin") or "").upper() != requested_coin:
            continue
        created_day = _date_ist(p.get("created_at") or p.get("signal_time"))
        if created_day == target_day:
            rows.append(p)

    stats = {
        "total_signals": len(rows), "entry_confirmed": 0, "pending_entry": 0,
        "resolved": 0, "wins": 0, "losses": 0,
        "tp1_reached": 0, "tp2_reached": 0, "tp3_reached": 0,
        "unresolved_expiry": 0, "open_active": 0, "excluded_before_entry": 0,
        "legacy_target_hits": 0,
    }
    by_strategy = defaultdict(lambda: {
        "signals": 0, "entry_confirmed": 0, "resolved": 0, "wins": 0,
        "losses": 0, "tp1": 0, "tp2": 0, "tp3": 0, "legacy_target_hits": 0,
    })
    for p in rows:
        status = str(p.get("status") or "UNKNOWN").upper()
        strategy = str(p.get("signal_type") or "NORMAL").upper()
        s = by_strategy[strategy]
        s["signals"] += 1
        entered = bool(p.get("paper_entry_price") or p.get("entry_confirmed_at") or status in {
            "ACTIVE", "STOPPED", "TRAIL_STOPPED", "TARGET_HIT", "EXPIRED"
        })
        if entered:
            stats["entry_confirmed"] += 1
            s["entry_confirmed"] += 1
        elif status == "PENDING_ENTRY":
            stats["pending_entry"] += 1
        elif status == "EXPIRED_BEFORE_ENTRY":
            stats["excluded_before_entry"] += 1

        stage = max(0, min(3, int(p.get("stage") or 0)))
        for n, key in ((1, "tp1_reached"), (2, "tp2_reached"), (3, "tp3_reached")):
            if stage >= n:
                stats[key] += 1
                s["tp" + str(n)] += 1
        if status in CLOSED_WIN:
            stats["resolved"] += 1
            stats["wins"] += 1
            s["resolved"] += 1
            s["wins"] += 1
            if status == "TARGET_HIT":
                stats["legacy_target_hits"] += 1
                s["legacy_target_hits"] += 1
        elif status in CLOSED_LOSS:
            # STOPPED can also mean a profit-protecting trailing stop. If the
            # recorded stop is at/above the confirmed paper entry, the exit is
            # non-loss-making and must not be counted as a losing trade.
            profitable_stop = False
            if status == "STOPPED":
                try:
                    entry_price = float(p.get("paper_entry_price") or p.get("entry") or 0)
                    stop_price = float(p.get("sl") or 0)
                    profitable_stop = entry_price > 0 and stop_price >= entry_price
                except (TypeError, ValueError):
                    profitable_stop = False
            stats["resolved"] += 1
            s["resolved"] += 1
            if profitable_stop:
                stats["wins"] += 1
                s["wins"] += 1
            else:
                stats["losses"] += 1
                s["losses"] += 1
        elif status in EXPIRED:
            if status == "EXPIRED_BEFORE_ENTRY":
                continue
            if stage >= 1:
                stats["resolved"] += 1
                stats["wins"] += 1
                s["resolved"] += 1
                s["wins"] += 1
            else:
                stats["unresolved_expiry"] += 1
        elif status in {"ACTIVE", "RISK_LEVELS_UNAVAILABLE"}:
            stats["open_active"] += 1

    stats["accuracy_pct"] = round(stats["wins"] * 100.0 / stats["resolved"], 2) if stats["resolved"] else None
    for s in by_strategy.values():
        s["accuracy_pct"] = round(s["wins"] * 100.0 / s["resolved"], 2) if s["resolved"] else None

    return {
        "status": "OK", "date": target_day, "timezone": "Asia/Kolkata",
        **stats, "strategies": dict(by_strategy),
        "method": "Accuracy = resolved paper trades won / resolved paper trades × 100. STOPPED below entry is a loss; STOPPED at/above the confirmed paper entry is a profit-protecting stop and a win; TRAIL_STOPPED is a win after a target stage; legacy TARGET_HIT is a terminal target win. Pending, active, and expired-before-entry are excluded. Expired after entry but before TP1 remains unresolved until settlement data is available.",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
