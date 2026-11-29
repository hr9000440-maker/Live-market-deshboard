#!/usr/bin/env python3
"""Read-only health checks for dashboard, option gateway, Telegram config and signal workflows."""
import json, os, sys, time, datetime, urllib.request, urllib.parse, py_compile

BASE = "https://live-market-deshboard.onrender.com"
PAGES = "https://hr9000440-maker.github.io/Live-market-deshboard/"
REPO = "hr9000440-maker/Live-market-deshboard"
COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE")
ALERT_STATE_PATH = "state/health_alerts.json"
issues, notes = [], []

def request_json(url, headers=None, timeout=20):
    h = {"User-Agent": "dashboard-health-monitor/2.0", "Accept": "application/json"}
    if headers: h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        body = response.read().decode("utf-8", "replace")
        if response.status != 200: raise RuntimeError("HTTP " + str(response.status))
        return json.loads(body)

def check_page(label, url, expected):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "dashboard-health-monitor/2.0"})
        with urllib.request.urlopen(req, timeout=25) as r:
            body = r.read(250000).decode("utf-8", "replace")
            if r.status != 200: raise RuntimeError("HTTP " + str(r.status))
        if expected.lower() not in body.lower(): raise RuntimeError("expected page content missing")
        print("PASS " + label + ": HTTP 200")
    except Exception as e:
        issues.append(label + ": " + str(e))
        print("FAIL " + label + ": " + str(e))

def telegram_tokens():
    names = ("TELEGRAM_BOT_TOKEN", "TELEGRAMBOTTOKAN",
             "TELEGRAM_BOT_TOKAN", "TELEGRAM_BOT_FATHER")
    return list(dict.fromkeys(os.getenv(name, "").strip() for name in names if os.getenv(name, "").strip()))

def check_telegram():
    tokens = telegram_tokens()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not tokens or not chat:
        issues.append("Telegram secrets: configured bot token alias or TELEGRAM_CHAT_ID missing")
        print("FAIL Telegram configuration: required secrets missing")
        return
    errors = []
    for index, token in enumerate(tokens, start=1):
        try:
            me = request_json("https://api.telegram.org/bot" + token + "/getMe", timeout=15)
            if not me.get("ok"): raise RuntimeError(me.get("description", "getMe failed"))
            chat_info = request_json("https://api.telegram.org/bot" + token + "/getChat?chat_id=" + urllib.parse.quote(chat), timeout=15)
            if not chat_info.get("ok"): raise RuntimeError(chat_info.get("description", "getChat failed"))
            print("PASS Telegram bot authentication and target chat lookup (configured alias " + str(index) + ")")
            return
        except Exception as e:
            errors.append("alias " + str(index) + ": " + str(e)[:160])
    message = "all configured token aliases failed: " + " / ".join(errors)
    issues.append("Telegram bot/chat check: " + message)
    print("FAIL Telegram bot/chat check: " + message)
def check_options():
    for coin in COINS:
        try:
            data = request_json(BASE + "/api/options/" + coin, timeout=25)
            if data.get("error"): raise RuntimeError(str(data.get("error")) + " " + str(data.get("details", "")))
            rows = data.get("rows")
            if not isinstance(rows, list): raise RuntimeError("option rows missing or invalid")
            underlying = float(data.get("underlying") or 0)
            if underlying <= 0: raise RuntimeError("underlying price missing")
            live, expiries = 0, set()
            for row in rows:
                if not isinstance(row, dict): continue
                try:
                    bid, ask = float(row.get("bid_price") or 0), float(row.get("ask_price") or 0)
                    if bid > 0 and ask >= bid: live += 1
                    exp = row.get("expiry")
                    if exp: expiries.add(str(exp))
                except (TypeError, ValueError): pass
            if not rows: notes.append(coin + " options: API works but no listed contracts returned")
            elif live == 0:
                message = coin + " options: " + str(len(rows)) + " contracts but no valid live bid/ask quotes"
                # Some exchanges list ZEC option instruments without executable
                # two-sided quotes. Keep this visible as a warning, but do not
                # mark the whole dashboard unhealthy or permit a synthetic quote.
                notes.append(message + " — safely unavailable; no ZEC option alert will be generated")
            print("PASS " + coin + " options gateway: rows=" + str(len(rows)) + ", live bid/ask=" + str(live) + ", expiries=" + str(len(expiries)) + ", source=" + str(data.get("source")))
        except Exception as e:
            issues.append(coin + " options gateway: " + str(e))
            print("FAIL " + coin + " options gateway: " + str(e))

def check_crypto_feeds():
    for coin in ("BTC", "ETH", "BNB", "ZEC"):
        symbol = coin + "USDT"
        urls = [
            "https://api.binance.com/api/v3/klines?symbol=" + symbol + "&interval=15m&limit=3",
            "https://data-api.binance.vision/api/v3/klines?symbol=" + symbol + "&interval=15m&limit=3",
        ]
        ok, errs = False, []
        for url in urls:
            try:
                rows = request_json(url, timeout=15)
                if not isinstance(rows, list) or len(rows) < 2 or not all(float(x[4]) > 0 for x in rows):
                    raise RuntimeError("invalid candle response")
                ok = True
                break
            except Exception as e: errs.append(str(e))
        if ok: print("PASS " + coin + " public 15m candle feed")
        else:
            issues.append(coin + " market feed: " + " / ".join(errs))
            print("FAIL " + coin + " market feed")

def check_coinswitch_futures_feed():
    """Validate the Render CoinSwitch Futures V2 feed payload, candle freshness and duplicates."""
    last_error = "futures feed did not become ready"
    for attempt in range(4):
        try:
            data = request_json(BASE + "/api/coinswitch/futures/klines", timeout=20)
            coins = data.get("coins")
            if not isinstance(coins, dict):
                raise RuntimeError("futures feed coins map missing")
            connection = str(data.get("connection") or "").lower()
            if connection != "connected":
                raise RuntimeError("CoinSwitch futures WebSocket is not connected: " + (connection or "unknown"))
            connected_at = data.get("connected_at")
            connected_age = None
            if connected_at:
                connected_dt = datetime.datetime.fromisoformat(str(connected_at).replace("Z", "+00:00"))
                connected_age = max(0.0, (datetime.datetime.now(datetime.timezone.utc) - connected_dt).total_seconds())
            now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
            coin_errors = []
            for coin in ("BTC", "ETH", "BNB", "ZEC"):
                try:
                    item = coins.get(coin)
                    if not isinstance(item, dict):
                        raise RuntimeError("payload missing")
                    rows = item.get("candles")
                    if not isinstance(rows, list) or not rows:
                        raise RuntimeError("candles missing")
                    stamps = []
                    for row in rows:
                        if not isinstance(row, dict):
                            raise RuntimeError("malformed candle")
                        stamp = int(row.get("start_time") or 0)
                        op = float(row.get("open") or 0)
                        high = float(row.get("high") or 0)
                        low = float(row.get("low") or 0)
                        close = float(row.get("close") or 0)
                        volume = float(row.get("volume") or 0)
                        if stamp <= 0 or min(op, high, low, close) <= 0 or volume < 0:
                            raise RuntimeError("zero/missing OHLCV")
                        if high < max(op, close, low) or low > min(op, high, close):
                            raise RuntimeError("invalid OHLC range")
                        stamps.append(stamp)
                    if len(stamps) != len(set(stamps)) or stamps != sorted(stamps):
                        raise RuntimeError("duplicate/unsorted candle timestamps")
                    if float(item.get("last_price") or 0) <= 0:
                        raise RuntimeError("last price missing")
                    age = item.get("age_seconds")
                    if not item.get("fresh") or age is None or float(age) > 120:
                        raise RuntimeError("stale live update age=" + str(age))
                    completed = [row for row in rows if row.get("closed") and int(row.get("close_time") or 0) <= now_ms]
                    if not completed:
                        if connected_age is not None and connected_age <= 1200:
                            notes.append(coin + " futures stream is live; waiting for first completed 15m candle after connection")
                            print("NOTE " + coin + " futures stream warming up: rows=" + str(len(rows)) +
                                  ", live age=" + str(round(float(age))) + "s; no completed candle yet")
                            continue
                        raise RuntimeError("no completed 15m candle after WebSocket warm-up")
                    completed_age = (now_ms - int(completed[-1].get("close_time") or 0)) / 1000.0
                    if completed_age < 0 or completed_age > 1800:
                        raise RuntimeError("latest completed 15m candle stale (" + str(round(completed_age)) + "s)")
                    print("PASS " + coin + " CoinSwitch futures candles: rows=" + str(len(rows)) +
                          ", latest closed age=" + str(round(completed_age)) + "s, live age=" + str(round(float(age))) + "s")
                except Exception as coin_exc:
                    coin_errors.append(coin + ": " + str(coin_exc))
                    print("FAIL " + coin + " CoinSwitch futures candles: " + str(coin_exc))
            if coin_errors:
                raise RuntimeError("; ".join(coin_errors))
            return
        except Exception as e:
            last_error = str(e)
            if attempt < 3:
                time.sleep(3)
    issues.append("CoinSwitch futures klines feed: " + last_error)
    print("FAIL CoinSwitch futures klines feed: " + last_error)


def check_workflow(name, label, gh_token):
    if not gh_token:
        notes.append("GitHub Actions run status skipped: GITHUB_TOKEN unavailable")
        return
    try:
        data = request_json("https://api.github.com/repos/" + REPO + "/actions/workflows/" + name + "/runs?per_page=1",
            {"Authorization": "Bearer " + gh_token, "X-GitHub-Api-Version": "2022-11-28"}, 20)
        runs = data.get("workflow_runs") or []
        if not runs:
            notes.append(label + ": no run recorded yet")
            print("NOTE " + label + ": no run recorded yet")
            return
        run = runs[0]
        status, conclusion = run.get("status"), run.get("conclusion")
        print("INFO " + label + ": status=" + str(status) + ", conclusion=" + str(conclusion) + ", updated=" + str(run.get("updated_at")))
        if status == "completed" and conclusion != "success":
            issues.append(label + " latest run: " + str(conclusion))
        elif status != "completed":
            notes.append(label + " latest run is still " + str(status))
    except Exception as e:
        notes.append(label + " run status unavailable: " + str(e))

def check_option_level_math():
    """Validate market-derived Delta-ATR option levels without enforcing legacy percentages."""
    path = "state/option_positions.json"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            positions = json.load(handle)
        if not isinstance(positions, list):
            raise RuntimeError("option positions ledger must be a JSON list")
    except FileNotFoundError:
        notes.append("Option SL/TP ledger not present yet; market-level source checks only")
        positions = []
    except Exception as exc:
        issues.append("Option SL/TP ledger: " + str(exc))
        print("FAIL Option SL/TP ledger: " + str(exc))
        return

    checked = 0
    legacy_closed = 0
    unavailable = 0
    bad = []
    for index, position in enumerate(positions, start=1):
        try:
            if not isinstance(position, dict):
                raise ValueError("record is not an object")
            status = str(position.get("status") or "").upper()
            signal_type = str(position.get("signal_type") or "").upper()
            if signal_type == "JACKPOT":
                # Separate Jackpot scanner has its own multiplier plan; do not mix it with normal signals.
                continue
            if status == "RISK_LEVELS_UNAVAILABLE":
                unavailable += 1
                continue
            # Historical terminal records retain their original entry anchor and levels.
            # Only open/pending records can affect current risk monitoring; validating
            # closed records against a simulated fill anchor creates false mismatch alerts.
            if status not in ("ACTIVE", "PENDING_ENTRY"):
                legacy_closed += 1
                continue
            risk = float(position.get("risk_unit") or 0)
            delta = abs(float(position.get("delta") or 0))
            anchor_value = position.get("paper_entry_price") if status == "ACTIVE" else position.get("entry")
            anchor = float(anchor_value or position.get("entry") or 0)
            if not (risk > 0 and 0 < delta <= 1 and anchor > risk):
                if status in ("ACTIVE", "PENDING_ENTRY"):
                    raise ValueError("active/pending record missing valid Delta-ATR risk inputs")
                legacy_closed += 1
                continue
            sl = float(position.get("sl") or 0)
            tp1 = float(position.get("tp1") or 0)
            tp2 = float(position.get("tp2") or 0)
            tp3 = float(position.get("tp3") or 0)
            expected = (anchor-risk, anchor+1.5*risk, anchor+2.5*risk, anchor+4.0*risk)
            actual = (sl, tp1, tp2, tp3)
            if not all(value > 0 and value < float("inf") for value in actual):
                raise ValueError("missing or non-positive market SL/TP")
            if any(abs(a-b) > max(1e-6, abs(b)*1e-6) for a, b in zip(actual, expected)):
                raise ValueError("stored SL/TP do not match Delta-ATR risk unit")
            if not (sl < anchor < tp1 < tp2 < tp3):
                raise ValueError("expected SL < simulated Entry < TP1 < TP2 < TP3")
            checked += 1
        except Exception as exc:
            label = (position.get("contract") or position.get("key") or index) if isinstance(position, dict) else index
            bad.append(str(label) + ": " + str(exc))

    try:
        with open("index.html", "r", encoding="utf-8") as handle:
            page = handle.read()
        with open("options_strong_signals.py", "r", encoding="utf-8") as handle:
            scanner = handle.read()
        with open("option_risk.py", "r", encoding="utf-8") as handle:
            risk_helpers = handle.read()
        page_ok = all(token in page for token in (
            "function calculateOptionPremiumRisk", "resolveDashboardOptionDelta",
            "window.cryptoLastGoodSignals?.[coin]?.atr", "IV_BLACK_SCHOLES_ESTIMATE",
            "Market SL (1× Delta-ATR)", "RISK_LEVELS_UNAVAILABLE"))
        scanner_ok = all(token in scanner for token in (
            "def market_risk_levels(", "market_risk_levels(limit_usd",
            "resolve_option_delta(row, underlying)", '"risk_unit": risk_unit'))
        helper_ok = all(token in risk_helpers for token in (
            "def resolve_option_delta(", "IV_BLACK_SCHOLES_ESTIMATE", "math.erf"))
        if not page_ok or not scanner_ok or not helper_ok:
            bad.append("dashboard/scanner market Delta-ATR or IV fallback calculation path is missing or inconsistent")
    except Exception as exc:
        bad.append("could not inspect market SL/TP source: " + str(exc))

    if bad:
        message = "Option market SL/TP validation failed: " + " | ".join(bad[:8])
        issues.append(message)
        print("FAIL " + message)
    else:
        print("PASS Option market SL/TP: " + str(checked) +
              " Delta-ATR records checked; " + str(legacy_closed) +
              " legacy closed records preserved; " + str(unavailable) +
              " records safely marked risk-data unavailable")

def main():
    check_page("GitHub Pages dashboard", PAGES, "LIVE MARKET DASHBOARD")
    check_page("Render dashboard", BASE + "/", "LIVE MARKET DASHBOARD")
    try:
        health = request_json(BASE + "/health", timeout=15)
        if health.get("status") != "ok": raise RuntimeError("health status is not ok")
        print("PASS Render health endpoint")
    except Exception as e:
        issues.append("Render health endpoint: " + str(e))
        print("FAIL Render health endpoint: " + str(e))

    check_crypto_feeds()
    check_coinswitch_futures_feed()
    check_option_level_math()
    check_options()
    for filename, label in (
        ("app.py", "Market data/API gateway"),
        ("options_strong_signals.py", "Option scanner"),
        ("track_option_positions.py", "Option premium monitor"),
    ):
        try:
            py_compile.compile(filename, doraise=True)
            print("PASS " + label + " Python syntax")
        except Exception as e:
            issues.append(label + " Python syntax: " + str(e))
            print("FAIL " + label + " Python syntax: " + str(e))

    check_telegram()
    gh = os.getenv("GITHUB_TOKEN", "")
    check_workflow("options-strong-signals.yml", "BTC/ETH/ZEC option Telegram scanner", gh)
    check_workflow("option-premium-monitor.yml", "Option premium SL/TP monitor", gh)
    try:
        with open(".github/workflows/crypto-telegram.yml", "r", encoding="utf-8") as wf:
            workflow_text = wf.read()
        if "schedule:" not in workflow_text:
            notes.append("Crypto futures Telegram workflow is MANUAL-ONLY (no automatic schedule is configured)")
            print("NOTE Crypto futures Telegram workflow is manual-only; it will not send scheduled alerts")
    except OSError as e:
        notes.append("Could not inspect crypto futures workflow schedule: " + str(e))

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print("\nHEALTH SUMMARY " + stamp)
    for n in notes: print("NOTE " + n)
    for i in issues: print("ISSUE " + i)

    current_keys = sorted(set(issue.split(":", 1)[0].strip() for issue in issues))
    try:
        with open(ALERT_STATE_PATH, "r", encoding="utf-8") as handle:
            alert_state = json.load(handle)
        previously_alerted = set(alert_state.get("alerted_issues", []))
    except FileNotFoundError:
        previously_alerted = set()
    except Exception as exc:
        print("NOTE health alert dedupe state unreadable; treating current issues as new: " + str(exc)[:160])
        previously_alerted = set()

    # Keep only alerts that are still active; a resolved issue can alert again if it returns.
    previously_alerted.intersection_update(current_keys)
    new_keys = set(current_keys) - previously_alerted
    if issues and new_keys:
        new_issues = [issue for issue in issues if issue.split(":", 1)[0].strip() in new_keys]
        tokens = telegram_tokens()
        chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        msg = "⚠️ DASHBOARD HEALTH CHECK\n" + "\n".join(new_issues) + "\nChecked: " + stamp
        if tokens and chat:
            errors = []
            for token in tokens:
                try:
                    payload = json.dumps({"chat_id": chat, "text": msg}).encode()
                    req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage",
                        data=payload, headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=20) as response:
                        result = json.loads(response.read().decode())
                    if result.get("ok"):
                        previously_alerted.update(new_keys)
                        print("PASS Telegram new health alert sent")
                        break
                    errors.append(str(result.get("description", "Telegram send failed"))[:160])
                except Exception as e:
                    errors.append(str(e)[:160])
            else:
                print("FAIL Telegram health alert: all configured token aliases failed: " + " / ".join(errors))
        else:
            print("FAIL Telegram health alert: bot/chat configuration unavailable")
    elif issues:
        print("NOTE duplicate health alert suppressed for " + str(len(current_keys)) + " ongoing issue(s)")

    next_state = {"active_issues": current_keys, "alerted_issues": sorted(previously_alerted)}
    try:
        old_state = {}
        with open(ALERT_STATE_PATH, "r", encoding="utf-8") as handle:
            old_state = json.load(handle)
    except Exception:
        pass
    if next_state != old_state:
        os.makedirs(os.path.dirname(ALERT_STATE_PATH), exist_ok=True)
        with open(ALERT_STATE_PATH, "w", encoding="utf-8") as handle:
            json.dump(next_state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    if issues:
        sys.exit(1)

    print("All critical checks passed. Notes are informational; no trading actions were taken.")

if __name__ == "__main__":
    main()
