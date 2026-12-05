#!/usr/bin/env python3
"""Independent, strict BTC/ETH 15m jackpot option alerts. Alert-only; never places orders."""
import json
import math
import os
import sys
from datetime import datetime, timezone

from options_strong_signals import (
    OPTION_API, candles, ema, expiry_ms, get_json, rsi, telegram, trend_strength
)

JACKPOT_COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE")
STATE_PATH = "state/jackpot_option_signals.json"
TP1_MULTIPLIER = 2.0
TP2_MULTIPLIER = 5.0
TP3_MULTIPLIER = 10.0

def market_stop_loss(entry, underlying_atr, delta):
    """Return (stop, risk_unit) from same-contract USD premium and underlying USD ATR."""
    entry = float(entry)
    underlying_atr = float(underlying_atr)
    delta = abs(float(delta))
    if not all(math.isfinite(x) for x in (entry, underlying_atr, delta)):
        raise ValueError("Market SL inputs must be finite")
    risk_unit = underlying_atr * delta
    if entry <= 0 or underlying_atr <= 0 or not 0 < delta <= 1 or not 0 < risk_unit < entry:
        raise ValueError("Market SL unavailable: valid premium, ATR and Delta required")
    return entry - risk_unit, risk_unit



def save_jackpot_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def strict_jackpot_signal(coin):
    """Early alert from the currently forming 15m candle; one alert per candle."""
    rows, source = candles(coin)
    if len(rows) < 35:
        raise RuntimeError("Jackpot के लिए पर्याप्त 15m candles उपलब्ध नहीं हैं")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    current = rows[-1]
    candle_open = int(float(current[0]))
    age = now_ms - candle_open
    if age < -60000 or age > 20 * 60 * 1000:
        raise RuntimeError("15m market candle stale/future है; Jackpot scan सुरक्षित रूप से रोका गया")
    closed = rows[:-1]
    if len(closed) < 30:
        raise RuntimeError("Jackpot confirmation के लिए पर्याप्त closed 15m candles नहीं हैं")
    op, high, low, close, volume = (float(current[i]) for i in (1, 2, 3, 4, 5))
    candle_range = high - low
    if candle_range <= 0 or volume <= 0:
        print(f"{coin}: 15m signal rejected — invalid candle range/volume (range={candle_range:.6g}, volume={volume:.6g})")
        return None
    closes = [float(x[4]) for x in closed]
    highs = [float(x[2]) for x in closed]
    lows = [float(x[3]) for x in closed]
    _, atr_value = trend_strength(highs, lows, closes, 14)
    if not atr_value or atr_value <= 0:
        raise RuntimeError("Jackpot market SL के लिए valid 15m ATR उपलब्ध नहीं")
    volumes = [float(x[5]) for x in closed]
    e9 = ema(closes[-30:], 9)
    e21 = ema(closes[-50:], 21)
    rv = rsi(closes[-60:] + [close], 14)
    avg_volume = sum(volumes[-20:]) / 20.0
    volume_ratio = volume / avg_volume if avg_volume > 0 else 0.0
    body_ratio = abs(close - op) / candle_range
    close_location = (close - low) / candle_range
    spread_pct = abs(e9 - e21) / close * 100.0 if close > 0 else 0.0
    base_high = max(highs[-4:])
    base_low = min(lows[-4:])
    early_bull = (
        high > base_high and close > op and close > e9
        and e9 >= e21 * 0.995 and 48 <= rv <= 78
        and body_ratio >= 0.30 and close_location >= 0.60
        and volume_ratio >= 0.35
    )
    early_bear = (
        low < base_low and close < op and close < e9
        and e9 <= e21 * 1.005 and 22 <= rv <= 52
        and body_ratio >= 0.30 and close_location <= 0.40
        and volume_ratio >= 0.35
    )
    if early_bull:
        direction, phase = "STRONG BUY CALL", "LIVE EARLY IGNITION"
    elif early_bear:
        direction, phase = "STRONG BUY PUT", "LIVE EARLY IGNITION"
    else:
        bull_checks = {"breakout_high": high > base_high, "green_candle": close > op, "close_above_ema9": close > e9, "ema9_near_or_above_ema21": e9 >= e21 * 0.995, "rsi_48_to_78": 48 <= rv <= 78, "body_at_least_30pct": body_ratio >= 0.30, "close_in_top_40pct": close_location >= 0.60, "volume_at_least_0.35x": volume_ratio >= 0.35}
        bear_checks = {"breakdown_low": low < base_low, "red_candle": close < op, "close_below_ema9": close < e9, "ema9_near_or_below_ema21": e9 <= e21 * 1.005, "rsi_22_to_52": 22 <= rv <= 52, "body_at_least_30pct": body_ratio >= 0.30, "close_in_bottom_40pct": close_location <= 0.40, "volume_at_least_0.35x": volume_ratio >= 0.35}
        failed_bull = [k for k, v in bull_checks.items() if not v]
        failed_bear = [k for k, v in bear_checks.items() if not v]
        print(f"{coin}: 15m ignition not confirmed — CALL failed: {','.join(failed_bull)}; PUT failed: {','.join(failed_bear)}; RSI={rv:.1f}, volume={volume_ratio:.2f}x, body={body_ratio:.2f}, close-location={close_location:.2f}")
        return None
    return {
        "direction": direction, "phase": phase, "price": close, "rsi": rv,
        "ema9": e9, "ema21": e21, "candle_time": candle_open,
        "source": source, "volume_ratio": volume_ratio,
        "body_ratio": body_ratio, "spread_pct": spread_pct,
        "direction_timeframe": "15m LIVE", "atr": atr_value,
    }


def best_jackpot_option(coin, direction, underlying, payload):
    """Choose liquid, live-quoted OTM contracts in the ₹1–₹100 premium band."""
    source = str(payload.get("source") or "")
    # Use only the dashboard's known public option providers for each supported asset.
    # A contract still needs a valid live bid/ask and OI or volume below.
    allowed_sources = {
        "BTC": ("deribit",),
        "ETH": ("deribit",),
        "BNB": ("gate.io",),
        "ZEC": ("paradex", "derive"),
        "DOGE": ("bybit", "binance", "gate.io"),
    }
    if not any(provider in source.lower() for provider in allowed_sources.get(coin, ())):
        raise RuntimeError(f"{coin} के लिए अनुमत live option provider नहीं मिला: {source or 'unknown'}")
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise RuntimeError("Options gateway response में rows नहीं हैं")
    wanted_side = "C" if "CALL" in direction else "P"
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    candidates = []
    rejected = {"malformed_contract": 0, "invalid_expiry": 0, "expired": 0, "wrong_call_put_side": 0, "not_otm": 0, "bad_bid_ask_or_no_liquidity": 0, "spread_over_10pct": 0, "premium_below_₹1": 0, "premium_above_₹100": 0}
    premium_1_to_2_candidates = 0
    scanned = 0
    for row in raw_rows:
        scanned += 1
        if not isinstance(row, dict):
            continue
        name = str(row.get("instrument_name") or "")
        parts = name.split("-")
        if not name or len(parts) < 4:
            rejected["malformed_contract"] += 1
            continue
        expiry = str(row.get("expiry") or parts[1])
        expiry_stamp = expiry_ms(expiry)
        if not expiry_stamp:
            rejected["invalid_expiry"] += 1
            continue
        # Date-only symbols such as 05DEC26 represent the whole expiry date,
        # not midnight UTC. Keep them eligible during that date; live Bid/Ask
        # validation below still rejects contracts whose market has expired.
        expiry_text = str(expiry).strip()
        date_only = ("T" not in expiry_text and not expiry_text.isdigit()
                     and len(expiry_text) <= 10)
        expiry_cutoff = expiry_stamp + (24 * 60 * 60 * 1000 - 1 if date_only else 0)
        if expiry_cutoff < now_ms:
            rejected["expired"] += 1
            continue
        option_type = str(row.get("option_type") or "").upper()
        is_side = (
            option_type in (wanted_side, "CALL" if wanted_side == "C" else "PUT")
            or name.upper().endswith("-" + wanted_side)
            or name.upper().endswith("-" + ("CALL" if wanted_side == "C" else "PUT"))
        )
        if not is_side:
            rejected["wrong_call_put_side"] += 1
            continue
        try:
            strike = float(row.get("strike") or parts[2])
            bid = float(row.get("bid_price") or 0)
            ask = float(row.get("ask_price") or 0)
            oi = float(row.get("open_interest") or 0)
            volume = float(row.get("volume") or 0)
            gamma = abs(float(row.get("gamma") or 0))
            delta = abs(float(row.get("delta") or 0))
        except (TypeError, ValueError):
            rejected["bad_bid_ask_or_no_liquidity"] += 1
            continue
        if wanted_side == "C" and strike <= underlying:
            rejected["not_otm"] += 1
            continue
        if wanted_side == "P" and strike >= underlying:
            rejected["not_otm"] += 1
            continue
        if not (strike > 0 and bid > 0 and ask >= bid and (oi > 0 or volume > 0)):
            rejected["bad_bid_ask_or_no_liquidity"] += 1
            continue
        midpoint = (bid + ask) / 2.0
        spread = (ask - bid) / midpoint if midpoint > 0 else 999
        if spread > 0.10:
            rejected["spread_over_10pct"] += 1
            continue
        # Dashboard normalizes most option premiums to underlying-coin units.
        # Bybit DOGE premiums are already USDT, so do not multiply those quotes again.
        quote_is_usd = coin == "DOGE" and "bybit" in source.lower()
        bid_usd = bid if quote_is_usd else bid * underlying
        ask_usd = ask if quote_is_usd else ask * underlying
        premium_inr = ask_usd * 95.0
        if 1.0 <= premium_inr <= 2.0:
            premium_1_to_2_candidates += 1
        if premium_inr < 1.0:
            rejected["premium_below_₹1"] += 1
            continue
        if premium_inr > 100.0:
            rejected["premium_above_₹100"] += 1
            continue
        candidates.append({
            "name": name, "strike": strike, "expiry": expiry,
            "expiry_rank": expiry_stamp, "bid": bid_usd, "ask": ask_usd,
            "entry": ask_usd, "spread": spread, "premium_inr": premium_inr,
            "gamma": gamma, "delta": delta, "oi": oi, "volume": volume,
        })
    if not candidates:
        summary = ", ".join(f"{k}={v}" for k, v in rejected.items())
        raise RuntimeError(f"कोई OTM live-provider contract नहीं मिला; rows={scanned}; ₹1–₹2 योग्य live candidates={premium_1_to_2_candidates}; rejection counts: {summary}")
    selected = min(
        candidates,
        key=lambda x: (
            x["expiry_rank"], x["premium_inr"], x["spread"],
            -x["gamma"], -(x["oi"] + x["volume"]),
        ),
    )
    selected["premium_1_to_2_candidates"] = premium_1_to_2_candidates
    # Advisory label only; it does not bypass the strict signal or quote filters.
    risk_points = 0
    risk_notes = []
    if selected["spread"] > 0.05:
        risk_points += 1
        risk_notes.append("spread 5% से अधिक")
    if selected["gamma"] <= 0:
        risk_points += 1
        risk_notes.append("Gamma डेटा उपलब्ध/सकारात्मक नहीं")
    if selected["delta"] <= 0 or selected["delta"] >= 1:
        risk_points += 1
        risk_notes.append("Delta असामान्य/अनुपलब्ध")
    if selected["oi"] <= 0:
        risk_points += 1
        risk_notes.append("Open Interest शून्य; केवल volume उपलब्ध")
    if selected["volume"] <= 0:
        risk_points += 1
        risk_notes.append("Volume शून्य; केवल Open Interest उपलब्ध")
    selected["risk_level"] = "HIGH" if risk_points >= 3 else ("CAUTION" if risk_points >= 1 else "CHECKED")
    selected["risk_notes"] = risk_notes
    return selected

def main():
    state = {}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise RuntimeError("Jackpot duplicate-state file format गलत है")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        print("Jackpot state read failed; refusing to overwrite: " + str(exc), file=sys.stderr)
        raise SystemExit(1)

    sent = 0
    errors = 0
    for coin in JACKPOT_COINS:
        try:
            signal = strict_jackpot_signal(coin)
            if not signal:
                print(coin + ": strict Jackpot conditions not met")
                continue

            payload = get_json(OPTION_API.format(coin=coin), timeout=25)
            underlying = float(payload.get("underlying") or 0)
            if underlying <= 0:
                raise RuntimeError("Options gateway underlying price unavailable")

            option = best_jackpot_option(coin, signal["direction"], underlying, payload)
            key = "JACKPOT|" + coin + "|" + option["name"] + "|" + signal["direction"]
            stamp = str(signal["candle_time"])
            if state.get(key) == stamp:
                print(coin + ": Jackpot duplicate already sent for this closed candle")
                continue

            # Initial stop uses live underlying 15m ATR × this contract Delta.
            # Both risk and premium are compared in USD units.
            option["sl"], option["risk_unit"] = market_stop_loss(
                option["entry"], signal["atr"], option["delta"]
            )
            # Existing Jackpot premium-multiple targets remain unchanged.
            option["tp1"] = option["entry"] * TP1_MULTIPLIER
            option["tp2"] = option["entry"] * TP2_MULTIPLIER
            option["tp3"] = option["entry"] * TP3_MULTIPLIER
            quote_source = str(payload.get("source") or "unknown")
            side = "BUY CALL" if "CALL" in signal["direction"] else "BUY PUT"
            message = (
                "💎 JACKPOT " + coin + " — " + signal["phase"] + " (15m)\n"
                + side + "\n"
                + "Contract: " + option["name"] + "\n"
                + f"Strike: {option['strike']:,.2f} | Expiry: {option['expiry']}\n"
                + f"Underlying: {underlying:,.2f} USD\n"
                + f"Bid: {option['bid']:.4f} USD | Ask: {option['ask']:.4f} USD\n"
                + f"Suggested LIMIT BUY: {option['entry']:.4f} USD (लगभग ₹{option['premium_inr']:.2f} प्रति premium unit)\n"
                + f"🛑 Market SL (15m ATR × |Delta|): {option['sl']:.4f} USD\n"
                + f"Underlying ATR: {signal['atr']:.6g} USD | Delta: {abs(float(option['delta'])):.4f} | Risk unit: {option['risk_unit']:.6g} USD\n"
                + f"🎯 TP1 (2x premium): {option['tp1']:.4f} USD\n"
                + f"🎯 TP2 (5x premium): {option['tp2']:.4f} USD\n"
                + f"🚀 JACKPOT TP3 (10x premium): {option['tp3']:.4f} USD\n"
                + f"Spread: {option['spread']*100:.2f}% (max 10%) | OTM | Gamma: {option['gamma']:.6g} | Delta: {option['delta']:.4f}\n"
                + f"🧾 Risk Advisor Check: {option['risk_level']} | ₹1–₹2 eligible contracts in scan: {option['premium_1_to_2_candidates']}\n"
                + ("Risk notes: " + ", ".join(option["risk_notes"]) + "\n" if option["risk_notes"] else "Risk notes: कोई अतिरिक्त quote/Gamma/Delta चेतावनी नहीं; नुकसान का जोखिम बना रहता है।\n")
                + f"RSI14: {signal['rsi']:.1f} | EMA9: {signal['ema9']:.2f} | EMA21: {signal['ema21']:.2f}\n"
                + f"Volume: {signal['volume_ratio']:.2f}x 20-candle average | EMA gap: {signal['spread_pct']:.2f}%\n"
                + f"15m live-candle source: {signal['source']} | Option source: {quote_source}\n"
                + "₹1–₹100 premium band; live OTM quote only. 10x target बहुत high-risk और non-guaranteed है; premium शून्य तक जा सकता है। "
                + "Signal only — कोई order अपने-आप place नहीं होगा।"
            )

            telegram(message)

            # Share the existing premium monitor ledger; unique JACKPOT key keeps
            # this record separate from normal signals without changing their rules.
            positions_path = "state/option_positions.json"
            try:
                with open(positions_path, "r", encoding="utf-8") as pf:
                    positions = json.load(pf)
                if not isinstance(positions, list):
                    raise RuntimeError("Option positions ledger format गलत है")
            except FileNotFoundError:
                positions = []
            except json.JSONDecodeError as exc:
                raise RuntimeError("Option positions ledger invalid JSON; not overwritten: " + str(exc))

            # Each fresh confirmed candle gets its own tracking record.
            # Keep the signal dedupe key separate so an old entry cannot be reused.
            position_id = key + "|" + stamp
            if not any(p.get("key") == position_id for p in positions):
                positions.append({
                    "key": position_id,
                    "signal_key": key,
                    "signal_candle_time": stamp,
                    "signal_type": "JACKPOT",
                    "coin": coin,
                    "contract": option["name"],
                    "source": quote_source,
                    "entry": option["entry"],
                    "premium_inr": option["premium_inr"],
                    "gamma": option["gamma"],
                    "delta": option["delta"],
                    "signal_atr": signal["atr"],
                    "risk_unit": option["risk_unit"],
                    "risk_model": "DELTA_ATR_V1",
                    "sl": option["sl"],
                    "tp1": option["tp1"],
                    "tp2": option["tp2"],
                    "tp3": option["tp3"],
                    "peak": option["entry"],
                    "stage": 0,
                    "status": "ACTIVE",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                })
                os.makedirs("state", exist_ok=True)
                with open(positions_path, "w", encoding="utf-8") as pf:
                    json.dump(positions, pf, ensure_ascii=False, indent=2)
                    pf.write("\n")

            state[key] = stamp
            save_jackpot_state(state)
            sent += 1
            print(coin + ": JACKPOT alert sent " + option["name"])
        except Exception as exc:
            message = str(exc)
            # A strict quote/price/liquidity filter finding no matching contract is a normal safe skip,
            # not a failed workflow. Keep genuine provider/API/runtime failures visible as errors.
            if "कोई OTM live-provider contract नहीं मिला" in message:
                print(coin + ": SKIPPED — " + message + "; no alert sent")
                continue
            errors += 1
            print(coin + ": JACKPOT ERROR: " + message, file=sys.stderr)

    print(f"Jackpot completed. Alerts sent: {sent}; coin errors: {errors}")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
