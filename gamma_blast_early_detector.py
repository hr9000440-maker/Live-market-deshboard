#!/usr/bin/env python3
"""Independent Gamma Blast early detector. Alert-only; never places orders.
Uses the existing public options gateway and Binance 1m spot candles.
A first run only seeds a baseline; later runs compare the same option contract.
"""
import json, os, sys, time
from datetime import datetime, timezone
from options_strong_signals import OPTION_API, get_json, telegram

COINS = ("BTC", "ETH", "BNB", "ZEC")
STATE_PATH = "state/gamma_blast_state.json"
MAX_SPREAD_PCT = 10.0
MIN_PREMIUM_JUMP_PCT = 8.0
MIN_UNDERLYING_MOVE_PCT = 0.18
MIN_DELTA_ABS = 0.05
MIN_VOLUME_RATIO = 1.20


def market_movement_sl(entry, underlying_atr, delta, premium_factor=1.0):
    """Convert underlying ATR × absolute option Delta into option premium quote units."""
    import math
    try:
        entry, underlying_atr = float(entry), float(underlying_atr)
        delta, premium_factor = abs(float(delta)), float(premium_factor)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(x) for x in (entry, underlying_atr, delta, premium_factor)):
        return None
    if entry <= 0 or underlying_atr <= 0 or not 0 < delta <= 1 or premium_factor <= 0:
        return None
    risk_unit = underlying_atr * delta * premium_factor
    if not math.isfinite(risk_unit) or not 0 < risk_unit < entry:
        return None
    stop = entry - risk_unit
    return stop if math.isfinite(stop) and stop > 0 else None

def num(row, *keys):
    for key in keys:
        value = row.get(key)
        try:
            if value not in (None, ""):
                return float(value)
        except (TypeError, ValueError):
            pass
    return 0.0

def contract_type(row, name):
    typ = str(row.get("option_type") or row.get("type") or "").upper()
    if typ in ("C", "CALL"): return "CALL"
    if typ in ("P", "PUT"): return "PUT"
    upper = name.upper()
    if upper.endswith("-C") or "CALL" in upper: return "CALL"
    if upper.endswith("-P") or "PUT" in upper: return "PUT"
    return ""


def underlying_move(coin):
    # Use completed 1m OHLC candles from multiple public spot feeds.
    sources = [
        ("KuCoin", "https://api.kucoin.com/api/v1/market/candles?symbol="+coin+"-USDT&type=1min", "kucoin"),
        ("Binance", "https://api.binance.com/api/v3/klines?symbol="+coin+"USDT&interval=1m&limit=20", "binance"),
        ("Binance data-api", "https://data-api.binance.vision/api/v3/klines?symbol="+coin+"USDT&interval=1m&limit=20", "binance"),
        ("Gate.io", "https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair="+coin+"_USDT&interval=1m&limit=20", "gate"),
    ]
    errors = []
    for source, url, fmt in sources:
        try:
            payload = get_json(url, timeout=15)
            raw = payload.get("data") if fmt == "kucoin" and isinstance(payload, dict) else payload
            if fmt == "kucoin" and (payload.get("code") != "200000" or not isinstance(raw, list)):
                raise RuntimeError("KuCoin candles unavailable")
            if not isinstance(raw, list):
                raise RuntimeError("candle response is not a list")
            bars = []
            for x in raw:
                if not isinstance(x, list):
                    continue
                try:
                    ts = int(float(x[0]))
                    if fmt == "kucoin":
                        op, close, high, low = float(x[1]), float(x[2]), float(x[3]), float(x[4])
                    elif fmt == "gate":
                        op, high, low, close = float(x[5]), float(x[3]), float(x[4]), float(x[2])
                    else:
                        op, high, low, close = float(x[1]), float(x[2]), float(x[3]), float(x[4])
                    if min(op, high, low, close) <= 0 or high < low:
                        continue
                    bars.append((ts, op, high, low, close))
                except (TypeError, ValueError, IndexError):
                    continue
            # Providers may return newest-first; sort before dropping the forming candle.
            bars.sort(key=lambda item: item[0])
            # Exclude the forming candle; use the last 14 completed true ranges.
            if len(bars) < 16:
                raise RuntimeError("not enough valid 1m OHLC candles")
            completed = bars[:-1]
            latest, base = completed[-1][4], completed[-6][4]
            if base <= 0:
                raise RuntimeError("invalid 1m reference close")
            true_ranges = []
            for i in range(1, len(completed)):
                _, _, high, low, _ = completed[i]
                prev_close = completed[i-1][4]
                true_ranges.append(max(high-low, abs(high-prev_close), abs(low-prev_close)))
            atr_values = true_ranges[-14:]
            atr = sum(atr_values) / len(atr_values) if atr_values else 0.0
            if atr <= 0:
                raise RuntimeError("1m ATR unavailable")
            print(coin + ": 1m data source=" + source + " | ATR=" + str(round(atr, 8)))
            return latest, (latest/base-1.0)*100.0, atr
        except Exception as exc:
            errors.append(source + ": " + str(exc)[:100])
    raise RuntimeError("1m underlying candles/ATR unavailable: " + " | ".join(errors))

def market_confirmation(coin, side):
    """Fail closed unless 1m direction and 15m EMA trend agree."""
    feeds = [
        ("Binance", "https://api.binance.com/api/v3/klines?symbol="+coin+"USDT&interval=1m&limit=3", "https://api.binance.com/api/v3/klines?symbol="+coin+"USDT&interval=15m&limit=30"),
        ("Binance data-api", "https://data-api.binance.vision/api/v3/klines?symbol="+coin+"USDT&interval=1m&limit=3", "https://data-api.binance.vision/api/v3/klines?symbol="+coin+"USDT&interval=15m&limit=30"),
    ]
    errors=[]
    for source, one_url, fifteen_url in feeds:
        try:
            one=get_json(one_url, timeout=12)
            fifteen=get_json(fifteen_url, timeout=12)
            if not isinstance(one,list) or len(one)<3 or not isinstance(fifteen,list) or len(fifteen)<23:
                raise RuntimeError("confirmation candles insufficient")
            last=float(one[-2][4]); prev=float(one[-3][4])
            one_move=(last/prev-1.0)*100.0 if prev>0 else 0.0
            closes=[float(x[4]) for x in fifteen[:-1] if len(x)>=5]
            if len(closes)<22 or min(closes[-22:])<=0:
                raise RuntimeError("15m EMA history insufficient")
            def ema_value(values, period):
                alpha=2.0/(period+1.0); value=values[0]
                for item in values[1:]:
                    value=alpha*item+(1-alpha)*value
                return value
            e9=ema_value(closes[-25:],9); e21=ema_value(closes[-25:],21)
            one_ok=(one_move>0 if side=="CALL" else one_move<0)
            trend_ok=(e9>e21 if side=="CALL" else e9<e21)
            return {"one_min_move":one_move,"ema9_15m":e9,"ema21_15m":e21,
                    "one_min_ok":one_ok,"trend_15m_ok":trend_ok,"source":source}
        except Exception as exc:
            errors.append(source+": "+str(exc)[:100])
    raise RuntimeError("1m/15m confirmation unavailable: "+" | ".join(errors))


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            state=json.load(f)
        if not isinstance(state, dict): raise ValueError("state is not object")
        return state
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise RuntimeError("Gamma state read failed; refusing overwrite: "+str(exc))

def save_state(state):
    os.makedirs("state", exist_ok=True)
    tmp=STATE_PATH+".tmp"
    with open(tmp,"w",encoding="utf-8") as f: json.dump(state,f,ensure_ascii=False,indent=2)
    os.replace(tmp,STATE_PATH)

def main():
    state=load_state()
    now=int(time.time())
    updates={}
    alerts=0
    errors=0
    for coin in COINS:
        try:
            payload=get_json(OPTION_API.format(coin=coin),timeout=25)
            rows=payload.get("rows")
            if not isinstance(rows,list) or not rows: raise RuntimeError("option gateway rows missing")
            spot, spot_move, spot_atr=underlying_move(coin)
            candidates=[]
            for row in rows:
                name=str(row.get("instrument_name") or row.get("symbol") or "")
                side=contract_type(row,name)
                bid=num(row,"bid_price","best_bid","bid")
                ask=num(row,"ask_price","best_ask","ask")
                mark=num(row,"mark_price","mark","last_price","last")
                if not name or not side or bid<=0 or ask<bid or mark<=0: continue
                mid=(bid+ask)/2
                spread=(ask-bid)/mid*100 if mid else 999
                if spread>MAX_SPREAD_PCT: continue
                expiry=str(row.get("expiry") or (name.split("-")[1] if len(name.split("-"))>2 else ""))
                strike=num(row,"strike")
                if not strike:
                    try: strike=float(name.split("-")[-2])
                    except Exception: continue
                # Avoid illiquid stale contracts and prefer near-ATM options.
                oi=num(row,"open_interest","oi")
                vol=num(row,"volume","volume_24h","volume24h")
                if oi<=0 and vol<=0: continue
                greeks=row.get("greeks") if isinstance(row.get("greeks"),dict) else {}
                delta=num(row,"delta") or num(greeks,"delta")
                gamma=num(row,"gamma") or num(greeks,"gamma")
                iv=num(row,"mark_iv","markIV","implied_volatility","iv") or num(greeks,"iv")
                key=coin+"|"+name
                prev=state.get(key,{})
                old_mark=num(prev,"mark")
                premium_change=(mark/old_mark-1)*100 if old_mark>0 else None
                old_oi=num(prev,"oi")
                old_vol=num(prev,"vol")
                oi_change=((oi-old_oi)/old_oi*100) if old_oi>0 and oi>0 else None
                vol_ratio=(vol/old_vol) if old_vol>0 and vol>0 else None
                candidates.append((abs(strike-spot), {
                    "key":key,"name":name,"side":side,"strike":strike,"expiry":expiry,
                    "bid":bid,"ask":ask,"mark":mark,"spread":spread,"oi":oi,"vol":vol,
                    "delta":delta,"gamma":gamma,"iv":iv,"premium_change":premium_change,
                    "oi_change":oi_change,"vol_ratio":vol_ratio,"old_mark":old_mark
                }))
            if not candidates: raise RuntimeError("no liquid CALL/PUT option quotes passed spread/OI/volume checks")
            # Evaluate the nearest-ATM CALL and PUT separately.
            chosen=[]
            for side in ("CALL","PUT"):
                same=[x[1] for x in candidates if x[1]["side"]==side]
                if same: chosen.append(min(same,key=lambda x:abs(x["strike"]-spot)))
            if not chosen: raise RuntimeError("near-ATM CALL/PUT quotes unavailable")
            for q in chosen:
                updates[q["key"]]={"mark":q["mark"],"bid":q["bid"],"ask":q["ask"],"oi":q["oi"],"vol":q["vol"],"time":now}
                change=q["premium_change"]
                # Premium expansion alone is never directional proof.
                direction_ok=(spot_move>MIN_UNDERLYING_MOVE_PCT if q["side"]=="CALL" else spot_move < -MIN_UNDERLYING_MOVE_PCT)
                premium_ok=(change is not None and change>=MIN_PREMIUM_JUMP_PCT)
                volume_ok=(q["vol_ratio"] is not None and q["vol_ratio"]>=MIN_VOLUME_RATIO)
                delta_ok=(abs(q["delta"])>=MIN_DELTA_ABS and (q["delta"]>0 if q["side"]=="CALL" else q["delta"]<0))
                gamma_ok=(q["gamma"]>0)
                confirmation=market_confirmation(coin,q["side"])
                # Require spot move, 1m direction, 15m trend and valid signed Greeks.
                if premium_ok and direction_ok and volume_ok and delta_ok and gamma_ok and confirmation["one_min_ok"] and confirmation["trend_15m_ok"]:
                    stamp=str(int(now/300))
                    dedupe="sent|"+q["key"]
                    if state.get(dedupe)==stamp: continue
                    # /api/options/<coin> normalizes every provider's option premium
                    # into underlying-coin units (Deribit native coin premium; other
                    # providers are divided by their index/underlying in app.py).
                    # Therefore convert BOTH premium and underlying ATR to USD with spot.
                    premium_factor = spot
                    entry = q["ask"] * premium_factor
                    sl = market_movement_sl(entry, spot_atr, q["delta"], premium_factor)
                    if sl is None:
                        print(coin+": market ATR × Delta SL unavailable/invalid for "+q["name"]+"; alert safely skipped")
                        continue
                    # Keep existing Gamma Blast targets unchanged; only replace fixed -25% SL.
                    tp1, tp2, tp3=entry*1.25,entry*1.50,entry*1.75
                    msg=(
                        "⚡ GAMMA BLAST EARLY ALERT — "+coin+"\n"
                        +("STRONG BUY CALL" if q["side"]=="CALL" else "STRONG BUY PUT")+"\n"
                        +"Contract: "+q["name"]+"\n"
                        +f"Underlying: {spot:.2f} USD | 5m move: {spot_move:+.2f}%\n"
                        +f"Premium: {q['mark']*premium_factor:.4f} USD | Previous: {q['old_mark']*premium_factor:.4f} USD | Change: {change:+.2f}%\n"
                        +f"Bid: {q['bid']*premium_factor:.4f} USD | Ask/Entry: {entry:.4f} USD | Spread: {q['spread']:.2f}%\n"
                        +f"OI: {q['oi']:.2f} | OI change: {q['oi_change'] if q['oi_change'] is not None else 'N/A'}\n"
                        +f"Volume: {q['vol']:.2f} | Volume ratio: {q['vol_ratio'] if q['vol_ratio'] is not None else 'N/A'}\n"
                        +f"Delta: {q['delta'] if q['delta'] else 'N/A'} | Gamma: {q['gamma'] if q['gamma'] else 'N/A'} | IV: {q['iv'] if q['iv'] else 'N/A'}\n"
                        +f"Market SL (1m ATR × |Delta|): {sl:.4f} USD | ATR: {spot_atr:.6f} | Delta: {q['delta']:.4f} | TP1: {tp1:.4f} | TP2: {tp2:.4f} | TP3: {tp3:.4f} USD\n"
                        +"Quote source: "+str(payload.get("source") or "existing public options gateway")+"\n"
                        +"Independent early detector; alert only, no automatic order. Premium feed is not verified as CoinSwitch."
                    )
                    telegram(msg)
                    audit_events = state.setdefault("__audit_events__", [])
                    audit_events.append({
                        "id": dedupe + "|" + stamp, "source": "GAMMA_BLAST",
                        "coin": coin, "contract": q["name"],
                        "direction": "BUY CALL" if q["side"] == "CALL" else "BUY PUT", "signal_time": int(now * 1000),
                        "sent_at": int(time.time() * 1000),
                        "underlying_entry": float(spot),
                        "option_entry": float(entry), "option_sl": float(sl),
                        "option_targets": [float(tp1), float(tp2), float(tp3)],
                        "underlying_sl": None, "underlying_targets": []
                    })
                    audit_events[:] = audit_events[-500:]
                    state[dedupe]=stamp
                    alerts+=1
            print(coin+": checked "+str(len(chosen))+" near-ATM contracts")
        except Exception as exc:
            reason = str(exc)
            # A coin with no liquid/live option quote is a normal no-signal
            # outcome, not a broken workflow. Keep strict liquidity filters.
            if "no liquid CALL/PUT option quotes passed spread/OI/volume checks" in reason:
                print(coin + ": no eligible liquid option quote; safely skipped")
                continue
            errors+=1
            print(coin+": ERROR: "+reason,file=sys.stderr)
    state.update(updates)
    save_state(state)
    print("Gamma Blast complete; alerts="+str(alerts)+" errors="+str(errors))
    if errors: raise SystemExit(1)

if __name__=="__main__": main()
