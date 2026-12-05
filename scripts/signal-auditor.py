#!/usr/bin/env python3
"""Independent market-move auditor. Never places orders."""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone

EVENT_SOURCES = [
    ("ZERO_HERO", "state/jackpot_early_signals.json"),
    ("GAMMA_BLAST", "state/gamma_blast_state.json"),
]
STATE_PATH = "state/signal_audit.json"
COINS = ("BTC", "ETH", "BNB", "ZEC")
HORIZONS = (15, 30, 60)
MOVE_STATE_KEY = "market_moves"
MOVE_BODY_THRESHOLD_PCT = 0.75
MOVE_RANGE_THRESHOLD_PCT = 1.20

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
            ms={"1m":60000,"5m":300000,"15m":900000,"1h":3600000}[interval]
            rows=[]
            now=int(time.time()*1000)
            for x in raw:
                t=int(x[0]); o=float(x[1]); h=float(x[2]); l=float(x[3]); c=float(x[4]); v=float(x[5])
                if t+ms<=now and h>0 and l>0 and c>0:
                    rows.append({"t":t,"o":o,"h":h,"l":l,"c":c,"v":v})
            if rows: return rows
            raise RuntimeError("no completed candles")
        except Exception as exc: errors.append(str(exc)[:100])
    raise RuntimeError(coin+" "+interval+" candles unavailable: "+" | ".join(errors))

def ema_value(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1)
    value = float(values[0])
    for item in values[1:]:
        value = float(item) * alpha + value * (1 - alpha)
    return value


def rsi_value(values, period=14):
    if len(values) <= period:
        return None
    gains = [max(float(values[i])-float(values[i-1]), 0.0) for i in range(1, len(values))]
    losses = [max(float(values[i-1])-float(values[i]), 0.0) for i in range(1, len(values))]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain*(period-1)+gains[i])/period
        avg_loss = (avg_loss*(period-1)+losses[i])/period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - 100.0/(1.0+avg_gain/avg_loss)


def pro_1h_diagnostics(rows, expected_side=None):
    """Explain observable PRO 1H gates using completed OHLC indicators."""
    if len(rows) < 220:
        return {"ready": False, "reason": "EMA200 history unavailable"}
    closes = [x["c"] for x in rows]
    close = closes[-1]
    e9, e21, e50, e200 = [ema_value(closes, p) for p in (9,21,50,200)]
    rv = rsi_value(closes,14)
    macd_line = ema_value(closes,12) - ema_value(closes,26)
    # MACD signal is calculated from the full MACD line series.
    fast, slow = [], []
    for i in range(len(closes)):
        fast.append(ema_value(closes[:i+1],12))
        slow.append(ema_value(closes[:i+1],26))
    line = [a-b for a,b in zip(fast,slow) if a is not None and b is not None]
    signal = ema_value(line,9) if len(line) >= 9 else None
    buy = close > e9 > e21 > e50 > e200 and rv is not None and rv > 50 and signal is not None and macd_line > signal
    sell = close < e9 < e21 < e50 < e200 and rv is not None and rv < 50 and signal is not None and macd_line < signal
    adx = adx_value(rows,14)
    st = supertrend_value(rows,10,3.0)
    expected = str(expected_side or "").upper()
    failed=[]
    if expected in ("BUY", "BUY / LONG", "LONG"):
        if not (close > e9 > e21 > e50 > e200): failed.append("BUY EMA stack fail")
        if rv is None or rv <= 50: failed.append("BUY RSI confirmation fail")
        if signal is None or macd_line <= signal: failed.append("BUY MACD confirmation fail")
        if adx is None or adx["adx"] <= 25: failed.append("BUY ADX14 not above 25")
        if st is None or st["direction"] != "BUY": failed.append("BUY Supertrend(3,10) not bullish")
        expected_core = bool(buy and adx is not None and adx["adx"] > 25 and st is not None and st["direction"] == "BUY")
        alignment = "BUY"
    elif expected in ("SELL", "SELL / SHORT", "SHORT"):
        if not (close < e9 < e21 < e50 < e200): failed.append("SELL EMA stack fail")
        if rv is None or rv >= 50: failed.append("SELL RSI confirmation fail")
        if signal is None or macd_line >= signal: failed.append("SELL MACD confirmation fail")
        if adx is None or adx["adx"] <= 25: failed.append("SELL ADX14 not above 25")
        if st is None or st["direction"] != "SELL": failed.append("SELL Supertrend(3,10) not bearish")
        expected_core = bool(sell and adx is not None and adx["adx"] > 25 and st is not None and st["direction"] == "SELL")
        alignment = "SELL"
    else:
        if not (close > e9 > e21 > e50 > e200): failed.append("BUY EMA stack fail")
        if not (close < e9 < e21 < e50 < e200): failed.append("SELL EMA stack fail")
        if rv is None or rv == 50: failed.append("RSI direction neutral")
        if signal is None or macd_line == signal: failed.append("MACD confirmation unavailable/flat")
        expected_core = None
        alignment = None
    return {"ready": True, "close": close, "ema9": e9, "ema21": e21, "ema50": e50,
            "ema200": e200, "rsi14": round(rv,2) if rv is not None else None,
            "macd": macd_line, "macd_signal": signal, "buy_core": bool(buy),
            "sell_core": bool(sell), "adx14": round(adx["adx"],2) if adx else None,
            "plus_di14": round(adx["plus_di"],2) if adx else None,
            "minus_di14": round(adx["minus_di"],2) if adx else None,
            "supertrend_direction": st["direction"] if st else None,
            "supertrend_line": st["line"] if st else None, "expected_side": alignment,
            "expected_core_pass": expected_core, "observable_failures": failed,
            "note": "Independent Wilder ADX14 and standard Supertrend(3,10) estimates from completed 1H OHLC; verify against the exact TradingView feed/settings."}



def adx_value(rows, period=14):
    """Wilder ADX from completed OHLC candles."""
    if len(rows) < period * 2 + 1:
        return None
    trs=[]; plus_dm=[]; minus_dm=[]
    for i in range(1,len(rows)):
        cur,prev=rows[i],rows[i-1]
        up=float(cur["h"])-float(prev["h"])
        down=float(prev["l"])-float(cur["l"])
        trs.append(max(float(cur["h"])-float(cur["l"]), abs(float(cur["h"])-float(prev["c"])), abs(float(cur["l"])-float(prev["c"]))))
        plus_dm.append(up if up>down and up>0 else 0.0)
        minus_dm.append(down if down>up and down>0 else 0.0)
    tr=sum(trs[:period]); plus=sum(plus_dm[:period]); minus=sum(minus_dm[:period])
    dx=[]; pdi=mdi=0.0
    for i in range(period-1,len(trs)):
        if i>period-1:
            tr=tr-tr/period+trs[i]
            plus=plus-plus/period+plus_dm[i]
            minus=minus-minus/period+minus_dm[i]
        pdi=100.0*plus/tr if tr else 0.0
        mdi=100.0*minus/tr if tr else 0.0
        dx.append(100.0*abs(pdi-mdi)/(pdi+mdi) if pdi+mdi else 0.0)
    if len(dx)<period: return None
    adx=sum(dx[:period])/period
    for value in dx[period:]:
        adx=(adx*(period-1)+value)/period
    return {"adx":adx,"plus_di":pdi,"minus_di":mdi}


def supertrend_value(rows, period=10, multiplier=3.0):
    """Standard ATR-band Supertrend from completed OHLC candles."""
    if len(rows)<period+2: return None
    trs=[0.0]
    for i in range(1,len(rows)):
        cur,prev=rows[i],rows[i-1]
        trs.append(max(float(cur["h"])-float(cur["l"]), abs(float(cur["h"])-float(prev["c"])), abs(float(cur["l"])-float(prev["c"]))))
    atr=sum(trs[1:period+1])/period
    final_upper=final_lower=None
    trend=1
    line=None
    for i in range(period,len(rows)):
        if i>period:
            atr=(atr*(period-1)+trs[i])/period
        mid=(float(rows[i]["h"])+float(rows[i]["l"]))/2.0
        basic_upper=mid+multiplier*atr
        basic_lower=mid-multiplier*atr
        prev_close=float(rows[i-1]["c"])
        if final_upper is None:
            final_upper,final_lower=basic_upper,basic_lower
        else:
            final_upper=basic_upper if basic_upper<final_upper or prev_close>final_upper else final_upper
            final_lower=basic_lower if basic_lower>final_lower or prev_close<final_lower else final_lower
        close=float(rows[i]["c"])
        if trend==1 and close<final_lower: trend=-1
        elif trend==-1 and close>final_upper: trend=1
        line=final_lower if trend==1 else final_upper
    return {"direction":"BUY" if trend==1 else "SELL","line":line,"atr":atr}


def detect_missed_moves(state, market):
    """Flag unusually large completed 15m moves and compare them with recorded same-direction signals."""
    moves = state.setdefault(MOVE_STATE_KEY, {})
    performance = read_json("state/performance.json", {"trades": []})
    trades = performance.get("trades", []) if isinstance(performance,dict) else []
    new_alerts=[]
    for coin in COINS:
        if coin not in market or "1h" not in market[coin]:
            continue
        hourly_rows = market[coin]["1h"]
        for candle in market[coin].get("15m", []):
            if candle["c"] <= 0 or candle["o"] <= 0:
                continue
            body_pct = (candle["c"]/candle["o"]-1.0)*100.0
            range_pct = (candle["h"]/candle["l"]-1.0)*100.0 if candle["l"] > 0 else 0.0
            # A large wick/range alone is not a directional move. Require a
            # meaningful candle body to avoid alerts for near-zero closes.
            if abs(body_pct) < MOVE_BODY_THRESHOLD_PCT:
                continue
            move_id = f"{coin}:{candle['t']}"
            if move_id in moves:
                old_diag = moves[move_id].get("pro_1h", {})
                if "adx14" not in old_diag or "supertrend_direction" not in old_diag:
                    prior_side = "BUY / LONG" if body_pct > 0 else "SELL / SHORT"
                    prior_close_ms = candle["t"] + 15*60*1000
                    prior_h1 = [row for row in hourly_rows if row["t"] + 60*60*1000 <= prior_close_ms]
                    refreshed = pro_1h_diagnostics(prior_h1, prior_side)
                    refreshed["as_of_utc"] = datetime.fromtimestamp(prior_close_ms/1000, timezone.utc).isoformat()
                    refreshed["hourly_candle_close_utc"] = (
                        datetime.fromtimestamp(prior_h1[-1]["t"]/1000 + 3600, timezone.utc).isoformat()
                        if prior_h1 else None
                    )
                    moves[move_id]["pro_1h"] = refreshed
                    moves[move_id]["diagnostics_refreshed_at"] = datetime.now(timezone.utc).isoformat()
                continue
            side = "BUY / LONG" if body_pct > 0 else "SELL / SHORT"
            close_ms = candle["t"] + 15*60*1000
            # Compare against the last fully closed 1H candle available at
            # this 15m candle's close. Never reuse today's/latest 1H state for
            # historical 15m moves that happened hours earlier.
            h1_asof = [row for row in hourly_rows if row["t"] + 60*60*1000 <= close_ms]
            diag = pro_1h_diagnostics(h1_asof, side)
            diag["as_of_utc"] = datetime.fromtimestamp(close_ms/1000, timezone.utc).isoformat()
            diag["hourly_candle_close_utc"] = (
                datetime.fromtimestamp(h1_asof[-1]["t"]/1000 + 3600, timezone.utc).isoformat()
                if h1_asof else None
            )
            matching = []
            for trade in trades:
                try:
                    if str(trade.get("coin","")).upper()!=coin:
                        continue
                    ts=int(trade.get("candleTime") or 0)
                    if abs(ts-candle["t"]) <= 60*60*1000 and str(trade.get("side","")).upper()==side:
                        matching.append(trade)
                except (TypeError,ValueError):
                    continue
            status = "SIGNAL_FOUND" if matching else "MISSED_MOVE_NO_MATCHING_SIGNAL"
            record={"coin":coin,"candle_time":candle["t"],"close_time":close_ms,
                    "direction":side,"body_move_pct":round(body_pct,3),
                    "range_pct":round(range_pct,3),"close":candle["c"],
                    "status":status,"pro_1h":diag,
                    "detected_at":datetime.now(timezone.utc).isoformat()}
            moves[move_id]=record
            if status=="MISSED_MOVE_NO_MATCHING_SIGNAL":
                fails=", ".join(diag.get("observable_failures") or []) or diag.get("reason") or "Observable EMA/RSI/MACD core passed or not available"
                new_alerts.append(
                    f"⚠️ MISSED MARKET MOVE — {coin}\n"
                    f"15m move: {body_pct:+.2f}% | range: {range_pct:.2f}%\n"
                    f"Direction: {side} | candle close UTC: {datetime.fromtimestamp(close_ms/1000,timezone.utc).isoformat()}\n"
                    f"PRO 1H {side.split(' / ')[0]} check: {'conditions pass' if diag.get('expected_core_pass') else 'conditions not aligned' if diag.get('ready') else '1H history unavailable'}\n"
                    f"Visible blockers: {fails}\n"
                    f"ADX14: {diag.get('adx14', '—')} | +DI/-DI: {diag.get('plus_di14', '—')}/{diag.get('minus_di14', '—')} | Supertrend(3,10): {diag.get('supertrend_direction', '—')} | line: {diag.get('supertrend_line', '—')}\n"
                    f"{diag.get('note','')}\n"
                    "यह missed-move audit है, नया trade signal नहीं। कोई order नहीं लगाया गया।"
                )
    # Keep the audit file bounded; retain latest 2,000 15m move records.
    if len(moves)>2000:
        ordered=sorted(moves.items(), key=lambda item:int(item[1].get("candle_time",0)))
        for key,_ in ordered[:-2000]:
            moves.pop(key,None)
    return new_alerts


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

    fast_pass = os.getenv("AUDIT_FAST_PASS", "").strip().lower() in ("1", "true", "yes")
    market={}
    errors=[]
    intervals = ("1m",) if fast_pass else ("1m","5m","15m","1h")
    for coin in COINS:
        market[coin]={}
        for iv in intervals:
            try:
                market[coin][iv]=candles(coin,iv)
            except Exception as exc:
                errors.append(str(exc))
                print("DATA ERROR:",exc)

    # Expensive 15m missed-move scan runs on full passes only.
    missed_move_alerts = [] if fast_pass else detect_missed_moves(state, market)
    for alert in missed_move_alerts:
        print(alert)
        send_telegram(alert)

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
            for iv in (("1m",) if fast_pass else ("1m","5m","15m")):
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
    print("Signal auditor run complete; mode:", "fast 1m monitor" if fast_pass else "full audit")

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
