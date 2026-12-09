"""Read-only multi-exchange liquidation monitor.

Binance and Bybit publish public liquidation snapshots. Hyperliquid does not
publish a global public liquidation feed; its large-trade stream is therefore
kept in a separate proxy bucket and never counted as a liquidation.
"""
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from urllib.request import Request, urlopen

import websocket

COINS = ("BTC", "ETH", "BNB", "ZEC", "MNT")
SYMBOLS = tuple(coin + "USDT" for coin in COINS)
EVENTS = deque(maxlen=1500)
LOCK = threading.RLock()
STARTED = False
LAST_TELEGRAM_AT = 0.0
SOURCE = {
    "Binance": {"state": "starting", "last_message_at": None, "last_error": None},
    "Bybit": {"state": "starting", "last_message_at": None, "last_error": None},
    "Hyperliquid": {"state": "starting", "last_message_at": None, "last_error": None},
}
SEEN = deque(maxlen=3000)
SEEN_SET = set()


def _iso(ms=None):
    value = (float(ms) / 1000.0) if ms else time.time()
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _status(source, state=None, error=None):
    with LOCK:
        row = SOURCE[source]
        if state:
            row["state"] = state
        row["last_message_at"] = _iso()
        row["last_error"] = (str(error)[:180] if error else None)


def _add_event(source, coin, side, price, quantity, timestamp_ms, notional, kind="liquidation"):
    try:
        price = float(price or 0)
        quantity = float(quantity or 0)
        notional = float(notional or (price * quantity))
        timestamp_ms = int(timestamp_ms or time.time() * 1000)
        coin = str(coin or "").upper().replace("USDT", "")
        side = str(side or "").upper()
        if coin not in COINS or price <= 0 or quantity <= 0 or notional <= 0:
            return
        key = (source, coin, side, timestamp_ms, round(notional, 2), kind)
        with LOCK:
            if key in SEEN_SET:
                return
            if len(SEEN) == SEEN.maxlen:
                SEEN_SET.discard(SEEN[0])
            SEEN.append(key)
            SEEN_SET.add(key)
            EVENTS.appendleft({
                "source": source, "coin": coin, "side": side,
                "price": price, "quantity": quantity, "notional_usd": notional,
                "timestamp_ms": timestamp_ms, "time": _iso(timestamp_ms),
                "kind": kind,
            })
        _maybe_telegram_cascade()
    except (TypeError, ValueError, OverflowError):
        return


def _maybe_telegram_cascade():
    global LAST_TELEGRAM_AT
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    now = time.time()
    with LOCK:
        recent = [e for e in EVENTS if e["kind"] == "liquidation" and now - e["timestamp_ms"] / 1000 <= 60]
        total = sum(e["notional_usd"] for e in recent)
        if total < float(os.getenv("LIQUIDATION_CASCADE_USD", "1000000")) or len(recent) < 3 or now - LAST_TELEGRAM_AT < 300:
            return
        LAST_TELEGRAM_AT = now
    message = (
        "⚠️ LIQUIDATION CASCADE (60s)\n"
        f"Total: ${total:,.0f}\n"
        f"Events: {len(recent)}\n"
        "Long liquidations: " + f"${sum(e['notional_usd'] for e in recent if e['side'] == 'LONG'):,.0f}\n"
        "Short liquidations: " + f"${sum(e['notional_usd'] for e in recent if e['side'] == 'SHORT'):,.0f}\n"
        "Read-only alert; not a trade instruction."
    )
    try:
        body = json.dumps({"chat_id": chat_id, "text": message}).encode()
        req = Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=8):
            pass
    except Exception:
        # Keep scanner running; Telegram is an optional notification channel.
        pass


def _binance_loop():
    url = "wss://fstream.binance.com/market/ws/!forceOrder@arr"
    while True:
        try:
            _status("Binance", "connecting")

            def on_open(ws):
                _status("Binance", "connected")

            def on_message(ws, raw):
                try:
                    payload = json.loads(raw)
                    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                        payload = payload["data"]
                    order = payload.get("o", {}) if isinstance(payload, dict) else {}
                    if not order:
                        return
                    symbol = str(order.get("s") or payload.get("ps") or "")
                    coin = next((c for c in COINS if symbol.startswith(c)), None)
                    side = "LONG" if str(order.get("S", "")).upper() == "SELL" else "SHORT"
                    price = float(order.get("ap") or order.get("p") or 0)
                    qty = float(order.get("z") or order.get("l") or order.get("q") or 0)
                    _add_event("Binance", coin, side, price, qty,
                               order.get("T") or payload.get("E"), price * qty)
                    _status("Binance", "connected")
                except Exception:
                    return

            def on_error(ws, error):
                _status("Binance", "error", error)

            def on_close(ws, code, message):
                _status("Binance", "disconnected", message)

            app = websocket.WebSocketApp(url, on_open=on_open, on_message=on_message,
                                         on_error=on_error, on_close=on_close)
            app.run_forever(ping_interval=20, ping_timeout=10)
        except Exception as exc:
            _status("Binance", "error", exc)
        time.sleep(5)


def _bybit_loop():
    url = "wss://stream.bybit.com/v5/public/linear"
    while True:
        try:
            _status("Bybit", "connecting")

            def on_open(ws):
                ws.send(json.dumps({"op": "subscribe", "args": ["allLiquidation." + s for s in SYMBOLS]}))
                _status("Bybit", "connected")

            def on_message(ws, raw):
                try:
                    payload = json.loads(raw)
                    topic = str(payload.get("topic", ""))
                    if not topic.startswith("allLiquidation."):
                        return
                    for item in payload.get("data", []) if isinstance(payload.get("data"), list) else [payload.get("data", {})]:
                        if not isinstance(item, dict):
                            continue
                        symbol = str(item.get("s") or topic.rsplit(".", 1)[-1])
                        coin = next((c for c in COINS if symbol.startswith(c)), None)
                        # Bybit documents Buy as a liquidated long and Sell as a liquidated short.
                        side = "LONG" if str(item.get("S", "")).lower() == "buy" else "SHORT"
                        price = float(item.get("p") or 0)
                        qty = float(item.get("v") or 0)
                        _add_event("Bybit", coin, side, price, qty,
                                   item.get("T") or payload.get("ts"), price * qty)
                    _status("Bybit", "connected")
                except Exception:
                    return

            def on_error(ws, error):
                _status("Bybit", "error", error)

            def on_close(ws, code, message):
                _status("Bybit", "disconnected", message)

            app = websocket.WebSocketApp(url, on_open=on_open, on_message=on_message,
                                         on_error=on_error, on_close=on_close)
            app.run_forever(ping_interval=20, ping_timeout=10)
        except Exception as exc:
            _status("Bybit", "error", exc)
        time.sleep(5)


def _hyperliquid_loop():
    url = "wss://api.hyperliquid.xyz/ws"
    while True:
        try:
            _status("Hyperliquid", "connecting")

            def on_open(ws):
                for coin in COINS:
                    ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}}))
                _status("Hyperliquid", "connected")

            def on_message(ws, raw):
                try:
                    payload = json.loads(raw)
                    if payload.get("channel") != "trades":
                        return
                    for trade in payload.get("data", []) if isinstance(payload.get("data"), list) else []:
                        coin = str(trade.get("coin") or "").upper()
                        price = float(trade.get("px") or 0)
                        qty = float(trade.get("sz") or 0)
                        notional = price * qty
                        # A large public trade is only a flow proxy, never labeled a liquidation.
                        if coin in COINS and notional >= float(os.getenv("HYPERLIQUID_LARGE_TRADE_USD", "250000")):
                            side = "BUY" if str(trade.get("side", "")).upper() == "B" else "SELL"
                            _add_event("Hyperliquid", coin, side, price, qty,
                                       trade.get("time"), notional, kind="large_trade_proxy")
                    _status("Hyperliquid", "connected")
                except Exception:
                    return

            def on_error(ws, error):
                _status("Hyperliquid", "error", error)

            def on_close(ws, code, message):
                _status("Hyperliquid", "disconnected", message)

            app = websocket.WebSocketApp(url, on_open=on_open, on_message=on_message,
                                         on_error=on_error, on_close=on_close)
            app.run_forever(ping_interval=20, ping_timeout=10)
        except Exception as exc:
            _status("Hyperliquid", "error", exc)
        time.sleep(5)


def start():
    global STARTED
    with LOCK:
        if STARTED:
            return
        STARTED = True
    for target in (_binance_loop, _bybit_loop, _hyperliquid_loop):
        threading.Thread(target=target, daemon=True, name="liquidation-" + target.__name__).start()


def snapshot():
    now = time.time()
    cutoff = now - 60
    with LOCK:
        recent_all = list(EVENTS)
        sources = {key: dict(value) for key, value in SOURCE.items()}
    recent = [e for e in recent_all if e["timestamp_ms"] / 1000 >= cutoff]
    liquidations = [e for e in recent if e["kind"] == "liquidation"]
    proxies = [e for e in recent if e["kind"] == "large_trade_proxy"]
    long_usd = sum(e["notional_usd"] for e in liquidations if e["side"] == "LONG")
    short_usd = sum(e["notional_usd"] for e in liquidations if e["side"] == "SHORT")
    total = long_usd + short_usd
    threshold = float(os.getenv("LIQUIDATION_CASCADE_USD", "1000000"))
    by_coin = {}
    for coin in COINS:
        rows = [e for e in liquidations if e["coin"] == coin]
        by_coin[coin] = {
            "long_usd": sum(e["notional_usd"] for e in rows if e["side"] == "LONG"),
            "short_usd": sum(e["notional_usd"] for e in rows if e["side"] == "SHORT"),
            "count": len(rows),
        }
    return {
        "status": "LIVE" if any(v["state"] == "connected" for v in sources.values()) else "CONNECTING",
        "updated_at": _iso(),
        "window_seconds": 60,
        "cascade_threshold_usd": threshold,
        "cascade": total >= threshold and len(liquidations) >= 3,
        "liquidation_total_usd": total,
        "long_liquidation_usd": long_usd,
        "short_liquidation_usd": short_usd,
        "liquidation_count": len(liquidations),
        "hyperliquid_large_trade_proxy_usd": sum(e["notional_usd"] for e in proxies),
        "hyperliquid_proxy_count": len(proxies),
        "by_coin": by_coin,
        "sources": sources,
        "events": recent_all[:30],
        "note": "Binance/Bybit are public liquidation feeds. Hyperliquid rows are large-trade proxies, not confirmed liquidations. Read-only; never a standalone trade signal.",
        "telegram_configured": bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")),
    }
