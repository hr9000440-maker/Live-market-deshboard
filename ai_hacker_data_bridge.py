"""Read-only live-data bridge for the isolated AI Hacker paper lab.

Uses public Bybit linear klines for candles. Option-chain rows are accepted only
when the upstream adapter supplies a genuine source timestamp; proxy response time
is deliberately not treated as quote time. No trading or account endpoints.
"""
from datetime import datetime, timezone

from ai_hacker_precision import assess_paper_candidate


BYBIT_INTERVALS = {"1m": "1", "5m": "5", "15m": "15"}


def fetch_closed_candles(fetch_json, coin, timeframe, limit=100, now_ms=None):
    if timeframe not in BYBIT_INTERVALS:
        raise ValueError("unsupported timeframe")
    coin = str(coin).upper()
    if coin not in ("BTC", "ETH", "BNB", "ZEC"):
        raise ValueError("unsupported coin")
    interval = BYBIT_INTERVALS[timeframe]
    url = (
        "https://api.bybit.com/v5/market/kline?category=linear&symbol="
        + coin + "USDT&interval=" + interval + "&limit=" + str(min(max(int(limit), 25), 200))
    )
    payload = fetch_json(url, timeout=10)
    if not isinstance(payload, dict) or payload.get("retCode") != 0:
        raise RuntimeError("Bybit kline API returned an invalid response")
    raw = (payload.get("result") or {}).get("list") or []
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    rows = []
    interval_ms = int(interval) * 60_000
    for item in reversed(raw):
        if not isinstance(item, list) or len(item) < 6:
            continue
        try:
            start = int(item[0])
            close_time = start + interval_ms - 1
            if close_time >= now_ms:
                continue
            row = {
                "start_time": start,
                "open": float(item[1]),
                "high": float(item[2]),
                "low": float(item[3]),
                "close": float(item[4]),
                "volume": float(item[5]),
                "closed": True,
            }
            rows.append(row)
        except (TypeError, ValueError, OverflowError):
            continue
    return rows


def normalize_option_chain(option_payload, now_ms=None):
    """Map existing dashboard option rows without inventing quote timestamps."""
    if not isinstance(option_payload, dict):
        return None
    source_ts = option_payload.get("source_timestamp_ms")
    if source_ts is None:
        # The current proxy updated_at is server response time, not upstream quote time.
        return None
    contracts = []
    for row in option_payload.get("rows") or []:
        if not isinstance(row, dict):
            continue
        contracts.append({
            "symbol": row.get("instrument_name", ""),
            "side": row.get("option_type", ""),
            "strike": row.get("strike"),
            "bid": row.get("bid_price"),
            "ask": row.get("ask_price"),
            "volume": row.get("volume"),
            "open_interest": row.get("open_interest"),
            "iv": row.get("iv"),
            "delta": row.get("delta"),
            "gamma": row.get("gamma"),
            "theta": row.get("theta"),
            "vega": row.get("vega"),
        })
    return {
        "confirmed": bool(contracts),
        "timestamp_ms": source_ts,
        "contracts": contracts,
    }


def audit_coin(fetch_json, coin, option_payload=None, fundamentals=None, now_ms=None):
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    candles, fetch_errors = {}, []
    for timeframe in ("1m", "5m", "15m"):
        try:
            candles[timeframe] = fetch_closed_candles(
                fetch_json, coin, timeframe, now_ms=now_ms
            )
        except Exception as exc:
            fetch_errors.append(timeframe + ": " + str(exc)[:160])
    normalized_options = normalize_option_chain(option_payload, now_ms)
    result = assess_paper_candidate(
        candles, normalized_options, fundamentals, now_ms=now_ms
    )
    result.update({
        "coin": str(coin).upper(),
        "source": "Bybit V5 public linear candles",
        "option_chain_status": (
            "UPSTREAM_TIMESTAMP_MISSING" if normalized_options is None
            else "VALIDATED_BY_PAPER_AUDITOR"
        ),
        "fundamental_status": "NOT_CONNECTED" if fundamentals is None else "REVIEWED",
        "fetch_errors": fetch_errors,
        "mode": "PAPER_ONLY",
    })
    return result
