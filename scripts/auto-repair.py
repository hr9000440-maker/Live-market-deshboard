#!/usr/bin/env python3
"""Conservative self-healing: restore damaged generated JSON from git history and retry transient failed jobs."""
import datetime as dt, io, json, os, subprocess, sys, urllib.request, urllib.parse, urllib.error, zipfile

REPO = "hr9000440-maker/Live-market-deshboard"
API = "https://api.github.com"
STATE_FILES = ("state/signals.json", "state/performance.json", "state/option_positions.json", "state/health_alerts.json")
WORKFLOWS = ("crypto-telegram.yml", "options-strong-signals.yml", "option-premium-monitor.yml",
"jackpot-early-option-signals.yml", "jackpot-option-signals.yml", "early-option-premium-watcher.yml",
"gamma-blast-early-scanner.yml", "signal-auditor.yml")
TRANSIENT = ("timed out", "timeout", "connection reset", "temporary failure in name resolution",
"http 429", "http 500", "http 502", "http 503", "http 504", "bad gateway",
"service unavailable", "gateway timeout", "econnreset", "etimedout", "tls handshake")
REPORT = {"restored_json": [], "workflow_retries": [], "warnings": [], "errors": []}

def git(*args, check=True):
    return subprocess.run(["git", *args], check=check, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

def repair_json(path):
    try:
        with open(path, encoding="utf-8") as f: json.load(f)
        return False
    except FileNotFoundError: return False
    except Exception as exc: print("Invalid generated JSON", path, str(exc)[:120])
    commits = git("log", "-n", "30", "--format=%H", "--", path, check=False).stdout.splitlines()
    for commit in commits[1:]:
        old = git("show", commit + ":" + path, check=False)
        if old.returncode: continue
        try: json.loads(old.stdout)
        except Exception: continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f: f.write(old.stdout)
        REPORT["restored_json"].append(path + " restored from " + commit[:12])
        return True
    REPORT["errors"].append(path + " invalid; no prior valid committed copy found, left untouched")
    return False

def api(path, token, method="GET"):
    req = urllib.request.Request(API + path, method=method, headers={
      "Authorization":"Bearer "+token, "Accept":"application/vnd.github+json",
      "X-GitHub-Api-Version":"2022-11-28", "User-Agent":"dashboard-safe-auto-repair"})
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read()
    return json.loads(raw.decode()) if raw else {}

def retry_failed(token):
    if not token:
        REPORT["warnings"].append("GITHUB_TOKEN missing; workflow retry disabled")
        return
    for wf in WORKFLOWS:
      try:
        runs = api("/repos/"+REPO+"/actions/workflows/"+urllib.parse.quote(wf,safe="")+"/runs?per_page=1", token).get("workflow_runs",[])
        if not runs: continue
        run = runs[0]
        if run.get("status") != "completed" or run.get("conclusion") != "failure": continue
        age = (dt.datetime.now(dt.timezone.utc)-dt.datetime.fromisoformat(run["updated_at"].replace("Z","+00:00"))).total_seconds()/60
        if age > 25 or int(run.get("run_attempt",1)) >= 2: continue
        jobs = api("/repos/"+REPO+"/actions/runs/"+str(run["id"])+"/jobs?per_page=100",token).get("jobs",[])
        evidence=[]
        for job in jobs:
          if job.get("conclusion") != "failure": continue
          try:
            req=urllib.request.Request(API+"/repos/"+REPO+"/actions/jobs/"+str(job["id"])+"/logs",headers={
              "Authorization":"Bearer "+token,"Accept":"application/vnd.github+json","User-Agent":"dashboard-safe-auto-repair"})
            with urllib.request.urlopen(req,timeout=25) as r: raw_logs=r.read(5000000)
            try:
              with zipfile.ZipFile(io.BytesIO(raw_logs)) as archive:
                logs="\\n".join(archive.read(name).decode("utf-8","replace") for name in archive.namelist() if not name.endswith("/")).lower()
            except zipfile.BadZipFile:
              logs=raw_logs.decode("utf-8","replace").lower()
            if any(marker in logs for marker in TRANSIENT): evidence.append(job.get("name",str(job["id"])))
          except Exception as exc: REPORT["warnings"].append(wf+" log check: "+str(exc)[:100])
        if evidence:
          api("/repos/"+REPO+"/actions/runs/"+str(run["id"])+"/rerun-failed-jobs",token,"POST")
          REPORT["workflow_retries"].append(wf+" run "+str(run["id"])+" retried once; transient evidence: "+", ".join(evidence))
      except Exception as exc: REPORT["warnings"].append(wf+" retry check: "+str(exc)[:140])

def telegram():
    tokens=list(dict.fromkeys(os.getenv(k,"").strip() for k in ("TELEGRAM_BOT_TOKEN","TELEGRAMBOTTOKAN","TELEGRAM_BOT_TOKAN","TELEGRAM_BOT_FATHER") if os.getenv(k,"").strip()))
    chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not tokens or not chat or not (REPORT["restored_json"] or REPORT["workflow_retries"] or REPORT["errors"]): return
    lines=["🛠 DASHBOARD AUTO-REPAIR REPORT"]
    lines += ["✅ "+x for x in REPORT["restored_json"]]
    lines += ["🔁 "+x for x in REPORT["workflow_retries"]]
    lines += ["⚠️ "+x for x in REPORT["errors"]+REPORT["warnings"]]
    lines += ["Application logic is never edited automatically."]
    data=urllib.parse.urlencode({"chat_id":chat,"text":"\n".join(lines)}).encode()
    for token in tokens:
      try:
        req=urllib.request.Request("https://api.telegram.org/bot"+token+"/sendMessage",data=data)
        with urllib.request.urlopen(req,timeout=15) as r:
          if json.loads(r.read().decode()).get("ok"): print("Telegram repair report sent"); return
      except Exception as exc: print("Telegram report failed:",str(exc)[:100])

def main():
    print("Safe auto-repair started")
    changed=False
    for path in STATE_FILES: changed = repair_json(path) or changed
    pyfiles=git("ls-files","*.py").stdout.splitlines()
    if pyfiles:
      p=subprocess.run([sys.executable,"-m","py_compile",*pyfiles],text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
      if p.returncode: REPORT["errors"].append("Python syntax error; no speculative code edit: "+p.stdout[-1400:])
      else: print("PASS Python syntax:",len(pyfiles),"files")
    for path in git("ls-files","*.js").stdout.splitlines():
      p=subprocess.run(["node","--check",path],text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
      if p.returncode: REPORT["errors"].append("JavaScript syntax error in "+path+": "+p.stdout[-800:])
    retry_failed(os.getenv("GITHUB_TOKEN",""))
    with open("auto-repair-report.json","w",encoding="utf-8") as f: json.dump(REPORT,f,ensure_ascii=False,indent=2)
    telegram()
    print("AUTO-REPAIR REPORT",json.dumps(REPORT,ensure_ascii=False))
    if changed: print("Recovered generated state; workflow will commit only the recovered JSON files.")

if __name__=="__main__": main()
