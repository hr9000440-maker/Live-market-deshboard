"""Read-only public Deribit options market-data adapter.

Uses only public /api/v2 methods. No credentials, private account endpoints,
order placement, transfers, or withdrawals are implemented here.
"""
import json
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone


BASE = "https://www.deribit.com/api/v2"


def _get_json(method, params=None, timeout=10):
    query = urllib.parse.urlencode(params or {})
    url = BASE + "/public/" + method + (("?" + query) if query else "")
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "LiveMarketDashboard/1.0"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError("Deribit HTTP " + str(response.status))
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("error"):
        error = payload["error"]
        raise RuntimeError("Deribit API: " + str(error.get("message") or error)[:160])
    if "result" not in payload:
        raise RuntimeError("Deribit returned an invalid response")
    return payload["result"]


def _number(value):
    try:
        number = float(value or 0)
        return number if number == number and abs(number) != float("inf") else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def fetch_options_chain(currency="ETH", max_contracts=60):
    currency = str(currency).upper()
    if currency not in ("ETH", "BTC"):
        raise ValueError("Unsupported Deribit options currency")

    instruments = _get_json("get_instruments", {
        "currency": currency, "kind": "option", "expired": "false"
    })
    summaries = _get_json("get_book_summary_by_currency", {
        "currency": currency, "kind": "option"
    })
    index = _get_json("get_index_price", {"index_name": currency.lower() + "_usd"})
    underlying = _number(index.get("index_price"))
    if underlying <= 0:
        raise RuntimeError("Deribit index price is unavailable")

    instrument_map = {
        item.get("instrument_name"): item
        for item in instruments
        if isinstance(item, dict) and item.get("instrument_name")
    }
    now_ms = int(time.time() * 1000)
    candidates = []
    for quote in summaries:
        if not isinstance(quote, dict):
            continue
        name = quote.get("instrument_name")
        meta = instrument_map.get(name)
        if not meta:
            continue
        expiry_ms = int(meta.get("expiration_timestamp") or 0)
        if expiry_ms <= now_ms:
            continue
        strike = _number(meta.get("strike"))
        option_type = str(meta.get("option_type") or "").upper()
        if strike <= 0 or option_type not in ("call", "put"):
            continue
        days_to_expiry = max(0.0, (expiry_ms - now_ms) / 86400000.0)
        candidates.append((days_to_expiry, abs(strike - underlying) / underlying, name, quote, meta))

    if not candidates:
        raise RuntimeError("No unexpired Deribit option contracts found")

    # Focus on the nearest seven calendar days and rank near-ATM contracts first.
    nearest_days = min(item[0] for item in candidates)
    window = [item for item in candidates if item[0] <= max(7.0, nearest_days + 7.0)]
    window.sort(key=lambda item: (item[0], item[1]))
    selected = window[:max(1, min(int(max_contracts), 100))]

    def get_ticker(item):
        name = item[2]
        try:
            ticker = _get_json("ticker", {"instrument_name": name}, timeout=8)
            return name, ticker, None
        except Exception as exc:
            return name, {}, str(exc)[:120]

    tickers = {}
    errors = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(get_ticker, item) for item in selected]
        for future in as_completed(futures):
            name, ticker, error = future.result()
            if ticker:
                tickers[name] = ticker
            elif error:
                errors.append(name + ": " + error)

    rows = []
    for _, _, name, quote, meta in selected:
        ticker = tickers.get(name, {})
        greeks = ticker.get("greeks") or {}
        expiry_ms = int(meta.get("expiration_timestamp") or 0)
        rows.append({
            "instrument_name": name,
            "strike": _number(meta.get("strike")),
            "option_type": "C" if str(meta.get("option_type", "")).lower() == "call" else "P",
            "expiry": datetime.fromtimestamp(expiry_ms / 1000, timezone.utc).strftime("%d%b%y").upper(),
            "expiration_timestamp": expiry_ms,
            "days_to_expiry": round(max(0.0, (expiry_ms - now_ms) / 86400000.0), 6),
            "bid_price": _number(ticker.get("best_bid_price", quote.get("bid_price"))),
            "ask_price": _number(ticker.get("best_ask_price", quote.get("ask_price"))),
            "mark_price": _number(ticker.get("mark_price", quote.get("mark_price"))),
            "last_price": _number(ticker.get("last_price", quote.get("last"))),
            "open_interest": _number(quote.get("open_interest")),
            "volume": _number(quote.get("volume", quote.get("volume24h"))),
            "underlying_price": _number(ticker.get("underlying_price", quote.get("underlying_price"))) or underlying,
            "delta": _number(greeks.get("delta")),
            "gamma": _number(greeks.get("gamma")),
            "theta": _number(greeks.get("theta")),
            "vega": _number(greeks.get("vega")),
            "mark_iv": _number(ticker.get("mark_iv")),
            "bid_iv": _number(ticker.get("bid_iv")),
            "ask_iv": _number(ticker.get("ask_iv")),
            "state": str(ticker.get("state") or meta.get("state") or "unknown"),
            "quote_timestamp": ticker.get("timestamp"),
            "source": "Deribit public API",
        })

    rows.sort(key=lambda row: (row["expiration_timestamp"], abs(row["strike"] - underlying), row["option_type"]))
    return {
        "ok": True,
        "source": "Deribit public API (unauthenticated read-only market data)",
        "mode": "READ_ONLY_NO_ORDERS",
        "currency": currency,
        "underlying": underlying,
        "underlying_index": currency.lower() + "_usd",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "count": len(rows),
        "rows": rows,
        "ticker_errors": errors[:10],
        "note": "Public quotes and Greeks only. No account access and no order placement.",
    }
