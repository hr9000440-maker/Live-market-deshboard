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
    # Gate.io USDT perpetual mark/last price is preferred because Binance/Bybit
    # can be region-blocked for GitHub-hosted runners.
    try:
        contract = urllib.parse.quote(symbol.replace("USDT", "_USDT"))
        url = "https://api.gateio.ws/api/v4/futures/usdt/tickers?contract=" + contract
        req = urllib.request.Request(url, headers={"User-Agent": "live-market-dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=8) as response:
            payload = json.loads(response.read().decode())
        row = payload[0] if isinstance(payload, list) and payload else {}
        price = float(row.get("mark_price") or row.get("last") or 0)
        if price > 0:
            return price, "Gate.io USDT Perpetual Mark/Last"
        raise ValueError("Gate.io futures ticker unavailable")
    except Exception as exc:
        errors.append("Gate.io: " + str(exc)[:90])
    # Binance USD-M perpetual mark price fallback.
    try:
        url = "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=" + urllib.parse.quote(symbol)
        req = urllib.request.Request(url, headers={"User-Agent": "live-market-dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=6) as response:
            payload = json.loads(response.read().decode())
        price = float(payload.get("markPrice") or 0)
        if price > 0:
            return price, "Binance Futures Mark"
        raise ValueError("markPrice missing")
    except Exception as exc:
        errors.append("Binance: " + str(exc)[:90])
    # Bybit linear perpetual fallback.
    try:
        url = "https://api.bybit.com/v5/market/tickers?category=linear&symbol=" + urllib.parse.quote(symbol)
        req = urllib.request.Request(url, headers={"User-Agent": "live-market-dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=6) as response:
            payload = json.loads(response.read().decode())
        rows = payload.get("result", {}).get("list", [])
        price = float(rows[0].get("markPrice") or rows[0].get("lastPrice") or 0) if rows else 0
        if payload.get("retCode") == 0 and price > 0:
            return price, "Bybit Linear Mark/Last"
        raise ValueError("ticker unavailable")
    except Exception as exc:
        errors.append("Bybit: " + str(exc)[:90])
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
    snapshots = {}
    events = {}
    warned_symbols = set()
    now = datetime.now(timezone.utc)
    bucket_epoch = int(now.timestamp()) // 300 * 300
    bucket = datetime.fromtimestamp(bucket_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")

    for p in positions:
        if p.get("status") != "ACTIVE":
            continue
        symbol = str(p.get("symbol") or (str(p.get("coin")) + "USDT"))
        try:
            if symbol not in cache:
                try:
                    cache[symbol] = fetch_price(symbol)
                except Exception as quote_error:
                    cache[symbol] = quote_error
            if isinstance(cache[symbol], Exception):
                raise cache[symbol]
            price, source = cache[symbol]
            side = p["side"]
            entry = float(p["entry"])
            atr = float(p.get("atr") or 0)
            stage = int(p.get("stage", 0))
            levels = [float(p.get(k) or 0) for k in ("sl", "tp1", "tp2", "tp3", "tp4")]
            if entry <= 0 or atr <= 0 or not all(v > 0 for v in levels):
                p["status"] = "RISK_LEVELS_UNAVAILABLE"
                p["monitor_state"] = "FUTURES_MARKET_LEVELS_INVALID"
                p["monitor_note"] = "Legacy futures position lacks valid market-structure SL/TP/ATR; excluded from active monitoring."
                p["last_checked"] = now.isoformat()
                changed = True
                continue
            if side == "BUY / LONG" and not (levels[0] < entry < levels[1] < levels[2] < levels[3] < levels[4]):
                p["status"] = "RISK_LEVELS_UNAVAILABLE"
                p["monitor_state"] = "FUTURES_MARKET_LEVEL_ORDER_INVALID"
                p["last_checked"] = now.isoformat()
                changed = True
                continue
            if side == "SELL / SHORT" and not (levels[0] > entry > levels[1] > levels[2] > levels[3] > levels[4]):
                p["status"] = "RISK_LEVELS_UNAVAILABLE"
                p["monitor_state"] = "FUTURES_MARKET_LEVEL_ORDER_INVALID"
                p["last_checked"] = now.isoformat()
                changed = True
                continue

            pnl_pct = ((price / entry) - 1.0) * 100.0
            if side == "SELL / SHORT":
                pnl_pct = -pnl_pct

            favorable_peak = float(p.get("peak_favorable_price") or entry)
            favorable_peak = max(favorable_peak, price) if side == "BUY / LONG" else min(favorable_peak, price)
            p["peak_favorable_price"] = favorable_peak

            # Ratchet the stop only in the protective direction; it never loosens.
            if stage >= 1:
                p["trail_sl"] = next_stop(p, price, stage)
            active_stop = float(p.get("trail_sl") if stage >= 1 and p.get("trail_sl") is not None else p["sl"])

            if stop_hit(side, price, active_stop):
                label = "TRAILING SL HIT" if stage >= 1 else "MARKET SL HIT"
                events.setdefault(symbol, []).append(
                    f"🛑 {label}: {p['coin']} {side} | Entry {entry:.8g} | Mark {price:.8g} | SL {active_stop:.8g} | P/L {pnl_pct:+.2f}%"
                )
                p["status"] = "STOPPED"
                p["closed_at"] = now.isoformat()
                p["exit_reason"] = label
                changed = True
                continue

            # Process every market-structure milestone crossed by this sampled quote.
            reached = []
            targets = [p.get("tp1"), p.get("tp2"), p.get("tp3"), p.get("tp4")]
            while stage < 4 and target_hit(side, price, float(targets[stage])):
                stage += 1
                p["stage"] = stage
                p["trail_sl"] = next_stop(p, price, stage)
                reached.append(stage)
            if reached:
                last = reached[-1]
                events.setdefault(symbol, []).append(
                    f"🎯 {p['coin']} {side}: TP{last} hit | Entry {entry:.8g} | Mark {price:.8g} | P/L {pnl_pct:+.2f}% | Trail SL {float(p['trail_sl']):.8g}"
                )
                changed = True

            if p.get("last_snapshot_bucket") != bucket:
                p["last_snapshot_bucket"] = bucket
                snapshots.setdefault(symbol, []).append({
                    "coin": p["coin"], "side": side, "entry": entry, "price": price,
                    "source": source, "pnl_pct": pnl_pct, "peak": favorable_peak,
                    "stop": active_stop, "tp1": levels[1], "tp2": levels[2],
                    "tp3": levels[3], "tp4": levels[4], "stage": stage,
                })
            p["last_snapshot_price"] = price
            p["last_price"] = price
            p["last_checked"] = now.isoformat()
            changed = True
        except Exception as exc:
            if symbol not in warned_symbols:
                print(f"WARN {symbol}: {exc}")
                warned_symbols.add(symbol)

    # One five-minute summary per coin, not one Telegram message per historical paper entry.
    for symbol in sorted(set(snapshots) | set(events)):
        items = snapshots.get(symbol, [])
        event_lines = events.get(symbol, [])
        coin = items[0]["coin"] if items else symbol.replace("USDT", "")
        active = [p for p in positions if p.get("status") == "ACTIVE" and str(p.get("symbol") or (str(p.get("coin")) + "USDT")) == symbol]
        price_info = cache.get(symbol)
        if items:
            price, source = price_info
            pnls = []
            stage_counts = {}
            for p in active:
                entry = float(p.get("entry") or 0)
                if entry <= 0:
                    continue
                pnl = ((price / entry) - 1.0) * 100.0
                if p.get("side") == "SELL / SHORT":
                    pnl = -pnl
                pnls.append(pnl)
                st = int(p.get("stage") or 0)
                stage_counts[st] = stage_counts.get(st, 0) + 1
            avg_pnl = sum(pnls) / len(pnls) if pnls else 0.0
            best = max(pnls) if pnls else 0.0
            worst = min(pnls) if pnls else 0.0
            lines = [
                f"🕔 FUTURES 5-MIN LIVE SUMMARY — {coin}",
                f"Current mark: {price:.8g} ({source})",
                f"Active paper positions: {len(active)} | Avg P/L: {avg_pnl:+.2f}% | Best/Worst: {best:+.2f}% / {worst:+.2f}%",
                "Stages: " + ", ".join(f"TP{k}: {v}" for k, v in sorted(stage_counts.items())),
            ]
            examples = sorted(active, key=lambda p: str(p.get("created_at") or ""), reverse=True)[:3]
            for p in examples:
                stop = float(p.get("trail_sl") if p.get("trail_sl") is not None else p.get("sl") or 0)
                lines.append(
                    f"{p.get('side')} Entry {float(p.get('entry') or 0):.8g} | SL/Trail {stop:.8g} | "
                    f"TP1 {float(p.get('tp1') or 0):.8g} / TP2 {float(p.get('tp2') or 0):.8g} / "
                    f"TP3 {float(p.get('tp3') or 0):.8g} / TP4 {float(p.get('tp4') or 0):.8g} | Stage {int(p.get('stage') or 0)}"
                )
        else:
            lines = [f"📣 FUTURES POSITION EVENTS — {coin}"]
        if event_lines:
            lines.append("Milestones / exits:")
            lines.extend(event_lines[:12])
            if len(event_lines) > 12:
                lines.append(f"... plus {len(event_lines)-12} more events in this five-minute slot.")
        send_telegram("\n".join(lines))

    if changed:
        os.makedirs("state", exist_ok=True)
        with open(PATH, "w", encoding="utf-8") as fh:
            json.dump(positions, fh, ensure_ascii=False, indent=2)
            fh.write("\n")

if __name__ == "__main__":
    main()
