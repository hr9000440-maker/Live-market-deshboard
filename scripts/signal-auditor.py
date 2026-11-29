#!/usr/bin/env python3
"""Independent alert auditor for Zero Hero and Gamma Blast. Never places orders."""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone

EVENT_SOURCES = [
    ("ZERO_HERO", "state/jackpot_early_signals.json"),
    ("GAMMA_BLAST", "state/gamma_blast_state.json"),
]
STATE_PATH = "state/signal_audit.json"
COINS = ("BTC", "ETH", "BNB", "ZEC")
HORIZONS = (15, 30, 60)

def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
        return value
    except FileNotFoundError:
        return default
    except Exception as exc:
        raise RuntimeError("Cannot safely read " + path + ": " + str(exc))

def save_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)

def candles(coin, interval):
    urls = [
        "https://api.binance.com/api/v3/klines?symbol="+coin+"USDT&interval="+interval+"&limit=1000",
        "https://data-api.binance.vision/api/v3/klines?symbol="+coin+"USDT&interval="+interval+"&limit=1000",
    ]
    errors=[]
    for url in urls:
        try:
            req=urllib.request.Request(url, headers={"User-Agent":"signal-auditor/1.0"})
            with urllib.request.urlopen(req, timeout=15) as response:
                raw=json.loads(response.read().decode("utf-8"))
            if not isinstance(raw,list): raise RuntimeError("invalid candle response")
            ms={"1m":60000,"5m":300000,"15m":900000}[interval]
            rows=[]
            now=int(time.time()*1000)
            for x in raw:
                t=int(x[0]); h=float(x[2]); l=float(x[3]); c=float(x[4])
                if t+ms<=now and h>0 and l>0 and c>0:
                    rows.append({"t":t,"h":h,"l":l,"c":c})
            if rows: return rows
            raise RuntimeError("no completed candles")
        except Exception as exc: errors.append(str(exc)[:100])
    raise RuntimeError(coin+" "+interval+" candles unavailable: "+" | ".join(errors))

def direction_ok(direction, entry, price):
    bullish = "CALL" in str(direction).upper()
    return price >= entry if bullish else price <= entry

def collect_events():
    events=[]
    for source,path in EVENT_SOURCES:
        data=read_json(path,{})
        rows=data.get("__audit_events__",[]) if isinstance(data,dict) else []
        for event in rows:
            if isinstance(event,dict) and event.get("id"):
                item=dict(event)
                item.setdefault("source",source)
                events.append(item)
    unique={}
    for e in events: unique[str(e["id"])]=e
    return list(unique.values())

def main():
    state=read_json(STATE_PATH,{"events":{},"reported_batches":0})
    if not isinstance(state,dict) or not isinstance(state.get("events",{}),dict):
        raise RuntimeError("Audit state schema invalid; refusing to reset")
    events=collect_events()
    known=state["events"]
    added=0
    for e in events:
        key=str(e["id"])
        if key not in known:
            known[key]={
                "source":e.get("source"),"coin":e.get("coin"),"contract":e.get("contract"),
                "direction":e.get("direction"),"signal_time":int(e.get("signal_time") or e.get("sent_at") or 0),
                "entry":float(e.get("underlying_entry") or 0),
                "option_entry":e.get("option_entry"),"underlying_sl":e.get("underlying_sl"),
                "underlying_targets":e.get("underlying_targets") or [],
                "option_sl":e.get("option_sl"),"option_targets":e.get("option_targets") or [],
                "created_at":datetime.now(timezone.utc).isoformat(),"checks":{},
                "status":"TRACKING"
            }
            added+=1

    market={}
    errors=[]
    for coin in COINS:
        try:
            market[coin]={iv:candles(coin,iv) for iv in ("1m","5m","15m")}
        except Exception as exc:
            errors.append(str(exc))
            print("DATA ERROR:",exc)

    updates=[]
    for key,event in known.items():
        if event.get("status")=="COMPLETE": continue
        coin=event.get("coin")
        if coin not in market: continue
        start=int(event.get("signal_time") or 0)
        entry=float(event.get("entry") or 0)
        if start<=0 or entry<=0: continue
        m1=[x for x in market[coin]["1m"] if x["t"]>=start]
        if not m1: continue

        # For Zero Hero, compare underlying invalidation and ATR targets on 1m candles.
        stop=event.get("underlying_sl")
        targets=event.get("underlying_targets") or []
        if stop is not None and targets and not event.get("first_hit"):
            bullish="CALL" in str(event.get("direction","")).upper()
            for row in m1:
                stop_hit=row["l"]<=float(stop) if bullish else row["h"]>=float(stop)
                target_hit=any(row["h"]>=float(t) for t in targets) if bullish else any(row["l"]<=float(t) for t in targets)
                if stop_hit:
                    event["first_hit"]={"result":"UNDERLYING SL FIRST","time":row["t"]}
                    break
                if target_hit:
                    event["first_hit"]={"result":"UNDERLYING TARGET FIRST","time":row["t"]}
                    break

        # Record 15/30/60 minute directional closes from each candle timeframe.
        for horizon in HORIZONS:
            for iv in ("1m","5m","15m"):
                label=str(horizon)+"m_"+iv
                if label in event["checks"]: continue
                due=start+horizon*60000
                rows=[x for x in market[coin][iv] if x["t"]+{"1m":60000,"5m":300000,"15m":900000}[iv]>=due]
                if rows:
                    row=rows[0]
                    if row["t"]+{"1m":60000,"5m":300000,"15m":900000}[iv] <= int(time.time()*1000):
                        close=float(row["c"])
                        event["checks"][label]={
                            "close":close,"move_pct":(close/entry-1)*100,
                            "direction_correct":direction_ok(event.get("direction"),entry,close),
                            "candle_time":row["t"]
                        }
        if len(event["checks"])>=len(HORIZONS)*3:
            event["status"]="COMPLETE"
            event["completed_at"]=datetime.now(timezone.utc).isoformat()
            updates.append(event)

    completed=[(k,v) for k,v in known.items() if v.get("status")=="COMPLETE" and not v.get("reported")]
    reports=[]
    if len(completed)>=10:
        batch=completed[:10]
        good=sum(1 for _,e in batch if e.get("checks",{}).get("60m_15m",{}).get("direction_correct"))
        reports.append("📋 SIGNAL AUDIT — 10 completed alerts\n"
            +"\n".join(f"{e.get('source')} {e.get('coin')} {e.get('direction')} {e.get('contract')} | 60m/15m direction: "+("RIGHT" if e.get('checks',{}).get('60m_15m',{}).get('direction_correct') else "WRONG/NO DATA")+
              (" | "+e.get("first_hit",{}).get("result","No underlying SL/TP level") if e.get("first_hit") else "") for _,e in batch)
            +f"\n60m/15m direction score: {good}/10. Underlying movement only; option premium SL/TP is not independently verified by historical option ticks.")
        for _,e in batch: e["reported"]=True
        state["reported_batches"]=int(state.get("reported_batches",0))+1

    # Report new/ongoing status even before a 10-signal batch.
    if added:
        print("New audit events imported:",added)
    print("Audit totals:",len(known),"completed:",sum(1 for e in known.values() if e.get("status")=="COMPLETE"),
          "tracking:",sum(1 for e in known.values() if e.get("status")=="TRACKING"))
    for report in reports:
        send_telegram(report)
    state["updated_at"]=datetime.now(timezone.utc).isoformat()
    state["last_data_errors"]=errors[-12:]
    save_json(STATE_PATH,state)
    if errors:
        print("Some coin feeds unavailable; those audits remain pending.")
    print("Signal auditor run complete.")

def send_telegram(message):
    names=("TELEGRAM_BOT_TOKEN","TELEGRAMBOTTOKAN","TELEGRAM_BOT_TOKAN","TELEGRAM_BOT_FATHER")
    tokens=list(dict.fromkeys(os.getenv(n,"").strip() for n in names if os.getenv(n,"").strip()))
    chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not tokens or not chat:
        print("Telegram secrets unavailable; report retained in audit state/log.")
        return
    import urllib.parse
    for token in tokens:
        try:
            data=urllib.parse.urlencode({"chat_id":chat,"text":message}).encode()
            req=urllib.request.Request("https://api.telegram.org/bot"+token+"/sendMessage",data=data)
            with urllib.request.urlopen(req,timeout=15) as response:
                if json.loads(response.read().decode()).get("ok"): return
        except Exception as exc:
            print("Telegram report delivery attempt failed:",str(exc)[:100])
    print("Telegram report not delivered; audit state remains saved.")

if __name__=="__main__":
    main()
