#!/usr/bin/env python3
"""Safe background supervisor: diagnose, retry transient failed workflows once, report. Never edits app code or trades."""
import json, os, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

REPO = "hr9000440-maker/Live-market-deshboard"
STATE = "state/auto_repair_state.json"
REPORT = "reports/auto-repair-latest.md"
BASES = [
    ("Render backend", "https://live-market-deshboard.onrender.com/"),
    ("GitHub Pages", "https://hr9000440-maker.github.io/Live-market-deshboard/"),
]
ALLOW_RETRY = {
    "Market SLTP tests", "Dashboard Health Monitor", "Read-only Option Signal Audit",
    "Independent Zero Hero and Gamma Blast Signal Auditor",
    "Server Option Movement Capture", "Option Premium Monitor",
    # Core signal pipelines: retry a failed/timed-out run once; never retry a
    # successful run merely because market conditions produced no signal.
    "Seven Coin 1h Direction 5m Entry CALL PUT Signals",
    "BTC ETH BNB ZEC Zero Hero 1h Direction 5m Entry",
    "BTC ETH Jackpot 10x Option Signals",
    "Early Option Premium Move Capture (5m)",
    "Crypto Telegram Background Signals",
    "Crypto Telegram Signals",
}

def request(url, token=None, data=None, timeout=20):
    headers={"User-Agent":"dashboard-safe-auto-repair/1.0","Accept":"application/vnd.github+json"}
    if token:
        headers["Authorization"]="Bearer "+token
        headers["X-GitHub-Api-Version"]="2022-11-28"
    body=None
    if data is not None:
        body=json.dumps(data).encode()
        headers["Content-Type"]="application/json"
    req=urllib.request.Request(url,data=body,headers=headers,method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req,timeout=timeout) as r:
        raw=r.read().decode("utf-8","replace")
        return json.loads(raw) if raw.strip().startswith(("{","[")) else {"text":raw,"status":r.status}

def check_url(label,url):
    try:
        result=request(url,timeout=25)
        return ("PASS",label+" reachable (HTTP 200)")
    except Exception as e:
        return ("WARN",label+" check failed: "+str(e)[:220])

def telegram_report(message):
    names=("TELEGRAM_BOT_TOKEN","TELEGRAMBOTTOKAN","TELEGRAM_BOT_TOKAN","TELEGRAM_BOT_FATHER")
    tokens=list(dict.fromkeys(os.getenv(name,"").strip() for name in names if os.getenv(name,"").strip()))
    chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not tokens or not chat:
        return "NOT VERIFIED: Telegram token alias/chat secret missing"
    import urllib.parse
    last_error="no token accepted the message"
    for token in tokens:
        try:
            data=urllib.parse.urlencode({"chat_id":chat,"text":message}).encode()
            req=urllib.request.Request("https://api.telegram.org/bot"+token+"/sendMessage",data=data,
                                      headers={"User-Agent":"dashboard-safe-auto-repair/1.0"})
            with urllib.request.urlopen(req,timeout=20) as r:
                payload=json.loads(r.read().decode())
            if payload.get("ok"):
                return "SENT: Telegram accepted report (message_id="+str(payload.get("result",{}).get("message_id"))+")"
            last_error=str(payload.get("description","Telegram rejected message"))
        except Exception as e:
            last_error=str(e)[:220]
    return "FAILED: "+last_error

def main():
    os.makedirs("state",exist_ok=True); os.makedirs("reports",exist_ok=True)
    try:
        with open(STATE,encoding="utf-8") as f: state=json.load(f)
    except FileNotFoundError: state={"retried_run_ids":[]}
    if not isinstance(state,dict) or not isinstance(state.get("retried_run_ids",[]),list):
        raise RuntimeError("Auto-repair state is invalid; refusing to overwrite it")
    token=os.getenv("GITHUB_TOKEN","").strip()
    checks=[]
    for label,url in BASES:
        checks.append(check_url(label,url))
    retries=[]
    workflow_errors=[]
    if token:
        try:
            payload=request("https://api.github.com/repos/"+REPO+"/actions/runs?per_page=50",token=token)
            now=datetime.now(timezone.utc)
            seen=set(str(x) for x in state.get("retried_run_ids",[]))
            for run in payload.get("workflow_runs",[]):
                name=run.get("name","")
                if name not in ALLOW_RETRY or name=="Safe Auto-Repair Supervisor":
                    continue
                if run.get("status")!="completed" or run.get("conclusion") not in ("failure","timed_out"):
                    continue
                rid=str(run.get("id"))
                try:
                    age=(now-datetime.fromisoformat(run["updated_at"].replace("Z","+00:00"))).total_seconds()/60
                except Exception: age=999999
                if age>45 or rid in seen:
                    continue
                # Retry failed jobs once only. Never rerun this supervisor itself.
                try:
                    request("https://api.github.com/repos/"+REPO+"/actions/runs/"+rid+"/rerun-failed-jobs",
                            token=token,data={})
                    seen.add(rid); retries.append("RERUN REQUESTED: "+name+" run #"+rid)
                except Exception as e:
                    workflow_errors.append("Retry failed for "+name+" run #"+rid+": "+str(e)[:150])
            state["retried_run_ids"]=sorted(seen)[-300:]
            state["last_checked_at"]=now.isoformat()
        except Exception as e:
            workflow_errors.append("GitHub Actions inspection failed: "+str(e)[:220])
    else:
        workflow_errors.append("GITHUB_TOKEN missing: cannot inspect or retry failed Actions")
    checks.extend(("WARN",x) for x in workflow_errors)
    checks.extend(("INFO",x) for x in retries)
    test_outcome=os.getenv("TESTS_OUTCOME","not-run")
    checks.append(("PASS" if test_outcome=="success" else "WARN","Local regression checks: "+test_outcome))
    stamp=datetime.now(timezone.utc).isoformat()
    counts={k:sum(1 for status,_ in checks if status==k) for k in ("PASS","WARN","INFO")}
    lines=["# Dashboard Auto-Repair Report","",
           "- Checked (UTC): "+stamp,
           "- Mode: safe diagnostics + one-time retry of allowlisted failed workflows",
           "- Application source changes: NOT performed automatically",
           "- Real orders/trades: NEVER",
           "",
           "## Result",
           f"- PASS: {counts['PASS']} | WARN: {counts['WARN']} | INFO: {counts['INFO']}",
           ""]
    for status,msg in checks: lines.append("- ["+status+"] "+msg)
    lines += ["","## Repair policy",
              "- Transient failures in the option, futures, premium-watch, and health pipelines may be retried once.",
              "- Successful scans with zero valid signals are diagnosed as market/filter outcomes, not blindly rerun as trades.",
              "- Repeated code/configuration failures are reported, not patched blindly.",
              "- A code repair must be proposed on a separate branch, pass tests, and be reviewed before merge.",
              "- Telegram delivery status is recorded separately; SENT means Telegram API accepted the message."]
    report="\n".join(lines)+"\n"
    with open(REPORT,"w",encoding="utf-8") as f: f.write(report)
    with open(STATE,"w",encoding="utf-8") as f: json.dump(state,f,indent=2,sort_keys=True); f.write("\n")
    short="🛠️ DASHBOARD AUTO-REPAIR REPORT\n"+f"PASS {counts['PASS']} | WARN {counts['WARN']} | INFO {counts['INFO']}\n"
    short+="\n".join("• "+msg for status,msg in checks if status!="PASS") or "All checked items passed."
    delivery=telegram_report(short[:3900])
    print(report)
    print("TELEGRAM DELIVERY: "+delivery)
    with open(REPORT,"a",encoding="utf-8") as f: f.write("\n- Telegram delivery: "+delivery+"\n")
    state["last_telegram_delivery"]=delivery
    with open(STATE,"w",encoding="utf-8") as f: json.dump(state,f,indent=2,sort_keys=True); f.write("\n")

if __name__=="__main__":
    main()
