"""Coincall public options market-data adapter (read-only)."""
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone


BASE = "https://api.coincall.com"


def _get(path):
    url = BASE + path
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "LiveMarketDashboard/1.0 (public market data; read-only)",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=12) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict) or int(payload.get("code", -1)) != 0:
        raise RuntimeError("Coincall public API returned an unsuccessful response")
    return payload.get("data")


def _positive(obj, *keys):
    for key in keys:
        try:
            value = float(obj.get(key) or 0)
            if value > 0:
                return value
        except (TypeError, ValueError, AttributeError):
            pass
    return 0.0


def fetch_mnt_options():
    """Return live MNT calls and puts from Coincall's public option-chain API."""
    instruments = _get("/open/option/getInstruments/MNT")
    if not isinstance(instruments, list):
        raise RuntimeError("Coincall MNT instrument catalogue has an unexpected format")

    active = {}
    for item in instruments:
        if not isinstance(item, dict) or item.get("isActive") is False:
            continue
        symbol = str(item.get("symbolName") or "").upper()
        if not symbol.startswith("MNT") or not symbol.endswith(("-C", "-P")):
            continue
        active[symbol] = item
    if not active:
        raise RuntimeError("Coincall currently returns no active MNT option contracts")

    chain = _get("/open/option/get/v1/MNTUSD")
    if not isinstance(chain, list):
        raise RuntimeError("Coincall MNT option-chain response has an unexpected format")

    rows = []
    underlying = 0.0
    for strike_group in chain:
        if not isinstance(strike_group, dict):
            continue
        for side_key, side in (("callOption", "C"), ("putOption", "P")):
            quote = strike_group.get(side_key)
            if not isinstance(quote, dict):
                continue
            symbol = str(quote.get("symbol") or quote.get("displayName") or "").upper()
            instrument = active.get(symbol)
            if not instrument:
                continue
            strike = _positive(quote, "strike") or _positive(instrument, "strike")
            if not strike:
                continue
            index_price = _positive(quote, "underlyingPrice", "indexPrice")
            if index_price and not underlying:
                underlying = index_price
            bid = _positive(quote, "bid", "bidPrice")
            ask = _positive(quote, "ask", "askPrice")
            mark = _positive(quote, "markPrice", "lastPrice", "premium")
            expiry_ms = _positive(instrument, "expirationTimestamp") or _positive(quote, "endTime")
            expiry = (
                datetime.fromtimestamp(expiry_ms / 1000, timezone.utc).strftime("%d%b%y").upper()
                if expiry_ms > 10_000_000_000 else (
                    datetime.fromtimestamp(expiry_ms, timezone.utc).strftime("%d%b%y").upper()
                    if expiry_ms > 0 else ""
                )
            )
            if not expiry:
                # Contract symbol commonly includes the expiry token.
                parts = symbol.split("-")
                expiry = parts[1] if len(parts) > 2 else ""
            rows.append({
                "instrument_name": symbol,
                "exchange_symbol": symbol,
                "strike": strike,
                "option_type": side,
                "expiry": expiry,
                # Keep the dashboard's existing normalized-premium convention.
                "bid_price": bid / index_price if bid and index_price else 0,
                "ask_price": ask / index_price if ask and index_price else 0,
                "mark_price": mark / index_price if mark and index_price else 0,
                "open_interest": quote.get("openInterest", quote.get("open_interest", 0)),
                "volume": quote.get("volume24h", quote.get("volume", 0)),
                "underlying_price": index_price,
                "bid_size": quote.get("bidSize", quote.get("bid_size", 0)),
                "ask_size": quote.get("askSize", quote.get("ask_size", 0)),
                "quote_timestamp": quote.get("timestamp", quote.get("time", quote.get("updatedAt"))),
                "delta": quote.get("delta"),
                "gamma": quote.get("gamma"),
                "vega": quote.get("vega"),
                "theta": quote.get("theta"),
                "mark_iv": quote.get("markIv", quote.get("iv")),
                "min_trade_amount": instrument.get("minQty", 0),
            })

    if not rows:
        raise RuntimeError("Coincall MNT catalogue exists but returned no matching live chain quotes")
    rows.sort(key=lambda row: (row.get("expiry", ""), float(row.get("strike") or 0), row.get("option_type", "")))
    return {
        "source": "Coincall public MNT options API",
        "underlying": underlying or None,
        "rows": rows,
        "count": len(rows),
        "updated_at": int(time.time() * 1000),
        "mode": "READ_ONLY_NO_ORDERS",
    }
