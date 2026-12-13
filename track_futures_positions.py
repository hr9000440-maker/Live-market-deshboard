#!/usr/bin/env python3
"""Five-minute quote monitor for movement-first USDT perpetual futures signals.
Uses the scanner's market-structure SL/TP levels and ratcheting volatility-aware trailing stops.
Telegram snapshots only; no exchange orders are placed or closed.
"""
import json, os, urllib.request, urllib.parse
from datetime import datetime, timezone

PATH = "state/futures_positions.json"
TOKEN_NAMES = ("TELEGRAM_BOT_TOKEN", "TELEGRAMBOTTOKAN", "TELEGRAM_BOT_TOKAN", "TELEGRAM_BOT_FATHER")

def fetch_price(symbol):
    errors = []
    # Binance USD-M perpetual mark price.
    try:
        url = "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=" + urllib.parse.quote(symbol)
        req = urllib.request.Request(url, headers={"User-Agent": "live-market-dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=15) as response:
            payload = json.loads(response.read().decode())
        price = float(payload.get("markPrice") or 0)
        if price > 0:
            return price, "Binance Futures Mark"
        raise ValueError("markPrice missing")
    except Exception as exc:
        errors.append("Binance: " + str(exc)[:100])
    # Bybit linear perpetual fallback.
    try:
        url = "https://api.bybit.com/v5/market/tickers?category=linear&symbol=" + urllib.parse.quote(symbol)
        req = urllib.request.Request(url, headers={"User-Agent": "live-market-dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=15) as response:
            payload = json.loads(response.read().decode())
        rows = payload.get("result", {}).get("list", [])
        price = float(rows[0].get("markPrice") or rows[0].get("lastPrice") or 0) if rows else 0
        if payload.get("retCode") == 0 and price > 0:
            return price, "Bybit Linear Mark/Last"
        raise ValueError("ticker unavailable")
    except Exception as exc:
        errors.append("Bybit: " + str(exc)[:100])
    # Gate.io USDT perpetual fallback; used when Binance/Bybit are region-blocked.
    try:
        contract = urllib.parse.quote(symbol.replace("USDT", "_USDT"))
        url = "https://api.gateio.ws/api/v4/futures/usdt/tickers?contract=" + contract
        req = urllib.request.Request(url, headers={"User-Agent": "live-market-dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=15) as response:
            payload = json.loads(response.read().decode())
        row = payload[0] if isinstance(payload, list) and payload else {}
        price = float(row.get("mark_price") or row.get("last") or 0)
        if price > 0:
            return price, "Gate.io USDT Perpetual Mark/Last"
        raise ValueError("Gate.io futures ticker unavailable")
    except Exception as exc:
        errors.append("Gate.io: " + str(exc)[:100])
    raise RuntimeError("No live futures price: " + " | ".join(errors))

def send_telegram(message):
    tokens = list(dict.fromkeys(os.getenv(name, "").strip() for name in TOKEN_NAMES if os.getenv(name, "").strip()))
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not tokens or not chat:
        raise RuntimeError("Telegram token/chat ID secrets missing")
    body = urllib.parse.urlencode({"chat_id": chat, "text": message, "disable_web_page_preview": "true"}).encode()
    errors = []
    for token in tokens:
        request = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage", data=body)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.loads(response.read().decode())
            if result.get("ok"):
                return
            errors.append(str(result.get("description", "Telegram error")))
        except Exception as exc:
            errors.append(str(exc)[:120])
    raise RuntimeError("Telegram delivery failed: " + " | ".join(errors))

def favorable(side, price, entry):
    return price >= entry if side == "BUY / LONG" else price <= entry

def stop_hit(side, price, stop):
    return price <= stop if side == "BUY / LONG" else price >= stop

def target_hit(side, price, target):
    return price >= target if side == "BUY / LONG" else price <= target

def next_stop(position, price, stage):
    side = position["side"]
    entry = float(position["entry"])
    atr = float(position["atr"])
    previous = position.get("trail_sl")
    if stage == 1:
        candidate = entry
    elif stage == 2:
        candidate = float(position["tp1"])
    elif stage == 3:
        candidate = float(position["tp2"])
    else:
        candidate = price - 1.2 * atr if side == "BUY / LONG" else price + 1.2 * atr
    if previous is not None:
        candidate = max(candidate, float(previous)) if side == "BUY / LONG" else min(candidate, float(previous))
    return candidate

def main():
    try:
        with open(PATH, encoding="utf-8") as fh:
            positions = json.load(fh)
        if not isinstance(positions, list):
            raise ValueError("futures ledger must be a JSON list")
    except FileNotFoundError:
        positions = []
    changed = False
    cache = {}
    now = datetime.now(timezone.utc)
    bucket_epoch = int(now.timestamp()) // 300 * 300
    bucket = datetime.fromtimestamp(bucket_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")

    for p in positions:
        if p.get("status") != "ACTIVE":
            continue
        symbol = str(p.get("symbol") or (str(p.get("coin")) + "USDT"))
        try:
            if symbol not in cache:
                cache[symbol] = fetch_price(symbol)
            price, source = cache[symbol]
            side = p["side"]
            entry = float(p["entry"])
            atr = float(p["atr"])
            stage = int(p.get("stage", 0))
            pnl_pct = ((price / entry) - 1.0) * 100.0
            if side == "SELL / SHORT":
                pnl_pct = -pnl_pct

            favorable_peak = float(p.get("peak_favorable_price") or entry)
            if side == "BUY / LONG":
                favorable_peak = max(favorable_peak, price)
            else:
                favorable_peak = min(favorable_peak, price)
            p["peak_favorable_price"] = favorable_peak

            # Ratchet the stop only in the protective direction; it never loosens.
            if stage >= 1:
                p["trail_sl"] = next_stop(p, price, stage)
            active_stop = float(p.get("trail_sl") if stage >= 1 and p.get("trail_sl") is not None else p["sl"])

            if stop_hit(side, price, active_stop):
                label = "TRAILING SL HIT" if stage >= 1 else "MARKET SL HIT"
                message = (
                    f"🛑 FUTURES RESULT — {label}\n{p['coin']} {side}\n"
                    f"Entry: {entry:.8g}\nCurrent Mark: {price:.8g}\nSL: {active_stop:.8g}\n"
                    f"Move from entry: {pnl_pct:+.2f}%\nPeak favourable price: {favorable_peak:.8g}\n"
                    "Signal tracking closed. No exchange order was placed."
                )
                send_telegram(message)
                p["status"] = "STOPPED"
                p["closed_at"] = now.isoformat()
                p["exit_reason"] = label
                changed = True
                continue

            # Process all milestones crossed by this sampled quote, in order.
            reached = []
            targets = [p.get("tp1"), p.get("tp2"), p.get("tp3"), p.get("tp4")]
            while stage < 4 and target_hit(side, price, float(targets[stage])):
                stage += 1
                p["stage"] = stage
                if stage <= 3:
                    p["trail_sl"] = next_stop(p, price, stage)
                else:
                    p["trail_sl"] = next_stop(p, price, stage)
                reached.append(stage)
            if reached:
                p["stage"] = stage
                last = reached[-1]
                send_telegram(
                    f"🎯 FUTURES TARGET HIT — TP{last}\n{p['coin']} {side}\n"
                    f"Entry: {entry:.8g}\nCurrent Mark: {price:.8g}\n"
                    f"TP1: {float(p['tp1']):.8g} | TP2: {float(p['tp2']):.8g}\n"
                    f"TP3: {float(p['tp3']):.8g} | TP4: {float(p['tp4']):.8g}\n"
                    f"Move from entry: {pnl_pct:+.2f}%\n"
                    f"Protective trailing SL: {float(p['trail_sl']):.8g}\n"
                    "Signal remains under monitoring; no order was placed."
                )
                changed = True

            if p.get("last_snapshot_bucket") != bucket:
                previous = p.get("last_snapshot_price")
                delta = price - float(previous) if previous is not None else 0.0
                delta_pct = (delta / float(previous) * 100.0) if previous else 0.0
                direction_word = "ऊपर" if delta > 0 else "नीचे" if delta < 0 else "स्थिर"
                current_stop = float(p.get("trail_sl") if p.get("trail_sl") is not None else p["sl"])
                send_telegram(
                    f"🕔 FUTURES 5-MIN LIVE UPDATE — {p['coin']} {side}\n"
                    f"Entry: {entry:.8g}\nCurrent Mark: {price:.8g} ({source})\n"
                    f"पिछले snapshot से: {delta:+.8g} ({delta_pct:+.2f}%, {direction_word})\n"
                    f"Entry से P/L: {pnl_pct:+.2f}%\n"
                    f"Favourable peak: {favorable_peak:.8g}\n"
                    f"Active SL / Trail: {current_stop:.8g}\n"
                    f"TP1 {float(p['tp1']):.8g} | TP2 {float(p['tp2']):.8g} | "
                    f"TP3 {float(p['tp3']):.8g} | TP4 {float(p['tp4']):.8g}\n"
                    f"Target stage: TP{stage} | 5m slot UTC: {bucket}\n"
                    "Live mark/last-price snapshot, not exchange OHLC. Signal tracking only; no orders."
                )
                p["last_snapshot_bucket"] = bucket
                p["last_snapshot_price"] = price
                changed = True
            else:
                # Keep the latest quote for the next bucket without duplicate alerts.
                p["last_snapshot_price"] = price
                changed = True
            p["last_price"] = price
            p["last_checked"] = now.isoformat()
        except Exception as exc:
            print(f"WARN {symbol}: {exc}")

    if changed:
        os.makedirs("state", exist_ok=True)
        with open(PATH, "w", encoding="utf-8") as fh:
            json.dump(positions, fh, ensure_ascii=False, indent=2)
            fh.write("\n")

if __name__ == "__main__":
    main()
