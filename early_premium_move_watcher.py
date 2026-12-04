#!/usr/bin/env python3
"""Broad low-premium option movement watcher. Alert-only; no orders.

Tracks every returned contract across expiries. A wide/missing spread must not
hide a premium movement: quote quality is reported separately from movement.
"""
import json, os, time
from options_strong_signals import OPTION_API, get_json, telegram

COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE")
STATE = "state/early_premium_watch.json"
MAX_AGE_MIN = 20
LEVELS = (5, 10, 20, 35, 75, 150, 300)


def number(row, *keys):
    for key in keys:
        value = row.get(key)
        try:
            if value not in (None, ""):
                parsed = float(value)
                if parsed > 0:
                    return parsed
        except (TypeError, ValueError):
            pass
    return 0.0


def load():
    try:
        with open(STATE, encoding="utf-8") as handle:
            state = json.load(handle)
        if not isinstance(state, dict):
            raise ValueError("state must be an object")
        state.setdefault("contracts", {})
        state.setdefault("sent_levels", {})
        return state
    except FileNotFoundError:
        return {"contracts": {}, "sent_levels": {}}
    except Exception as exc:
        raise RuntimeError("Cannot read watcher state safely: " + str(exc))


def save(state):
    os.makedirs("state", exist_ok=True)
    temporary = STATE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, separators=(",", ":"), sort_keys=True)
    os.replace(temporary, STATE)


def side_of(row, name):
    option_type = str(row.get("option_type") or row.get("type") or "").upper()
    if option_type in ("C", "CALL"):
        return "CALL"
    if option_type in ("P", "PUT"):
        return "PUT"
    upper_name = name.upper()
    if upper_name.endswith(("-C", "-CALL")):
        return "CALL"
    if upper_name.endswith(("-P", "-PUT")):
        return "PUT"
    return "UNKNOWN"


def premium_of(row):
    """Prefer exchange mark/last; use mid only when those are absent."""
    premium = number(row, "mark_price", "mark", "last_price", "last", "premium", "ltp")
    bid = number(row, "bid_price", "best_bid", "bid")
    ask = number(row, "ask_price", "best_ask", "ask")
    if premium <= 0 and bid > 0 and ask >= bid:
        premium = (bid + ask) / 2
    return premium, bid, ask


def main():
    state = load()
    now = int(time.time() * 1000)
    seen = 0
    alerts = 0
    errors = 0
    missing_quotes = 0
    wide_spreads = 0

    for coin in COINS:
        try:
            payload = get_json(OPTION_API.format(coin=coin), timeout=25)
            rows = payload.get("rows")
            if not isinstance(rows, list) or not rows:
                raise RuntimeError("option rows missing/empty")

            coin_seen = 0
            for row in rows:  # Do not truncate at 1,500: scan the complete returned chain.
                if not isinstance(row, dict):
                    continue
                name = str(row.get("instrument_name") or row.get("symbol") or row.get("exchange_symbol") or "")
                if not name:
                    continue
                premium, bid, ask = premium_of(row)
                if premium <= 0:
                    continue

                quote_ok = bid > 0 and ask >= bid and ask > 0
                spread = ((ask - bid) / ((ask + bid) / 2) * 100) if quote_ok and (ask + bid) > 0 else None
                if not quote_ok:
                    missing_quotes += 1
                elif spread is not None and spread > 15:
                    wide_spreads += 1

                key = coin + "|" + name
                previous = state["contracts"].get(key, {})
                old_premium = number(previous, "premium", "mark")
                old_ts = int(previous.get("ts") or 0)

                # Save every positive premium even if bid/ask is absent or spread is wide.
                state["contracts"][key] = {
                    "premium": premium, "mark": premium, "bid": bid, "ask": ask,
                    "spread_pct": spread, "quote_ok": quote_ok, "ts": now,
                    "source": str(payload.get("source") or "options gateway"),
                }
                seen += 1
                coin_seen += 1

                if old_premium <= 0 or old_ts <= 0:
                    continue
                age_minutes = (now - old_ts) / 60000
                if age_minutes <= 0 or age_minutes > MAX_AGE_MIN:
                    continue

                change = (premium / old_premium - 1) * 100
                if abs(change) < LEVELS[0]:
                    continue
                level = max((value for value in LEVELS if abs(change) >= value), default=0)
                if not level:
                    continue

                direction = "UP" if change > 0 else "DOWN"
                alert_key = key + "|" + direction + "|" + str(level)
                bucket = str(now // 300000)
                if state["sent_levels"].get(alert_key) == bucket:
                    continue

                quote_status = (
                    f"Bid: {bid:.8g} | Ask: {ask:.8g} | Spread: {spread:.2f}%"
                    if quote_ok and spread is not None
                    else "Bid/Ask: unavailable — movement alert only, no entry"
                )
                if spread is not None and spread > 15:
                    quote_status += " | WIDE SPREAD: liquidity risk"

                message = (
                    "🟡 WATCH ALERT — PREMIUM " + direction + " (TRADE नहीं)\n"
                    + f"Coin: {coin} | {side_of(row, name)}\n"
                    + f"Contract: {name}\n"
                    + f"Premium: {old_premium:.8g} → {premium:.8g} ({change:+.1f}% in {age_minutes:.1f} min)\n"
                    + quote_status + "\n"
                    + f"Source: {payload.get('source') or 'options gateway'}\n"
                    + "यह movement alert है, BUY आदेश नहीं। Quote/liquidity की पुष्टि के बिना entry न लें। कोई order नहीं लगाया गया।"
                )
                telegram(message)
                state["sent_levels"][alert_key] = bucket
                alerts += 1

            print(f"{coin}: scanned {coin_seen} premium-bearing contracts from {len(rows)} returned rows")
        except Exception as exc:
            errors += 1
            print(f"{coin}: watcher error: {str(exc)[:220]}")

    # Bound state size without silently truncating the current scan.
    if len(state["contracts"]) > 30000:
        state["contracts"] = dict(sorted(
            state["contracts"].items(),
            key=lambda item: item[1].get("ts", 0), reverse=True
        )[:25000])
    if len(state["sent_levels"]) > 50000:
        state["sent_levels"] = dict(list(state["sent_levels"].items())[-35000:])

    save(state)
    print(
        "Early premium watcher complete: "
        f"contracts={seen}, alerts={alerts}, missing_quotes={missing_quotes}, "
        f"wide_spreads={wide_spreads}, errors={errors}"
    )
    if errors == len(COINS):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
