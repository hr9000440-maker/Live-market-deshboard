#!/usr/bin/env python3
"""Read-only health checks for dashboard, option gateway, Telegram config and signal workflows.
Accepts verified per-coin futures REST fallback while still reporting unavailable feeds.
"""
import json, os, sys, time, datetime, urllib.request, urllib.error, urllib.parse, py_compile, subprocess

BASE = "https://live-market-deshboard.onrender.com"
PAGES = "https://hr9000440-maker.github.io/Live-market-deshboard/"
REPO = "hr9000440-maker/Live-market-deshboard"
COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE")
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
    """Read-only check using GitHub Actions secrets; no credentials are sent to Render."""
    try:
        from coinswitch_api import check_options_access
        data = check_options_access()
        if data.get("enabled"):
            print("PASS CoinSwitch Options API access: allowlisted; sample contracts=" +
                  str(data.get("contract_count_sample", 0)))
        else:
            message = str(data.get("message") or "access not enabled")[:180]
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

