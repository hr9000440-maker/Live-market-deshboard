#!/usr/bin/env python3
"""Read-only paper evaluation of five community-indicator-style signals.
These are transparent formula approximations, NOT the authors' original Pine scripts.
No orders, no changes to production signal thresholds or SL/TP.
"""
import json, math, os, urllib.request
from datetime import datetime, timezone

SYMBOLS = ("BTCUSDT", "ETHUSDT")
INTERVAL = "1h"
LIMIT = 1000
HORIZON = 12  # evaluate direction over next 12 closed hourly candles
REPORT = "reports/community-indicator-paper-latest.json"
MD = "reports/community-indicator-paper-latest.md"


def fetch(symbol):
    url = f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval={INTERVAL}&limit={LIMIT}"
    req = urllib.request.Request(url, headers={"User-Agent": "LiveMarketDashboard-PaperLab/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        rows = json.loads(r.read().decode())
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    rows = [x for x in rows if int(x[6]) < now]
    if len(rows) < 250:
        raise RuntimeError(f"{symbol}: insufficient closed candles ({len(rows)})")
    return [{"t":int(x[0]),"o":float(x[1]),"h":float(x[2]),"l":float(x[3]),"c":float(x[4]),"v":float(x[5])} for x in rows]


def ema(a, n):
    out=[None]*len(a); k=2/(n+1); s=None
    for i,x in enumerate(a):
        s=x if s is None else x*k+s*(1-k); out[i]=s
    return out


def rsi(a,n=14):
    out=[None]*len(a); ag=al=None
    for i in range(1,len(a)):
        g=max(a[i]-a[i-1],0); loss=max(a[i-1]-a[i],0)
        if i==n:
            ag=sum(max(a[j]-a[j-1],0) for j in range(1,n+1))/n
            al=sum(max(a[j-1]-a[j],0) for j in range(1,n+1))/n
        elif i>n:
            ag=(ag*(n-1)+g)/n; al=(al*(n-1)+loss)/n
        if i>=n: out[i]=100 if al==0 else 100-100/(1+ag/al)
    return out


def atr(rows,n=14):
    out=[None]*len(rows); vals=[]
    for i,x in enumerate(rows):
        tr=x["h"]-x["l"] if i==0 else max(x["h"]-x["l"],abs(x["h"]-rows[i-1]["c"]),abs(x["l"]-rows[i-1]["c"]))
        vals.append(tr)
        if i==n-1: out[i]=sum(vals[-n:])/n
        elif i>=n: out[i]=(out[i-1]*(n-1)+tr)/n
    return out


def calc(rows):
    c=[x["c"] for x in rows]; h=[x["h"] for x in rows]; l=[x["l"] for x in rows]
    e9,e20,e50=ema(c,9),ema(c,20),ema(c,50); rv=rsi(c); av=atr(rows)
    fast,slow=ema(c,12),ema(c,26); mac=[fast[i]-slow[i] for i in range(len(c))]; ms=ema(mac,9)
    # Squeeze Momentum approximation: BB inside KC + momentum proxy.
    signals={k:[0]*len(c) for k in ("QQE_MOD","SSL_HYBRID","SQUEEZE_MOMENTUM","UT_BOT","ALPHATREND")}
    trail=None; prev_ut=0
    for i in range(60,len(c)):
        if av[i] is None or rv[i] is None: continue
        # QQE-style RSI regime cross with smoothed RSI and threshold.
        q=ema([x if x is not None else 50 for x in rv[:i+1]],5)
        if q[i]>52 and q[i-1]<=52: signals["QQE_MOD"][i]=1
        elif q[i]<48 and q[i-1]>=48: signals["QQE_MOD"][i]=-1
        # SSL-style high/low MA channel direction change.
        up=ema([(h[j]+l[j])/2 for j in range(i+1)],10)[i]
        if c[i]>up and c[i-1]<=ema([(h[j]+l[j])/2 for j in range(i)],10)[-1]: signals["SSL_HYBRID"][i]=1
        elif c[i]<up and c[i-1]>=ema([(h[j]+l[j])/2 for j in range(i)],10)[-1]: signals["SSL_HYBRID"][i]=-1
        # Squeeze momentum proxy: BB width compressed vs KC, then momentum breaks zero.
        win=c[i-20:i+1]; mean=sum(win)/len(win); sd=(sum((z-mean)**2 for z in win)/len(win))**0.5
        trange=sum(av[j] or 0 for j in range(i-19,i+1))/20
        squeezed=sd*2 < trange*1.5
        mom=(c[i]-sum(c[i-20:i])/20)
        prevmom=(c[i-1]-sum(c[i-21:i-1])/20)
        if not squeezed and mom>0 and prevmom<=0: signals["SQUEEZE_MOMENTUM"][i]=1
        elif not squeezed and mom<0 and prevmom>=0: signals["SQUEEZE_MOMENTUM"][i]=-1
        # UT-Bot-style ATR trailing stop crossing.
        stop=c[i]-2*av[i] if c[i]> (trail if trail is not None else c[i]) else c[i]+2*av[i]
        old=trail if trail is not None else stop
        trail=max(old,stop) if c[i]>old else min(old,stop)
        if c[i]>trail and c[i-1]<=old: signals["UT_BOT"][i]=1
        elif c[i]<trail and c[i-1]>=old: signals["UT_BOT"][i]=-1
        # AlphaTrend-style ATR channel + RSI regime.
        alpha=(h[i]+l[i])/2 + (av[i]*1.0 if rv[i]<50 else -av[i]*1.0)
        if c[i]>alpha and c[i-1]<=alpha: signals["ALPHATREND"][i]=1
        elif c[i]<alpha and c[i-1]>=alpha: signals["ALPHATREND"][i]=-1
    return signals


def evaluate(rows, sigs):
    out={}
    for name, arr in sigs.items():
        trades=[]
        for i,side in enumerate(arr):
            if side and i+HORIZON<len(rows):
                entry=rows[i+1]["o"]; exitp=rows[i+HORIZON]["c"]
                ret=(exitp-entry)/entry*side*100
                trades.append(ret)
        wins=sum(x>0 for x in trades)
        out[name]={"signals":len(trades),"wins":wins,"losses":len(trades)-wins,
                   "win_rate_pct":round(100*wins/len(trades),2) if trades else None,
                   "avg_forward_return_pct":round(sum(trades)/len(trades),4) if trades else None,
                   "note":f"Next-open entry; {HORIZON}h close outcome; no fees/slippage"}
    # Equal-weight vote only when at least 2 of 5 agree; not a production signal.
    combo=[]
    for i in range(len(rows)-HORIZON-1):
        votes=sum(1 if s[i]>0 else -1 if s[i]<0 else 0 for s in sigs.values())
        side=1 if votes>=2 else -1 if votes<=-2 else 0
        if side:
            entry=rows[i+1]["o"]; exitp=rows[i+HORIZON]["c"]
            combo.append((exitp-entry)/entry*side*100)
    w=sum(x>0 for x in combo)
    out["FIVE_INDICATOR_VOTE"]={"signals":len(combo),"wins":w,"losses":len(combo)-w,
        "win_rate_pct":round(100*w/len(combo),2) if combo else None,
        "avg_forward_return_pct":round(sum(combo)/len(combo),4) if combo else None,
        "note":f"At least 2 of 5 agree; {HORIZON}h forward close; exploratory only"}
    return out


def main():
    result={"generated_at":datetime.now(timezone.utc).isoformat(),"timeframe":"1h","horizon_hours":HORIZON,
            "mode":"paper_only","method_warning":"Transparent approximations, not original Pine scripts; excludes fees, slippage, options IV/spread; exploratory not production-grade."}
    for sym in SYMBOLS:
        rows=fetch(sym); result[sym]={"candles":len(rows),"from":rows[0]["t"],"to":rows[-1]["t"],
                                      "results":evaluate(rows,calc(rows))}
    os.makedirs("reports",exist_ok=True)
    with open(REPORT,"w") as f: json.dump(result,f,indent=2)
    lines=["# Community Indicator Paper Lab","",f"Generated: {result['generated_at']}","",
      "**Paper-only. No orders or production signal changes.**",
      "Important: these are transparent formula approximations, not the original authors' Pine scripts. Fees, slippage, option IV and spread are excluded.",""]
    for sym,data in result.items():
        if not isinstance(data,dict) or "results" not in data: continue
        lines += [f"## {sym} — {data['candles']} closed 1H candles","",
                  "| Model | Signals | Wins | Losses | Win rate | Avg 12h return |","|---|---:|---:|---:|---:|---:|"]
        for name,x in data["results"].items():
            lines.append(f"| {name} | {x['signals']} | {x['wins']} | {x['losses']} | {x['win_rate_pct'] if x['win_rate_pct'] is not None else 'N/A'}% | {x['avg_forward_return_pct'] if x['avg_forward_return_pct'] is not None else 'N/A'}% |")
        lines.append("")
    with open(MD,"w") as f: f.write("\n".join(lines))
    print(f"Paper lab report written: {MD} and {REPORT}")

if __name__=="__main__": main()
