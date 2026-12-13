import json
import os
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from datetime import datetime, timezone
from flask import Flask, jsonify, send_from_directory, make_response, request
from big_player_advisor import build_big_player_report
from hybrid_advisor import build_hybrid_report
from institutional_1h_advisor import build_report as build_institutional_1h_report
from liquidation_scanner import start as start_liquidation_scanner, snapshot as liquidation_snapshot

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=None)

# Short per-coin cache prevents rapid refreshes from stampeding public option APIs.
_options_cache_lock = threading.RLock()
_options_cache = {}
_OPTIONS_CACHE_TTL = 15

# CoinSwitch public Futures V2 market-data stream. This connection is read-only:
# no account actions, order endpoints, API secrets, or trading permissions are used.
COINS = ("BTC", "ETH", "BNB", "ZEC")  # option-health/advisor supported set
FUTURES_COINS = COINS + ("HYPE", "MNT", "ANT")
SYMBOLS = {coin + "USDT": coin for coin in FUTURES_COINS}
NAMESPACE = "/exchange_2"
KLINE_EVENT = "FETCH_CANDLESTICK_CS_PRO"
feed_lock = threading.RLock()
feed = {
    "connection": "starting",
    "connected_at": None,
    "last_message_at": None,
    "last_error": None,
    "coins": {coin: {"symbol": coin + "USDT", "candles": []} for coin in FUTURES_COINS},
}
_socket_thread_started = False

# Cached Binance USD-M Futures REST fallback for every supported underlying.
# CoinSwitch remains preferred; REST is used only when that coin's WebSocket candle is stale.
_futures_fallback_lock = threading.RLock()
_futures_fallback_cache = {coin: {"fetched_at": 0.0, "candles": [], "error": None} for coin in FUTURES_COINS}


def _get_futures_fallback(coin, now_ms):
    coin = str(coin).upper()
    if coin not in FUTURES_COINS:
        return [], "unsupported fallback symbol"
    with _futures_fallback_lock:
        cached = _futures_fallback_cache[coin]
        if time.monotonic() - cached["fetched_at"] < 45:
            return cached["candles"], cached["error"]
    errors = []
    payload = None
    for host in ("https://fapi.binance.com", "https://fapi1.binance.com", "https://fapi2.binance.com"):
        try:
            payload = _fetch_json(
                host + "/fapi/v1/klines?symbol=" + coin + "USDT&interval=15m&limit=200",
                timeout=6, retries=1
            )
            if not isinstance(payload, list) or not payload:
                raise RuntimeError("empty or invalid candle list")
            break
        except Exception as exc:
            errors.append(host.split("//", 1)[-1] + ": " + str(exc)[:100])
            payload = None
    source_name = "Binance USD-M Futures REST fallback"
    if payload is None:
        # Gate.io publicly lists the MNT_USDT USDT perpetual and exposes 15m candles.
        # This is an independent futures source, not a synthetic or spot-price substitute.
        try:
            gate_rows = _fetch_json(
                "https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract="
                + coin + "_USDT&interval=15m&limit=200",
                timeout=8, retries=1
            )
            if not isinstance(gate_rows, list) or not gate_rows:
                raise RuntimeError("Gate.io returned no futures candles")
            payload = gate_rows
            source_name = "Gate.io USDT perpetual futures REST fallback"
        except Exception as exc:
            errors.append("Gate.io USDT futures: " + str(exc)[:100])
            payload = None
    if payload is None:
        # Last independent public perpetual-swap fallback.
        try:
            okx = _fetch_json(
                "https://www.okx.com/api/v5/market/candles?instId=" + coin + "-USDT-SWAP&bar=15m&limit=200",
                timeout=8, retries=1
            )
            if not isinstance(okx, dict) or okx.get("code") != "0":
                raise RuntimeError("OKX response: " + str((okx or {}).get("msg", "invalid response")))
            payload = list(reversed(okx.get("data") or []))
            if not payload:
                raise RuntimeError("OKX returned no swap candles")
            source_name = "OKX USDT swap REST fallback"
        except Exception as exc:
            errors.append("OKX USDT swap: " + str(exc)[:100])
            message = " | ".join(errors[-4:])[:240]
            with _futures_fallback_lock:
                cached = _futures_fallback_cache[coin]
                cached.update({"error": message})
                # Keep the timestamp of the last successful fetch. A failed retry
                # must never make old candles look fresh to diagnostics or signals.
                return cached["candles"], message
    rows = []
    for item in payload:
        try:
            if source_name == "Gate.io USDT perpetual futures REST fallback":
                if not isinstance(item, dict):
                    continue
                start_time = int(item["t"]) * 1000
                op, high, low, close = map(float, (item["o"], item["h"], item["l"], item["c"]))
                volume = float(item.get("v") or 0)
                quote_volume = float(item.get("sum") or 0)
                close_time = start_time + 15 * 60 * 1000 - 1
                is_closed = close_time <= now_ms
            else:
                if not isinstance(item, list) or len(item) < 6:
                    continue
                start_time = int(item[0])
                op, high, low, close = map(float, (item[1], item[2], item[3], item[4]))
                volume = float(item[5])
                if source_name == "OKX USDT swap REST fallback":
                    quote_volume = float(item[7]) if len(item) > 7 else 0.0
                    close_time = start_time + 15 * 60 * 1000 - 1
                    is_closed = (len(item) > 8 and str(item[8]) == "1") or close_time <= now_ms
                else:
                    if len(item) < 8:
                        continue
                    quote_volume, close_time = float(item[7]), int(item[6])
                    is_closed = close_time <= now_ms
            if start_time <= 0 or min(op, high, low, close) <= 0 or high < max(op, close, low) or low > min(op, close, high) or volume < 0:
                continue
            rows.append({
                "symbol": coin + "USDT", "interval": 15, "open": op, "high": high,
                "low": low, "close": close, "volume": volume, "quote_volume": quote_volume,
                "start_time": start_time, "close_time": close_time,
                "closed": is_closed, "exchange_update_time": now_ms,
                "source": source_name,
            })
        except (TypeError, ValueError, OverflowError):
            continue
    # Gate.io returns futures candles newest-first; normalize every provider
    # into chronological order before indicators consume the rows.
    rows.sort(key=lambda row: int(row.get("start_time") or 0))
    if not rows:
        message = source_name + " returned no valid " + coin + " candles"
        with _futures_fallback_lock:
            cached = _futures_fallback_cache[coin]
            cached.update({"error": message})
            # Preserve last successful fetched_at; stale cache is never relabeled fresh.
            return cached["candles"], message
    rows = rows[-200:]
    with _futures_fallback_lock:
        _futures_fallback_cache[coin].update({
            "fetched_at": time.monotonic(), "candles": rows, "error": None
        })
    return rows, None


def _get_bnb_futures_fallback(now_ms):
    # Backwards-compatible wrapper for existing BNB call sites.
    return _get_futures_fallback("BNB", now_ms)


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _start_coinswitch_socket():
    global _socket_thread_started
    with feed_lock:
        if _socket_thread_started:
            return
        _socket_thread_started = True

    def runner():
        try:
            import socketio
        except Exception as exc:
            with feed_lock:
                feed["connection"] = "dependency_missing"
                feed["last_error"] = str(exc)[:240]
            return

        sio = socketio.Client(
            logger=False,
            engineio_logger=False,
            reconnection=True,
            reconnection_attempts=0,
            reconnection_delay=1,
            reconnection_delay_max=30,
        )

        @sio.event(namespace=NAMESPACE)
        def connect():
            with feed_lock:
                feed["connection"] = "connected"
                feed["connected_at"] = _utc_now()
                feed["last_error"] = None
            for coin in FUTURES_COINS:
                sio.emit(
                    KLINE_EVENT,
                    {"event": "subscribe", "pair": coin + "USDT_15"},
                    namespace=NAMESPACE,
                )

        @sio.event(namespace=NAMESPACE)
        def disconnect():
            with feed_lock:
                feed["connection"] = "disconnected"

        @sio.on(KLINE_EVENT, namespace=NAMESPACE)
        def on_kline(payload):
            if not isinstance(payload, dict):
                return
            symbol = str(payload.get("s", "")).upper()
            coin = SYMBOLS.get(symbol)
            if not coin:
                return
            try:
                candle = {
                    "symbol": symbol,
                    "interval": 15,
                    "open": float(payload["o"]),
                    "high": float(payload["h"]),
                    "low": float(payload["l"]),
                    "close": float(payload["c"]),
                    "volume": float(payload["v"]),
                    "quote_volume": float(payload.get("q", 0) or 0),
                    "start_time": int(payload["t"]),
                    "close_time": int(payload["T"]),
                    "closed": bool(payload.get("x", False)),
                    "exchange_update_time": int(payload.get("ts", 0) or 0),
                }
                if not all(candle[k] == candle[k] for k in ("open", "high", "low", "close", "volume")):
                    return
                if candle["close"] <= 0 or candle["high"] < candle["low"] or candle["volume"] < 0:
                    return
            except (KeyError, TypeError, ValueError, OverflowError):
                return

            with feed_lock:
                rows = feed["coins"][coin]["candles"]
                existing = next((i for i, row in enumerate(rows) if row["start_time"] == candle["start_time"]), None)
                if existing is None:
                    rows.append(candle)
                else:
                    rows[existing] = candle
                rows.sort(key=lambda row: row["start_time"])
                feed["coins"][coin]["candles"] = rows[-200:]
                feed["last_message_at"] = _utc_now()

        while True:
            try:
                with feed_lock:
                    feed["connection"] = "connecting"
                sio.connect(
                    "https://ws.coinswitch.co",
                    namespaces=[NAMESPACE],
                    transports=["websocket"],
                    socketio_path="/pro/realtime-rates-socket/futures/exchange_2",
                    wait=True,
                    wait_timeout=25,
                )
                sio.wait()
            except Exception as exc:
                with feed_lock:
                    feed["connection"] = "reconnecting"
                    feed["last_error"] = str(exc)[:240]
                time.sleep(10)

    threading.Thread(target=runner, name="coinswitch-futures-feed", daemon=True).start()


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response



def _fetch_json(url, timeout=12, retries=3):
    """Fetch public market data with bounded retry/backoff for transient provider failures."""
    import json
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "LiveMarketDashboard/1.0"},
    )
    errors = []
    for attempt in range(max(1, int(retries))):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError("upstream HTTP " + str(response.status))
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:160]
            errors.append("HTTP " + str(exc.code) + (": " + detail if detail else ""))
            # Retry rate limits and server-side failures only; do not hide permanent client errors.
            if exc.code not in (408, 425, 429) and exc.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            errors.append(type(exc).__name__ + ": " + str(exc)[:160])
        if attempt + 1 < max(1, int(retries)):
            time.sleep(min(2 ** attempt, 8))
    raise RuntimeError("upstream request failed after " + str(max(1, int(retries))) +
                       " attempts: " + " | ".join(errors))


# Deribit public ETH options feed: market-data-only, no API key or order permissions.
_deribit_options_cache = {}
_deribit_options_lock = threading.RLock()

@app.get("/api/deribit/options/<coin>")
def deribit_options(coin):
    """Read-only Deribit option chain with live quotes and Greeks; never places orders."""
    coin = str(coin).upper()
    if coin not in ("ETH", "BTC"):
        return jsonify({"error": "Deribit options endpoint currently supports ETH and BTC only"}), 400
    now = time.monotonic()
    with _deribit_options_lock:
        cached = _deribit_options_cache.get(coin)
        if cached and now - cached[0] < 10:
            response = make_response(jsonify(cached[1]))
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["X-Deribit-Cache"] = "HIT"
            return response
    try:
        from deribit_api import fetch_options_chain
        payload = fetch_options_chain(coin, max_contracts=200)
        with _deribit_options_lock:
            _deribit_options_cache[coin] = (time.monotonic(), payload)
        response = make_response(jsonify(payload))
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["X-Deribit-Cache"] = "MISS"
        return response
    except Exception as exc:
        return jsonify({
            "error": "Deribit public options data unavailable",
            "details": str(exc)[:220],
            "source": "Deribit public API",
            "mode": "READ_ONLY_NO_ORDERS",
        }), 503


@app.get("/api/options/<coin>")
def crypto_options(coin):
    """Read-only public option-chain proxy; keeps browser CORS out of the data path."""
    coin = coin.upper()
    if coin not in ("BTC", "ETH", "ZEC", "DOGE", "BNB", "MNT"):
        return jsonify({"error": "unsupported coin", "coin": coin}), 400
    now = time.monotonic()
    with _options_cache_lock:
        cached = _options_cache.get(coin)
        if cached and now - cached[0] < _OPTIONS_CACHE_TTL:
            response = make_response(jsonify(cached[1]))
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["X-Options-Cache"] = "HIT"
            return response
    errors = []
    rows = []
    underlying = None
    source = None
    source_meta = {}
    # Prefer the user's CoinSwitch PRO option quotes when this API key is allowlisted.
    # The adapter is read-only; external venues remain clearly labeled fallbacks only.
    try:
        from coinswitch_api import fetch_options_market
        cs_payload = fetch_options_market(coin)
        rows = cs_payload.get("rows") or []
        underlying = float(cs_payload.get("underlying") or 0) or None
        source = str(cs_payload.get("source") or "CoinSwitch PRO Options API")
    except Exception as exc:
        errors.append("CoinSwitch Options API: " + str(exc)[:180])
    # Keep CoinSwitch first choice, but a catalogue without an executable
    # two-sided quote must not suppress the already-supported public venues.
    if rows:
        has_executable_quote = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                bid = float(row.get("bid_price") or 0)
                ask = float(row.get("ask_price") or 0)
                oi = float(row.get("open_interest") or 0)
                volume = float(row.get("volume") or 0)
            except (TypeError, ValueError):
                continue
            if bid > 0 and ask >= bid and ask > 0 and (oi > 0 or volume > 0):
                has_executable_quote = True
                break
        if not has_executable_quote:
            errors.append("CoinSwitch returned contracts without executable live bid/ask plus OI/volume; trying public venue fallback")
            rows = []
            underlying = None
            source = None
    if not rows and coin == "MNT":
        # Coincall lists MNT options and exposes public read-only instruments + chain.
        # Try this independent source before Bybit/other venues.
        try:
            from coincall_options import fetch_mnt_options
            cc_payload = fetch_mnt_options()
            rows = cc_payload.get("rows") or []
            underlying = float(cc_payload.get("underlying") or 0) or None
            source = cc_payload.get("source") or "Coincall public MNT options API"
        except Exception as exc:
            errors.append("Coincall MNT Options API: " + str(exc)[:180])

    if not rows and coin in ("DOGE", "MNT"):
        # Bybit public MNT/DOGE options market data. Read-only; no account key or order API.
        # Discover requested coin contracts, with a fallback to the documented All listing.
        try:
            base_payload = _fetch_json("https://api.bybit.com/v5/market/option-base-coins?underlyingType=0")
            if base_payload.get("retCode") != 0:
                raise RuntimeError("Bybit base-coin discovery: " + str(base_payload.get("retMsg", "unknown error")))
            base_rows = (base_payload.get("result") or {}).get("list") or []
            listed_base = next((x for x in base_rows if str(x.get("baseCoin", "")).upper() == coin), None)
            # Do not reject solely on hasSymbol: the instrument catalogue is the
            # authoritative source and Bybit's discovery flag can lag listings.

            instruments_payload = _fetch_json("https://api.bybit.com/v5/market/instruments-info?category=option&baseCoin=" + coin + "&limit=1000")
            if instruments_payload.get("retCode") != 0:
                raise RuntimeError("Bybit instruments API: " + str(instruments_payload.get("retMsg", "unknown error")))
            instruments = (instruments_payload.get("result") or {}).get("list") or []
            # Some API edge nodes may ignore the baseCoin filter; use documented All listing as fallback.
            if not any(str(x.get("baseCoin", "")).upper() == coin for x in instruments if isinstance(x, dict)):
                all_payload = _fetch_json("https://api.bybit.com/v5/market/instruments-info?category=option&baseCoin=All&status=Trading&limit=1000")
                if all_payload.get("retCode") != 0:
                    raise RuntimeError("Bybit fallback instruments API: " + str(all_payload.get("retMsg", "unknown error")))
                instruments = (all_payload.get("result") or {}).get("list") or []
            instruments = [x for x in instruments if isinstance(x, dict)
                           and str(x.get("baseCoin", "")).upper() == coin
                           and str(x.get("status", "TRADING")).upper() in ("TRADING", "PRELAUNCH", "DELIVERING")]

            tickers_payload = _fetch_json("https://api.bybit.com/v5/market/tickers?category=option&baseCoin=" + coin + "")
            if tickers_payload.get("retCode") != 0:
                raise RuntimeError("Bybit tickers API: " + str(tickers_payload.get("retMsg", "unknown error")))
            tickers = (tickers_payload.get("result") or {}).get("list") or []
            ticker_map = {str(x.get("symbol", "")).upper(): x for x in tickers if isinstance(x, dict)}

            for item in instruments:
                symbol = str(item.get("symbol") or "").upper()
                parts = symbol.split("-")
                if len(parts) < 4 or parts[0] != coin:
                    continue
                try:
                    strike = float(parts[2])
                except (TypeError, ValueError):
                    continue
                expiry_ms = int(item.get("deliveryTime") or 0)
                expiry = (datetime.fromtimestamp(expiry_ms / 1000, timezone.utc).strftime("%d%b%y").upper()
                          if expiry_ms > 0 else parts[1].upper())
                side = str(item.get("optionsType") or parts[3]).upper()
                option_type = "C" if side.startswith("CALL") or side == "C" else ("P" if side.startswith("PUT") or side == "P" else "")
                if strike <= 0 or not expiry or not option_type:
                    continue
                quote = ticker_map.get(symbol, {})
                def _num(*keys):
                    for key in keys:
                        try:
                            value = float(quote.get(key) or 0)
                            if value > 0:
                                return value
                        except (TypeError, ValueError):
                            pass
                    return 0.0
                index_price = _num("indexPrice", "underlyingPrice")
                bid = _num("bid1Price", "bidPrice")
                ask = _num("ask1Price", "askPrice")
                mark = _num("markPrice", "lastPrice")
                if index_price > 0 and underlying is None:
                    underlying = index_price
                # Bybit USDT-settled option premiums are already USDT values.
                rows.append({
                    "instrument_name": coin + "-" + expiry + "-" + format(strike, "g") + "-" + option_type,
                    "exchange_symbol": symbol,
                    "strike": strike,
                    "option_type": option_type,
                    "expiry": expiry,
                    "bid_price": bid / index_price if bid > 0 and index_price > 0 else 0,
                    "ask_price": ask / index_price if ask > 0 and index_price > 0 else 0,
                    "mark_price": mark / index_price if mark > 0 and index_price > 0 else 0,
                    "open_interest": quote.get("openInterest", 0),
                    "volume": quote.get("volume24h", 0),
                    "bid_size": quote.get("bid1Size", quote.get("bidSize", 0)),
                    "ask_size": quote.get("ask1Size", quote.get("askSize", 0)),
                    "quote_timestamp": quote.get("ts", quote.get("timestamp", tickers_payload.get("time"))),
                    "underlying_price": index_price,
                    "min_trade_amount": (item.get("lotSizeFilter") or {}).get("minOrderQty", 0),
                    "delta": quote.get("delta"), "gamma": quote.get("gamma"),
                    "vega": quote.get("vega"), "theta": quote.get("theta"),
                    "mark_iv": quote.get("markIv"),
                })
            source = "Bybit public options API"
            if not rows:
                errors.append("Bybit confirms " + coin + " options, but no active contracts/quotes were returned")
        except Exception as exc:
            errors.append("Bybit: " + str(exc)[:180])

        # Collector-backed fallback: only accept a fresh MNT/Bybit chain snapshot.
        # It provides mark/IV/OI/volume/Greeks but no executable bid/ask; never trade-ready.
        if not rows and coin == "MNT":
            try:
                from coinboss_options import fetch_mnt_chain
                cb_payload = fetch_mnt_chain()
                rows = cb_payload.get("rows") or []
                underlying = float(cb_payload.get("underlying") or 0) or None
                source = cb_payload.get("source") or "CoinBoss MNT options snapshot"
                source_meta = {
                    "quality": cb_payload.get("quality"),
                    "age_seconds": cb_payload.get("age_seconds"),
                    "observed_at": cb_payload.get("observed_at"),
                    "trade_ready": False,
                    "quote_execution": "MARK_ONLY_NO_BID_ASK",
                }
            except Exception as exc:
                errors.append("CoinBoss MNT options snapshot: " + str(exc)[:180])

        # Binance public European Options API fallback. This is also read-only:
        # it fetches listed DOGE contracts and public quotes only; no order endpoints.
        if not rows:
            try:
                info = _fetch_json("https://eapi.binance.com/eapi/v1/exchangeInfo")
                symbols = (info.get("optionSymbols") or []) if isinstance(info, dict) else []
                doge_symbols = [x for x in symbols if isinstance(x, dict)
                                and str(x.get("underlying", "")).upper() == coin + "USDT"
                                and str(x.get("status", "")).upper() == "TRADING"]
                tickers = _fetch_json("https://eapi.binance.com/eapi/v1/ticker")
                ticker_map = {str(x.get("symbol", "")).upper(): x for x in tickers if isinstance(x, dict)} if isinstance(tickers, list) else {}
                marks = _fetch_json("https://eapi.binance.com/eapi/v1/mark")
                mark_map = {str(x.get("symbol", "")).upper(): x for x in marks if isinstance(x, dict)} if isinstance(marks, list) else {}
                try:
                    index_data = _fetch_json("https://eapi.binance.com/eapi/v1/index?underlying=" + coin + "USDT")
                    underlying = float(index_data.get("indexPrice") or 0) or None
                except Exception as exc:
                    errors.append("Binance index: " + str(exc)[:100])
                for item in doge_symbols:
                    symbol = str(item.get("symbol") or "").upper()
                    parts = symbol.split("-")
                    if len(parts) < 4:
                        continue
                    try:
                        strike = float(item.get("strikePrice") or parts[2])
                    except (TypeError, ValueError):
                        continue
                    side = str(item.get("side") or parts[-1]).upper()
                    option_type = "C" if side == "CALL" or side == "C" else ("P" if side == "PUT" or side == "P" else "")
                    if strike <= 0 or not option_type:
                        continue
                    expiry_ms = int(item.get("expiryDate") or 0)
                    expiry = (datetime.fromtimestamp(expiry_ms / 1000, timezone.utc).strftime("%d%b%y").upper()
                              if expiry_ms > 0 else parts[1].upper())
                    quote = ticker_map.get(symbol, {})
                    mark = mark_map.get(symbol, {})
                    def _binance_num(obj, *keys):
                        for key in keys:
                            try:
                                value = float(obj.get(key) or 0)
                                if value > 0:
                                    return value
                            except (TypeError, ValueError):
                                pass
                        return 0.0
                    bid = _binance_num(quote, "bidPrice")
                    ask = _binance_num(quote, "askPrice")
                    last = _binance_num(quote, "lastPrice")
                    mark_price = _binance_num(mark, "markPrice") or last
                    rows.append({
                        "instrument_name": coin + "-" + expiry + "-" + format(strike, "g") + "-" + option_type,
                        "exchange_symbol": symbol,
                        "strike": strike,
                        "option_type": option_type,
                        "expiry": expiry,
                        # Normalize USDT premium by index so the existing UI can convert it back to USD.
                        "bid_price": bid / underlying if bid > 0 and underlying else 0,
                        "ask_price": ask / underlying if ask > 0 and underlying else 0,
                        "mark_price": mark_price / underlying if mark_price > 0 and underlying else 0,
                        "open_interest": quote.get("amount", 0),
                        "volume": quote.get("volume", 0),
                        "underlying_price": underlying or 0,
                        "min_trade_amount": item.get("minQty", 0),
                    })
                if rows:
                    source = "Binance public options API"
                else:
                    errors.append("Binance: no active DOGE option contracts with quotes")
            except Exception as exc:
                errors.append("Binance: " + str(exc)[:180])
            if not rows:
                # Gate.io public Options API fallback. Read-only market endpoints;
                # discover coin + " underlying first so unsupported pairs are never fabricated.
                try:
                    gate_underlyings = _fetch_json("https://api.gateio.ws/api/v4/options/underlyings", timeout=6, retries=1)
                    gate_underlying = next(
                        (x for x in gate_underlyings if isinstance(x, dict)
                         and str(x.get("name", "")).upper() in (coin + "_USDT", coin + "_USD")),
                        None,
                    ) if isinstance(gate_underlyings, list) else None
                    if not gate_underlying:
                        raise RuntimeError("Gate.io does not currently list " + coin + " options underlying")
                    gate_pair = str(gate_underlying.get("name")).upper()
                    contracts = _fetch_json(
                        "https://api.gateio.ws/api/v4/options/contracts?underlying=" + gate_pair,
                        timeout=6, retries=1
                    )
                    tickers = _fetch_json(
                        "https://api.gateio.ws/api/v4/options/tickers?underlying=" + gate_pair,
                        timeout=6, retries=1
                    )
                    if not isinstance(contracts, list) or not isinstance(tickers, list):
                        raise RuntimeError("Gate.io options response format changed")
                    ticker_map = {
                        str(x.get("name", "")).upper(): x for x in tickers if isinstance(x, dict)
                    }
                    for item in contracts:
                        if not isinstance(item, dict):
                            continue
                        name = str(item.get("name") or "").upper()
                        parts = name.split("-")
                        if len(parts) < 4 or not name.startswith(coin + "_"):
                            continue
                        try:
                            strike = float(parts[-2])
                        except (TypeError, ValueError):
                            continue
                        is_call = item.get("is_call")
                        option_type = "C" if is_call is True else ("P" if is_call is False else "")
                        if not option_type or strike <= 0:
                            continue
                        expiry_ts = int(float(item.get("expiration_time") or 0))
                        expiry = (
                            datetime.fromtimestamp(expiry_ts, timezone.utc).strftime("%d%b%y").upper()
                            if expiry_ts > 0 else (parts[1] if len(parts) > 1 else "")
                        )
                        quote = ticker_map.get(name, {})
                        try:
                            index_price = float(
                                quote.get("index_price") or item.get("index_price")
                                or item.get("underlying_price")
                                or gate_underlying.get("index_price") or 0
                            )
                        except (TypeError, ValueError):
                            index_price = 0.0
                        def _gate_num(obj, *keys):
                            for key in keys:
                                try:
                                    value = float(obj.get(key) or 0)
                                    if value > 0:
                                        return value
                                except (TypeError, ValueError):
                                    pass
                            return 0.0
                        # Gate's contracts endpoint can carry quote fields too;
                        # do not discard them when the separate ticker list omits a symbol.
                        bid = _gate_num(quote, "bid1_price", "bid_price") or _gate_num(item, "bid1_price", "bid_price")
                        ask = _gate_num(quote, "ask1_price", "ask_price") or _gate_num(item, "ask1_price", "ask_price")
                        mark = (
                            _gate_num(quote, "mark_price", "last_price")
                            or _gate_num(item, "mark_price", "last_price")
                        )
                        if index_price > 0 and underlying is None:
                            underlying = index_price
                        rows.append({
                            "instrument_name": name,
                            "exchange_symbol": name,
                            "strike": strike,
                            "option_type": option_type,
                            "expiry": expiry,
                            # Gate premiums are quoted in USDT/USD; normalize to DOGE
                            # because the existing chain UI converts mark * underlying.
                            "bid_price": bid / index_price if bid > 0 and index_price > 0 else 0,
                            "ask_price": ask / index_price if ask > 0 and index_price > 0 else 0,
                            "mark_price": mark / index_price if mark > 0 and index_price > 0 else 0,
                            "open_interest": quote.get("position_size", item.get("position_size", 0)),
                            "volume": quote.get("volume_24h", quote.get("trade_size", item.get("trade_size", 0))),
                            "underlying_price": index_price,
                            "min_trade_amount": item.get("order_size_min", 0),
                        })
                    if rows:
                        source = "Gate.io public options API"
                    else:
                        raise RuntimeError("Gate.io lists " + coin + " underlying but returned no active contracts")
                except Exception as exc:
                    errors.append("Gate.io: " + str(exc)[:180])
            if not rows:
                return jsonify({"error": coin + " options data unavailable from Bybit, Binance and Gate.io", "details": errors[-4:], "coin": coin, "rows": [], "underlying": underlying, "updated_at": _utc_now(), "count": 0}), 502
    elif not rows and coin == "BNB":
        # Gate.io public Options API fallback. Discover the underlying first;
        # never fabricate BNB option contracts if Gate does not list BNB_USDT.
        try:
            gate_underlyings = _fetch_json("https://api.gateio.ws/api/v4/options/underlyings", timeout=6, retries=1)
            gate_underlying = next(
                (x for x in gate_underlyings if isinstance(x, dict)
                 and str(x.get("name", "")).upper() in ("BNB_USDT", "BNB_USD")),
                None,
            ) if isinstance(gate_underlyings, list) else None
            if not gate_underlying:
                raise RuntimeError("Gate.io options catalogue does not list BNB_USDT/BNB_USD")
            gate_pair = str(gate_underlying.get("name")).upper()
            contracts = _fetch_json(
                "https://api.gateio.ws/api/v4/options/contracts?underlying=" + gate_pair
            )
            tickers = _fetch_json(
                "https://api.gateio.ws/api/v4/options/tickers?underlying=" + gate_pair
            )
            if not isinstance(contracts, list) or not isinstance(tickers, list):
                raise RuntimeError("Gate.io options response format changed")
            ticker_map = {
                str(x.get("name", "")).upper(): x for x in tickers if isinstance(x, dict)
            }
            for item in contracts:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").upper()
                parts = name.split("-")
                if len(parts) < 4 or not (name.startswith("BNB-") or name.startswith("BNB_")):
                    continue
                try:
                    strike = float(item.get("strike_price") or parts[-2])
                except (TypeError, ValueError):
                    continue
                is_call = item.get("is_call")
                option_type = "C" if is_call is True else ("P" if is_call is False else "")
                if not option_type or strike <= 0:
                    continue
                expiry_ts = int(float(item.get("expiration_time") or 0))
                expiry = (parts[1] if len(parts) > 1 and parts[1].isdigit() and len(parts[1]) == 8 else (
                    datetime.fromtimestamp(expiry_ts, timezone.utc).strftime("%d%b%y").upper()
                    if expiry_ts > 0 else (parts[1] if len(parts) > 1 else "")
                ))
                quote = ticker_map.get(name, {})
                def _bnb_gate_num(obj, *keys):
                    for key in keys:
                        try:
                            value = float(obj.get(key) or 0)
                            if value > 0:
                                return value
                        except (TypeError, ValueError):
                            pass
                    return 0.0
                index_price = _bnb_gate_num(
                    quote, "index_price", "underlying_price"
                ) or _bnb_gate_num(item, "index_price", "underlying_price") or _bnb_gate_num(
                    gate_underlying, "index_price"
                )
                bid = _bnb_gate_num(quote, "bid1_price", "bid_price")
                ask = _bnb_gate_num(quote, "ask1_price", "ask_price")
                mark = _bnb_gate_num(quote, "mark_price", "last_price") or _bnb_gate_num(
                    item, "mark_price", "last_price"
                )
                if index_price > 0 and underlying is None:
                    underlying = index_price
                rows.append({
                    "instrument_name": name,
                    "exchange_symbol": name,
                    "strike": strike,
                    "option_type": option_type,
                    "expiry": expiry,
                    # Normalize Gate quote-currency premiums to BNB units for
                    # compatibility with the existing premium × underlying UI.
                    "bid_price": bid / index_price if bid > 0 and index_price > 0 else 0,
                    "ask_price": ask / index_price if ask > 0 and index_price > 0 else 0,
                    "mark_price": mark / index_price if mark > 0 and index_price > 0 else 0,
                    "open_interest": quote.get("position_size", item.get("position_size", 0)),
                    "volume": quote.get("volume_24h", quote.get("trade_size", item.get("trade_size", 0))),
                    "underlying_price": index_price,
                    "bid_size": quote.get("bid1_size", 0), "ask_size": quote.get("ask1_size", 0),
                    "quote_timestamp": quote.get("timestamp", quote.get("time", quote.get("update_time"))),
                    "delta": quote.get("delta"), "gamma": quote.get("gamma"),
                    "vega": quote.get("vega"), "theta": quote.get("theta"),
                    "mark_iv": quote.get("mark_iv"), "rho": quote.get("rho"),
                    "min_trade_amount": item.get("order_size_min", 0),
                })
            if not rows:
                raise RuntimeError("Gate.io lists BNB underlying but returned no active option contracts")
            source = "Gate.io public options API"
        except Exception as exc:
            errors.append("Gate.io: " + str(exc)[:180])
            return jsonify({
                "error": "BNB options data unavailable from Gate.io",
                "details": errors[-4:],
                "coin": coin,
                "source": "Gate.io public options API",
                "rows": [],
                "underlying": underlying,
                "updated_at": _utc_now(),
                "count": 0,
            }), 502
    elif not rows and coin in ("BTC", "ETH"):
        hosts = ("https://api.deribit.com/api/v2/public/", "https://www.deribit.com/api/v2/public/")
        instruments = summaries = None
        for host in hosts:
            try:
                payload = _fetch_json(host + "get_instruments?currency=" + coin + "&kind=option&expired=false", timeout=5, retries=1)
                if isinstance(payload.get("result"), list):
                    instruments = payload["result"]
                    break
                errors.append("instruments response format")
            except Exception as exc:
                errors.append("instruments: " + str(exc)[:140])
        for host in hosts:
            try:
                payload = _fetch_json(host + "get_book_summary_by_currency?currency=" + coin + "&kind=option", timeout=5, retries=1)
                if isinstance(payload.get("result"), list):
                    summaries = payload["result"]
                    break
                errors.append("summary response format")
            except Exception as exc:
                errors.append("summary: " + str(exc)[:140])
        if instruments is None and summaries is None:
            return jsonify({"error": "Deribit option API unavailable", "details": errors[-4:]}), 502
        summary_map = {x.get("instrument_name"): x for x in (summaries or []) if isinstance(x, dict)}
        source_rows = instruments if instruments else (summaries or [])
        for item in source_rows:
            if not isinstance(item, dict):
                continue
            name = item.get("instrument_name", "")
            if not name.startswith(coin + "-") or item.get("is_active") is False:
                continue
            quote = summary_map.get(name, {})
            try:
                strike = float(quote.get("strike") or item.get("strike") or 0)
            except (TypeError, ValueError):
                strike = 0
            if strike <= 0:
                continue
            row = dict(item)
            row.update(quote)
            row.update({
                "instrument_name": name,
                "strike": strike,
                "option_type": quote.get("option_type") or item.get("option_type") or "",
                "expiry": name.split("-")[1] if len(name.split("-")) > 1 else "",
                "bid_price": quote.get("bid_price", 0),
                "ask_price": quote.get("ask_price", 0),
                "mark_price": quote.get("mark_price", 0),
                "open_interest": quote.get("open_interest", 0),
                "volume": quote.get("volume", 0),
                "underlying_price": quote.get("underlying_price", 0),
                "bid_size": quote.get("bid_amount", quote.get("bid_size", 0)),
                "ask_size": quote.get("ask_amount", quote.get("ask_size", 0)),
                "mark_iv": quote.get("mark_iv"),
                "min_trade_amount": item.get("min_trade_amount", quote.get("min_trade_amount", 0)),
            })
            rows.append(row)
            try:
                p = float(row.get("underlying_price") or 0)
                if p > 0 and underlying is None:
                    underlying = p
            except (TypeError, ValueError):
                pass
        # Fetch full ticker Greeks and top-of-book sizes only for a bounded
        # near-ATM sample; avoid hundreds of public API calls per page refresh.
        if underlying is not None and rows:
            near_rows = sorted(
                [r for r in rows if r.get("strike") and abs(float(r["strike"]) / float(underlying) - 1.0) <= 0.06],
                key=lambda r: abs(float(r["strike"]) / float(underlying) - 1.0)
            )[:12]
            def _deribit_ticker(row):
                for host in hosts:
                    try:
                        data = _fetch_json(host + "ticker?instrument_name=" + urllib.parse.quote(str(row["instrument_name"])), timeout=4, retries=1)
                        result = data.get("result") or {}
                        if isinstance(result, dict):
                            return row["instrument_name"], result
                    except Exception:
                        continue
                return row["instrument_name"], {}
            ticker_results = {}
            with ThreadPoolExecutor(max_workers=6) as pool:
                for name, ticker in pool.map(_deribit_ticker, near_rows):
                    ticker_results[name] = ticker
            for row in rows:
                ticker = ticker_results.get(row.get("instrument_name"))
                if not ticker:
                    continue
                greeks = ticker.get("greeks") if isinstance(ticker.get("greeks"), dict) else {}
                row.update({
                    "delta": greeks.get("delta"), "gamma": greeks.get("gamma"),
                    "vega": greeks.get("vega"), "theta": greeks.get("theta"),
                    "rho": greeks.get("rho"), "mark_iv": ticker.get("mark_iv"),
                    "bid_size": ticker.get("best_bid_amount"),
                    "ask_size": ticker.get("best_ask_amount"),
                    "bid_price": ticker.get("best_bid_price", row.get("bid_price", 0)),
                    "ask_price": ticker.get("best_ask_price", row.get("ask_price", 0)),
                    "mark_price": ticker.get("mark_price", row.get("mark_price", 0)),
                    "open_interest": ticker.get("open_interest", row.get("open_interest", 0)),
                    "volume": ticker.get("stats", {}).get("volume", row.get("volume", 0)),
                    "quote_timestamp": ticker.get("timestamp", quote.get("timestamp")),
                })
        source = "Deribit public options API"
    elif not rows:
        try:
            markets = _fetch_json("https://api.prod.paradex.trade/v1/markets?asset_kind=OPTION&base_asset=ZEC", timeout=6, retries=1)
            summaries = _fetch_json("https://api.prod.paradex.trade/v1/markets/summary?market=ALL&asset_kind=OPTION&base_asset=ZEC", timeout=6, retries=1)
            market_list = markets.get("results") or markets.get("data") or []
            summary_list = summaries.get("results") or summaries.get("data") or []
            if not isinstance(market_list, list) or not isinstance(summary_list, list):
                raise RuntimeError("Paradex response format changed")
            by_symbol = {}
            for summary in summary_list:
                if not isinstance(summary, dict):
                    continue
                summary_symbol = (summary.get("symbol") or summary.get("market") or summary.get("instrument_name") or "").upper()
                if summary_symbol:
                    by_symbol[summary_symbol] = summary
            for item in market_list:
                if not isinstance(item, dict):
                    continue
                name = item.get("symbol") or item.get("market") or item.get("instrument_name") or ""
                if "ZEC" not in name.upper():
                    continue
                quote = by_symbol.get(name.upper(), {})
                try:
                    strike = float(item.get("strike_price") or item.get("strike") or quote.get("strike_price") or quote.get("strike") or 0)
                except (TypeError, ValueError):
                    strike = 0
                if strike <= 0:
                    continue
                exp = item.get("expiry_date") or item.get("expiration_date") or item.get("expiry") or item.get("expiration") or ""
                if not exp and item.get("expiry_at"):
                    try:
                        exp = datetime.fromtimestamp(float(item["expiry_at"]) / 1000, timezone.utc).strftime("%d%b%y").upper()
                    except (TypeError, ValueError, OverflowError, OSError):
                        exp = ""
                if not exp and item.get("expiry_timestamp"):
                    try:
                        expiry_stamp = float(item["expiry_timestamp"])
                        if expiry_stamp > 10_000_000_000:
                            expiry_stamp /= 1000
                        exp = datetime.fromtimestamp(expiry_stamp, timezone.utc).strftime("%d%b%y").upper()
                    except (TypeError, ValueError, OverflowError, OSError):
                        exp = ""
                if not exp:
                    exp = next((part for part in name.replace("_", "-").split("-") if len(part) in (6, 8) and part.isdigit()), "")
                typ = str(item.get("option_type") or item.get("option_side") or item.get("type") or name.split("-")[-1]).upper()
                # Paradex ZEC options are quoted in USD, while this dashboard's
                # shared option-chain renderer expects premiums in underlying-coin
                # units and converts them back to USD with premium * underlying.
                # Normalize each quote using that contract's own underlying price.
                try:
                    index_price = float(
                        quote.get("underlying_price") or item.get("underlying_price") or 0
                    )
                except (TypeError, ValueError):
                    index_price = 0.0
                def _paradex_price(*values):
                    for value in values:
                        try:
                            number = float(value or 0)
                            if number > 0:
                                return number
                        except (TypeError, ValueError):
                            pass
                    return 0.0
                bid_usd = _paradex_price(quote.get("bid"), quote.get("bid_price"), item.get("bid"), item.get("bid_price"))
                ask_usd = _paradex_price(quote.get("ask"), quote.get("ask_price"), item.get("ask"), item.get("ask_price"))
                mark_usd = _paradex_price(quote.get("mark_price"), quote.get("mark"), item.get("mark_price"), item.get("mark"))
                # Never invent a quote or divide by a missing/invalid index price.
                bid_coin = bid_usd / index_price if bid_usd > 0 and index_price > 0 else 0
                ask_coin = ask_usd / index_price if ask_usd > 0 and index_price > 0 else 0
                mark_coin = mark_usd / index_price if mark_usd > 0 and index_price > 0 else 0
                rows.append({
                    "instrument_name": name, "strike": strike,
                    "option_type": "C" if "CALL" in typ or typ == "C" else ("P" if "PUT" in typ or typ == "P" else typ),
                    "expiry": exp,
                    "bid_price": bid_coin,
                    "ask_price": ask_coin,
                    "mark_price": mark_coin,
                    "open_interest": quote.get("open_interest", item.get("open_interest", 0)),
                    "volume": quote.get("volume_24h") or quote.get("volume") or quote.get("total_volume") or item.get("volume_24h") or item.get("volume") or 0,
                    "underlying_price": index_price,
                    "bid_size": quote.get("bid_size", quote.get("bid_amount", 0)),
                    "ask_size": quote.get("ask_size", quote.get("ask_amount", 0)),
                    "quote_timestamp": quote.get("timestamp", quote.get("time", quote.get("updated_at"))),
                    "delta": (quote.get("greeks") or {}).get("delta", quote.get("delta")),
                    "gamma": (quote.get("greeks") or {}).get("gamma", quote.get("gamma")),
                    "vega": (quote.get("greeks") or {}).get("vega", quote.get("vega")),
                    "theta": (quote.get("greeks") or {}).get("theta", quote.get("theta")),
                    "mark_iv": quote.get("mark_iv", quote.get("iv")),
                    "min_trade_amount": item.get("min_trade_amount", item.get("order_size_increment", item.get("min_order_size", 0))),
                })
            underlying = next((float(x.get("underlying_price") or 0) for x in rows if float(x.get("underlying_price") or 0) > 0), None)
            # If Paradex publishes contracts without live quotes, query the
            # public Derive ticker API before declaring ZEC unavailable.
            if not any(
                float(row.get("bid_price") or 0) > 0
                or float(row.get("ask_price") or 0) > 0
                or float(row.get("mark_price") or 0) > 0
                for row in rows
            ):
                base = "https://api.lyra.finance/public/"
                def _post_public(path, payload):
                    import json
                    from urllib.request import Request, urlopen
                    req = Request(
                        base + path, data=json.dumps(payload).encode("utf-8"),
                        headers={"Accept": "application/json", "Content-Type": "application/json",
                                 "User-Agent": "LiveMarketDashboard/1.0"},
                    )
                    with urlopen(req, timeout=15) as response:
                        return json.loads(response.read().decode("utf-8"))
                instruments_response = _post_public(
                    "get_instruments",
                    {"currency": "ZEC", "instrument_type": "option", "expired": False},
                )
                instruments = instruments_response.get("result") or instruments_response.get("instruments") or []
                if not isinstance(instruments, list) or not instruments:
                    raise RuntimeError("Paradex quotes empty; Derive has no active ZEC instruments")
                expiry_dates = sorted({
                    str(x.get("expiry_date") or x.get("expiryDate"))
                    for x in instruments if isinstance(x, dict)
                    and (x.get("expiry_date") or x.get("expiryDate"))
                })
                derive_rows = []
                for expiry_date in expiry_dates:
                    ticker_response = _post_public(
                        "get_tickers",
                        {"currency": "ZEC", "instrument_type": "option", "expiry_date": expiry_date},
                    )
                    tickers = ticker_response.get("result") or ticker_response.get("tickers") or []
                    for ticker in tickers if isinstance(tickers, list) else []:
                        if not isinstance(ticker, dict):
                            continue
                        name = str(ticker.get("instrument_name") or ticker.get("instrumentName") or ticker.get("symbol") or "")
                        instrument = next((x for x in instruments if isinstance(x, dict)
                                           and str(x.get("instrument_name") or x.get("instrumentName") or "") == name), {})
                        try:
                            strike = float(instrument.get("strike") or instrument.get("strike_price") or ticker.get("strike") or 0)
                        except (TypeError, ValueError):
                            strike = 0
                        if not name or strike <= 0:
                            continue
                        raw_type = str(instrument.get("option_type") or instrument.get("optionType") or name.split("-")[-1]).upper()
                        option_type = "C" if raw_type in ("C", "CALL") else ("P" if raw_type in ("P", "PUT") else "")
                        if not option_type:
                            continue
                        pricing = ticker.get("option_pricing") or ticker.get("optionPricing") or {}
                        def _positive(*values):
                            for value in values:
                                try:
                                    number = float(value or 0)
                                    if number > 0:
                                        return number
                                except (TypeError, ValueError):
                                    pass
                            return 0.0
                        index_price = _positive(ticker.get("index_price"), ticker.get("indexPrice"))
                        bid_usd = _positive(ticker.get("best_bid_price"), ticker.get("bid_price"), ticker.get("bidPrice"))
                        ask_usd = _positive(ticker.get("best_ask_price"), ticker.get("ask_price"), ticker.get("askPrice"))
                        mark_usd = _positive(ticker.get("mark_price"), ticker.get("markPrice"), pricing.get("mark_price"), pricing.get("markPrice"))
                        exp = str(instrument.get("expiry_date") or instrument.get("expiryDate") or expiry_date)
                        if exp.isdigit() and len(exp) == 8:
                            exp = datetime.strptime(exp, "%Y%m%d").strftime("%d%b%y").upper()
                        derive_rows.append({
                            "instrument_name": name, "exchange_symbol": name,
                            "strike": strike, "option_type": option_type, "expiry": exp,
                            "bid_price": bid_usd / index_price if bid_usd and index_price else 0,
                            "ask_price": ask_usd / index_price if ask_usd and index_price else 0,
                            "mark_price": mark_usd / index_price if mark_usd and index_price else 0,
                            "open_interest": ticker.get("open_interest", ticker.get("openInterest", 0)),
                            "volume": ticker.get("volume_24h", ticker.get("volume", 0)),
                            "underlying_price": index_price,
                            "bid_size": ticker.get("best_bid_amount", ticker.get("bid_size", 0)),
                            "ask_size": ticker.get("best_ask_amount", ticker.get("ask_size", 0)),
                            "delta": pricing.get("delta", ticker.get("delta")),
                            "gamma": pricing.get("gamma", ticker.get("gamma")),
                            "vega": pricing.get("vega", ticker.get("vega")),
                            "theta": pricing.get("theta", ticker.get("theta")),
                            "mark_iv": pricing.get("mark_iv", ticker.get("mark_iv", ticker.get("iv"))),
                            "min_trade_amount": instrument.get("minimum_amount", instrument.get("amount_step", 0)),
                        })
                if not any(float(x.get("bid_price") or 0) > 0 or float(x.get("ask_price") or 0) > 0 or float(x.get("mark_price") or 0) > 0 for x in derive_rows):
                    raise RuntimeError("Derive returned no live ZEC option quotes")
                rows = derive_rows
                underlying = next((float(x.get("underlying_price") or 0) for x in rows if float(x.get("underlying_price") or 0) > 0), underlying)
                source = "Derive public options API (USD quotes normalized)"
            else:
                source = "Paradex public options API (USD quotes normalized)"
        except Exception as exc:
            errors.append("Paradex: " + str(exc)[:180])
            return jsonify({"error": "ZEC option API unavailable or no listed ZEC options", "details": errors}), 502

    if not underlying:
        try:
            ticker = _fetch_json("https://api.binance.com/api/v3/ticker/price?symbol=" + coin + "USDT", timeout=7)
            underlying = float(ticker.get("price") or 0) or None
        except Exception as exc:
            errors.append("spot fallback: " + str(exc)[:120])
    # Normalize top-of-book quote quality once for every venue. A contract is
    # trade-ready only when both sides, spread, OI/volume and visible sizes exist.
    snapshot_at = _utc_now()
    for row in rows:
        if not isinstance(row, dict):
            continue
        def _quote_num(*keys):
            for key in keys:
                try:
                    value = float(row.get(key) or 0)
                    if value > 0:
                        return value
                except (TypeError, ValueError):
                    pass
            return 0.0
        def _quote_time_iso(*keys):
            for key in keys:
                raw = row.get(key)
                if raw in (None, ""):
                    continue
                try:
                    if isinstance(raw, (int, float)) or str(raw).strip().replace(".", "", 1).isdigit():
                        stamp = float(raw)
                        if stamp > 10_000_000_000:
                            stamp /= 1000.0
                        elif stamp < 1_000_000_000:
                            continue
                        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
                    parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    return parsed.astimezone(timezone.utc).isoformat()
                except (TypeError, ValueError, OverflowError, OSError):
                    continue
            return None
        exchange_quote_time = _quote_time_iso(
            "exchange_quote_timestamp", "quote_timestamp", "timestamp",
            "ts", "updated_at", "updatedAt", "time"
        )
        bid = _quote_num("bid_price", "best_bid_price", "bid")
        ask = _quote_num("ask_price", "best_ask_price", "ask")
        mark = _quote_num("mark_price", "mark")
        bid_size = _quote_num("bid_size", "best_bid_amount", "bid_amount", "bid_qty", "bidSize")
        ask_size = _quote_num("ask_size", "best_ask_amount", "ask_amount", "ask_qty", "askSize")
        oi = _quote_num("open_interest", "openInterest", "oi")
        volume = _quote_num("volume", "volume24h", "volume_24h")
        mid = (bid + ask) / 2 if bid > 0 and ask >= bid and ask > 0 else 0.0
        spread_pct = ((ask - bid) / mid) if mid > 0 else None
        two_sided = bid > 0 and ask > 0 and ask >= bid and mark > 0
        has_liquidity = bid_size > 0 and ask_size > 0 and oi > 0 and volume > 0
        exchange_age = None
        if exchange_quote_time:
            try:
                exchange_age = max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(exchange_quote_time)).total_seconds())
            except (TypeError, ValueError):
                exchange_age = None
        exchange_time_fresh = exchange_age is not None and exchange_age <= 20
        reasons = []
        if not two_sided:
            reasons.append("valid two-sided bid/ask/mark missing")
        if not exchange_time_fresh:
            reasons.append("exchange timestamp missing or older than 20 seconds")
        if spread_pct is None:
            reasons.append("spread unavailable")
        elif spread_pct > 0.10:
            reasons.append("spread above 10%")
        if oi <= 0 or volume <= 0:
            reasons.append("OI or 24h volume missing")
        if bid_size <= 0 or ask_size <= 0:
            reasons.append("top-of-book bid/ask size missing")
        row.update({
            "bid_price": bid, "ask_price": ask, "mark_price": mark,
            "bid_size": bid_size, "ask_size": ask_size,
            "open_interest": oi, "volume": volume,
            "spread_pct": spread_pct,
            "two_sided_quote": two_sided,
            "visible_liquidity_ok": has_liquidity,
            "quote_trade_ready": bool(two_sided and spread_pct is not None
                                      and spread_pct <= 0.10 and has_liquidity and exchange_time_fresh),
            "quote_block_reason": "; ".join(reasons),
            "exchange_source": source or "Unknown source",
            "quote_received_at": snapshot_at,
            "exchange_quote_timestamp": exchange_quote_time,
            "exchange_timestamp_verified": bool(exchange_quote_time),
            "exchange_quote_age_seconds": round(exchange_age, 3) if exchange_age is not None else None,
        })
    call_oi = sum(float(r.get("open_interest") or 0) for r in rows if str(r.get("option_type") or "").upper() in ("C", "CALL"))
    put_oi = sum(float(r.get("open_interest") or 0) for r in rows if str(r.get("option_type") or "").upper() in ("P", "PUT"))
    def _top_oi(side):
        eligible = [r for r in rows if str(r.get("option_type") or "").upper() in (("C", "CALL") if side == "CALL" else ("P", "PUT"))]
        return sorted(eligible, key=lambda r: float(r.get("open_interest") or 0), reverse=True)[:5]
    chain_analysis = {
        "call_open_interest": call_oi, "put_open_interest": put_oi,
        "put_call_oi_ratio": (put_oi / call_oi) if call_oi > 0 else None,
        "top_call_oi_strikes": [{"strike": r.get("strike"), "expiry": r.get("expiry"), "oi": r.get("open_interest")} for r in _top_oi("CALL")],
        "top_put_oi_strikes": [{"strike": r.get("strike"), "expiry": r.get("expiry"), "oi": r.get("open_interest")} for r in _top_oi("PUT")],
        "interpretation_note": "OI is outstanding contracts, not proof of buyer or seller identity. Bid/ask sizes show visible resting liquidity only."
    }
    response_payload = {
        "coin": coin, "source": source, "rows": rows, "chain_analysis": chain_analysis,
        "underlying": underlying, "updated_at": _utc_now(),
        "count": len(rows), "details": errors[-4:],
        "market_data_meta": source_meta if source_meta else None,
    }
    # Emit a compact, secret-free audit line for each of the five monitored
    # option underlyings. This runs inside the API after the exchange response
    # has been normalized, so logs show actual returned quotes, not UI guesses.
    if coin in ("BTC", "ETH", "BNB", "ZEC", "MNT"):
        valid_rows = [item for item in rows if isinstance(item, dict)]
        two_sided_rows = []
        fresh_rows = 0
        trade_ready_rows = 0
        for item in valid_rows:
            try:
                bid_value = float(item.get("bid_price") or 0)
                ask_value = float(item.get("ask_price") or 0)
                if bid_value > 0 and ask_value >= bid_value and ask_value > 0:
                    two_sided_rows.append(item)
                if item.get("exchange_quote_age_seconds") is not None and float(item["exchange_quote_age_seconds"]) <= 20:
                    fresh_rows += 1
                if item.get("quote_trade_ready"):
                    trade_ready_rows += 1
            except (TypeError, ValueError):
                continue
        two_sided_rows.sort(
            key=lambda item: float(item.get("open_interest") or 0) + float(item.get("volume") or 0),
            reverse=True
        )
        quote_samples = []
        for item in two_sided_rows[:2]:
            quote_samples.append({
                "contract": item.get("instrument_name") or item.get("exchange_symbol"),
                "bid": item.get("bid_price"), "ask": item.get("ask_price"),
                "mark": item.get("mark_price"), "spread_pct": item.get("spread_pct"),
                "bid_size": item.get("bid_size"), "ask_size": item.get("ask_size"),
                "oi": item.get("open_interest"), "volume_24h": item.get("volume"),
                "exchange_timestamp": item.get("exchange_quote_timestamp"),
                "exchange_age_seconds": item.get("exchange_quote_age_seconds"),
                "timestamp_verified": item.get("exchange_timestamp_verified"),
                "trade_ready": item.get("quote_trade_ready"),
                "blocked_reason": item.get("quote_block_reason"),
            })
        print("OPTION_DATA_AUDIT " + json.dumps({
            "coin": coin, "source": source, "underlying": underlying,
            "contracts": len(valid_rows), "two_sided_quotes": len(two_sided_rows),
            "fresh_exchange_quotes_le_20s": fresh_rows,
            "trade_ready_quotes": trade_ready_rows,
            "samples": quote_samples, "source_meta": source_meta or None,
            "errors": errors[-4:],
            "checked_at": snapshot_at,
        }, separators=(",", ":"), default=str))
    if rows:
        with _options_cache_lock:
            _options_cache[coin] = (time.monotonic(), response_payload)
    response = make_response(jsonify(response_payload))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["X-Options-Cache"] = "MISS"
    return response


# Loris Tools funding context. Server-side only: the API key is never sent to the browser.
_loris_lock = threading.RLock()
_loris_cache = {"at": 0, "payload": None}

def _fetch_loris_funding():
    import json
    from urllib.request import Request, urlopen
    api_key = os.getenv("LORIS_API_KEY")
    if not api_key:
        return {"status": "not_configured", "message": "LORIS_API_KEY environment variable is missing."}, 503
    request = Request(
        "https://api.loris.tools/funding",
        headers={"Accept": "application/json", "X-Api-Key": api_key,
                 "User-Agent": "LiveMarketDashboard/1.0"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("funding_rates"), dict):
            return {"status": "invalid_response", "message": "Loris returned an unexpected funding response."}, 502

        # Free tier includes aggregated BTC/ETH market stats (including 24h
        # liquidation totals), but NOT the live liquidation-events feed.
        # Keep this as risk context only; never use it as a standalone trigger.
        market_context = {}
        market_context_errors = {}
        for symbol in ("BTC", "ETH"):
            try:
                stats_request = Request(
                    "https://api.loris.tools/markets/" + symbol + "/stats",
                    headers={"Accept": "application/json", "X-Api-Key": api_key,
                             "User-Agent": "LiveMarketDashboard/1.0"},
                    method="GET",
                )
                with urlopen(stats_request, timeout=8) as stats_response:
                    stats_payload = json.loads(stats_response.read().decode("utf-8"))
                if isinstance(stats_payload, dict) and stats_payload.get("symbol"):
                    market_context[symbol] = stats_payload
                else:
                    market_context_errors[symbol] = "invalid_response"
            except Exception as stats_exc:
                stats_code = getattr(stats_exc, "code", None)
                market_context_errors[symbol] = (
                    "unauthorized" if stats_code == 401 else
                    "tier_limited" if stats_code == 403 else
                    "rate_limited" if stats_code == 429 else
                    "unavailable"
                )

        return {
            "status": "ok",
            "source": "Loris Tools",
            "updated_at": payload.get("timestamp"),
            "symbols": payload.get("symbols", []),
            "funding_rates": payload.get("funding_rates", {}),
            "funding_intervals": payload.get("funding_intervals", {}),
            "oi_rankings": payload.get("oi_rankings", {}),
            "market_context": market_context,
            "market_context_errors": market_context_errors,
            "market_context_note": "BTC/ETH aggregate stats include 24h liquidation totals and OI. This is delayed aggregate context, not a live liquidation feed or trade trigger.",
            "note": "Funding rates are 8-hour-normalized basis points. Context only; not a trade trigger."
        }, 200
    except Exception as exc:
        # Do not include request headers or secret values in logs/responses.
        reason = str(exc)[:160]
        status_code = getattr(exc, "code", None)
        if status_code == 401:
            return {"status": "unauthorized", "message": "Loris rejected the API key (HTTP 401). Check the Render secret."}, 502
        if status_code == 403:
            return {"status": "tier_limited", "message": "Loris key is valid but this endpoint or requested data is not included in the current plan (HTTP 403)."}, 502
        if status_code == 429:
            return {"status": "rate_limited", "message": "Loris rate limit reached. Please retry later."}, 503
        return {"status": "unavailable", "message": "Loris funding request failed: " + reason}, 503


@app.get("/api/liquidations")
def api_liquidations():
    """Read-only public liquidation and large-trade proxy snapshot."""
    start_liquidation_scanner()
    response = make_response(jsonify(liquidation_snapshot()))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/api/loris/funding")
def loris_funding():
    """Read-only Loris cross-venue funding context; does not affect trade signals."""
    now = time.time()
    with _loris_lock:
        cached = _loris_cache.get("payload")
        if cached and now - _loris_cache.get("at", 0) < 30:
            response = make_response(jsonify(cached[0]), cached[1])
            response.headers["Cache-Control"] = "no-store, max-age=0"
            return response
    payload, status_code = _fetch_loris_funding()
    if status_code == 200:
        with _loris_lock:
            _loris_cache["at"] = time.time()
            _loris_cache["payload"] = (payload, status_code)
    response = make_response(jsonify(payload), status_code)
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response

@app.get("/api/algo/status")
def algo_status():
    return jsonify({
        "credentials_configured": bool(os.getenv("COINSWITCH_API_KEY") and os.getenv("COINSWITCH_SECRET_KEY")),
        "api_validation": "not_checked",
        "live_orders": "NOT_ACTIVE",
        "mode": "SAFE_SETUP",
        "message": "API key validation only; no orders can be placed from this endpoint."
    })

@app.get("/api/algo/validate")
def algo_validate():
    try:
        from coinswitch_api import validate_keys
        status, result = validate_keys()
        valid = status == 200 and str(result.get("message", "")).lower() == "valid access"
        return jsonify({"valid": valid, "http_status": status, "message": "CoinSwitch API access verified" if valid else "CoinSwitch returned an unexpected validation response"}), (200 if valid else 502)
    except Exception as exc:
        safe = str(exc)[:200]
        return jsonify({"valid": False, "message": safe}), 503

# Separate read-only check for the Options allowlist. This is intentionally
# independent of generic API-key validation: Spot/Futures key validity does
# not prove that the private-beta Options category is enabled.
_options_access_lock = threading.RLock()
_options_access_cache = {"at": 0.0, "payload": None}
_OPTIONS_ACCESS_CACHE_TTL = 60

@app.get("/api/algo/options-access")
def algo_options_access():
    now = time.monotonic()
    with _options_access_lock:
        cached = _options_access_cache["payload"]
        if cached and now - _options_access_cache["at"] < _OPTIONS_ACCESS_CACHE_TTL:
            return jsonify(cached), (200 if cached.get("enabled") else 502)
    try:
        from coinswitch_api import check_options_access
        result = check_options_access()
        # Return only the safe access status; never expose request headers,
        # API keys, signatures, secret material, or raw upstream response bodies.
        payload = {
            "enabled": bool(result.get("enabled")),
            "status": str(result.get("status") or ("enabled" if result.get("enabled") else "unverified")),
            "verification_available": bool(result.get("verification_available", False)),
            "http_status": result.get("http_status"),
            "contract_count_sample": int(result.get("contract_count_sample") or 0),
            "message": str(result.get("message") or "Options access could not be verified.")[:300],
            "source": str(result.get("source") or "CoinSwitch Options API"),
            "orders_submitted": False,
            "funds_transferred": False,
            "checked_at": _utc_now(),
        }
    except Exception as exc:
        payload = {
            "enabled": False, "http_status": None, "contract_count_sample": 0,
            "message": str(exc)[:180], "source": "CoinSwitch HFT Options API",
            "orders_submitted": False, "checked_at": _utc_now(),
        }
    with _options_access_lock:
        _options_access_cache["at"] = time.monotonic()
        _options_access_cache["payload"] = payload
    return jsonify(payload), (200 if payload["enabled"] or payload.get("status") == "unverified" else 502)


@app.get("/api/algo/coinswitch-options-live")
def algo_coinswitch_options_live():
    """Read-only CoinSwitch Options probe with shared HFT-account blocker detection."""
    coins = ("BTC", "ETH", "BNB", "ZEC", "DOGE", "MNT", "SOL", "XRP")
    results = []
    shared_blocker = None

    def unavailable(coin, message, state="UNAVAILABLE"):
        return {
            "coin": coin, "state": state,
            "source": "CoinSwitch PRO Options API",
            "contract_count": 0, "two_sided_quote_count": 0,
            "one_sided_quote_count": 0, "error": message[:420],
            "checked_at": _utc_now(),
            "orders_submitted": False, "funds_transferred": False,
        }

    for coin in coins:
        if shared_blocker:
            results.append(unavailable(
                coin, shared_blocker,
                state="BLOCKED_BY_SHARED_HFT_ACCOUNT_REQUIREMENT"
            ))
            continue
        try:
            from coinswitch_api import fetch_options_market
            payload = fetch_options_market(coin)
            rows = payload.get("rows") or []
            valid_rows = [row for row in rows if isinstance(row, dict)]
            two_sided = sum(
                1 for row in valid_rows
                if float(row.get("bid_price") or 0) > 0
                and float(row.get("ask_price") or 0) > 0
            )
            one_sided = sum(
                1 for row in valid_rows
                if float(row.get("bid_price") or 0) > 0
                or float(row.get("ask_price") or 0) > 0
            )
            state = (
                "LIVE_QUOTES" if two_sided else
                "CONTRACTS_WITHOUT_TWO_SIDED_QUOTES" if valid_rows else
                "NO_CONTRACTS"
            )
            results.append({
                "coin": coin, "state": state,
                "source": str(payload.get("source") or "CoinSwitch PRO Options API"),
                "contract_count": len(valid_rows),
                "two_sided_quote_count": two_sided,
                "one_sided_quote_count": one_sided,
                "underlying_price": payload.get("underlying"),
                "checked_at": _utc_now(),
                "orders_submitted": False, "funds_transferred": False,
            })
        except Exception as exc:
            message = str(exc)
            if "Please transfer funds before placing this request" in message:
                shared_blocker = (
                    "CoinSwitch reports: Please transfer funds before placing this request. "
                    "The HFT account may not be provisioned/funded for this API key, or the "
                    "previous transfer may not be linked to this HFT account. Verify the "
                    "existing transfer with CoinSwitch; do not repeat a transfer blindly. "
                    "Options API allowlisting is a separate requirement."
                )
                results.append(unavailable(
                    coin, shared_blocker, state="HFT_ACCOUNT_PROVISIONING_OR_FUNDING_REQUIRED"
                ))
            else:
                results.append(unavailable(coin, message))

    live_count = sum(1 for item in results if item["state"] == "LIVE_QUOTES")
    response = make_response(jsonify({
        "checked_at": _utc_now(),
        "source": "CoinSwitch PRO Options API only (no fallback)",
        "overall_state": "LIVE" if live_count else "NOT_VERIFIED",
        "shared_blocker_detected": bool(shared_blocker),
        "next_action": (
            "Ask CoinSwitch to verify the existing HFT transfer and confirm HFT account "
            "provisioning for this API key; separately confirm Options API allowlisting."
            if shared_blocker else None
        ),
        "coins": results,
        "orders_submitted": False,
        "funds_transferred": False,
    }))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/api/advisor/big-players")
def big_player_advisor():
    """Read-only multi-source futures flow analysis for BTC/ETH/BNB/ZEC."""
    try:
        report = build_big_player_report(_fetch_json)
        response = make_response(jsonify(report))
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response
    except Exception as exc:
        response = make_response(jsonify({
            "error": "Big Player Advisor data unavailable",
            "details": str(exc)[:180],
            "updated_at": _utc_now(),
        }), 503)
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response



@app.get("/api/advisor/hybrid")
def hybrid_market_advisor():
    """Read-only technical + market-flow advisor; no orders are placed."""
    try:
        report = build_hybrid_report(_fetch_json)
        response = make_response(jsonify(report))
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response
    except Exception as exc:
        response = make_response(jsonify({
            "error": "Hybrid Advisor data unavailable",
            "details": str(exc)[:180],
            "updated_at": _utc_now(),
        }), 503)
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response


# Read-only diagnostics. Results are cached briefly to avoid stressing public APIs.
_diagnostics_lock = threading.RLock()
_diagnostics_cache = {"at": 0, "report": None}
_browser_error_lock = threading.RLock()
_browser_errors = []

@app.post("/api/diagnostics/browser-error")
def diagnostics_browser_error():
    from flask import request
    payload = request.get_json(silent=True) or {}
    item = {
        "at": _utc_now(),
        "message": str(payload.get("message") or "Unknown browser error")[:300],
        "source": str(payload.get("source") or "")[:240],
        "line": int(payload.get("line") or 0) if str(payload.get("line") or "0").isdigit() else 0,
        "kind": str(payload.get("kind") or "error")[:40],
    }
    with _browser_error_lock:
        _browser_errors.append(item)
        del _browser_errors[:-30]
    return jsonify({"stored": True})

@app.get("/api/advisor/institutional-1h")
def institutional_1h_advisor():
    """Read-only 1H trend + futures-flow + option quote-quality context."""
    try:
        coins = ("BTC", "ETH", "BNB", "ZEC", "MNT")
        option_payloads = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {coin: pool.submit(crypto_options, coin) for coin in coins}
            for coin, future in futures.items():
                try:
                    response = future.result()
                    if isinstance(response, tuple):
                        response = response[0]
                    option_payloads[coin] = response.get_json(silent=True) or {}
                except Exception as exc:
                    option_payloads[coin] = {"error": str(exc)[:140], "rows": []}
        flow_report = build_big_player_report(_fetch_json)
        report = build_institutional_1h_report(_fetch_json, option_payloads, flow_report)
        response = make_response(jsonify(report))
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response
    except Exception as exc:
        return jsonify({
            "error": "Institutional 1H Advisor data unavailable",
            "details": str(exc)[:180],
            "mode": "READ_ONLY_NO_ORDERS",
        }), 503




@app.get("/api/accuracy/daily")
def daily_option_accuracy():
    """Daily paper-trade accuracy; unresolved/unknown expiry outcomes are excluded."""
    from accuracy_report import build_accuracy_report
    day = str(request.args.get("date") or "").strip() or None
    if day:
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return jsonify({"error": "date must be YYYY-MM-DD"}), 400
    report = build_accuracy_report(os.path.join(BASE_DIR, "state", "option_positions.json"), day, request.args.get("coin"))
    response = make_response(jsonify(report))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response

@app.get("/api/option-positions")
def option_positions():
    """Read-only view of saved scanner records; stale records are never labelled live."""
    import json
    path = os.path.join(BASE_DIR, "state", "option_positions.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            records = json.load(handle)
        if not isinstance(records, list):
            raise ValueError("positions ledger format is not a list")
        now = datetime.now(timezone.utc)
        active = []
        requested_coin = str(request.args.get("coin") or "").strip().upper()
        for item in records:
            # This endpoint backs the "Pending + Paper Active" panel only.
            # Closed/expired records remain in the ledger for history, not in the live panel.
            if not isinstance(item, dict) or str(item.get("status", "")).upper() not in ("ACTIVE", "PENDING_ENTRY", "RISK_LEVELS_UNAVAILABLE"):
                continue
            if requested_coin and str(item.get("coin") or "").upper() != requested_coin:
                continue
            checked = item.get("last_checked")
            age_seconds = None
            try:
                stamp = datetime.fromisoformat(str(checked).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                age_seconds = max(0, int((now - stamp.astimezone(timezone.utc)).total_seconds()))
            except Exception:
                pass
            row = {
                "coin": item.get("coin"), "contract": item.get("contract"),
                "signal": item.get("market_signal"), "status": item.get("status"),
                "entry": item.get("entry"), "paper_entry_price": item.get("paper_entry_price"),
                "entry_confirmed_at": item.get("entry_confirmed_at"),
                "sl": item.get("sl"), "tp1": item.get("tp1"),
                "tp2": item.get("tp2"), "tp3": item.get("tp3"),
                "last_premium": item.get("last_premium"),
                "pnl_pct": ((float(item.get("last_premium") or 0) / float(item.get("paper_entry_price") or item.get("entry") or 0) - 1) * 100)
                           if float(item.get("paper_entry_price") or item.get("entry") or 0) > 0 and (item.get("paper_entry_price") is not None or item.get("status") == "ACTIVE") else None,
                "last_checked": checked, "age_seconds": age_seconds,
                "freshness": "STALE" if age_seconds is None or age_seconds > 180 else "RECENT",
                "entry_is_current": bool(age_seconds is not None and age_seconds <= 180
                                          and str(item.get("status", "")).upper() in ("ACTIVE", "PENDING_ENTRY")),
                "source": item.get("source"),
            }
            active.append(row)
        active.sort(key=lambda x: x.get("last_checked") or x.get("entry_confirmed_at") or "", reverse=True)
        active = active[:50]
        response = make_response(jsonify({
            "records": active, "count": len(active), "updated_at": _utc_now(),
            "note": "Paper ledger: PENDING_ENTRY waits for public ASK >= ABOVE trigger; ACTIVE is a simulated entry only. RECENT means recently checked, not a real exchange fill."
        }))
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response
    except Exception as exc:
        return jsonify({"error": "Option positions ledger unavailable", "details": str(exc)[:160]}), 503


@app.get("/api/diagnostics")
def diagnostics_report():
    now = time.time()
    with _diagnostics_lock:
        cached = _diagnostics_cache.get("report")
        if cached and now - _diagnostics_cache.get("at", 0) < 60:
            return jsonify(cached)

    def check_market_ticker(coin, market):
        """Try independent public providers; a Bybit 403 is not a market outage if fallback is live."""
        errors = []
        if market == "spot":
            providers = [
                ("Bybit", "https://api.bybit.com/v5/market/tickers?category=spot&symbol=" + coin + "USDT", "bybit"),
                ("Binance", "https://api.binance.com/api/v3/ticker/price?symbol=" + coin + "USDT", "price"),
                ("Binance mirror", "https://data-api.binance.vision/api/v3/ticker/price?symbol=" + coin + "USDT", "price"),
            ]
        else:
            providers = [
                ("Bybit", "https://api.bybit.com/v5/market/tickers?category=linear&symbol=" + coin + "USDT", "bybit"),
                ("Binance USD-M", "https://fapi.binance.com/fapi/v1/ticker/price?symbol=" + coin + "USDT", "price"),
                ("Binance USD-M mirror", "https://fapi1.binance.com/fapi/v1/ticker/price?symbol=" + coin + "USDT", "price"),
                ("OKX USDT swap", "https://www.okx.com/api/v5/market/ticker?instId=" + coin + "-USDT-SWAP", "okx"),
            ]
        for label, url, kind in providers:
            try:
                payload = _fetch_json(url, timeout=6, retries=1)
                if kind == "bybit":
                    if int(payload.get("retCode", -1)) != 0:
                        raise RuntimeError(str(payload.get("retMsg") or "Bybit API error"))
                    rows = (payload.get("result") or {}).get("list") or []
                    field = "lastPrice" if market == "spot" else "markPrice"
                    price = float((rows[0] or {}).get(field) or 0) if rows else 0
                elif kind == "okx":
                    if not isinstance(payload, dict) or payload.get("code") != "0":
                        raise RuntimeError("OKX ticker response: " + str((payload or {}).get("msg", "invalid response")))
                    ticker_rows = payload.get("data") or []
                    price = float((ticker_rows[0] or {}).get("last") or 0) if ticker_rows else 0
                else:
                    price = float(payload.get("price") or 0)
                if price <= 0:
                    raise RuntimeError("provider returned no positive price")
                return {"state": "OK", "price": price, "source": label, "errors": errors}
            except Exception as exc:
                errors.append(label + ": " + str(exc)[:100])
        return {"state": "ERROR", "price": None, "source": None, "errors": errors}

    def check_coin(coin):
        spot = check_market_ticker(coin, "spot")
        fut = check_market_ticker(coin, "futures")
        result = {
            "coin": coin,
            "spot": spot["state"], "spot_price": spot["price"], "spot_source": spot["source"],
            "futures": fut["state"], "mark_price": fut["price"], "futures_source": fut["source"],
            "market_data_source": "multi-provider public API fallback",
            "option_count": 0, "options": "UNKNOWN",
            "errors": ["spot: " + " | ".join(spot["errors"])] if spot["state"] != "OK" else [],
        }
        if fut["state"] != "OK":
            result["errors"].append("futures: " + " | ".join(fut["errors"]))
        try:
            with app.test_client() as client:
                response = client.get("/api/options/" + coin)
                body = response.get_json(silent=True) or {}
                result["options"] = "OK" if response.status_code == 200 and int(body.get("count") or len(body.get("rows") or [])) > 0 else "UNAVAILABLE"
                result["option_count"] = int(body.get("count") or len(body.get("rows") or []))
                if response.status_code != 200:
                    result["errors"].append("options HTTP " + str(response.status_code) + ": " + str(body.get("error") or body.get("details") or "")[:100])
        except Exception as exc:
            result["options"] = "ERROR"
            result["errors"].append("options: " + str(exc)[:120])
        return result

    diagnostic_coins = COINS + (("MNT",) if "MNT" not in COINS else ())
    with ThreadPoolExecutor(max_workers=5) as pool:
        coins = list(pool.map(check_coin, diagnostic_coins))

    with feed_lock:
        stream = {
            "connection": feed.get("connection"),
            "last_message_at": feed.get("last_message_at"),
            "last_error": feed.get("last_error"),
            "coins": {}
        }
        now_ms = int(time.time() * 1000)
        for coin, data in feed["coins"].items():
            rows = data.get("candles") or []
            last = rows[-1] if rows else None
            age = int((now_ms - last["exchange_update_time"]) / 1000) if last and last.get("exchange_update_time") else None
            stream["coins"][coin] = {"candles": len(rows), "age_seconds": age,
                                     "fresh": bool(age is not None and age <= 120),
                                     "source": "CoinSwitch Futures V2 WebSocket"}
        # If an individual CoinSwitch stream is stale, try a bounded Binance REST
        # fallback for that same underlying. Preserve the original WebSocket state in
        # the response and explicitly label the selected source.
        for fallback_coin in FUTURES_COINS:
            current = stream["coins"].get(fallback_coin, {})
            if current.get("fresh"):
                continue
            fallback_rows, fallback_error = _get_futures_fallback(fallback_coin, now_ms)
            if fallback_rows:
                with _futures_fallback_lock:
                    fetched_at = _futures_fallback_cache[fallback_coin].get("fetched_at", 0)
                fallback_age = max(0, int(time.monotonic() - fetched_at)) if fetched_at else None
                if fallback_age is not None and fallback_age <= 120:
                    stream["coins"][fallback_coin] = {
                        "candles": len(fallback_rows), "age_seconds": fallback_age,
                        "fresh": True, "source": "Binance USD-M Futures REST fallback",
                        "websocket_stale": True,
                    }
            elif fallback_error:
                current["fallback_error"] = fallback_error[:160]

    with _browser_error_lock:
        browser_errors = list(_browser_errors[-10:])

    report = {
        "checked_at": _utc_now(),
        "server": "OK",
        "coin_checks": coins,
        "coinswitch_stream": stream,
        "browser_errors": browser_errors,
        "note": "Read-only diagnostics. HTTP/API availability does not guarantee a correct trading signal."
    }
    with _diagnostics_lock:
        _diagnostics_cache["at"] = time.time()
        _diagnostics_cache["report"] = report
    return jsonify(report)

@app.get("/api/security/fingerprint-config")
def fingerprint_security_config():
    """Expose only the Fingerprint browser public key; never expose a server secret."""
    public_key = os.environ.get("FINGERPRINT_PUBLIC_API_KEY", "").strip()
    response = make_response(jsonify({
        "configured": bool(public_key),
        "public_api_key": public_key if public_key else None,
        "mode": "READ_ONLY_VISITOR_MONITOR",
    }))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "live-market-dashboard"})





@app.get("/api/ant/technical")
def ant_technical():
    """Read-only ANT USDT perpetual technical snapshot; 1m is early context, not a trade trigger."""
    interval = str(request.args.get("interval", "1m")).lower()
    if interval not in ("1m", "15m"):
        return jsonify({"error": "interval must be 1m or 15m"}), 400
    now_ms = int(time.time() * 1000)
    errors = []
    rows = []
    source = None
    # Binance USD-M Futures is the primary ANT perpetual feed.
    for host in ("https://fapi.binance.com", "https://fapi1.binance.com", "https://fapi2.binance.com"):
        try:
            payload = _fetch_json(
                host + "/fapi/v1/klines?symbol=ANTUSDT&interval=" + interval + "&limit=120",
                timeout=8, retries=1
            )
            if not isinstance(payload, list) or len(payload) < 35:
                raise RuntimeError("insufficient ANT futures candles")
            rows = [x for x in payload if isinstance(x, list) and len(x) >= 7 and int(x[6]) <= now_ms]
            if len(rows) < 35:
                raise RuntimeError("fewer than 35 closed ANT futures candles")
            source = "Binance USD-M Futures"
            break
        except Exception as exc:
            errors.append("Binance: " + str(exc)[:120])
    if not rows:
        try:
            payload = _fetch_json(
                "https://api.bybit.com/v5/market/kline?category=linear&symbol=ANTUSDT&interval="
                + ("1" if interval == "1m" else "15") + "&limit=120",
                timeout=8, retries=1
            )
            if payload.get("retCode") != 0:
                raise RuntimeError(str(payload.get("retMsg", "Bybit response error")))
            duration = 60000 if interval == "1m" else 900000
            for x in (payload.get("result") or {}).get("list", []):
                ts = int(x[0])
                if ts + duration - 1 <= now_ms:
                    rows.append([ts, x[1], x[2], x[3], x[4], x[5], ts + duration - 1])
            rows.sort(key=lambda x: int(x[0]))
            if len(rows) < 35:
                raise RuntimeError("fewer than 35 closed ANT futures candles")
            source = "Bybit USDT Perpetual"
        except Exception as exc:
            errors.append("Bybit: " + str(exc)[:120])
    if not rows:
        try:
            payload = _fetch_json(
                "https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=ANT_USDT&interval="
                + interval + "&limit=120",
                timeout=8, retries=1
            )
            for x in payload if isinstance(payload, list) else []:
                if not isinstance(x, dict):
                    continue
                ts = int(x.get("t", 0)) * 1000
                close_time = ts + (60000 if interval == "1m" else 900000) - 1
                if close_time <= now_ms:
                    rows.append([ts, x.get("o"), x.get("h"), x.get("l"), x.get("c"), x.get("v", 0), close_time])
            rows.sort(key=lambda x: int(x[0]))
            if len(rows) < 35:
                raise RuntimeError("fewer than 35 closed ANT futures candles")
            source = "Gate.io USDT Perpetual"
        except Exception as exc:
            errors.append("Gate.io: " + str(exc)[:120])
    if not rows:
        return jsonify({"error": "ANT perpetual futures data unavailable", "details": errors}), 502

    candles = []
    try:
        for x in rows[-100:]:
            op, high, low, close, volume = map(float, (x[1], x[2], x[3], x[4], x[5]))
            if min(op, high, low, close) <= 0 or high < max(op, close, low) or low > min(op, close, high) or volume < 0:
                continue
            candles.append({"time": int(x[0]), "open": op, "high": high, "low": low,
                            "close": close, "volume": volume})
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "ANT candle data malformed", "source": source}), 502
    if len(candles) < 35:
        return jsonify({"error": "ANT candle history insufficient", "source": source}), 502

    closes = [x["close"] for x in candles]
    def calc_ema(values, period):
        alpha = 2.0 / (period + 1.0)
        result = values[0]
        for value in values[1:]:
            result = value * alpha + result * (1.0 - alpha)
        return result
    def calc_rsi(values, period=14):
        changes = [values[i] - values[i - 1] for i in range(1, len(values))]
        sample = changes[-period:]
        gains = sum(max(v, 0.0) for v in sample) / period
        losses = sum(max(-v, 0.0) for v in sample) / period
        return 100.0 if losses == 0 else 100.0 - 100.0 / (1.0 + gains / losses)
    ema9 = calc_ema(closes[-60:], 9)
    ema26 = calc_ema(closes[-100:], 26)
    # MACD is computed as the difference of EMA12/EMA26 over the available series.
    fast_values, slow_values = [], []
    for i in range(len(closes)):
        fast_values.append(calc_ema(closes[:i + 1], 12))
        slow_values.append(calc_ema(closes[:i + 1], 26))
    macd_line = [a - b for a, b in zip(fast_values, slow_values)]
    signal_line = calc_ema(macd_line[-60:], 9)
    macd_value = macd_line[-1]
    volume_avg = sum(x["volume"] for x in candles[-21:-1]) / 20.0
    volume_ratio = candles[-1]["volume"] / volume_avg if volume_avg > 0 else None
    rsi_value = calc_rsi(closes)
    side = "BUY / LONG" if closes[-1] > ema9 > ema26 and rsi_value >= 50 and macd_value > signal_line else "SELL / SHORT" if closes[-1] < ema9 < ema26 and rsi_value <= 50 and macd_value < signal_line else "WAIT"
    return jsonify({
        "symbol": "ANTUSDT", "market": "USDT_PERPETUAL", "interval": interval,
        "source": source, "updated_at": _utc_now(), "last_closed_candle": candles[-1]["time"],
        "price": closes[-1], "ema9": ema9, "ema26": ema26, "rsi14": rsi_value,
        "macd": macd_value, "macd_signal": signal_line, "macd_histogram": macd_value - signal_line,
        "volume": candles[-1]["volume"], "volume_avg20": volume_avg, "volume_ratio": volume_ratio,
        "direction": side, "candles": candles[-40:], "mode": "READ_ONLY_PAPER_SIGNAL",
        "note": "1m is early direction only; wait for a completed 15m signal before considering a trade."
    })


@app.get("/api/backtest/klines/<symbol>")
def backtest_klines(symbol):
    """Read-only, paginated 1h spot candles for historical strategy testing."""
    symbol = str(symbol).upper()
    if symbol not in ("BTCUSDT", "ETHUSDT", "MNTUSDT"):
        return jsonify({"error": "Unsupported historical backtest symbol"}), 400
    try:
        start_time = int(request.args.get("startTime", "0"))
        end_time = int(request.args.get("endTime", str(int(time.time() * 1000))))
        limit = min(1000, max(1, int(request.args.get("limit", "1000"))))
        if start_time < 0 or end_time <= start_time or end_time - start_time > 366 * 24 * 60 * 60 * 1000:
            return jsonify({"error": "Invalid time range; maximum 366 days per request"}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "startTime, endTime and limit must be valid integers"}), 400
    query = urllib.parse.urlencode({"symbol": symbol, "interval": "1h", "startTime": start_time,
                                    "endTime": end_time, "limit": limit})
    errors = []
    payload = None
    for host in ("https://data-api.binance.vision", "https://api.binance.com"):
        try:
            candidate = _fetch_json(host + "/api/v3/klines?" + query, timeout=12, retries=1)
            if not isinstance(candidate, list):
                raise RuntimeError("invalid candle response")
            payload = candidate
            break
        except Exception as exc:
            errors.append(host.split("//", 1)[-1] + ": " + str(exc)[:120])
    if payload is None:
        return jsonify({"error": "Historical candle provider unavailable", "details": errors}), 502
    now_ms = int(time.time() * 1000)
    candles = []
    for row in payload:
        try:
            if not isinstance(row, list) or len(row) < 7:
                continue
            opened = int(row[0])
            closed = int(row[6])
            if closed > now_ms:
                continue
            o, h, low, c, vol = map(float, (row[1], row[2], row[3], row[4], row[5]))
            if min(o, h, low, c) <= 0 or h < max(o, c, low) or low > min(o, c, h) or vol < 0:
                continue
            candles.append([opened, o, h, low, c, vol, closed])
        except (TypeError, ValueError, OverflowError):
            continue
    return jsonify({"symbol": symbol, "interval": "1h", "source": "Binance Spot public klines",
                    "count": len(candles), "candles": candles, "server_time": now_ms})


@app.get("/api/coinswitch/futures/klines")
def coinswitch_futures_klines():
    _start_coinswitch_socket()
    with feed_lock:
        snapshot = {
            "source": "CoinSwitch Futures V2 WebSocket",
            "connection": feed["connection"],
            "connected_at": feed["connected_at"],
            "last_message_at": feed["last_message_at"],
            "last_error": feed["last_error"],
            "server_time": _utc_now(),
            "coins": feed["coins"],
        }
    now_ms = int(time.time() * 1000)
    for coin, coin_data in snapshot["coins"].items():
        rows = coin_data.get("candles") or []
        last = rows[-1] if rows else None
        age_ms = (now_ms - int(last.get("exchange_update_time") or 0)) if last else None
        completed = [
            row for row in rows
            if row.get("closed") and int(row.get("close_time") or 0) <= now_ms
        ]
        latest_completed_age = (
            now_ms - int(completed[-1].get("close_time") or 0)
        ) if completed else None
        # WebSocket subscriptions stream current candles; they do not reliably
        # backfill the 22 closed candles needed by indicators. Keep REST history
        # as a clearly labeled bootstrap and merge fresh WebSocket candles over it.
        websocket_live = bool(
            last and last.get("exchange_update_time")
            and age_ms is not None and 0 <= age_ms <= 120000
        )
        needs_history = (
            len(completed) < 22
            or latest_completed_age is None
            or latest_completed_age > 1800000
        )
        coin_data["websocket_live"] = websocket_live
        coin_data["websocket_age_seconds"] = max(0, int(age_ms / 1000)) if websocket_live and age_ms is not None else None
        if needs_history:
            fallback_rows, fallback_error = _get_futures_fallback(coin, now_ms)
            if fallback_rows:
                merged = {int(row["start_time"]): row for row in fallback_rows}
                for ws_row in rows:
                    merged[int(ws_row["start_time"])] = ws_row
                coin_data["candles"] = sorted(merged.values(), key=lambda row: int(row["start_time"]))[-200:]
                history_source = fallback_rows[-1].get("source") or "Futures REST history"
                coin_data["history_fallback_active"] = True
                coin_data["source"] = (
                    "CoinSwitch Futures V2 WebSocket + " + history_source + " history"
                    if websocket_live else history_source
                )
                coin_data["fallback_active"] = not websocket_live
                coin_data["fallback_error"] = None
            else:
                coin_data["history_fallback_active"] = False
                coin_data["fallback_active"] = False
                coin_data["fallback_error"] = fallback_error
                coin_data["source"] = "CoinSwitch Futures V2 WebSocket" if websocket_live else "No fresh futures source"
        else:
            coin_data["source"] = "CoinSwitch Futures V2 WebSocket"
            coin_data["fallback_active"] = False
            coin_data["history_fallback_active"] = False
            coin_data["fallback_error"] = None
    for coin_data in snapshot["coins"].values():
        rows = coin_data["candles"]
        last = rows[-1] if rows else None
        coin_data["candle_count"] = len(rows)
        coin_data["last_price"] = last["close"] if last else None
        coin_data["last_candle_closed"] = last["closed"] if last else None
        coin_data["age_seconds"] = max(0, int((now_ms - last["exchange_update_time"]) / 1000)) if last and last.get("exchange_update_time") else None
        coin_data["fresh"] = bool(last and last.get("exchange_update_time") and 0 <= now_ms - last["exchange_update_time"] <= 120000)
        coin_data["last_update_at"] = (
            datetime.fromtimestamp(last["exchange_update_time"] / 1000, tz=timezone.utc).isoformat()
            if last and last.get("exchange_update_time") else None
        )
    active_sources = sorted({
        str(item.get("source"))
        for item in snapshot["coins"].values()
        if item.get("source")
    })
    if active_sources:
        snapshot["source"] = " + ".join(active_sources)
    response = make_response(jsonify(snapshot))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/api/mnt/exchange-data")
def mnt_exchange_data():
    """Read-only MNT USDT perpetual ticker, order book and contract statistics."""
    base = "https://api.gateio.ws/api/v4/futures/usdt/"
    urls = {
        "ticker": base + "tickers?contract=MNT_USDT",
        "orderbook": base + "order_book?contract=MNT_USDT&limit=10",
        "contract": base + "contracts/MNT_USDT",
        "stats": base + "contract_stats?contract=MNT_USDT&interval=15m&limit=1",
    }
    def fetch_one(item):
        key, url = item
        try:
            return key, _fetch_json(url, timeout=6, retries=1), None
        except Exception as exc:
            return key, None, str(exc)[:180]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(pool.map(fetch_one, urls.items()))
    ticker_payload = results["ticker"][1]
    ticker = ticker_payload[0] if isinstance(ticker_payload, list) and ticker_payload else {}
    book = results["orderbook"][1] if isinstance(results["orderbook"][1], dict) else {}
    contract = results["contract"][1] if isinstance(results["contract"][1], dict) else {}
    stats_payload = results["stats"][1]
    stats = stats_payload[-1] if isinstance(stats_payload, list) and stats_payload else {}
    def number(value):
        try:
            value = float(value)
            return value if value == value and abs(value) != float("inf") else None
        except (TypeError, ValueError):
            return None
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    bid = number(ticker.get("highest_bid")) or (number(bids[0].get("p")) if bids and isinstance(bids[0], dict) else None)
    ask = number(ticker.get("lowest_ask")) or (number(asks[0].get("p")) if asks and isinstance(asks[0], dict) else None)
    spread = ((ask - bid) / ((ask + bid) / 2) * 100) if bid and ask and ask >= bid and (ask + bid) > 0 else None
    errors = {key: err for key, (_, _, err) in results.items() if err}
    data = {
        "exchange": "Gate.io",
        "contract": "MNT_USDT",
        "last_price": number(ticker.get("last")),
        "mark_price": number(contract.get("mark_price")) or number(ticker.get("mark_price")),
        "index_price": number(contract.get("index_price")) or number(ticker.get("index_price")),
        "bid": bid, "ask": ask, "spread_pct": spread,
        "high_24h": number(ticker.get("high_24h")),
        "low_24h": number(ticker.get("low_24h")),
        "change_24h_pct": number(ticker.get("change_percentage")),
        "volume_24h_usd": number(ticker.get("volume_24h_quote")) or number(ticker.get("volume_24h_usd")),
        "funding_rate": number(contract.get("funding_rate")) or number(ticker.get("funding_rate")),
        "funding_interval_seconds": number(contract.get("funding_interval")),
        "open_interest": number(stats.get("open_interest")) or number(contract.get("position_size")),
        "open_interest_usd": number(stats.get("open_interest_usd")),
        "long_liq_usd": number(stats.get("long_liq_usd")),
        "short_liq_usd": number(stats.get("short_liq_usd")),
        "taker_long_short_ratio": number(stats.get("lsr_taker")),
        "bid_depth": len(bids), "ask_depth": len(asks),
        "bid_size_top": number(ticker.get("highest_size")),
        "ask_size_top": number(ticker.get("lowest_size")),
        "updated_at": _utc_now(),
        "quality": "PARTIAL" if errors else "FRESH",
        "trade_ready": bool(bid and ask and ask >= bid and spread is not None and spread <= 10),
        "errors": errors,
        "mode": "READ_ONLY_NO_ORDERS",
    }
    if not any(data.get(key) is not None for key in ("last_price", "mark_price", "index_price")):
        return jsonify({"error": "Gate.io MNT market data unavailable", "details": errors, "source": "Gate.io"}), 503
    response = make_response(jsonify(data))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/<path:filename>")
def files(filename):
    response = make_response(send_from_directory(BASE_DIR, filename))
    # Do not let mobile browsers keep an old dashboard script after a deployment.
    if filename == "mnt-dashboard.html":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
