#!/usr/bin/env python3
"""Merge concurrent option-position ledger updates without losing scanner or monitor state."""
import json
import sys
from datetime import datetime, timezone


TERMINAL = {"STOPPED", "TRAIL_STOPPED", "TARGET_HIT", "EXPIRED", "EXPIRED_BEFORE_ENTRY"}
STATUS_RANK = {
    "RISK_LEVELS_UNAVAILABLE": 0, "PENDING_ENTRY": 2, "ACTIVE": 3,
    "EXPIRED_BEFORE_ENTRY": 4, "EXPIRED": 5, "STOPPED": 5,
    "TARGET_HIT": 6, "TRAIL_STOPPED": 6,
}


def _load(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, list) else []
    except FileNotFoundError:
        return []


def _stamp(record):
    for key in ("last_checked", "entry_confirmed_at", "updated_at", "created_at"):
        value = record.get(key)
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError):
            pass
    return 0.0


def _identity(record):
    key = str(record.get("key") or record.get("signal_key") or "").strip()
    if key:
        return key
    return "|".join(str(record.get(k) or "") for k in (
        "coin", "contract", "signal_type", "signal_candle_time", "created_at"
    ))


def _merge_record(existing, incoming):
    old_rank = STATUS_RANK.get(str(existing.get("status") or "").upper(), 1)
    new_rank = STATUS_RANK.get(str(incoming.get("status") or "").upper(), 1)
    old_time, new_time = _stamp(existing), _stamp(incoming)
    # A terminal outcome must never be replaced by a stale ACTIVE/PENDING snapshot.
    if old_rank >= 4 and new_rank < 4:
        winner, other = existing, incoming
    elif new_rank >= 4 and old_rank < 4:
        winner, other = incoming, existing
    elif (new_rank, new_time) >= (old_rank, old_time):
        winner, other = incoming, existing
    else:
        winner, other = existing, incoming
    merged = dict(other)
    merged.update(winner)
    # Preserve monotonic monitoring fields across concurrent snapshots.
    try:
        merged["peak"] = max(float(existing.get("peak") or 0), float(incoming.get("peak") or 0))
    except (TypeError, ValueError):
        pass
    try:
        merged["stage"] = max(int(existing.get("stage") or 0), int(incoming.get("stage") or 0))
    except (TypeError, ValueError):
        pass
    return merged


def merge(remote, local):
    merged = {}
    order = []
    for record in remote + local:
        if not isinstance(record, dict):
            continue
        key = _identity(record)
        if not key:
            continue
        if key not in merged:
            merged[key] = dict(record)
            order.append(key)
        else:
            merged[key] = _merge_record(merged[key], record)
    return [merged[key] for key in order]


def main():
    if len(sys.argv) != 4:
        raise SystemExit("usage: merge_option_positions.py REMOTE.json LOCAL.json OUTPUT.json")
    records = merge(_load(sys.argv[1]), _load(sys.argv[2]))
    with open(sys.argv[3], "w", encoding="utf-8") as handle:
        json.dump(records, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    print("Merged option ledger records:", len(records))


if __name__ == "__main__":
    main()
