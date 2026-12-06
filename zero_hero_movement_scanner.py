#!/usr/bin/env python3
"""Unbounded-premium, movement-first Zero Hero scanner.
Alert-only: never submits orders. No balance, premium band, candle, RSI, EMA,
MACD, OI, volume, OTM-distance, or fixed-spread eligibility gate.
A contract must still be listed, unexpired, and have a coherent live quote.
"""
import json
import os
import time
from datetime import datetime, timezone, timedelta

from options_strong_signals import OPTION_API, get_json, telegram, expiry_ms

COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE")
STATE_PATH = "state/zero_hero_movement.json"
COOLDOWN_MS = 15 * 60 * 1000
TOP_MOVERS_PER_COIN = 5
USD_INR_REFERENCE = 95.0


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise RuntimeError("Zero Hero movement state must be an object")
        state.setdefault("contracts", {})
        state.setdefault("underlying", {})
        state.setdefault("last_alert", {})
        return state
    except FileNotFoundError:
        return {"contracts": {}, "underlying": {}, "last_alert": {}}


def save_state(state):
    os.makedirs("state", exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_PATH)


def contract_expiry(row, name):
    parts = name.split("-")
    value = str(row.get("expiry") or (parts[1] if len(parts) > 1 else ""))
    stamp = expiry_ms(value)
    if not stamp:
        return value, 0
    # Date-only expiry symbols remain eligible through the expiry date (UTC).
    if "T" not in value and not value.isdigit() and len(value) <= 10:
        stamp += 24 * 60 * 60 * 1000 - 1
    return value, stamp


def option_side(row, name):
    typ = str(row.get("option_type") or "").upper()
    if typ in ("C", "CALL") or name.upper().endswith(("-C", "-CALL")):
        return "CALL"
    if typ in ("P", "PUT") or name.upper().endswith(("-P", "-PUT")):
        return "PUT"
    return "UNKNOWN"


def scan_coin(coin, state, now):
    payload = get_json(OPTION_API.format(coin=coin), timeout=25)
    source = str(payload.get("source") or "unknown")
    if "coinswitch" not in source.lower():
        details = payload.get("details") if isinstance(payload.get("details"), list) else []
        print(coin + ": PAUSED — CoinSwitch option quotes are not verified; source=" + (source or "unknown") + "; details=" + str(details[-2:]) + "; no alert sent")
        return 0
    underlying = float(payload.get("underlying") or 0)
    rows = payload.get("rows")
    if underlying <= 0 or not isinstance(rows, list):
        raise RuntimeError("Underlying or option-chain rows unavailable")

    previous_underlying = state["underlying"].get(coin)
    underlying_change = None
    if isinstance(previous_underlying, dict) and float(previous_underlying.get("price") or 0) > 0:
        old = float(previous_underlying["price"])
        underlying_change = (underlying / old - 1.0) * 100.0
    state["underlying"][coin] = {"price": underlying, "ts": now}

    movers = []
    scanned = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("instrument_name") or "")
        side = option_side(row, name)
        if not name or side == "UNKNOWN":
            continue
        expiry, expiry_stamp = contract_expiry(row, name)
        if not expiry_stamp or expiry_stamp < now:
            continue
        try:
            bid = float(row.get("bid_price") or 0)
            ask = float(row.get("ask_price") or 0)
            mark = float(row.get("mark_price") or row.get("mark") or 0)
        except (TypeError, ValueError):
            continue
        # Only reject impossible/unexecutable quotes; no premium or spread band.
        if bid <= 0 or ask <= 0 or ask < bid:
            continue
        observed = (bid + ask) / 2.0 if ask > 0 else mark
        if observed <= 0:
            observed = mark
        if observed <= 0:
            continue
        scanned += 1
        key = coin + "|" + name
        previous = state["contracts"].get(key)
        premium_change = None
        if isinstance(previous, dict) and float(previous.get("observed") or 0) > 0:
            premium_change = (observed / float(previous["observed"]) - 1.0) * 100.0
        state["contracts"][key] = {
            "observed": observed, "bid": bid, "ask": ask, "ts": now,
            "underlying": underlying
        }
        # Movement-first: any observed premium expansion is eligible; no fixed
        # percentage, candle, indicator, balance, OI, volume, OTM or spread gate.
        if premium_change is not None and premium_change > 0:
            movers.append({
                "key": key, "name": name, "side": side, "expiry": expiry,
                "bid": bid, "ask": ask, "observed": observed,
                "premium_change": premium_change,
                "underlying_change": underlying_change,
                "strike": row.get("strike"),
                "delta": row.get("delta"), "gamma": row.get("gamma"),
                "oi": row.get("open_interest"), "volume": row.get("volume")
            })

    movers.sort(key=lambda x: x["premium_change"], reverse=True)
    # Dynamic gamma ranking: compare only currently rising, quoted contracts.
    # This is a relative reference, not a fixed premium, candle, or indicator gate.
    gamma_values = []
    for candidate in movers:
        try:
            candidate_gamma = float(candidate.get("gamma") or 0)
        except (TypeError, ValueError):
            candidate_gamma = 0.0
        if candidate_gamma > 0:
            gamma_values.append(candidate_gamma)
    gamma_values.sort()
    gamma_mid = gamma_values[(len(gamma_values) - 1) // 2] if gamma_values else None
    sent = 0
    for item in movers[:TOP_MOVERS_PER_COIN]:
        last = int(state["last_alert"].get(item["key"]) or 0)
        if now - last < COOLDOWN_MS:
            continue
        underlying_text = (
            f"{item['underlying_change']:+.4f}% since previous scan"
            if item["underlying_change"] is not None else "baseline not yet available"
        )
        try:
            gamma_value = float(item.get("gamma") or 0)
        except (TypeError, ValueError):
            gamma_value = 0.0
        aligned_underlying = (
            item["underlying_change"] is not None
            and ((item["side"] == "CALL" and item["underlying_change"] > 0)
                 or (item["side"] == "PUT" and item["underlying_change"] < 0))
        )
        is_gamma_blast = bool(
            gamma_mid is not None and gamma_value > 0
            and gamma_value >= gamma_mid and aligned_underlying
        )
        alert_type = "GAMMA BLAST — LIVE MOVEMENT ALERT" if is_gamma_blast else "ZERO HERO — LIVE MOVEMENT ALERT"
        message = (
            "🚀 " + alert_type + "\n"
            f"Coin: {coin} | Side: BUY {item['side']}\n"
            f"Contract: {item['name']} | Expiry: {item['expiry']}\n"
            f"Underlying: {underlying:.8g} USD | Move: {underlying_text}\n"
            f"Option premium expansion: +{item['premium_change']:.4f}% since previous scan\n"
            f"Live Bid / Ask: {item['bid']:.10g} / {item['ask']:.10g}\n"
            f"Observed premium: {item['observed']:.10g} (native API quote units; no fixed premium band)\n"
            f"Strike: {item['strike'] or 'API not supplied'} | Delta: {item['delta'] or 'not supplied'} | Gamma: {item['gamma'] or 'not supplied'}\n"
            f"OI: {item['oi'] or 'not supplied'} | Volume: {item['volume'] or 'not supplied'}\n"
            f"Source: {source}\n"
            "Status: movement detected, not a guaranteed entry. Check live executable quote, expiry and risk before any trade. No order was placed."
        )
        telegram(message)
        state["last_alert"][item["key"]] = now
        sent += 1

    print(f"{coin}: scanned {scanned} live-quoted contracts across all listed premium values; rising-premium candidates={len(movers)}; dynamic gamma reference={gamma_mid}; alerts={sent}")
    return sent


def main():
    state = load_state()
    now = int(time.time() * 1000)
    total = errors = 0
    for coin in COINS:
        try:
            total += scan_coin(coin, state, now)
        except Exception as exc:
            errors += 1
            print(f"{coin}: ZERO HERO MOVEMENT SCAN ERROR: {str(exc)[:240]}")
    save_state(state)
    print(f"Zero Hero movement scan complete: alerts={total}; coin errors={errors}")
    if errors == len(COINS):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
