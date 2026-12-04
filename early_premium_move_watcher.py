#!/usr/bin/env python3
"""Broad low-premium option movement watcher. Alert-only; no orders.
Tracks every quoted contract across expiries, not just the nearest OTM contract.
"""
import json, os, time
from options_strong_signals import OPTION_API, get_json, telegram

COINS=("BTC","ETH","BNB","ZEC")
STATE="state/early_premium_watch.json"
MAX_SPREAD_PCT=15.0
MAX_AGE_MIN=20
MIN_PREMIUM_CHANGE_PCT=15.0
LEVELS=(15,35,75,150,300)
MAX_CONTRACTS_PER_COIN=1500

def number(row,*keys):
    for key in keys:
        v=row.get(key)
        try:
            if v not in (None,""): return float(v)
        except (TypeError,ValueError): pass
    return 0.0

def load():
    try:
        with open(STATE,encoding="utf-8") as f:
            x=json.load(f)
        if not isinstance(x,dict): raise ValueError("state must be object")
        x.setdefault("contracts",{}); x.setdefault("sent_levels",{})
        return x
    except FileNotFoundError:
        return {"contracts":{},"sent_levels":{}}
    except Exception as e:
        raise RuntimeError("Cannot read watcher state safely: "+str(e))

def save(x):
    os.makedirs("state",exist_ok=True)
    tmp=STATE+".tmp"
    with open(tmp,"w",encoding="utf-8") as f: json.dump(x,f,indent=2,sort_keys=True)
    os.replace(tmp,STATE)

def side_of(row,name):
    t=str(row.get("option_type") or row.get("type") or "").upper()
    if t in ("C","CALL"): return "CALL"
    if t in ("P","PUT"): return "PUT"
    n=name.upper()
    return "CALL" if n.endswith(("-C","-CALL")) else "PUT" if n.endswith(("-P","-PUT")) else "UNKNOWN"

def main():
    state=load(); now=int(time.time()*1000); seen=0; alerts=0; errors=0
    for coin in COINS:
        try:
            payload=get_json(OPTION_API.format(coin=coin),timeout=25)
            rows=payload.get("rows")
            if not isinstance(rows,list) or not rows: raise RuntimeError("option rows missing/empty")
            for row in rows[:MAX_CONTRACTS_PER_COIN]:
                name=str(row.get("instrument_name") or row.get("symbol") or "")
                bid=number(row,"bid_price","best_bid","bid")
                ask=number(row,"ask_price","best_ask","ask")
                mark=number(row,"mark_price","mark","last_price","last")
                if not name or bid<=0 or ask<bid or ask<=0 or mark<=0: continue
                mid=(bid+ask)/2
                spread=(ask-bid)/mid*100 if mid>0 else 999
                if spread>MAX_SPREAD_PCT: continue
                key=coin+"|"+name
                old=state["contracts"].get(key,{})
                old_mark=number(old,"mark"); old_ts=int(old.get("ts") or 0)
                # Save every valid quote so the next run can compare this exact contract.
                state["contracts"][key]={"mark":mark,"bid":bid,"ask":ask,"spread_pct":spread,"ts":now,
                    "source":str(payload.get("source") or "options gateway")}
                seen+=1
                if old_mark<=0 or old_ts<=0: continue
                age=(now-old_ts)/60000
                if age<=0 or age>MAX_AGE_MIN: continue
                change=(mark/old_mark-1)*100
                if change<MIN_PREMIUM_CHANGE_PCT: continue
                level=max((v for v in LEVELS if change>=v),default=0)
                if not level: continue
                alert_key=key+"|"+str(level)
                if state["sent_levels"].get(alert_key)==str(now//300000): continue
                direction=side_of(row,name)
                msg=("🚨 EARLY OPTION PREMIUM MOVE — WATCH ALERT\n"
                    +f"Coin: {coin} | {direction}\nContract: {name}\n"
                    +f"Premium: {old_mark:.8g} → {mark:.8g} ({change:+.1f}% in {age:.1f} min)\n"
                    +f"Bid: {bid:.8g} | Ask: {ask:.8g} | Spread: {spread:.2f}%\n"
                    +f"Quote source: {payload.get('source') or 'options gateway'}\n"
                    +"यह EARLY WATCH है, BUY आदेश नहीं। Underlying दिशा, liquidity, expiry और live quote अलग से confirm करें। कोई order नहीं लगाया गया।")
                telegram(msg)
                state["sent_levels"][alert_key]=str(now//300000)
                alerts+=1
            print(f"{coin}: watched {seen} valid contracts so far")
        except Exception as exc:
            errors+=1; print(f"{coin}: watcher error: {str(exc)[:200]}")
    # Bound state size; retain recent observations and dedupe keys.
    if len(state["contracts"])>12000:
        state["contracts"]=dict(sorted(state["contracts"].items(),key=lambda kv:kv[1].get("ts",0),reverse=True)[:10000])
    if len(state["sent_levels"])>30000:
        state["sent_levels"]=dict(list(state["sent_levels"].items())[-20000:])
    save(state)
    print(f"Early premium watcher complete: contracts={seen}, alerts={alerts}, errors={errors}")
    if errors==len(COINS): raise SystemExit(1)

if __name__=="__main__": main()
