#!/usr/bin/env python3
"""Read-only health checks for dashboard, option gateway, Telegram config and signal workflows.
Accepts verified per-coin futures REST fallback while still reporting unavailable feeds.
"""
import json, os, sys, time, datetime, urllib.request, urllib.error, urllib.parse, py_compile, subprocess

BASE = "https://live-market-deshboard.onrender.com"
PAGES = "https://hr9000440-maker.github.io/Live-market-deshboard/"
REPO = "hr9000440-maker/Live-market-deshboard"
COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE", "MNT")
ALERT_STATE_PATH = "state/health_alerts.json"
issues, warnings, notes = [], [], []

def request_json(url, headers=None, timeout=20):
    h = {"User-Agent": "dashboard-health-monitor/2.0", "Accept": "application/json"}
    if headers: h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        body = response.read().decode("utf-8", "replace")
        if response.status != 200: raise RuntimeError("HTTP " + str(response.status))
        return json.loads(body)

def request_json_retry(url, headers=None, timeout=20, attempts=3):
    """Retry transient gateway/network failures before declaring a feed unhealthy."""
    last_error = None
    for attempt in range(attempts):
        try:
            return request_json(url, headers=headers, timeout=timeout)
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))
    raise last_error

def check_coinswitch_options_access():
    """Run the Node Ed25519 client with GitHub Actions secrets; no credentials go to Render."""
    try:
        result = subprocess.run(
            ["node", "scripts/coinswitch-api-check.js", "--options-access"],
            check=True, capture_output=True, text=True, timeout=25
        )
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        if payload.get("enabled"):
            print("PASS CoinSwitch Options API access: allowlisted; sample contracts=" +
                  str(payload.get("contract_count_sample", 0)))
        else:
            message = str(payload.get("message") or "access not enabled")[:180]
            notes.append("CoinSwitch Options API access not verified: " + message)
            print("NOTE CoinSwitch Options API access not verified: " + message)
    except Exception as exc:
        message = str(exc)[:160]
        notes.append("CoinSwitch Options API access probe unavailable: " + message)
        print("NOTE CoinSwitch Options API access probe unavailable: " + message)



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

def load_health_state(path):
    """Read dedupe state safely, including legacy files with trailing junk."""
    with open(path, "r", encoding="utf-8") as handle:
        raw = handle.read().lstrip(chr(65279)).strip()
    if not raw:
        return {}
    # Decode the first complete JSON value and ignore any legacy trailing bytes.
    state, end = json.JSONDecoder().raw_decode(raw)
    if not isinstance(state, dict):
        raise ValueError("health state must be a JSON object")
    state.setdefault("active_issues", [])
    state.setdefault("alerted_issues", [])
    if not isinstance(state["active_issues"], list) or not isinstance(state["alerted_issues"], list):
        raise ValueError("health state issue fields must be lists")
    return state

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
    auth_errors, transient_errors = [], []
    for index, token in enumerate(tokens, start=1):
        try:
            me = request_json_retry("https://api.telegram.org/bot" + token + "/getMe", timeout=12, attempts=2)
            if not me.get("ok"): raise RuntimeError(me.get("description", "getMe failed"))
            chat_info = request_json_retry("https://api.telegram.org/bot" + token + "/getChat?chat_id=" + urllib.parse.quote(chat), timeout=12, attempts=2)
            if not chat_info.get("ok"): raise RuntimeError(chat_info.get("description", "getChat failed"))
            print("PASS Telegram bot authentication and target chat lookup (configured alias " + str(index) + ")")
            return
        except urllib.error.HTTPError as exc:
            message = "alias " + str(index) + ": HTTP " + str(exc.code)
            if exc.code in (401, 403, 404):
                auth_errors.append(message)
            else:
                transient_errors.append(message)
        except Exception as exc:
            transient_errors.append("alias " + str(index) + ": " + str(exc)[:120])
    if transient_errors:
        message = "temporary Telegram/network check failure: " + " / ".join(auth_errors + transient_errors)
        warnings.append("Telegram delivery probe temporarily unavailable: " + message[:200])
        print("WARN Telegram delivery probe temporarily unavailable: " + message[:200])
    else:
        message = "all configured token aliases rejected: " + " / ".join(auth_errors)
        issues.append("Telegram bot/chat authentication: " + message)
        print("FAIL Telegram bot/chat authentication: " + message)


def send_health_telegram(message):
    """Send operational health alerts to the configured Telegram destination."""
    tokens = telegram_tokens()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not tokens or not chat:
        raise RuntimeError("Telegram token/chat ID secrets missing")
    body = json.dumps({"chat_id": chat, "text": message}).encode("utf-8")
    errors = []
    for token in tokens:
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/sendMessage",
            data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                result = json.loads(response.read().decode("utf-8"))
            if result.get("ok"):
                return True
            errors.append(str(result.get("description") or "Telegram send failed"))
        except urllib.error.HTTPError as exc:
            errors.append("HTTP " + str(exc.code) + ": " + exc.read().decode("utf-8", "replace")[:120])
            if exc.code == 401:
                continue
        except Exception as exc:
            errors.append(type(exc).__name__ + ": " + str(exc)[:120])
    raise RuntimeError("Telegram health alert failed: " + " | ".join(errors))


def check_options():
    for coin in COINS:
        try:
            data = request_json_retry(BASE + "/api/options/" + coin, timeout=25, attempts=3)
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
                notes.append(message + " — safely unavailable; no " + coin + " option alert will be generated")
            print("PASS " + coin + " options gateway: rows=" + str(len(rows)) + ", live bid/ask=" + str(live) + ", expiries=" + str(len(expiries)) + ", source=" + str(data.get("source")))
        except Exception as e:
            issues.append(coin + " options gateway: " + str(e))
            print("FAIL " + coin + " options gateway: " + str(e))

def check_crypto_feeds():
    """Check completed 1H spot candles; try Bybit first, then Binance public mirrors."""
    interval_ms = 60 * 60 * 1000
    now_ms = int(time.time() * 1000)
    for coin in ("BTC", "ETH", "BNB", "ZEC", "SOL", "XRP", "DOGE"):
        symbol = coin + "USDT"
        sources = [
            ("Bybit", "https://api.bybit.com/v5/market/kline?category=spot&symbol=" + symbol + "&interval=60&limit=5", "bybit"),
            ("Binance", "https://api.binance.com/api/v3/klines?symbol=" + symbol + "&interval=1h&limit=5", "binance"),
            ("Binance mirror", "https://data-api.binance.vision/api/v3/klines?symbol=" + symbol + "&interval=1h&limit=5", "binance"),
        ]
        errors, passed = [], False
        for label, url, kind in sources:
            try:
                payload = request_json(url, timeout=12)
                if kind == "bybit":
                    if int(payload.get("retCode", -1)) != 0:
                        raise RuntimeError(str(payload.get("retMsg") or "Bybit API error"))
                    raw_rows = (payload.get("result") or {}).get("list") or []
                    rows = [{"start": int(x[0]), "close": float(x[4])} for x in raw_rows if len(x) >= 5]
                else:
                    rows = [{"start": int(x[0]), "close": float(x[4])} for x in payload if isinstance(x, list) and len(x) >= 5]
                completed = [x for x in rows if x["start"] > 0 and x["close"] > 0 and x["start"] + interval_ms <= now_ms]
                if not completed:
                    raise RuntimeError("no completed 1H candle")
                age = (now_ms - (max(x["start"] for x in completed) + interval_ms)) / 1000
                if age < 0 or age > 7200:
                    raise RuntimeError("latest completed 1H candle stale (" + str(round(age)) + "s)")
                print("PASS " + coin + " completed 1H spot candles via " + label + " (closed age=" + str(round(age)) + "s)")
                passed = True
                break
            except Exception as exc:
                errors.append(label + ": " + str(exc)[:120])
        if not passed:
            issues.append(coin + " 1H market feed: " + " / ".join(errors))
            print("FAIL " + coin + " 1H market feed")

def check_coinswitch_futures_feed():
    """Validate live CoinSwitch candles or the backend's verified per-coin Binance futures fallback."""
    last_error = "futures feed did not become ready"
    fallback_coins = set()
    for attempt in range(4):
        try:
            data = request_json(BASE + "/api/coinswitch/futures/klines", timeout=20)
            coins = data.get("coins")
            if not isinstance(coins, dict):
                raise RuntimeError("futures feed coins map missing")
            connection = str(data.get("connection") or "").lower()
            connection_ok = connection == "connected"
            connected_at = data.get("connected_at")
            connected_age = None
            if connected_at:
                connected_dt = datetime.datetime.fromisoformat(str(connected_at).replace("Z", "+00:00"))
                connected_age = max(0.0, (datetime.datetime.now(datetime.timezone.utc) - connected_dt).total_seconds())
            now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
            coin_errors = []
            for coin in ("BTC", "ETH", "BNB", "ZEC", "MNT"):
                try:
                    item = coins.get(coin)
                    if not isinstance(item, dict):
                        raise RuntimeError("payload missing")
                    rows = item.get("candles")
                    fallback_active = bool(item.get("fallback_active"))
                    source = str(item.get("source") or "")
                    if not isinstance(rows, list) or not rows:
                        fallback_error = str(item.get("fallback_error") or "no fallback error supplied")
                        raise RuntimeError("candles missing; REST fallback: " + fallback_error[:180])
                    verified_fallback = fallback_active and any(
                        provider in source for provider in (
                            "Binance USD-M Futures REST fallback",
                            "OKX USDT swap REST fallback",
                        )
                    )
                    if not verified_fallback and not connection_ok:
                        raise RuntimeError("CoinSwitch WebSocket disconnected and no verified futures fallback: " + (connection or "unknown"))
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
                        raise RuntimeError("stale live/fallback update age=" + str(age))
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
                    if verified_fallback:
                        fallback_coins.add(coin)
                    feed_label = "Binance USD-M fallback" if verified_fallback else "CoinSwitch WebSocket"
                    print("PASS " + coin + " " + feed_label + " futures candles: rows=" + str(len(rows)) +
                          ", latest closed age=" + str(round(completed_age)) + "s, update age=" + str(round(float(age))) + "s")
                except Exception as coin_exc:
                    coin_errors.append(coin + ": " + str(coin_exc))
                    print("FAIL " + coin + " CoinSwitch futures candles: " + str(coin_exc))
            if coin_errors:
                raise RuntimeError("; ".join(coin_errors))
            return fallback_coins
        except Exception as e:
            last_error = str(e)
            if attempt < 3:
                time.sleep(3)
    issues.append("CoinSwitch futures klines feed: " + last_error)
    print("FAIL CoinSwitch futures klines feed: " + last_error)
    return fallback_coins


def check_render_diagnostics(futures_fallback_coins=None):
    """Inspect backend's live diagnostic report and surface browser/WebSocket failures."""
    try:
        data = request_json(BASE + "/api/diagnostics", timeout=45)
        if not isinstance(data, dict) or not isinstance(data.get("coin_checks"), list):
            raise RuntimeError("diagnostics payload missing coin_checks")
        for coin in data["coin_checks"]:
            if not isinstance(coin, dict):
                continue
            symbol = str(coin.get("coin") or "UNKNOWN")
            for key in ("spot", "futures"):
                state = str(coin.get(key) or "UNKNOWN").upper()
                if key == "futures" and symbol in (futures_fallback_coins or set()):
                    print("PASS " + symbol + " diagnostics futures: verified REST futures fallback active")
                    continue
                if state in ("ERROR", "BAD", "UNKNOWN"):
                    detail = " ".join(coin.get("errors") or [])[:180]
                    if symbol == "MNT":
                        # MNT spot/derivatives REST mirrors may be blocked (403/451/400)
                        # even while the independently checked CoinSwitch live futures
                        # stream is healthy. Keep this visible as a warning; never treat
                        # the failed diagnostic mirror as a tradable quote source.
                        warnings.append("MNT diagnostics " + key + ": " + state + " — external REST sources unavailable; independent live-feed checks still gate signals. " + detail)
                        print("WARN MNT diagnostics " + key + ": " + state + " (external REST source unavailable)")
                    else:
                        issues.append(symbol + " diagnostics " + key + ": " + state + " " + detail)
                        print("FAIL " + symbol + " diagnostics " + key + ": " + state)
            option_state = str(coin.get("options") or "UNKNOWN").upper()
            if option_state in ("ERROR", "BAD"):
                issues.append(symbol + " diagnostics options: " + option_state)
            elif option_state == "UNAVAILABLE":
                notes.append(symbol + " options: listed contracts/quotes currently unavailable")
        stream = data.get("coinswitch_stream") or {}
        stream_connected = str(stream.get("connection") or "").lower() == "connected"
        if not stream_connected and len(futures_fallback_coins or set()) < 5:
            issues.append("CoinSwitch diagnostics WebSocket: " + str(stream.get("connection") or "unknown") +
                          " (not all BTC/ETH/BNB/ZEC futures have a verified REST fallback)")
        for symbol, item in (stream.get("coins") or {}).items():
            if symbol in (futures_fallback_coins or set()):
                continue
            if not item.get("fresh"):
                issues.append(symbol + " CoinSwitch live stream: stale/no update (age=" + str(item.get("age_seconds")) + "s)")
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30)
        for error in data.get("browser_errors") or []:
            try:
                stamp = datetime.datetime.fromisoformat(str(error.get("at") or "").replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=datetime.timezone.utc)
                if stamp >= cutoff:
                    issues.append("Browser " + str(error.get("kind") or "error") + ": " + str(error.get("message") or "unknown")[:180])
            except Exception:
                notes.append("Browser diagnostics contains an error with an unreadable timestamp")
        print("PASS Render diagnostics endpoint: checked " + str(len(data["coin_checks"])) + " coins and browser/stream status")
    except Exception as exc:
        # Optional diagnostics JSON can transiently 502 during Render restarts.
        # Core feeds are checked independently below.
        warnings.append("Render diagnostics endpoint temporarily unavailable: " + str(exc)[:180])
        print("WARN Render diagnostics endpoint temporarily unavailable: " + str(exc)[:180])


def check_workflow(name, label, gh_token, max_age_minutes=45):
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
        updated = str(run.get("updated_at") or "")
        print("INFO " + label + ": status=" + str(status) + ", conclusion=" + str(conclusion) + ", updated=" + updated)
        if status == "completed" and conclusion != "success":
            issues.append(label + " latest run: " + str(conclusion))
        elif status != "completed":
            notes.append(label + " latest run is still " + str(status))
        if updated:
            stamp = datetime.datetime.fromisoformat(updated.replace("Z", "+00:00"))
            age = (datetime.datetime.now(datetime.timezone.utc) - stamp).total_seconds() / 60
            if age > max_age_minutes:
                warnings.append(label + " workflow stale: latest run " + str(round(age)) + " minutes ago")
                print("WARN " + label + " workflow stale: latest run " + str(round(age)) + " minutes ago")
    except Exception as e:
        notes.append(label + " run status unavailable: " + str(e)[:180])

def check_option_level_math():
    """Validate market-structure option levels and retain compatibility for historical Delta-ATR records."""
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
            if status == "RISK_LEVELS_UNAVAILABLE":
                unavailable += 1
                continue
            # Historical terminal records retain their original entry anchor and levels.
            # Only open/pending records can affect current risk monitoring; validating
            # closed records against a simulated fill anchor creates false mismatch alerts.
            if status not in ("ACTIVE", "PENDING_ENTRY"):
                legacy_closed += 1
                continue
            # Historical Jackpot records without the new risk model are not retroactively rewritten.
            if signal_type == "JACKPOT" and position.get("risk_model") != "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE":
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
            risk_model = str(position.get("risk_model") or "")
            if not all(value > 0 and value < float("inf") for value in (sl, tp1, tp2, tp3)):
                raise ValueError("missing or non-positive market SL/TP")
            if risk_model == "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE":
                if not (0 < sl < anchor < tp1 < tp2 < tp3):
                    raise ValueError("market-structure levels must be ordered around the simulated entry")
                if abs((anchor - sl) - risk) > max(1e-6, abs(anchor - sl)*1e-5):
                    raise ValueError("stored risk unit does not match structure-derived stop distance")
                checked += 1
                continue
            if risk_model != "DELTA_ATR_V1":
                raise ValueError("active/pending position has an unknown risk model")
            expected_sl = anchor - risk
            expected_targets = (anchor+1.5*risk, anchor+2.5*risk, anchor+4.0*risk)
            actual_targets = (tp1, tp2, tp3)
            tolerance = max(1e-6, abs(expected_sl)*1e-6)
            if sl < expected_sl - tolerance:
                raise ValueError("trailing SL is wider than the original Delta-ATR risk level")
            if any(abs(a-b) > max(1e-6, abs(b)*1e-6) for a, b in zip(actual_targets, expected_targets)):
                raise ValueError("stored targets do not match legacy Delta-ATR risk unit")
            if not (0 < sl < anchor < tp1 < tp2 < tp3):
                raise ValueError("expected 0 < SL < simulated Entry < TP1 < TP2 < TP3")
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
            "calculateMarketStructureLevels", "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE", "RISK_LEVELS_UNAVAILABLE"))
        scanner_ok = all(token in scanner for token in (
            "def market_risk_levels(", "market_risk_levels(limit_usd", "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE", "market_structure_levels("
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
    futures_fallback_coins = check_coinswitch_futures_feed()
    check_render_diagnostics(futures_fallback_coins)
    check_option_level_math()
    check_options()
    for filename, label in (
        ("app.py", "Market data/API gateway"),
        ("options_strong_signals.py", "Option scanner"),
        ("track_option_positions.py", "Option premium monitor"),
        ("jackpot_option_signals.py", "Jackpot option scanner"),
        ("jackpot_early_option_signals.py", "Zero Hero early scanner"),
        ("gamma_blast_early_scanner.py", "Gamma Blast scanner"),
        ("coinswitch_api.py", "CoinSwitch API client"),
        ("scripts/signal-auditor.py", "Independent signal auditor"),
        ("signal_audit_checker.py", "Option signal audit checker"),
    ):
        try:
            py_compile.compile(filename, doraise=True)
            print("PASS " + label + " Python syntax")
        except Exception as e:
            issues.append(label + " Python syntax: " + str(e))
            print("FAIL " + label + " Python syntax: " + str(e))
    try:
        subprocess.run(["node", "--check", "scripts/crypto-telegram.js"], check=True, capture_output=True, text=True, timeout=20)
        print("PASS Crypto Telegram JavaScript syntax")
    except Exception as e:
        issues.append("Crypto Telegram JavaScript syntax: " + str(e)[:180])
        print("FAIL Crypto Telegram JavaScript syntax: " + str(e)[:180])

    check_telegram()
    check_coinswitch_options_access()
    gh = os.getenv("GITHUB_TOKEN", "")
    # Core trade scanners are scheduled every five minutes; delayed runs are reported in Actions logs.
    # Alert promptly when GitHub scheduled runs are delayed instead of waiting 30-50 minutes.
    for workflow, label, age_limit in (
        # The Python background scanner is the active futures signal pipeline.
        # The dedicated perpetual-futures workflow is the only active futures runner.
        ("futures-telegram.yml", "Perpetual Futures Telegram scanner", 15),
        ("options-strong-signals.yml", "Option Telegram scanner", 15),
        ("option-premium-monitor.yml", "Option premium SL/TP monitor", 20),
        ("jackpot-early-option-signals.yml", "Zero Hero early option scanner", 15),
        ("gamma-blast-early-scanner.yml", "Gamma Blast early option scanner", 15),
        ("signal-auditor.yml", "Independent signal auditor", 30),
        ("dashboard-health-monitor.yml", "Master health monitor", 50),
        ("option-signal-audit.yml", "Option signal audit", 130),
        ("coinswitch-api-check.yml", "CoinSwitch API credential check", 500),
    ):
        check_workflow(workflow, label, gh, age_limit)
    try:
        with open(".github/workflows/futures-telegram.yml", "r", encoding="utf-8") as wf:
            workflow_text = wf.read()
        if "schedule:" not in workflow_text or not any(cron in workflow_text for cron in ('cron: "1-59/5 * * * *"', "cron: '1-59/5 * * * *'")):
            issues.append("1H Futures Telegram schedule: expected five-minute background scan is missing")
            print('FAIL 1H Futures Telegram schedule: expected a five-minute cron schedule')
    except OSError as e:
        notes.append("Could not inspect active futures background workflow schedule: " + str(e))

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print("\nHEALTH SUMMARY " + stamp)
    for n in notes: print("NOTE " + n)
    for i in issues: print("ISSUE " + i)

    findings = issues + warnings
    current_keys = sorted(set(item.split(":", 1)[0].strip() for item in findings))
    try:
        alert_state = load_health_state(ALERT_STATE_PATH)
    except FileNotFoundError:
        alert_state = {}
    except Exception as exc:
        print("NOTE health alert dedupe state unreadable; treating current findings as new: " + str(exc)[:160])
        alert_state = {}

    old_active = set(alert_state.get("active_issues", []))
    old_alerted = set(alert_state.get("alerted_issues", []))
    old_alerted.intersection_update(current_keys)
    new_keys = set(current_keys) - old_alerted
    resolved_keys = old_active - set(current_keys)
    sent_keys = set(old_alerted)

    if new_keys or resolved_keys:
        parts = ["🩺 DASHBOARD HEALTH REPORT", stamp]
        if new_keys:
            parts.append("⚠️ नई समस्या / चेतावनी:")
            for item in (issues + warnings):
                key = item.split(":", 1)[0].strip()
                if key in new_keys:
                    parts.append("• " + item[:260])
        if resolved_keys:
            parts.append("✅ ठीक हुई समस्या:")
            parts.extend("• " + key for key in sorted(resolved_keys)[:8])
        parts.append("यह केवल सिस्टम रिपोर्ट है; कोई ट्रेड/ऑर्डर नहीं लगाया गया।")
        try:
            send_health_telegram("\n".join(parts)[:3900])
            sent_keys.update(new_keys)
            print("PASS Telegram health report sent: new=" + str(len(new_keys)) +
                  ", resolved=" + str(len(resolved_keys)))
        except Exception as exc:
            print("WARN Telegram health report could not be delivered: " + str(exc)[:220])
            # Do not mark undelivered findings as alerted; the next scheduled
            # health run will retry without spamming already delivered alerts.

    next_state = {
        "active_issues": current_keys,
        "alerted_issues": sorted(sent_keys.intersection(current_keys))
    }
    if next_state != alert_state:
        os.makedirs(os.path.dirname(ALERT_STATE_PATH), exist_ok=True)
        with open(ALERT_STATE_PATH, "w", encoding="utf-8") as handle:
            json.dump(next_state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    if issues:
        sys.exit(1)

    if warnings:
        print("Critical checks passed with " + str(len(warnings)) + " warning(s); Telegram alerting remains enabled.")
    else:
        print("All critical checks passed. Notes are informational; no trading actions were taken.")

if __name__ == "__main__":
    main()
