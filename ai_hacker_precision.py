"""Experimental, read-only precision auditor for the AI Hacker paper lab.

This module is deliberately NOT imported by the live scanner. It validates supplied
market evidence and returns a paper-only assessment. Missing/stale evidence fails
closed; it never creates or places orders.
"""
from datetime import datetime, timezone
from math import isfinite

TIMEFRAMES = ("1m", "5m", "15m")
MAX_AGE_MS = {"1m": 3 * 60_000, "5m": 12 * 60_000, "15m": 35 * 60_000}


def _number(value):
    try:
        result = float(value)
        return result if isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def validate_candles(rows, timeframe, now_ms=None):
    """Validate chronological, closed OHLCV candles; return (ok, errors, metrics)."""
    errors = []
    metrics = {}
    if timeframe not in MAX_AGE_MS:
        return False, ["unsupported timeframe"], metrics
    if not isinstance(rows, list) or len(rows) < 25:
        return False, ["at least 25 candles are required"], metrics

    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    seen = set()
    previous_start = None
    clean = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            errors.append(f"candle {index}: invalid row")
            continue
        start = _number(row.get("start_time"))
        values = {key: _number(row.get(key)) for key in ("open", "high", "low", "close", "volume")}
        if start is None or any(value is None for value in values.values()):
            errors.append(f"candle {index}: missing/non-numeric OHLCV")
            continue
        start = int(start)
        if start in seen:
            errors.append(f"duplicate candle timestamp: {start}")
            continue
        seen.add(start)
        if previous_start is not None and start <= previous_start:
            errors.append("candles are not in strictly ascending order")
        previous_start = start
        o, h, low, close, volume = (values[k] for k in ("open", "high", "low", "close", "volume"))
        if min(o, h, low, close) <= 0 or volume < 0 or h < max(o, low, close) or low > min(o, h, close):
            errors.append(f"candle {index}: invalid OHLCV relationships")
            continue
        if row.get("closed") is not True:
            errors.append(f"candle {index}: candle is not confirmed closed")
        clean.append((start, close, volume))

    if errors:
        return False, errors[:12], metrics
    if len(clean) < 25:
        return False, ["not enough valid candles"], metrics
    age = now_ms - clean[-1][0]
    if age < 0:
        return False, ["latest candle timestamp is in the future"], metrics
    if age > MAX_AGE_MS[timeframe]:
        return False, [f"stale {timeframe} candle ({age // 1000}s old)"], metrics

    closes = [item[1] for item in clean]
    volumes = [item[2] for item in clean]
    metrics = {
        "count": len(clean),
        "last_close": closes[-1],
        "last_candle_age_ms": age,
        "volume_ratio_5_vs_20": (
            (sum(volumes[-5:]) / 5) / (sum(volumes[-25:-5]) / 20)
            if sum(volumes[-25:-5]) > 0 else None
        ),
        "ema9": _ema(closes, 9),
        "ema21": _ema(closes, 21),
        "rsi14": _rsi(closes, 14),
    }
    metrics["direction"] = (
        "UP" if metrics["last_close"] > metrics["ema9"] > metrics["ema21"]
        else "DOWN" if metrics["last_close"] < metrics["ema9"] < metrics["ema21"]
        else "MIXED"
    )
    return True, [], metrics


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = value * alpha + result * (1.0 - alpha)
    return result


def _rsi(values, period=14):
    if len(values) <= period:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(change, 0.0) for change in changes[-period:]]
    losses = [max(-change, 0.0) for change in changes[-period:]]
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))


def assess_paper_candidate(candles_by_timeframe, option_chain=None, fundamentals=None,
                           now_ms=None):
    """Return an evidence audit for paper testing only, never a live trading signal."""
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    errors, metrics = [], {}
    for timeframe in TIMEFRAMES:
        ok, problems, result = validate_candles(
            (candles_by_timeframe or {}).get(timeframe), timeframe, now_ms
        )
        if not ok:
            errors.extend(f"{timeframe}: {problem}" for problem in problems)
        else:
            metrics[timeframe] = result

    if errors:
        return {
            "mode": "PAPER_ONLY",
            "status": "DATA_REJECTED",
            "eligible": False,
            "score": 0,
            "errors": errors,
            "timeframes": metrics,
            "reason": "खराब, अधूरा या पुराना डेटा होने पर सिग्नल नहीं बनाया जाएगा।",
        }

    directions = [metrics[tf]["direction"] for tf in TIMEFRAMES]
    aligned = directions[0] == directions[1] == directions[2] and directions[0] != "MIXED"
    option_ok = _valid_option_evidence(option_chain, now_ms)
    fundamental_ok = _valid_fundamental_evidence(fundamentals, now_ms)
    score = 0
    score += 35 if aligned else 0
    score += 15 if metrics["1m"]["direction"] == metrics["5m"]["direction"] else 0
    score += 15 if metrics["5m"]["volume_ratio_5_vs_20"] is not None and metrics["5m"]["volume_ratio_5_vs_20"] >= 1.2 else 0
    score += 20 if option_ok else 0
    score += 15 if fundamental_ok else 0

    eligible = aligned and option_ok and fundamental_ok and score >= 85
    return {
        "mode": "PAPER_ONLY",
        "status": "PAPER_STRONG_CANDIDATE" if eligible else "PAPER_WAIT",
        "eligible": eligible,
        "score": score,
        "direction": directions[-1] if aligned else "MIXED",
        "timeframes": metrics,
        "checks": {
            "multi_timeframe_alignment": aligned,
            "option_chain_valid": option_ok,
            "fundamental_evidence_valid": fundamental_ok,
        },
        "reason": (
            "सभी आवश्यक जाँचें पास; केवल Paper Lab में आगे मूल्यांकन करें।"
            if eligible else "मजबूत उम्मीदवार के लिए सभी स्वतंत्र पुष्टियाँ उपलब्ध नहीं हैं।"
        ),
        "disclaimer": "यह परीक्षण परिणाम है, लाभ/सटीकता की गारंटी या live order recommendation नहीं।",
    }


def _valid_option_evidence(data, now_ms):
    if not isinstance(data, dict) or data.get("confirmed") is not True:
        return False
    ts = _number(data.get("timestamp_ms"))
    spread = _number(data.get("spread_pct"))
    bid = _number(data.get("bid"))
    ask = _number(data.get("ask"))
    volume = _number(data.get("volume"))
    oi = _number(data.get("open_interest"))
    return bool(
        ts is not None and 0 <= now_ms - ts <= 60_000
        and spread is not None and 0 <= spread <= 2
        and bid is not None and ask is not None and 0 < bid <= ask
        and volume is not None and volume > 0
        and oi is not None and oi > 0
    )


def _valid_fundamental_evidence(data, now_ms):
    if not isinstance(data, dict) or data.get("reviewed") is not True:
        return False
    ts = _number(data.get("timestamp_ms"))
    sources = data.get("source_count")
    risk = data.get("risk_level")
    return bool(
        ts is not None and 0 <= now_ms - ts <= 30 * 60_000
        and isinstance(sources, int) and sources >= 2
        and risk in ("LOW", "NORMAL")
    )
