#!/usr/bin/env python3
"""Independent Gamma Blast early detector. Alert-only; never places orders.

Uses 1m underlying breakout + 5m directional bias, live option bid/ask,
OI/volume and premium expansion. Snapshots are persisted between scheduled runs
so OI/volume/premium changes can be measured instead of guessed.
"""
import json, os, time
from datetime import datetime, timezone
from options_strong_signals import OPTION_API, get_json, ema, rsi, telegram, choose_expiry, expiry_ms
from option_risk import resolve_option_delta

COINS = ("BTC", "ETH", "BNB", "ZEC")
STATE = "state/gamma_blast_snapshots.json"
USD_INR = 95.0
# Executable ASK premium converted to INR; not total lot cost.
MIN_PREMIUM_INR = 1.0
MAX_PREMIUM_INR = 100.0
MAX_SPREAD = 0.10
MIN_PREMIUM_MOVE = 0.04
MIN_VOLUME_RATIO = 1.20
MAX_OTM_PCT = 70.0
MIN_OTM_PCT = 0.2
SNAPSHOT_LIMIT = 12

def klines(coin, interval, limit=80):
    symbol = coin + "USDT"
    kucoin_interval = {"1min":"1min", "5min":"5min", "1hour":"1hour"}[interval]
    binance_interval = {"1min":"1m", "5min":"5m", "1hour":"1h"}[interval]
    duration_ms = {"1min":60000, "5min":300000, "1hour":3600000}[interval]
    stale_minutes = {"1min":5, "5min":15, "1hour":120}[interval]
    urls = [
        f"https://api.kucoin.com/api/v1/market/candles?symbol={coin}-USDT&type={kucoin_interval}",
        f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval={binance_interval}&limit={limit}",
        f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={binance_interval}&limit={limit}",
    ]
    errors = []
    for i, url in enumerate(urls):
        try:
            p = get_json(url, timeout=12)
            raw = p.get("data") if i == 0 else p
            if i == 0 and (p.get("code") != "200000" or not isinstance(raw, list)):
                raise RuntimeError("KuCoin candle response unavailable")
            rows = []
            for x in raw:
                if not isinstance(x, list) or len(x) < 6: continue
                if i == 0:
                    ts = int(float(x[0])) * 1000
                    op, close, high, low, vol = map(float, (x[1], x[2], x[3], x[4], x[5]))
                else:
                    ts = int(x[0])
                    op, high, low, close, vol = map(float, (x[1], x[2], x[3], x[4], x[5]))
                if min(op, close, high, low) <= 0 or vol < 0: continue
                rows.append([ts, op, high, low, close, vol, ts + duration_ms - 1])
            rows.sort(key=lambda x: x[0])
            if len(rows) >= 30 and int(time.time()*1000) - rows[-1][0] < stale_minutes*60000:
                return rows, "KuCoin" if i == 0 else "Binance"
            errors.append("stale/insufficient candles")
        except Exception as e:
            errors.append(str(e)[:90])
    raise RuntimeError(interval + " candles unavailable: " + " | ".join(errors[-3:]))

def market_trigger(coin):
    m1, src1 = klines(coin, "1min")
    m5, src5 = klines(coin, "5min")
    h1, srch1 = klines(coin, "1hour")
    # Ignore every currently forming candle. 1m/5m detect early movement;
    # the final CALL/PUT direction must agree with the latest completed 1H candle.
    a, b, h = m1[:-1], m5[:-1], h1[:-1]
    if len(a) < 25 or len(b) < 25 or len(h) < 25: return None
    last = a[-1]
    op, high, low, close, vol = last[1:6]
    prior_high = max(x[2] for x in a[-6:-1])
    prior_low = min(x[3] for x in a[-6:-1])
    avg_vol = sum(x[5] for x in a[-21:-1]) / 20
    vol_ratio = vol / avg_vol if avg_vol else 0
    e9 = ema([x[4] for x in b[-30:]], 9)
    e21 = ema([x[4] for x in b[-50:]], 21)
    e9_prev = ema([x[4] for x in b[-31:-1]], 9)
    rv = rsi([x[4] for x in b], 14)
    hclose = h[-1][4]
    hcloses = [x[4] for x in h]
    h9 = ema(hcloses[-30:], 9)
    h21 = ema(hcloses[-50:], 21)
    h_rsi = rsi(hcloses, 14)
    h1_bull = hclose > h9 and h9 > h21 and h_rsi >= 40
    h1_bear = hclose < h9 and h9 < h21 and h_rsi <= 60
    bull = close > prior_high and close > op and close > e9 and e9 >= e9_prev and e9 >= e21 * 0.997 and vol_ratio >= MIN_VOLUME_RATIO and h1_bull
    bear = close < prior_low and close < op and close < e9 and e9 <= e9_prev and e9 <= e21 * 1.003 and vol_ratio >= MIN_VOLUME_RATIO and h1_bear
    if not bull and not bear: return None
    tr = []
    for i in range(max(1, len(b)-15), len(b)):
        tr.append(max(b[i][2]-b[i][3], abs(b[i][2]-b[i-1][4]), abs(b[i][3]-b[i-1][4])))
    atr_5m = sum(tr)/len(tr) if tr else 0
    return {
        "side": "C" if bull else "P", "direction": "BUY CALL" if bull else "BUY PUT",
        "price": close, "rsi": rv, "ema9": e9, "ema21": e21,
        "h1_close": hclose, "h1_ema9": h9, "h1_ema21": h21, "h1_rsi": h_rsi,
        "atr": atr_5m, "volume_ratio": vol_ratio, "candle_time": int(last[0]),
        "sources": src1 + "/" + src5 + "/" + srch1
    }

def pick_contract(payload, side, underlying):
    rows = payload.get("rows") or []
    expiry = choose_expiry(rows)
    if not expiry: raise RuntimeError("listed expiry missing")
    candidates = []
    rejects = {"quote":0,"liquidity":0,"otm":0,"spread":0,"premium":0,"greeks":0}
    now_ms = int(time.time() * 1000)
    for x in rows:
        name = str(x.get("instrument_name") or "")
        parts = name.split("-")
        row_expiry = str(x.get("expiry") or (parts[1] if len(parts) > 2 else expiry))
        expiry_rank = expiry_ms(row_expiry)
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
        if oi <= 0 or volume <= 0:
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
        if not delta_info or gamma <= 0:
            rejects["greeks"] += 1
            continue
        is_usd = any(k in str(payload.get("source","")).lower() for k in ("paradex","bybit","binance"))
        factor = 1 if is_usd else underlying
        bid_usd, ask_usd, mark_usd = bid*factor, ask*factor, mark*factor
        bid_inr, ask_inr, mark_inr = bid_usd*USD_INR, ask_usd*USD_INR, mark_usd*USD_INR
        if not (MIN_PREMIUM_INR <= ask_inr <= MAX_PREMIUM_INR and MIN_PREMIUM_INR <= mark_inr <= MAX_PREMIUM_INR):
            rejects["premium"] += 1
            continue
        candidates.append({
            "name": name, "strike": strike, "expiry": row_expiry, "expiry_rank": expiry_rank,
            "bid": bid_usd, "ask": ask_usd, "mark": mark_usd,
            "bid_inr": bid_inr, "ask_inr": ask_inr, "mark_inr": mark_inr,
            "oi": oi, "volume": volume, "spread": spread, "otm": otm,
            "delta": abs(float(delta_info["delta"])), "delta_source": delta_info["source"],
            "gamma": gamma,
        })
    if not candidates:
        print("OPTION FILTER REJECTIONS | "+payload.get("source", "unknown")+" | "+side+" | "+str(rejects))
        raise RuntimeError("No executable ₹1–₹100 option passed live quotes, OI/volume, 0.2–70% OTM, <=10% spread and Delta/Gamma checks")
    return min(candidates, key=lambda x: (x["expiry_rank"], abs(x["otm"]-1.0), x["spread"]))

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
            if "coinswitch" not in source.lower():
                print(coin + ": CoinSwitch PRO option quotes are not verified; external reference source " + (source or "unknown") + " suppressed; no Gamma Blast trade alert")
                continue
            side=trig["side"] if trig else None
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
                if not trig or s != side or not prev: continue
                age=(now-int(prev.get("ts",0)))/60000
                if age<=0 or age>20: continue
                prem_change=opt["mark"]/float(prev.get("mark") or opt["mark"])-1
                vol_delta=max(0,opt["volume"]-float(prev.get("volume") or 0))
                oi_delta=(opt["oi"]/float(prev.get("oi") or opt["oi"])-1) if float(prev.get("oi") or 0)>0 else 0
                if prem_change < MIN_PREMIUM_MOVE: continue
                if opt["spread"] > MAX_SPREAD or opt["oi"]<=0 or opt["volume"]<=0: continue
                # Rising traded volume confirms participation; OI is reported and monitored,
                # but not forced to rise because exchange OI snapshots may lag.
                if vol_delta <= 0: continue
                alert_key=key+"|"+trig["direction"]
                candle_stamp=str(trig["candle_time"])
                if state["alerts"].get(alert_key)==candle_stamp: continue
                entry=opt["ask"]
                risk_unit=trig["atr"]*opt["delta"]
                if risk_unit <= 0:
                    print(coin+": Delta-ATR risk unavailable; gamma entry skipped")
                    continue
                sl=max(0.0,entry-risk_unit)
                tp1,tp2,tp3=entry+1.5*risk_unit,entry+2.5*risk_unit,entry+4.0*risk_unit
                message=(
                    "💎 HERO ZERO / GAMMA BLAST — ₹1–₹100 PREMIUM\n"
                    f"Coin: {coin} | {trig['direction']}\nContract: {opt['name']}\n"
                    f"Underlying: {underlying:.2f} USD | Entry reference (ASK): ₹{opt['ask_inr']:.2f} estimated / {entry:.6f} USD\n"
                    f"Premium band: ₹{MIN_PREMIUM_INR:.0f}–₹{MAX_PREMIUM_INR:.0f} | Mark: ₹{opt['mark_inr']:.2f} | Bid: ₹{opt['bid_inr']:.2f} | Spread: {opt['spread']*100:.2f}%\n"
                    f"Premium momentum: +{prem_change*100:.1f}% in {age:.1f} min | OTM: {opt['otm']:.2f}%\n"
                    f"OI: {opt['oi']:.0f} | OI change since snapshot: {oi_delta*100:+.2f}% | Volume: {opt['volume']:.4g} | Volume change: +{vol_delta:.4g}\n"
                    f"Delta: {opt['delta']:.4f} ({opt['delta_source']}) | Gamma: {opt['gamma']:.6g}\n"
                    f"1m breakout volume: {trig['volume_ratio']:.2f}x | 5m RSI: {trig['rsi']:.1f} | 1H RSI: {trig['h1_rsi']:.1f}\n"
                    f"Risk: 1R = 5m ATR × Delta = {risk_unit:.4f} USD | SL: {sl:.4f} | TP1: {tp1:.4f} | TP2: {tp2:.4f} | TP3: {tp3:.4f} USD\n"
                    f"Sources: {trig['sources']} + {payload.get('source','unknown')}\n"
                    "₹ premium is estimated USD-to-INR equivalent, not verified CoinSwitch execution price or lot cost. 1H closed-candle direction confirmed; no order is placed."
                )
                telegram(message)
                state["alerts"][alert_key]=candle_stamp
                sent+=1
            if trig and side not in available_sides:
                print(coin+": "+trig["direction"]+" trigger found, but matching option side failed liquidity/quote filters")
            print(coin+": snapshot saved"+(" / trigger "+trig["direction"] if trig else " / no 1m breakout"))
        except Exception as e:
            print(coin+": GAMMA BLAST ERROR: "+str(e)[:220])
    save_state(state)
    print("Gamma Blast run complete; alerts sent:",sent)

if __name__=="__main__": main()
