import os, time, urllib.parse, urllib.request, urllib.error, json
from datetime import datetime, timezone
from cryptography.hazmat.primitives.asymmetric import ed25519

BASE = "https://coinswitch.co"

def signed_request(method, path, base=BASE):
    api_key = os.getenv("COINSWITCH_API_KEY", "")
    secret_hex = os.getenv("COINSWITCH_SECRET_KEY", "")
    if not api_key or not secret_hex:
        raise RuntimeError("CoinSwitch API credentials are not configured in Render environment")
    secret = bytes.fromhex(secret_hex)
    if len(secret) != 32:
        raise RuntimeError("CoinSwitch secret key format is invalid")
    epoch = str(int(time.time() * 1000))
    message = method.upper() + urllib.parse.unquote_plus(path) + epoch
    signature = ed25519.Ed25519PrivateKey.from_private_bytes(secret).sign(message.encode()).hex()
    headers = {
        "Content-Type": "application/json",
        # Identify this legitimate server-side API client to the upstream edge.
        # User-Agent is not part of the signed message and does not alter Ed25519 auth.
        "User-Agent": "LiveMarketDashboard/1.1 (+https://github.com/hr9000440-maker/Live-market-deshboard)",
        "Accept": "application/json",
        "X-AUTH-APIKEY": api_key,
        "X-AUTH-SIGNATURE": signature,
        "X-AUTH-EPOCH": epoch,
    }
    req = urllib.request.Request(base + path, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            raw = response.read().decode(errors="replace")
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                payload = {"raw_response": raw[:500]}
            return response.status, payload
    except urllib.error.HTTPError as exc:
        # Preserve CoinSwitch's actual error body for safe diagnostics.
        raw = exc.read().decode(errors="replace")
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw_response": raw[:500]}
        return exc.code, payload

def validate_keys():
    return signed_request("GET", "/trade/api/v2/validate/keys")


HFT_BASE = "https://dma.coinswitch.co"

def check_options_access():
    """
    Options allowlisting has no documented read-only status endpoint.
    Do not mistake a market-data probe for proof of allowlisting, and never
    call the POST funds-transfer endpoint from a diagnostic.
    """
    return {
        "enabled": False,
        "status": "unverified",
        "verification_available": False,
        "http_status": None,
        "contract_count_sample": 0,
        "message": (
            "CoinSwitch Options API is private-beta and allowlisted per API key. "
            "The published docs do not provide a read-only allowlist-status endpoint. "
            "The HFT funds-transfer endpoint is POST and moves assets, so this diagnostic "
            "does not call it. Options access must be confirmed by CoinSwitch support."
        ),
        "source": "CoinSwitch Options API access documentation",
        "orders_submitted": False,
        "funds_transferred": False,
    }

def fetch_options_market(coin):
    """Read-only CoinSwitch PRO Options chain via the allowlisted HFT API."""
    coin = str(coin).upper()
    if coin not in ("BTC", "ETH", "BNB", "ZEC", "DOGE", "MNT", "SOL", "XRP"):
        raise RuntimeError("Unsupported CoinSwitch option underlying: " + coin)

    def read(path):
        status, payload = signed_request("GET", path, base=HFT_BASE)
        if not isinstance(payload, dict):
            detail = {"response_type": type(payload).__name__, "body": str(payload)[:240]}
            raise RuntimeError(
                "CoinSwitch Options API HTTP " + str(status) +
                "; non-JSON response: " + json.dumps(detail, ensure_ascii=True)[:360]
            )

        ret_code = payload.get("retCode")
        ret_msg = payload.get("retMsg")
        # Accept numeric and string zero, while still requiring the documented
        # success code and a successful HTTP response.
        try:
            ret_code_ok = int(ret_code) == 0
        except (TypeError, ValueError):
            ret_code_ok = False

        if status != 200 or not ret_code_ok:
            safe_detail = {
                key: payload.get(key)
                for key in ("retCode", "retMsg", "code", "message", "msg", "error", "raw_response")
                if payload.get(key) is not None
            }
            if not safe_detail:
                safe_detail = {"response_keys": sorted(str(key) for key in payload.keys())[:30]}
            detail_text = json.dumps(safe_detail, ensure_ascii=True, default=str)[:420]
            raise RuntimeError(
                "CoinSwitch Options API HTTP " + str(status) +
                "; retCode=" + repr(ret_code) +
                "; retMsg=" + repr(ret_msg) +
                "; response=" + detail_text
            )

        result = payload.get("result") or {}
        rows = result.get("list") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError(
                "CoinSwitch Options API HTTP 200 retCode=0 but result.list is missing; "
                "response_keys=" + repr(sorted(str(key) for key in payload.keys())[:30])
            )
        return rows

    instruments = read("/v5/market/instruments-info?category=option&limit=1000")
    tickers = read("/v5/market/tickers?category=option")
    ticker_map = {
        str(row.get("symbol") or "").upper(): row
        for row in tickers if isinstance(row, dict) and row.get("symbol")
    }

    def positive(obj, *keys):
        for key in keys:
            try:
                value = float(obj.get(key) or 0)
                if value > 0:
                    return value
            except (TypeError, ValueError):
                pass
        return 0.0

    output = []
    underlying = 0.0
    for item in instruments:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or item.get("instrument_name") or "").upper()
        parts = symbol.replace("_", "-").split("-")
        base = str(item.get("baseCoin") or item.get("base_coin") or (parts[0] if parts else "")).upper()
        if base != coin or len(parts) < 4:
            continue
        try:
            strike = positive(item, "strikePrice", "strike_price", "strike") or float(parts[2])
        except (TypeError, ValueError):
            continue
        raw_side = str(item.get("optionsType") or item.get("optionType") or item.get("option_type") or parts[-1]).upper()
        side = "C" if raw_side in ("C", "CALL") or raw_side.startswith("CALL") else (
            "P" if raw_side in ("P", "PUT") or raw_side.startswith("PUT") else ""
        )
        if strike <= 0 or not side:
            continue
        expiry_ms = positive(item, "deliveryTime", "expiryTime", "expiry_timestamp")
        expiry = (
            datetime.fromtimestamp(expiry_ms / 1000, timezone.utc).strftime("%d%b%y").upper()
            if expiry_ms > 10_000_000_000 else (
                datetime.fromtimestamp(expiry_ms, timezone.utc).strftime("%d%b%y").upper()
                if expiry_ms > 0 else (parts[1] if len(parts) > 1 else "")
            )
        )
        if not expiry:
            continue
        quote = ticker_map.get(symbol, {})
        index_price = positive(quote, "indexPrice", "underlyingPrice", "underlying_price")
        if index_price <= 0:
            index_price = positive(item, "indexPrice", "underlyingPrice", "underlying_price")
        if index_price > 0 and underlying <= 0:
            underlying = index_price
        bid = positive(quote, "bid1Price", "bidPrice", "bid_price")
        ask = positive(quote, "ask1Price", "askPrice", "ask_price")
        mark = positive(quote, "markPrice", "mark_price", "lastPrice", "last_price")
        # HFT option quotes settle in the quote currency; normalize to underlying units
        # because the dashboard's shared chain renderer multiplies premium by index price.
        output.append({
            "instrument_name": symbol,
            "exchange_symbol": symbol,
            "strike": strike,
            "option_type": side,
            "expiry": expiry,
            "bid_price": bid / index_price if bid > 0 and index_price > 0 else 0,
            "ask_price": ask / index_price if ask > 0 and index_price > 0 else 0,
            "mark_price": mark / index_price if mark > 0 and index_price > 0 else 0,
            "open_interest": quote.get("openInterest", quote.get("open_interest", 0)),
            "volume": quote.get("volume24h", quote.get("volume", 0)),
            "underlying_price": index_price,
            "bid_size": quote.get("bid1Size", quote.get("bid_size", 0)),
            "ask_size": quote.get("ask1Size", quote.get("ask_size", 0)),
            "quote_timestamp": quote.get("ts", quote.get("timestamp", quote.get("time"))),
            "delta": quote.get("delta"), "gamma": quote.get("gamma"),
            "vega": quote.get("vega"), "theta": quote.get("theta"),
            "mark_iv": quote.get("markIv", quote.get("mark_iv")),
            "min_trade_amount": (item.get("lotSizeFilter") or {}).get("minOrderQty", 0),
        })
    if not output:
        raise RuntimeError("CoinSwitch Options API returned no active " + coin + " contracts with usable metadata")
    return {"source": "CoinSwitch PRO Options API", "underlying": underlying, "rows": output,
            "count": len(output), "updated_at": int(time.time() * 1000)}

