#!/usr/bin/env python3
"""Freqtrade-inspired trend/breakout strategy — PAPER ONLY.

Uses completed 1h candles for direction and completed 5m candles for entry.
It never sends Telegram messages, calls an exchange trading endpoint, or places orders.
This experiment is separate from the existing live alert scanners.
"""
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# Import only indicator helpers that actually exist in options_strong_signals.py.
# Futures candle retrieval is implemented locally below so this paper experiment
# does not depend on missing/undefined candle_1h/candles_5m imports.
from options_strong_signals import ema, rsi, macd, trend_strength


def _get_json(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "LiveMarketPaperTest/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _futures_candles(coin, timeframe, limit=120):
    """Fetch completed USDT perpetual candles; normalize rows to [ts,o,h,l,c,v]."""
    settings = {
        "1h": {"ms": 3600000, "bybit": "60", "binance": "1h", "okx": "1H"},
        "5m": {"ms": 300000, "bybit": "5", "binance": "5m", "okx": "5m"},
    }
    if timeframe not in settings:
        raise RuntimeError("Unsupported paper timeframe: " + str(timeframe))
    cfg = settings[timeframe]
    now_ms = int(time.time() * 1000)
    errors = []

    # Bybit linear perpetual is primary.
    try:
        payload = _get_json(
            "https://api.bybit.com/v5/market/kline?" + urllib.parse.urlencode({
                "category": "linear", "symbol": coin + "USDT",
                "interval": cfg["bybit"], "limit": limit
            })
        )
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            raise RuntimeError("Bybit response: " + str((payload or {}).get("retMsg", "invalid")))
        raw = list(reversed((payload.get("result") or {}).get("list") or []))
        rows = []
        for item in raw:
            if len(item) < 6:
                continue
            ts = int(item[0])
            if ts + cfg["ms"] > now_ms:
                continue
            op, hi, lo, cl, vol = map(float, item[1:6])
            if min(op, hi, lo, cl) <= 0 or vol < 0 or hi < max(op, cl, lo) or lo > min(op, cl, hi):
                continue
            rows.append([ts, op, hi, lo, cl, vol])
        if len(rows) < 55:
            raise RuntimeError("too few completed Bybit candles")
        if now_ms - (rows[-1][0] + cfg["ms"]) > cfg["ms"] * 2:
            raise RuntimeError("Bybit latest candle stale")
        return rows[-limit:], "Bybit linear USDT perpetual"
    except Exception as exc:
        errors.append("Bybit: " + str(exc)[:120])

    # Binance USD-M is the first fallback.
    for host in ("https://fapi.binance.com", "https://fapi1.binance.com", "https://fapi2.binance.com"):
        try:
            raw = _get_json(host + "/fapi/v1/klines?" + urllib.parse.urlencode({
                "symbol": coin + "USDT", "interval": cfg["binance"], "limit": limit
            }))
            if not isinstance(raw, list):
                raise RuntimeError("invalid Binance candle list")
            rows = []
            for item in raw:
                if len(item) < 8:
                    continue
                ts = int(item[0])
                if int(item[6]) > now_ms:
                    continue
                op, hi, lo, cl, vol = map(float, item[1:6])
                if min(op, hi, lo, cl) <= 0 or vol < 0 or hi < max(op, cl, lo) or lo > min(op, cl, hi):
                    continue
                rows.append([ts, op, hi, lo, cl, vol])
            rows.sort(key=lambda row: row[0])
            if len(rows) < 55:
                raise RuntimeError("too few completed Binance candles")
            if now_ms - (rows[-1][0] + cfg["ms"]) > cfg["ms"] * 2:
                raise RuntimeError("Binance latest candle stale")
            return rows[-limit:], "Binance USD-M perpetual"
        except Exception as exc:
            errors.append(host.split("//")[-1] + ": " + str(exc)[:100])

    # OKX swap is an independent final fallback.
    try:
        payload = _get_json(
            "https://www.okx.com/api/v5/market/candles?" + urllib.parse.urlencode({
                "instId": coin + "-USDT-SWAP", "bar": cfg["okx"], "limit": limit
            })
        )
        if not isinstance(payload, dict) or payload.get("code") != "0":
            raise RuntimeError("OKX response: " + str((payload or {}).get("msg", "invalid")))
        rows = []
        for item in reversed(payload.get("data") or []):
            if len(item) < 6:
                continue
            ts = int(item[0])
            confirmed = len(item) > 8 and str(item[8]) == "1"
            if not confirmed and ts + cfg["ms"] > now_ms:
                continue
            op, hi, lo, cl, vol = map(float, item[1:6])
            if min(op, hi, lo, cl) <= 0 or vol < 0 or hi < max(op, cl, lo) or lo > min(op, cl, hi):
                continue
            rows.append([ts, op, hi, lo, cl, vol])
        if len(rows) < 55:
            raise RuntimeError("too few completed OKX candles")
        if now_ms - (rows[-1][0] + cfg["ms"]) > cfg["ms"] * 2:
            raise RuntimeError("OKX latest candle stale")
        return rows[-limit:], "OKX USDT swap perpetual"
    except Exception as exc:
        errors.append("OKX: " + str(exc)[:120])

    raise RuntimeError(timeframe + " futures feeds failed: " + " | ".join(errors)[-500:])


def candles_1h(coin):
    return _futures_candles(coin, "1h")


def candles_5m(coin):
    return _futures_candles(coin, "5m")

COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE")
STATE_PATH = "state/freqtrade_paper_strategy.json"
REPORT_PATH = "reports/freqtrade-paper-latest.json"
STALE_1H_MS = 75 * 60 * 1000
FEE_PER_SIDE_PCT = 0.10
SLIPPAGE_PER_SIDE_PCT = 0.05
MAX_HISTORY = 500


def load_state():
    if not os.path.exists(STATE_PATH):
        return {"version": 1, "active": {}, "history": [], "last_candle": {}}
    with open(STATE_PATH, encoding="utf-8") as f:
        state = json.load(f)
    if not isinstance(state, dict) or not isinstance(state.get("active"), dict) or not isinstance(state.get("history"), list):
        raise RuntimeError("Paper state schema invalid; refusing to reset it")
    state.setdefault("last_candle", {})
    return state


def net_leg_pct(entry, exit_price, side, weight):
    slip = SLIPPAGE_PER_SIDE_PCT / 100.0
    effective_entry = entry * (1 + slip * side)
    effective_exit = exit_price * (1 - slip * side)
    gross = ((effective_exit / effective_entry) - 1) * side * 100.0
    fees = 2 * FEE_PER_SIDE_PCT * 1.0
    return weight * (gross - fees)


def close_position(state, coin, pos, status, price, candle_time):
    remaining = float(pos.get("remaining_weight", 1.0))
    if remaining > 0:
        pos["net_pnl_pct"] = round(float(pos.get("net_pnl_pct", 0.0)) +
                                   net_leg_pct(float(pos["entry"]), price, int(pos["side"]), remaining), 4)
    pos["remaining_weight"] = 0.0
    pos["status"] = status
    pos["exit_price"] = round(price, 8)
    pos["exit_time"] = int(candle_time)
    pos["closed_at_utc"] = datetime.now(timezone.utc).isoformat()
    state["history"].append(pos)
    state["history"] = state["history"][-MAX_HISTORY:]
    state["active"].pop(coin, None)
    print(f"{coin}: PAPER {status} | net={pos['net_pnl_pct']:+.3f}% | entry={pos['entry']:.6f} exit={price:.6f}")


def process_open_position(state, coin, pos, candle, atr):
    ts = int(float(candle[0]))
    if ts <= int(pos.get("last_processed_candle", pos["entry_time"])):
        return False
    op, high, low, close = (float(candle[i]) for i in (1, 2, 3, 4))
    side = int(pos["side"])
    stop = float(pos["stop"])
    tp1, tp2 = float(pos["tp1"]), float(pos["tp2"])

    # Conservative intrabar assumption: if stop and target are both touched,
    # count the stop first because OHLC candles do not reveal the true path.
    stop_hit = low <= stop if side == 1 else high >= stop
    if stop_hit:
        close_position(state, coin, pos, "SL_HIT" if pos["stage"] == 0 else "BREAKEVEN_OR_TRAIL_HIT", stop, ts)
        return True

    target1_hit = high >= tp1 if side == 1 else low <= tp1
    target2_hit = high >= tp2 if side == 1 else low <= tp2
    was_stage = int(pos["stage"])
    if was_stage == 0 and target1_hit:
        pos["net_pnl_pct"] = round(float(pos.get("net_pnl_pct", 0.0)) +
                                   net_leg_pct(float(pos["entry"]), tp1, side, 0.5), 4)
        pos["remaining_weight"] = 0.5
        pos["stage"] = 1
        # After TP1, move stop to breakeven; it may only tighten from here.
        pos["stop"] = float(pos["entry"])
        print(f"{coin}: PAPER TP1 | half booked | stop moved to breakeven")
    if target2_hit and was_stage >= 1:
        close_position(state, coin, pos, "TP2_HIT", tp2, ts)
        return True

    # ATR trailing activates only after TP1. It can tighten but never widen.
    if pos["stage"] >= 1 and atr > 0:
        candidate = high - 1.5 * atr if side == 1 else low + 1.5 * atr
        pos["stop"] = max(float(pos["stop"]), candidate) if side == 1 else min(float(pos["stop"]), candidate)
    pos["best_price"] = max(float(pos.get("best_price", high)), high) if side == 1 else min(float(pos.get("best_price", low)), low)
    pos["last_processed_candle"] = ts
    return False


def build_candidate(coin, hour_rows, five_rows, source_1h, source_5m):
    now_ms = int(time.time() * 1000)
    hour = [x for x in hour_rows if int(float(x[0])) + 3600000 <= now_ms]
    five = [x for x in five_rows if int(float(x[0])) + 300000 <= now_ms]
    if len(hour) < 52 or len(five) < 30:
        raise RuntimeError("insufficient completed candles")
    if now_ms - (int(float(hour[-1][0])) + 3600000) > STALE_1H_MS:
        raise RuntimeError("1h candle stale")
    hclose = [float(x[4]) for x in hour]
    h21, h50 = ema(hclose[-50:], 21), ema(hclose[-60:], 50)
    prev_h21 = ema(hclose[:-1][-50:], 21)
    long_bias = hclose[-1] > h21 > h50 and h21 > prev_h21
    short_bias = hclose[-1] < h21 < h50 and h21 < prev_h21
    if not (long_bias or short_bias):
        return None, "1h EMA21/50 direction not aligned"

    close_rows = five
    if len(close_rows) < 25:
        return None, "5m completed candles insufficient"
    closes = [float(x[4]) for x in close_rows]
    highs = [float(x[2]) for x in close_rows]
    lows = [float(x[3]) for x in close_rows]
    volumes = [float(x[5]) for x in close_rows]
    last = close_rows[-1]
    op, high, low, close, volume = (float(last[i]) for i in (1, 2, 3, 4, 5))
    previous_high = max(highs[-21:-1])
    previous_low = min(lows[-21:-1])
    avg_volume = sum(volumes[-21:-1]) / 20.0
    volume_ratio = volume / avg_volume if avg_volume > 0 else 0.0
    adx, atr = trend_strength(highs, lows, closes)
    rv = rsi(closes, 14)
    macd_line, macd_signal, macd_hist = macd(closes)
    candle_range = max(high - low, 1e-12)
    body = abs(close - op) / candle_range
    close_location = (close - low) / candle_range

    side = 0
    if long_bias and close > previous_high and close > op and rv >= 52 and rv <= 70 and macd_hist > 0 and close_location >= 0.70:
        side = 1
    elif short_bias and close < previous_low and close < op and rv >= 30 and rv <= 48 and macd_hist < 0 and close_location <= 0.30:
        side = -1
    if not side:
        return None, "5m Donchian breakout not confirmed"
    if adx < 20 or volume_ratio < 1.20 or body < 0.50 or atr <= 0:
        return None, f"quality gate: ADX={adx:.1f}, volume={volume_ratio:.2f}x, body={body:.2f}"
    entry = close
    risk = 1.5 * atr
    stop = entry - side * risk
    candidate = {
        "coin": coin, "side": side, "direction": "LONG" if side == 1 else "SHORT",
        "entry": round(entry, 8), "stop": round(stop, 8),
        "tp1": round(entry + side * 2.0 * risk, 8),
        "tp2": round(entry + side * 3.0 * risk, 8),
        "atr": round(atr, 8), "rsi": round(rv, 2), "adx": round(adx, 2),
        "volume_ratio": round(volume_ratio, 3), "candle_body_ratio": round(body, 3),
        "macd_hist": round(macd_hist, 8), "entry_time": int(float(last[0])),
        "last_processed_candle": int(float(last[0])),
        "stage": 0, "remaining_weight": 1.0, "net_pnl_pct": 0.0,
        "best_price": close, "status": "ACTIVE",
        "strategy": "Freqtrade-inspired 1h EMA21/50 + 5m Donchian20/ADX/Volume/ATR",
        "market_data": f"{source_1h} + {source_5m}",
    }
    return candidate, "candidate"


def main():
    state = load_state()
    errors = {}
    for coin in COINS:
        try:
            hour_rows, source_1h = candles_1h(coin)
            five_rows, source_5m = candles_5m(coin)
            five_closed = [x for x in five_rows if int(float(x[0])) + 300000 <= int(time.time() * 1000)]
            if not five_closed:
                raise RuntimeError("no completed 5m candle")
            last = five_closed[-1]
            candle_time = int(float(last[0]))
            closes = [float(x[4]) for x in five_closed]
            highs = [float(x[2]) for x in five_closed]
            lows = [float(x[3]) for x in five_closed]
            _, current_atr = trend_strength(highs, lows, closes)

            active = state["active"].get(coin)
            if active:
                closed = process_open_position(state, coin, active, last, current_atr)
                if not closed:
                    state["active"][coin] = active
                else:
                    state["last_candle"][coin] = candle_time
                    continue

            if coin in state["active"]:
                continue
            if int(state["last_candle"].get(coin, 0)) >= candle_time:
                continue
            candidate, reason = build_candidate(coin, hour_rows, five_rows, source_1h, source_5m)
            state["last_candle"][coin] = candle_time
            if candidate:
                state["active"][coin] = candidate
                print(f"{coin}: PAPER {candidate['direction']} | entry={candidate['entry']} SL={candidate['stop']} TP1={candidate['tp1']} TP2={candidate['tp2']}")
            else:
                print(f"{coin}: no paper entry | {reason}")
        except Exception as exc:
            errors[coin] = str(exc)[:240]
            print(f"{coin}: paper strategy data/error: {errors[coin]}")

    history = state["history"]
    wins = sum(1 for p in history if float(p.get("net_pnl_pct", 0)) > 0)
    losses = sum(1 for p in history if float(p.get("net_pnl_pct", 0)) <= 0)
    net = round(sum(float(p.get("net_pnl_pct", 0)) for p in history), 4)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "strategy": "Freqtrade-inspired trend-following breakout (paper only)",
        "timeframes": {"direction": "1h completed", "entry": "5m completed"},
        "coins": list(COINS),
        "active_paper_positions": len(state["active"]),
        "closed_paper_positions": len(history),
        "profitable": wins, "unprofitable": losses,
        "win_rate_pct": round(wins * 100.0 / len(history), 2) if history else None,
        "cumulative_net_pnl_pct": net,
        "fee_assumption_pct_per_side": FEE_PER_SIDE_PCT,
        "slippage_assumption_pct_per_side": SLIPPAGE_PER_SIDE_PCT,
        "open_positions": state["active"],
        "recent_results": history[-30:],
        "data_errors": errors,
        "limitations": [
            "Underlying spot paper test only; this is not CoinSwitch option premium P&L.",
            "Fee and slippage are estimates, not the user's exact exchange charges.",
            "No order is placed and no existing Telegram/live signal rule is modified.",
            "A small sample is not proof of an edge; compare after at least 100 closed paper trades and 30 days."
        ]
    }
    os.makedirs("state", exist_ok=True)
    os.makedirs("reports", exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Freqtrade-inspired PAPER run complete | active={len(state['active'])} closed={len(history)} wins={wins} losses={losses} net={net}% errors={len(errors)}")


if __name__ == "__main__":
    main()
