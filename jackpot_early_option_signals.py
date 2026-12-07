#!/usr/bin/env python3
"""Independent four-coin Zero Hero scanner. Alert-only; never places orders.

Uses completed 5m movement-first breakout as a direction override (even when 15m is neutral/opposite); otherwise uses completed 15m direction. Entry/SL use completed 5m candles and targets use 15m ATR. Requires executable live bid/ask, observable OI/volume and <=10% spread.
"""
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone

from options_strong_signals import OPTION_API, candles, expiry_ms, ema, get_json, rsi, telegram, hourly_market_bias, five_minute_reversal_signal


def macd(values, fast=12, slow=26, signal=9):
    line = []
    for i in range(len(values)):
        sample = values[:i + 1]
        line.append(ema(sample, fast) - ema(sample, slow))
    signal_line = ema(line[-signal * 3:], signal)
    return line[-1], signal_line, line[-1] - signal_line


def adx_value(highs, lows, closes, period=14):
    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, len(closes)):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm.append(max(up, 0.0) if up > down else 0.0)
        minus_dm.append(max(down, 0.0) if down > up else 0.0)
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    if len(trs) < period:
        return 0.0
    dx = []
    for end in range(period, len(trs) + 1):
        tr_sum = sum(trs[end-period:end])
        if tr_sum <= 0:
            dx.append(0.0)
            continue
        pdi = 100.0 * sum(plus_dm[end-period:end]) / tr_sum
        mdi = 100.0 * sum(minus_dm[end-period:end]) / tr_sum
        dx.append(100.0 * abs(pdi-mdi) / (pdi+mdi) if pdi+mdi else 0.0)
    return sum(dx[-period:]) / min(period, len(dx))


def supertrend_direction(highs, lows, closes, period=10, multiplier=3.0):
    if len(closes) < period + 2:
        return "UNKNOWN"
    trs = [max(highs[i]-lows[i], abs(highs[i]-closes[i-1]),
               abs(lows[i]-closes[i-1])) for i in range(1, len(closes))]
    atrs = [None] * len(closes)
    for i in range(period, len(closes)):
        atrs[i] = sum(trs[i-period:i]) / period
    final_upper = final_lower = None
    trend = 1
    for i in range(period, len(closes)):
        mid = (highs[i] + lows[i]) / 2.0
        basic_upper = mid + multiplier * atrs[i]
        basic_lower = mid - multiplier * atrs[i]
        if final_upper is None:
            final_upper, final_lower = basic_upper, basic_lower
        else:
            prev_close = closes[i-1]
            final_upper = basic_upper if basic_upper < final_upper or prev_close > final_upper else final_upper
            final_lower = basic_lower if basic_lower > final_lower or prev_close < final_lower else final_lower
        if trend == 1 and closes[i] < final_lower:
            trend = -1
        elif trend == -1 and closes[i] > final_upper:
            trend = 1
    return "BULLISH" if trend == 1 else "BEARISH"


COINS = ("BTC", "ETH", "BNB", "ZEC", "MNT")
STATE_PATH = "state/jackpot_early_signals.json"
BINANCE = "https://api.binance.com/api/v3/klines"
GATE = "https://api.gateio.ws/api/v4/spot/candlesticks"
USD_INR = 95.0
MIN_PREMIUM_INR = 1.0  # prioritize executable low-premium Zero Hero contracts
MAX_PREMIUM_INR = 10.0  # requested ₹1–₹10 entry band
MAX_SPREAD = 0.10


def fifteen_minute_signal(coin):
    """Zero Hero signal from the latest completed 15m candle only."""
    rows, source = candles(coin, "15m")
    now_ms = int(time.time() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 900000 <= now_ms]
    if len(closed) < 35:
        raise RuntimeError("15m signal indicators के लिए 35 completed candles कम हैं")
    last = closed[-1]
    if now_ms - (int(float(last[0])) + 900000) > 30 * 60 * 1000:
        raise RuntimeError("15m signal candle stale; safely paused")
    closes = [float(x[4]) for x in closed]
    highs = [float(x[2]) for x in closed]
    lows = [float(x[3]) for x in closed]
    volumes = [float(x[5]) for x in closed]
    op, high, low, close, volume = (float(last[i]) for i in (1, 2, 3, 4, 5))
    rng = high - low
    if rng <= 0:
        return None
    body = abs(close - op) / rng
    location = (close - low) / rng
    # Match the main options strategy exactly: completed 15m candle direction first;
    # breakout is STRONG, any directional candle is EARLY. Indicators are diagnostics only.
    prior_high, prior_low = max(highs[-4:-1]), min(lows[-4:-1])
    bullish_structure, bearish_structure = close > op, close < op
    bull = bullish_structure and close > prior_high
    bear = bearish_structure and close < prior_low
    ml, ms, mh = macd(closes)
    adx = adx_value(highs, lows, closes)
    st = supertrend_direction(highs, lows, closes)
    avg_vol = sum(volumes[-21:-1]) / 20.0
    vr = volume / avg_vol if avg_vol > 0 else 0.0
    direction = ("STRONG BUY CALL" if bull else
                 "STRONG BUY PUT" if bear else
                 "EARLY BUY CALL" if bullish_structure else
                 "EARLY BUY PUT" if bearish_structure else None)
    if not direction:
        print(f"{coin}: neutral completed 15m candle; no directional Zero Hero setup")
        return None
    trs = [max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1])) for i in range(max(1,len(closes)-14),len(closes))]
    atr = sum(trs) / max(1,len(trs))
    try:
        h1 = hourly_market_bias(coin).get("direction", "UNAVAILABLE")
    except Exception as exc:
        h1 = "UNAVAILABLE"
        print(f"{coin}: 1H trend context unavailable; 15m Zero Hero scan continues: {str(exc)[:120]}")
    return {"direction":direction,
        "price":close,"rsi":rsi(closes,14),"ema9":ema(closes[-50:],9),
        "ema21":ema(closes[-50:],21),"candle_time":int(float(last[0])),
        "source":source+" completed 15m","volume_ratio":vr,"body_ratio":body,
        "atr":atr,"macd":ml,"macd_signal":ms,"macd_hist":mh,"adx":adx,
        "supertrend":st,"move_pct":abs(close-closes[-2])/closes[-2]*100,
        "swing_low":min(lows[-6:]),"swing_high":max(highs[-6:]),"entry_tf":"15m","market_bias_1h":h1}



def five_minute_entry_and_sl(coin, direction):
    """15m chooses direction; completed 5m breakout confirms entry and sizes SL."""
    rows, source = candles(coin, "5m")
    now_ms = int(time.time() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 300000 <= now_ms]
    if len(closed) < 20:
        raise RuntimeError("5m entry/SL candles unavailable")
    last = closed[-1]
    if now_ms - (int(float(last[0])) + 300000) > 10 * 60 * 1000:
        raise RuntimeError("5m entry candle stale")
    op, high, low, close = (float(last[i]) for i in (1, 2, 3, 4))
    prior = closed[-4:-1]
    prior_high = max(float(x[2]) for x in prior)
    prior_low = min(float(x[3]) for x in prior)
    candle_range = high - low
    if candle_range <= 0:
        return None
    body_ratio = abs(close - op) / candle_range
    if "CALL" in direction:
        confirmed = close > op and close > prior_high and body_ratio >= 0.35
    else:
        confirmed = close < op and close < prior_low and body_ratio >= 0.35
    if not confirmed:
        print(f"{coin}: 15m direction valid; waiting for completed 5m entry candle")
        return None
    trs = []
    for i in range(1, len(closed)):
        prev_close = float(closed[i-1][4])
        hi, lo = float(closed[i][2]), float(closed[i][3])
        trs.append(max(hi-lo, abs(hi-prev_close), abs(lo-prev_close)))
    atr5 = sum(trs[-14:]) / min(14, len(trs))
    return {"time": int(float(last[0])), "close": close, "atr": atr5,
            "swing_low": min(float(x[3]) for x in closed[-6:]),
            "swing_high": max(float(x[2]) for x in closed[-6:]),
            "body_ratio": body_ratio, "source": source + " completed 5m"}

def confirm_15m(coin, direction):
    """Independent confirmation using completed 15m candles only."""
    rows, source = candles(coin)
    now_ms = int(time.time() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 900000 <= now_ms]
    if len(closed) < 30 or now_ms-(int(float(closed[-1][0]))+900000)>30*60*1000:
        raise RuntimeError("15m confirmation candles unavailable or stale")
    closes=[float(x[4]) for x in closed]; highs=[float(x[2]) for x in closed]; lows=[float(x[3]) for x in closed]
    close=closes[-1]; e9=ema(closes[-50:],9); e21=ema(closes[-50:],21); rv=rsi(closes,14)
    st=supertrend_direction(highs,lows,closes)
    ok=(close>closes[-2]) if "CALL" in direction else (close<closes[-2])
    if not ok:
        print(f"{coin}: 15m confirmation rejected {direction} | close={close:.6f} EMA9={e9:.6f} RSI={rv:.1f} ST={st}")
        return None
    ml,ms,mh=macd(closes); adx=adx_value(highs,lows,closes)
    return {"close":close,"ema9":e9,"ema21":e21,"rsi":rv,"source":source+" completed 15m",
            "macd":ml,"macd_signal":ms,"macd_hist":mh,"adx":adx,"supertrend":st}


def best_zero_hero_option(coin, direction, underlying, payload):
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise RuntimeError("Options gateway response में rows नहीं हैं")
    wanted = "C" if "CALL" in direction else "P"
    source = str(payload.get("source") or "").lower()
    quote_is_usd = any(x in source for x in ("paradex", "bybit", "binance"))
    # Try every current/future expiry in order. Previously only the nearest
    # expiry was checked, so an illiquid/overpriced front expiry could suppress
    # a valid contract in the next expiry even when all other filters passed.
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today_ms = int(today.timestamp() * 1000)
    expiries = sorted({
        str(row.get("expiry") or str(row.get("instrument_name") or "").split("-")[1])
        for row in rows
        if row.get("expiry") or len(str(row.get("instrument_name") or "").split("-")) > 1
    }, key=expiry_ms)
    expiries = [value for value in expiries if expiry_ms(value) >= today_ms]
    # Count rejection reasons for every coin so a missing Zero Hero entry is diagnosable.
    rejects = {"side": 0, "quote_or_liquidity": 0, "otm": 0, "spread": 0, "premium": 0}
    for expiry in expiries:
        candidates = []
        for row in rows:
            name = str(row.get("instrument_name") or "")
            parts = name.split("-")
            row_expiry = str(row.get("expiry") or (parts[1] if len(parts) > 1 else ""))
            if not name or row_expiry != expiry:
                continue
            typ = str(row.get("option_type") or "").upper()
            is_side = (typ in (wanted, "CALL" if wanted == "C" else "PUT")
                       or name.endswith("-" + wanted)
                       or name.endswith("-" + ("CALL" if wanted == "C" else "PUT")))
            if not is_side:
                rejects["side"] += 1
                continue
            try:
                strike = float(row.get("strike") or (parts[2] if len(parts) > 2 else 0))
                bid = float(row.get("bid_price") or 0)
                ask = float(row.get("ask_price") or 0)
                oi = float(row.get("open_interest") or 0)
                vol = float(row.get("volume") or 0)
            except (TypeError, ValueError):
                continue
            if strike <= 0 or bid <= 0 or ask < bid or ask <= 0 or (oi <= 0 and vol <= 0):
                rejects["quote_or_liquidity"] += 1
                continue
            otm_pct = ((strike - underlying) / underlying * 100) if wanted == "C" else ((underlying - strike) / underlying * 100)
            if not 0.2 <= otm_pct <= 70.0:
                rejects["otm"] += 1
                continue
            mid = (bid + ask) / 2.0
            spread = (ask - bid) / mid if mid > 0 else 999
            if spread > MAX_SPREAD:
                rejects["spread"] += 1
                continue
            bid_usd = bid if quote_is_usd else bid * underlying
            ask_usd = ask if quote_is_usd else ask * underlying
            ask_inr = ask_usd * USD_INR
            if not (MIN_PREMIUM_INR <= ask_inr <= MAX_PREMIUM_INR):
                rejects["premium"] += 1
                continue
            liquidity = min(oi + vol, 1000000.0)
            score = abs(otm_pct - 1.5) * 0.001 + spread * 0.01 - min(liquidity, 10000.0) * 1e-9
            greeks = row.get("greeks") if isinstance(row.get("greeks"), dict) else {}
            delta = float(row.get("delta") or greeks.get("delta") or 0)
            gamma = float(row.get("gamma") or greeks.get("gamma") or 0)
            candidates.append({"name": name, "strike": strike, "expiry": expiry,
                               "bid": bid_usd, "ask": ask_usd, "entry": ask_usd,
                               "premium_inr": ask_inr, "spread": spread, "score": score,
                               "oi": oi, "volume": vol, "delta": delta, "gamma": gamma})
        if candidates:
            # Keep the earliest expiry with at least one contract passing every
            # existing premium, OTM, liquidity and spread condition.
            return min(candidates, key=lambda x: x["score"])
    detail = " | filter rejects: " + ", ".join(f"{k}={v}" for k, v in rejects.items())
    raise RuntimeError(f"live {wanted} contract ₹1–₹10 ASK premium, 0.2–70% OTM, positive OI/Volume और <=10% spread के साथ नहीं मिला" + detail)


def monitor_positions(coin, payload, underlying, sig, state):
    positions = state.setdefault("__positions__", [])
    rows = payload.get("rows") if isinstance(payload.get("rows"), list) else []
    changed = False
    audit_events = state.get("__audit_events__") if isinstance(state.get("__audit_events__"), list) else []
    for pos in positions:
        if pos.get("coin") != coin or pos.get("status") != "ACTIVE":
            continue
        # Only monitor positions tied to the exact original ZERO_HERO entry audit.
        # Legacy/orphan positions are quarantined, never silently treated as live entries.
        entry_id = str(pos.get("key") or "")
        audit = next((e for e in reversed(audit_events)
                      if isinstance(e, dict) and e.get("source") == "ZERO_HERO"
                      and str(e.get("id") or "") == entry_id
                      and e.get("coin") == coin
                      and e.get("contract") == pos.get("contract")
                      and e.get("direction") == ("BUY CALL" if pos.get("direction") == "CALL" else "BUY PUT")
                      and float(e.get("option_entry") or 0) > 0
                      and float(e.get("underlying_entry") or 0) > 0), None)
        if not audit:
            pos["status"] = "UNVERIFIED"
            pos["monitor_note"] = "No exact original ZERO_HERO entry audit; target/SL alerts suppressed pending review."
            changed = True
            print(coin + ": quarantined unverified active position " + str(pos.get("contract") or "unknown"))
            continue
        quote = next((x for x in rows if str(x.get("instrument_name") or "") == pos.get("contract")), None)
        if not quote:
            continue
        try:
            bid = float(quote.get("bid_price") or 0)
            ask = float(quote.get("ask_price") or 0)
        except (TypeError, ValueError):
            continue
        if bid <= 0 or ask < bid:
            continue
        market = float(underlying)
        rows5, _ = candles(coin, "5m")
        now5 = int(time.time() * 1000)
        closed5 = [x for x in rows5 if int(float(x[0])) + 300000 <= now5]
        tr5 = [max(float(closed5[i][2])-float(closed5[i][3]), abs(float(closed5[i][2])-float(closed5[i-1][4])), abs(float(closed5[i][3])-float(closed5[i-1][4]))) for i in range(1, len(closed5))]
        atr = (sum(tr5[-14:]) / min(14, len(tr5))) if len(tr5) >= 14 else float(pos["atr"])
        call = pos["direction"] == "CALL"
        old_best = float(pos["best_underlying"])
        old_stop = float(pos["trail_underlying"])
        # Trail only from the latest completed 5m candle, not noisy live ticks.
        last5 = closed5[-1] if closed5 else None
        best = (max(old_best, float(last5[2])) if call else min(old_best, float(last5[3]))) if last5 else old_best
        candidate = best - 1.2 * atr if call else best + 1.2 * atr
        stop = max(old_stop, candidate) if call else min(old_stop, candidate)
        # SL is confirmed only by a completed 5m close; candle wicks/live ticks do not force exit.
        sl_check_price = float(last5[4]) if last5 else market
        rows15, _ = candles(coin, "15m")
        now15 = int(time.time() * 1000)
        closed15 = [x for x in rows15 if int(float(x[0])) + 900000 <= now15]
        tp_check_price = float(closed15[-1][4]) if closed15 else market
        pos.update({"best_underlying": best, "trail_underlying": stop, "atr": atr, "last_bid": bid})
        targets = pos["targets"]
        stage = int(pos.get("target_stage", 0))
        # Convert the live option quote to USD consistently with the entry quote.
        source = str(payload.get("source") or "").lower()
        quote_is_usd = any(x in source for x in ("paradex", "bybit", "binance"))
        bid_usd = bid if quote_is_usd else bid * market
        ask_usd = ask if quote_is_usd else ask * market
        entry_premium = float(pos.get("entry_premium") or 0)
        profit_pct = ((bid_usd / entry_premium) - 1.0) * 100.0 if entry_premium > 0 else None
        profit_text = f"{profit_pct:+.2f}%" if profit_pct is not None else "N/A"
        while stage < len(targets) and (tp_check_price >= targets[stage] if call else tp_check_price <= targets[stage]):
            hit_target = stage + 1
            stage += 1
            next_target = targets[stage] if stage < len(targets) else (best + 5.0 * atr if call else best - 5.0 * atr)
            telegram(
                "🚀 ZERO HERO — लक्ष्य पूरा हुआ: " + coin + "\\n" + pos["contract"]
                + f"\\nपहला संकेत: {audit.get('direction')} | ऑप्शन खरीद भाव: {float(audit.get('option_entry')):.6f} USD"
                + f"\\nशुरुआती BNB/कॉइन भाव: {float(audit.get('underlying_entry')):.4f} USD | संकेत समय: {datetime.fromtimestamp(float(audit.get('signal_time')) / 1000, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}"
                + f"\\nलक्ष्य {hit_target}: पूरा हुआ | कॉइन का भाव: {market:.4f} USD"
                + f"\\nऑप्शन Bid / Ask: {bid_usd:.6f} / {ask_usd:.6f} USD"
                + f"\\nखरीद भाव के मुकाबले लाभ/हानि: {profit_text}"
                + f"\\nनया Trailing SL स्तर: {stop:.4f} USD (कॉइन का भाव)"
                + f"\\nअगला लक्ष्य: {next_target:.4f} USD (कॉइन का भाव)"
                + "\\nक्या करें: अगला लक्ष्य और Trailing SL देखते रहें। यह केवल सूचना है; कोई ऑर्डर नहीं लगाया गया।"
            )
        pos["target_stage"] = stage
        if stage >= len(targets):
            targets.append(best + (5.0 * atr if call else -5.0 * atr))
        stopped = sl_check_price <= stop if call else sl_check_price >= stop
        if stopped:
            pos["status"] = "CLOSED"
            telegram(
                "🛑 ZERO HERO — Trailing SL लगा: " + coin + "\\n" + pos["contract"]
                + f"\\nकॉइन का भाव: {market:.4f} USD | Trailing SL: {stop:.4f} USD"
                + f"\\nOption Bid / Ask: {bid_usd:.6f} / {ask_usd:.6f} USD"
                + f"\\nProfit vs entry premium: {profit_text}"
                + "\\nक्या करें: SL स्तर पहुँच गया है। अपनी स्थिति जाँचें। यह केवल सूचना है; कोई ऑर्डर अपने-आप नहीं लगाया गया।"
            )
        elif abs(stop - old_stop) > 1e-12:
            telegram(
                "🔒 ZERO HERO — Trailing SL बदला: " + coin + "\\n" + pos["contract"]
                + f"\\nनया SL स्तर: {stop:.4f} USD | अब तक का बेहतर भाव: {best:.4f} | ATR: {atr:.4f}"
                + f"\\nOption Bid / Ask: {bid_usd:.6f} / {ask_usd:.6f} USD"
                + f"\\nProfit vs entry premium: {profit_text}"
                + "\\nक्या करें: SL केवल सुरक्षित दिशा में आगे बढ़ेगा, पीछे नहीं जाएगा। यह केवल सूचना है।"
            )
        changed = True
    return changed

def main():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            raw_state = f.read()
        try:
            state = json.loads(raw_state)
        except json.JSONDecodeError as parse_error:
            # Recover only the known legacy corruption: literal backslash-n
            # text appended after an otherwise complete JSON document.
            cleaned = raw_state.rstrip()
            while cleaned.endswith("\\n"):
                cleaned = cleaned[:-2].rstrip()
            state = json.loads(cleaned)
            print("Recovered legacy state file trailing literal \\n")
        if not isinstance(state, dict):
            raise RuntimeError("Zero Hero state format गलत है")
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError) as exc:
        print("State read failed; refusing to overwrite: " + str(exc), file=sys.stderr)
        raise SystemExit(1)

    sent = errors = 0
    for coin in COINS:
        sig = None
        try:
            # A completed 5m breakout is the primary early trigger and may override a neutral/opposite 15m candle.
            # If no 5m breakout is confirmed, retain the independent completed-15m Zero Hero scan.
            sig_5m = five_minute_reversal_signal(coin)
            if sig_5m:
                sig = sig_5m
                print(coin + ": completed 5m movement-first breakout selected; 15m ATR remains the TP basis")
            else:
                sig = fifteen_minute_signal(coin)
            payload = get_json(OPTION_API.format(coin=coin), timeout=25)
            underlying = float(payload.get("underlying") or 0)
            if underlying <= 0:
                raise RuntimeError("Options underlying unavailable")
            monitor_positions(coin, payload, underlying, sig, state)
            if not sig:
                print(coin + ": no qualified completed 5m breakout or 15m Zero Hero trigger; active positions monitored")
                continue
            # The same completed 5m breakout confirms entry and sizes SL; TP remains based on 15m ATR.
            entry_5m = five_minute_entry_and_sl(coin, sig["direction"])
            if not entry_5m:
                print(coin + ": waiting for completed 5m entry confirmation; active positions monitored")
                continue
            confirm = {"rsi": sig["rsi"], "supertrend": sig["supertrend"],
                       "source": sig["source"], "entry_5m": entry_5m}
            source = str(payload.get("source") or "")
            if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list) or not payload.get("rows"):
                raise RuntimeError("किसी उपलब्ध venue से option-chain rows नहीं मिलीं")
            option = best_zero_hero_option(coin, sig["direction"], underlying, payload)
            key = coin + "|" + option["name"] + "|" + sig["direction"]
            stamp = str(sig["candle_time"])
            if state.get(key) == stamp:
                print(coin + ": duplicate 15m signal suppressed")
                continue
            entry = float(option["entry"])
            delta, gamma = abs(float(option.get("delta") or 0)), abs(float(option.get("gamma") or 0))
            is_call = "CALL" in sig["direction"]
            sign = 1 if is_call else -1
            # SL uses completed 5m ATR; TP remains based on completed 15m ATR.
            sl_risk_unit = entry_5m["atr"] * delta if delta > 0 else 0.0
            tp_risk_unit = sig["atr"] * delta if delta > 0 else 0.0
            sl = max(0.0, entry - sl_risk_unit) if sl_risk_unit > 0 else None
            tp_values = ([entry + m * tp_risk_unit for m in (1.5, 2.5, 4.0)]
                         if tp_risk_unit > 0 else [])
            stop_underlying = (min(entry_5m["swing_low"], entry_5m["close"]-1.2*entry_5m["atr"])
                               if is_call else
                               max(entry_5m["swing_high"], entry_5m["close"]+1.2*entry_5m["atr"]))
            target_underlyings = [sig["price"]+sign*sig["atr"]*m for m in (1.5, 2.5, 4.0)]
            side = "BUY CALL" if is_call else "BUY PUT"
            target_lines = "\n".join(
                f"🎯 TP{i+1} ({m:g}R): {target_underlyings[i]:,.4f} USD underlying"
                + (f" | Option estimate: {tp_values[i]:.6f} USD" if tp_values else "")
                for i, m in enumerate((1.5, 2.5, 4.0))
            )
            msg = (
                "💎 ZERO HERO — TRADE BUY ALERT\n"
                + f"Coin: {coin}\n🟢 {side}\n"
                + f"Contract: {option['name']}\n"
                + f"Strike: {option['strike']:,.4f} | Expiry: {option['expiry']}\n"
                + f"Underlying: {underlying:,.2f} USD\n"
                + f"Bid: {option['bid']:.6f} | Ask / Entry: {entry:.6f} USD (लगभग ₹{option['premium_inr']:.2f})\n"
                + f"Premium: ₹{option['premium_inr']:.2f} estimated (₹1–₹10 scan band) | Spread: {option['spread']*100:.2f}% (max {MAX_SPREAD*100:.0f}%)\n"
                + (f"🛑 SL (5m ATR × Delta): {sl:.6f} USD option premium\n" if sl is not None else f"🛑 Underlying SL: {stop_underlying:,.4f} USD (Delta unavailable; option SL not estimated)\n")
                + target_lines + "\n"
                + (f"SL risk (5m): {sl_risk_unit:.6f} USD | TP risk (15m): {tp_risk_unit:.6f} USD | Delta: {delta:.4f} | Gamma: {gamma:.6g}\n" if sl_risk_unit > 0 and tp_risk_unit > 0 else f"Risk: Delta unavailable; premium R targets not estimated | Gamma: {gamma:.6g}\n")
                + f"OI: {option['oi']:.4g} | Volume: {option['volume']:.4g} | 15m Volume ratio: {sig['volume_ratio']:.2f}x\n"
                + f"RSI: {sig['rsi']:.1f} | EMA9: {sig['ema9']:.4f} | EMA21: {sig['ema21']:.4f} | ADX: {sig['adx']:.1f}\n"
                + f"15m RSI: {confirm['rsi']:.1f} | Supertrend: {confirm['supertrend']}\n"
                + f"5m ENTRY: completed breakout confirmed | close: {entry_5m['close']:.4f} | body: {entry_5m['body_ratio']*100:.0f}% | {entry_5m['source']}\n"
                + f"1H market direction (context only): {sig['market_bias_1h']}\n"
                + "Signal: ZERO HERO STRONG BUY | Dashboard confirmed direction\n"
                + f"Data: {sig['source']} | REFERENCE OPTION FEED: {payload.get('source','unknown')} (CoinSwitch execution price नहीं)\n"
                + "Completed 5m breakout override (or 15m direction fallback) + 5m completed-candle entry + 5m ATR SL + 15m ATR TP + live option quote/liquidity checks passed. Estimated INR premium is not a guaranteed CoinSwitch fill price. Verify contract and limit price before BUY; no automatic order is placed."
            )
            telegram(msg)
            audit_events = state.setdefault("__audit_events__", [])
            audit_events.append({"id":key+"|"+stamp,"source":"ZERO_HERO","coin":coin,
                "contract":option["name"],"direction":side,"signal_time":int(sig["candle_time"]),
                "option_data_source":str(payload.get("source") or "unknown"),"accuracy_tracking_only":True,
                "sent_at":int(time.time()*1000),"underlying_entry":float(sig["price"]),
                "option_entry":entry,"underlying_sl":float(stop_underlying),
                "underlying_targets":target_underlyings,"option_sl":sl,"option_targets":tp_values,
                "risk_unit":tp_risk_unit,"sl_risk_unit":sl_risk_unit,"risk_model":"DELTA_ATR_5M_SL_15M_TP","entry_timeframe":"5m","sl_timeframe":"5m","tp_timeframe":"15m","entry_candle_time":entry_5m["time"]})
            audit_events[:] = audit_events[-500:]
            positions = state.setdefault("__positions__", [])
            position_id = key + "|" + stamp
            if not any(p.get("key")==position_id for p in positions):
                positions.append({"key":position_id,"coin":coin,"contract":option["name"],"option_data_source":str(payload.get("source") or "unknown"),"accuracy_tracking_only":True,
                    "direction":"CALL" if is_call else "PUT","entry":entry,
                    "entry_premium":entry,"underlying_entry":sig["price"],
                    "underlying_sl":stop_underlying,"underlying_targets":target_underlyings,
                    "targets":target_underlyings,"best_underlying":sig["price"],
                    "trail_underlying":stop_underlying,"atr":entry_5m["atr"],
                    "target_stage":0,"status":"ACTIVE","option_sl":sl,
                    "option_targets":tp_values,"risk_unit":tp_risk_unit,"sl_risk_unit":sl_risk_unit,
                    "risk_model":"DELTA_ATR_5M_SL_15M_TP","sl_timeframe":"5m","tp_timeframe":"15m","created_at":int(time.time()*1000),
                    "last_alert":"ENTRY"})
            state[key]=stamp
            sent += 1
            print(coin + ": ZERO HERO 15m Telegram alert sent: " + option["name"])
        except Exception as exc:
            errors += 1
            print(coin + ": ZERO HERO ERROR: " + str(exc)[:240])

    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp_path = STATE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, ensure_ascii=False, indent=2)
    os.replace(tmp_path, STATE_PATH)
    print("Zero Hero 15m scan complete | Telegram alerts sent=" + str(sent) + " | errors=" + str(errors))

if __name__ == "__main__":
    main()
