"""CoinBoss public MNT options-chain snapshot adapter.

Read-only. This is a collector-backed snapshot (not an executable live BBO feed).
Only fresh, non-stale Bybit MNT linear rows are accepted.
"""
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone


BASE = "https://www.coinboss.com/api/sd/options/chain"


def fetch_mnt_chain():
    query = urllib.parse.urlencode({
        "coin": "MNT",
        "exchange": "bybit",
        "kind": "linear",
        "limit": 500,
        "offset": 0,
    })
    request = urllib.request.Request(
        BASE + "?" + query,
        headers={
            "Accept": "application/json",
            "User-Agent": "LiveMarketDashboard/1.0 (read-only options market data)",
        },
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        payload = json.loads(response.read().decode("utf-8"))

    if not isinstance(payload, dict) or payload.get("success") is not True:
        reason = payload.get("error") if isinstance(payload, dict) else "invalid response"
        raise RuntimeError("CoinBoss MNT chain request failed: " + str(reason)[:140])
    if str(payload.get("coin") or "").upper() != "MNT" or str(payload.get("exchange") or "").lower() != "bybit":
        raise RuntimeError("CoinBoss returned a mismatched coin or venue")

    meta = payload.get("meta") or {}
    quality = str(meta.get("quality") or "UNKNOWN").upper()
    if meta.get("is_stale") is True or quality not in ("FRESH", "PARTIAL"):
        raise RuntimeError("CoinBoss MNT Bybit chain is not fresh (quality=" + quality + ")")

    observed = meta.get("observed_at") or payload.get("now")
    try:
        age_seconds = max(0, (int(time.time() * 1000) - int(observed)) // 1000)
    except (TypeError, ValueError):
        age_seconds = None
    # CoinBoss documents a 25-minute freshness window. Enforce it locally too.
    if age_seconds is None or age_seconds > 1500:
        raise RuntimeError("CoinBoss MNT chain timestamp is missing or older than 25 minutes")

    underlying = float(payload.get("underlying_price") or payload.get("index_price") or 0)
    if underlying <= 0:
        raise RuntimeError("CoinBoss MNT chain has no valid underlying price")

    expiry_raw = str(payload.get("expiry") or "")
    expiry = expiry_raw
    try:
        expiry = datetime.strptime(expiry_raw, "%Y-%m-%d").strftime("%d%b%y").upper()
    except ValueError:
        pass

    rows = []
    for strike_row in payload.get("rows") or []:
        if not isinstance(strike_row, dict):
            continue
        try:
            strike = float(strike_row.get("strike") or 0)
        except (TypeError, ValueError):
            continue
        if strike <= 0:
            continue
        for side_key, option_type in (("call", "C"), ("put", "P")):
            leg = strike_row.get(side_key)
            if not isinstance(leg, dict):
                continue
            instrument = str(leg.get("instrument") or "")
            mark_usd = leg.get("mark_price_usd")
            if mark_usd is None:
                mark_usd = leg.get("mark_price")
            try:
                mark_usd = float(mark_usd or 0)
            except (TypeError, ValueError):
                mark_usd = 0.0
            if not instrument or mark_usd <= 0:
                continue
            rows.append({
                "instrument_name": instrument,
                "exchange_symbol": instrument,
                "strike": strike,
                "option_type": option_type,
                "expiry": expiry,
                # The existing dashboard stores premiums normalized to the underlying.
                "bid_price": 0,
                "ask_price": 0,
                "mark_price": mark_usd / underlying,
                "mark_price_usd": mark_usd,
                "open_interest": leg.get("oi_contracts"),
                "volume": leg.get("vol_contracts_24h"),
                "underlying_price": underlying,
                "bid_size": 0,
                "ask_size": 0,
                "delta": leg.get("delta"),
                "gamma": leg.get("gamma"),
                "vega": leg.get("vega"),
                "theta": leg.get("theta"),
                "mark_iv": leg.get("mark_iv"),
                "bid_iv": leg.get("bid_iv"),
                "ask_iv": leg.get("ask_iv"),
                "observed_at": leg.get("observed_at") or observed,
                "quote_quality": "MARK_ONLY_NO_BID_ASK",
            })

    if not rows:
        unavailable = payload.get("coverage", {}).get("unavailable", [])
        raise RuntimeError("CoinBoss has no fresh MNT Bybit option rows; coverage=" + json.dumps(unavailable)[:180])

    rows.sort(key=lambda row: (row.get("expiry", ""), float(row.get("strike") or 0), row.get("option_type", "")))
    return {
        "source": "CoinBoss Bybit MNT options snapshot (collector-backed; not live bid/ask)",
        "underlying": underlying,
        "rows": rows,
        "count": len(rows),
        "updated_at": int(time.time() * 1000),
        "observed_at": observed,
        "age_seconds": age_seconds,
        "quality": quality,
        "trade_ready": False,
        "quote_execution": "MARK_ONLY_NO_BID_ASK",
        "mode": "READ_ONLY_NO_ORDERS",
    }
