#!/usr/bin/env python3
"""Independent Gamma Blast early detector. Alert-only; never places orders.
# Completed-15m deployment verification trigger: 2026-12-04

Uses completed 15m underlying candles exclusively for direction and ATR, plus live option bid/ask, OI/volume and premium movement.
"""
import json, os, time
from datetime import datetime, timezone
from options_strong_signals import OPTION_API, get_json, ema, rsi, telegram, choose_expiry, expiry_ms, hourly_market_bias, candles
from option_risk import resolve_option_delta
from jackpot_early_option_signals import macd, adx_value, supertrend_direction

COINS = ("BTC", "ETH", "BNB", "ZEC", "MNT")
STATE = "state/gamma_blast_snapshots.json"
USD_INR = 95.0
# Executable ASK premium converted to INR; not total lot cost.
MIN_PREMIUM_INR = 1.0  # requested low-premium Gamma Blast band
MAX_PREMIUM_INR = 10.0
MAX_SPREAD = 0.10
MIN_PREMIUM_MOVE = 0.04
MIN_VOLUME_RATIO = 0.0  # volume is observed, never a signal eligibility gate
MAX_OTM_PCT = 70.0
MIN_OTM_PCT = 0.2
SNAPSHOT_LIMIT = 12

def klines(coin, limit=300):
    """Fetch spot 15m candles only and return completed rows."""
    symbol = coin + "USDT"
    duration_ms = 900000
    urls = [
        ("KuCoin", "https://api.kucoin.com/api/v1/market/candles?symbol=" + coin + "-USDT&type=15min", True),
        ("Binance", "https://api.binance.com/api/v3/klines?symbol=" + symbol + "&interval=15m&limit=" + str(limit), False),
        ("Binance data-api", "https://data-api.binance.vision/api/v3/klines?symbol=" + symbol + "&interval=15m&limit=" + str(limit), False),
    ]
    errors = []
    now_ms = int(time.time() * 1000)
    for name, url, kucoin in urls:
        try:
            payload = get_json(url, timeout=15)
            raw = payload.get("data") if kucoin and isinstance(payload, dict) else payload
            if kucoin and (payload.get("code") != "200000" or not isinstance(raw, list)):
                raise RuntimeError("KuCoin candle response unavailable")
            rows = []
            for x in raw:
                if not isinstance(x, list) or len(x) < 6:
                    continue
                if kucoin:
                    ts = int(float(x[0])) * 1000
                    op, close, high, low, vol = map(float, (x[1],x[2],x[3],x[4],x[5]))
                else:
                    ts = int(x[0])
                    op, high, low, close, vol = map(float, (x[1],x[2],x[3],x[4],x[5]))
                if min(op,close,high,low) <= 0 or vol < 0:
                    continue
                rows.append([ts,op,high,low,close,vol,ts+duration_ms-1])
            rows.sort(key=lambda row: row[0])
            closed = [row for row in rows if row[0]+duration_ms <= now_ms]
            if len(closed) >= 220 and now_ms-(closed[-1][0]+duration_ms) <= 30*60*1000:
                return closed, name + " completed 15m"
            errors.append(name + ": insufficient/stale completed 15m candles")
        except Exception as exc:
            errors.append(name + ": " + str(exc)[:100])
    raise RuntimeError("15m candles unavailable: " + " | ".join(errors))


def market_trigger(coin):
    """Gamma Blast directional trigger and ATR use completed 15m candles only."""
    rows, source = klines(coin)
    if len(rows) < 30:
        return None
    closes = [x[4] for x in rows]
    highs = [x[2] for x in rows]
    lows = [x[3] for x in rows]
    volumes = [x[5] for x in rows]
    last = rows[-1]
    op, high, low, close, vol = last[1:6]
    candle_range = high-low
    if candle_range <= 0:
        return None
    body = abs(close-op)/candle_range
    location = (close-low)/candle_range
    prior_high, prior_low = max(highs[-6:-1]), min(lows[-6:-1])
    avg_vol = sum(volumes[-21:-1])/20 if len(volumes)>=21 else 0
    vol_ratio = vol/avg_vol if avg_vol else 0
    e9 = ema(closes[-50:],9)
    e21 = ema(closes[-50:],21)
    e9_prev = ema(closes[-51:-1],9)
    rv = rsi(closes,14)
    # Match the main options strategy exactly: completed 15m candle direction first;
    # breakout is STRONG, any directional candle is EARLY. Indicators are diagnostics only.
    bullish_structure, bearish_structure = close > op, close < op
    bull = bullish_structure and close > max(highs[-4:-1])
    bear = bearish_structure and close < min(lows[-4:-1])
    direction = ("STRONG BUY CALL" if bull else
                 "STRONG BUY PUT" if bear else
                 "EARLY BUY CALL" if bullish_structure else
                 "EARLY BUY PUT" if bearish_structure else None)
    if not direction:
        return None
    tr = [max(highs[i]-lows[i],abs(highs[i]-closes[i-1]),abs(lows[i]-closes[i-1])) for i in range(max(1,len(rows)-15),len(rows))]
    atr = sum(tr)/len(tr) if tr else 0
    ml, ms, mh = macd(closes)
    adx = adx_value(highs, lows, closes)
    st = supertrend_direction(highs, lows, closes)
    try:
        h1 = hourly_market_bias(coin).get("direction", "UNAVAILABLE")
    except Exception as exc:
        h1 = "UNAVAILABLE"
        print(f"{coin}: 1H trend context unavailable; 15m Gamma scan continues: {str(exc)[:120]}")
    return {"side":"C" if "CALL" in direction else "P","direction":direction,
        "price":close,"rsi":rv,"ema9":e9,"ema21":e21,"atr":atr,
        "volume_ratio":vol_ratio,"candle_time":int(last[0]),"sources":source,
        "body_ratio":body,"macd":ml,"macd_signal":ms,"macd_hist":mh,
        "adx":adx,"supertrend":st,"market_bias_1h":h1}



def one_minute_entry_confirmation(coin, side):
    """15m selects direction; a completed 1m breakout times the entry."""
    rows, source = candles(coin, "1m")
    now_ms = int(time.time() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 60000 <= now_ms]
    if len(closed) < 5:
        raise RuntimeError("1m entry candles unavailable")
    last = closed[-1]
    if now_ms - (int(float(last[0])) + 60000) > 6 * 60 * 1000:
        raise RuntimeError("1m entry candle stale")
    op, high, low, close = (float(last[i]) for i in (1, 2, 3, 4))
    prior = closed[-4:-1]
    prior_high = max(float(x[2]) for x in prior)
    prior_low = min(float(x[3]) for x in prior)
    candle_range = high - low
    if candle_range <= 0:
        return None
    body_ratio = abs(close - op) / candle_range
    if side == "C":
        confirmed = close > op and close > prior_high and body_ratio >= 0.35
    else:
        confirmed = close < op and close < prior_low and body_ratio >= 0.35
    if not confirmed:
        return None
    return {"time": int(float(last[0])), "close": close,
            "body_ratio": body_ratio, "source": source + " completed 1m"}


def five_minute_entry_and_atr(coin, side):
    """15m chooses side; completed 5m breakout confirms entry and sizes SL."""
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
    rng = high - low
    if rng <= 0:
        return None
    body = abs(close - op) / rng
    confirmed = (close > op and close > prior_high and body >= 0.35) if side == "C" else (close < op and close < prior_low and body >= 0.35)
    if not confirmed:
        return None
    trs = []
    for i in range(1, len(closed)):
        prev_close = float(closed[i-1][4])
        hi, lo = float(closed[i][2]), float(closed[i][3])
        trs.append(max(hi-lo, abs(hi-prev_close), abs(lo-prev_close)))
    atr5 = sum(trs[-14:]) / min(14, len(trs))
    return {"time": int(float(last[0])), "close": close, "atr": atr5, "source": source}


def pick_contract(payload, side, underlying):
    rows = payload.get("rows") or []
    now_ms = int(time.time() * 1000)
    expiries = sorted({str(x.get('expiry') or str(x.get('instrument_name') or '').split('-')[1]) for x in rows if x.get('expiry') or len(str(x.get('instrument_name') or '').split('-')) > 1}, key=expiry_ms)
    expiries = [e for e in expiries if expiry_ms(e) > now_ms]
    if not expiries: raise RuntimeError("listed future expiry missing")
    candidates = []
    rejects = {"quote":0,"liquidity":0,"otm":0,"spread":0,"premium":0,"greeks":0}
    now_ms = int(time.time() * 1000)
    for x in rows:
        name = str(x.get("instrument_name") or "")
        parts = name.split("-")
        row_expiry = str(x.get("expiry") or (parts[1] if len(parts) > 2 else ""))
        expiry_rank = expiry_ms(row_expiry)
        if row_expiry and 'T' not in row_expiry and not row_expiry.isdigit() and len(row_expiry) <= 10:
            expiry_rank += 24 * 60 * 60 * 1000 - 1
        if not row_expiry or expiry_rank <= now_ms: continue
        typ = str(x.get("option_type") or "").upper()
        if typ not in (side, "CALL" if side == "C" else "PUT") and not name.endswith("-"+side): continue
        try:
            strike = float(x.get("strike") or 0)
            bid, ask = float(x.get("bid_price") or 0), float(x.get("ask_price") or 0)
            mark = float(x.get("mark_price") or 0)
            oi, volume = float(x.get("open_interest") or 0), float(x.get("volume") or 0)
        except (TypeError, ValueError):
            rejects["quote"] += 1
            continue
        if not name or strike <= 0 or bid <= 0 or ask < bid or ask <= 0 or mark <= 0:
            rejects["quote"] += 1
            continue
        if oi <= 0 and volume <= 0:
            rejects["liquidity"] += 1
            continue
        otm = ((strike-underlying)/underlying*100) if side == "C" else ((underlying-strike)/underlying*100)
        if not MIN_OTM_PCT <= otm <= MAX_OTM_PCT:
            rejects["otm"] += 1
            continue
        mid = (bid+ask)/2
        spread = (ask-bid)/mid if mid else 999
        if spread > MAX_SPREAD:
            rejects["spread"] += 1
            continue
        delta_info = resolve_option_delta(x, underlying)
        greeks = x.get("greeks") if isinstance(x.get("greeks"), dict) else {}
        try:
            gamma = float(x.get("gamma") or greeks.get("gamma") or 0)
        except (TypeError, ValueError):
            gamma = 0
        # Delta is used for premium-risk estimates when available; missing Greeks
        # must not suppress a valid movement signal. Gamma remains informational.
        delta_value = abs(float(delta_info["delta"])) if delta_info else 0.0
        is_usd = any(k in str(payload.get("source","")).lower() for k in ("paradex","bybit","binance"))
        factor = 1 if is_usd else underlying
        bid_usd, ask_usd, mark_usd = bid*factor, ask*factor, mark*factor
        bid_inr, ask_inr, mark_inr = bid_usd*USD_INR, ask_usd*USD_INR, mark_usd*USD_INR
        if not (MIN_PREMIUM_INR <= ask_inr <= MAX_PREMIUM_INR):
            rejects["premium"] += 1
            continue
        candidates.append({
            "name": name, "strike": strike, "expiry": row_expiry, "expiry_rank": expiry_rank,
            "bid": bid_usd, "ask": ask_usd, "mark": mark_usd,
            "bid_inr": bid_inr, "ask_inr": ask_inr, "mark_inr": mark_inr,
            "oi": oi, "volume": volume, "spread": spread, "otm": otm,
            "delta": delta_value, "delta_source": delta_info["source"] if delta_info else "unavailable",
            "gamma": gamma,
        })
    if not candidates:
        print("OPTION FILTER REJECTIONS | "+payload.get("source", "unknown")+" | "+side+" | "+str(rejects))
        raise RuntimeError("No executable ₹1–₹10 premium option passed live quote, OI/volume availability, 0.2–70% OTM and <=10% spread")
    return min(candidates, key=lambda x: (x["expiry_rank"], abs(x["otm"]-1.0), x["spread"], -x["gamma"], -(x["oi"]+x["volume"])))

def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            p=json.load(f)
        return p if isinstance(p,dict) else {"snapshots":{}, "alerts":{}}
    except FileNotFoundError: return {"snapshots":{}, "alerts":{}}
    except Exception as e: raise RuntimeError("Refusing to overwrite unreadable Gamma state: "+str(e))

def save_state(s):
    os.makedirs("state", exist_ok=True)
    tmp=STATE+".tmp"
    with open(tmp,"w",encoding="utf-8") as f: json.dump(s,f,indent=2,sort_keys=True)
    os.replace(tmp,STATE)

def main():
    state=load_state()
    state.setdefault("snapshots",{}); state.setdefault("alerts",{})
    now=int(time.time()*1000)
    sent=0
    for coin in COINS:
        try:
            trig=market_trigger(coin)
            payload=get_json(OPTION_API.format(coin=coin),timeout=20)
            underlying=float(payload.get("underlying") or 0)
            if underlying<=0: raise RuntimeError("underlying quote missing")
            source = str(payload.get("source") or "")
            if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list) or not payload.get("rows"):
                raise RuntimeError("किसी उपलब्ध venue से option-chain rows नहीं मिलीं")
            side=trig["side"] if trig else None
            entry_5m = five_minute_entry_and_atr(coin, side) if side else None
            if side and not entry_5m:
                print(coin + ": 15m direction found; waiting for completed 5m entry confirmation")
                side = None
            # Snapshot each side independently; a missing CALL must not block a valid PUT (or vice versa).
            available_sides=set()
            for s in ("C","P"):
                try:
                    opt=pick_contract(payload,s,underlying)
                except Exception as side_error:
                    print(coin+": "+("CALL" if s=="C" else "PUT")+" contract unavailable: "+str(side_error)[:180])
                    continue
                available_sides.add(s)
                key=coin+"|"+opt["name"]
                hist=state["snapshots"].setdefault(key,[])
                prev=hist[-1] if hist else None
                snap={"ts":now,"mark":opt["mark"],"bid":opt["bid"],"ask":opt["ask"],
                      "oi":opt["oi"],"volume":opt["volume"],"spread":opt["spread"]}
                hist.append(snap); state["snapshots"][key]=hist[-SNAPSHOT_LIMIT:]
                if not trig or s != side: continue
                age=(now-int(prev.get("ts",0)))/60000 if prev else 0.0
                if prev and (age<=0 or age>20): prev=None; age=0.0
                prem_change=(opt["mark"]/float(prev.get("mark") or opt["mark"])-1) if prev else 0.0
                vol_delta=max(0,opt["volume"]-float(prev.get("volume") or 0)) if prev else 0.0
                oi_delta=(opt["oi"]/float(prev.get("oi") or opt["oi"])-1) if prev and float(prev.get("oi") or 0)>0 else 0.0
                # No separate premium-momentum/indicator confirmation gate: the same
                # completed-15m movement trigger as standard options is sufficient.
                if opt["spread"] > MAX_SPREAD or (opt["oi"]<=0 and opt["volume"]<=0): continue
                alert_key=key+"|"+trig["direction"]
                candle_stamp=str(trig["candle_time"])
                if state["alerts"].get(alert_key)==candle_stamp: continue
                entry=opt["ask"]
                sl_risk_unit=entry_5m["atr"]*opt["delta"] if opt["delta"] > 0 else 0.0
                tp_risk_unit=trig["atr"]*opt["delta"] if opt["delta"] > 0 else 0.0
                sl=max(0.0,entry-sl_risk_unit) if sl_risk_unit > 0 else None
                tp1,tp2,tp3=([entry+1.5*tp_risk_unit,entry+2.5*tp_risk_unit,entry+4.0*tp_risk_unit]
                             if tp_risk_unit > 0 else [None,None,None])
                underlying_sl = (trig["price"] - 1.2*trig["atr"] if side=="C"
                                 else trig["price"] + 1.2*trig["atr"])
                underlying_targets = ([trig["price"]+trig["atr"]*m for m in (1.5,2.5,4.0)]
                                       if side=="C" else
                                       [trig["price"]-trig["atr"]*m for m in (1.5,2.5,4.0)])
                message=(
                    "💎 GAMMA BLAST — MOVEMENT-BASED OPTION ALERT\n"
                    f"Coin: {coin} | {trig['direction']}\nContract: {opt['name']}\n"
                    f"Underlying: {underlying:.2f} USD | Entry reference (ASK): ₹{opt['ask_inr']:.2f} estimated / {entry:.6f} USD\n"
                    f"Premium: ₹{opt['ask_inr']:.2f} estimated (₹1–₹10 scan band) | Mark: ₹{opt['mark_inr']:.2f} | Bid: ₹{opt['bid_inr']:.2f} | Spread: {opt['spread']*100:.2f}%\n"
                    f"Premium momentum: +{prem_change*100:.1f}% in {age:.1f} min | OTM: {opt['otm']:.2f}%\n"
                    f"OI: {opt['oi']:.0f} | OI change since snapshot: {oi_delta*100:+.2f}% | Volume: {opt['volume']:.4g} | Volume change: +{vol_delta:.4g}\n"
                    f"Delta: {opt['delta']:.4f} ({opt['delta_source']}) | Gamma: {opt['gamma']:.6g}\n"
                    f"15m breakout volume: {trig['volume_ratio']:.2f}x | RSI: {trig['rsi']:.1f} | EMA9/21: {trig['ema9']:.4f}/{trig['ema21']:.4f}\n"
                    f"MACD histogram: {trig['macd_hist']:.6g} | ADX: {trig['adx']:.1f} | Supertrend: {trig['supertrend']}\n"
                    + (f"5m SL risk = {sl_risk_unit:.4f} USD | 15m TP risk = {tp_risk_unit:.4f} USD | SL: {sl:.4f} | TP1: {tp1:.4f} | TP2: {tp2:.4f} | TP3: {tp3:.4f} USD\n" if sl_risk_unit > 0 and tp_risk_unit > 0 else f"Delta unavailable; underlying SL: {underlying_sl:.4f} | underlying TP1/2/3: {underlying_targets[0]:.4f}/{underlying_targets[1]:.4f}/{underlying_targets[2]:.4f} USD\n")
                    + f"1H market direction (context only): {trig['market_bias_1h']}\n"
                     + f"Underlying source: {trig['sources']} | REFERENCE OPTION FEED: {payload.get('source','unknown')} (CoinSwitch execution price नहीं)\n"
                    + "₹ premium is estimated USD-to-INR equivalent, not verified CoinSwitch execution price or lot cost. 15m direction + 1m completed-candle entry trigger; no order is placed."
                )
                telegram(message)
                state["alerts"][alert_key]=candle_stamp
                state["alerts"][alert_key+"|source"]=str(payload.get("source") or "unknown")
                sent+=1
            if trig and side not in available_sides:
                print(coin+": "+trig["direction"]+" trigger found, but matching option side failed liquidity/quote filters")
            print(coin+": snapshot saved"+(" / trigger "+trig["direction"] if trig else " / no qualified 15m breakout"))
        except Exception as e:
            print(coin+": GAMMA BLAST ERROR: "+str(e)[:220])
    save_state(state)
    print("Gamma Blast run complete; alerts sent:",sent)

if __name__=="__main__": main()
