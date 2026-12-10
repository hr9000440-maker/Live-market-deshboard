#!/usr/bin/env python3
"""Independent, strict BTC/ETH 15m jackpot option alerts. Alert-only; never places orders."""
import json
import math
import os
import sys
from datetime import datetime, timezone
from gammaflip_public import format_gammaflip_context

from options_strong_signals import (
    OPTION_API, candles, ema, expiry_ms, get_json, rsi, telegram, hourly_market_bias, five_minute_reversal_signal
)

JACKPOT_COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE", "MNT")
STATE_PATH = "state/jackpot_option_signals.json"
TP1_MULTIPLIER = 2.0
TP2_MULTIPLIER = 5.0
TP3_MULTIPLIER = 10.0


def jackpot_profit_targets(entry):
    """Return true 2x/5x/10x option-premium targets; reject invalid entries."""
    entry = float(entry)
    if not math.isfinite(entry) or entry <= 0:
        raise ValueError("Jackpot entry premium must be a finite positive number")
    return {
        "tp1": entry * TP1_MULTIPLIER,
        "tp2": entry * TP2_MULTIPLIER,
        "tp3": entry * TP3_MULTIPLIER,
    }


def save_jackpot_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def strict_jackpot_signal(coin):
    """Zero Hero / Jackpot trigger from the latest completed 15m candle; 1H is context only."""
    rows, source = candles(coin, "15m")
    if len(rows) < 35:
        raise RuntimeError("Jackpot के लिए पर्याप्त 15m candles उपलब्ध नहीं हैं")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 900000 <= now_ms]
    if len(closed) < 30:
        raise RuntimeError("Jackpot के लिए पर्याप्त completed 15m candles नहीं हैं")
    last = closed[-1]
    candle_open = int(float(last[0]))
    if now_ms - (candle_open + 900000) > 30 * 60 * 1000:
        raise RuntimeError("15m market candle stale है; Jackpot scan सुरक्षित रूप से रोका गया")
    op, high, low, close, volume = (float(last[i]) for i in (1, 2, 3, 4, 5))
    candle_range = high - low
    if candle_range <= 0:
        print(f"{coin}: 15m signal rejected — invalid candle range; volume is diagnostic only")
        return None
    history = closed[:-1]
    closes = [float(x[4]) for x in history]
    highs = [float(x[2]) for x in history]
    lows = [float(x[3]) for x in history]
    volumes = [float(x[5]) for x in history]
    e9 = ema(closes[-30:], 9)
    e21 = ema(closes[-50:], 21)
    rv = rsi(closes[-60:] + [close], 14)
    avg_volume = sum(volumes[-20:]) / 20.0
    volume_ratio = volume / avg_volume if avg_volume > 0 else 0.0
    body_ratio = abs(close - op) / candle_range
    close_location = (close - low) / candle_range
    spread_pct = abs(e9 - e21) / close * 100.0 if close > 0 else 0.0
    tr_values = [max(float(x[2])-float(x[3]), abs(float(x[2])-float(history[i-1][4])), abs(float(x[3])-float(history[i-1][4]))) for i,x in enumerate(history) if i > 0]
    atr = sum(tr_values[-14:]) / min(14, len(tr_values)) if tr_values else 0.0
    base_high = max(highs[-4:])
    base_low = min(lows[-4:])
    early_bull = high > base_high and close > op and close >= (high + low) / 2
    early_bear = low < base_low and close < op and close <= (high + low) / 2
    if early_bull:
        direction, phase = "STRONG BUY CALL", "15M CLOSED-CANDLE IGNITION"
    elif early_bear:
        direction, phase = "STRONG BUY PUT", "15M CLOSED-CANDLE IGNITION"
    else:
        print(f"{coin}: 15m ignition not confirmed; RSI={rv:.1f}, volume={volume_ratio:.2f}x, body={body_ratio:.2f}")
        return None
    try:
        h1 = hourly_market_bias(coin).get("direction", "UNAVAILABLE")
    except Exception as exc:
        h1 = "UNAVAILABLE"
        print(f"{coin}: 1H context unavailable (15m Jackpot scan continues): {str(exc)[:120]}")
    return {
        "direction": direction, "phase": phase, "price": close, "rsi": rv,
        "ema9": e9, "ema21": e21, "candle_time": candle_open,
        "source": source, "volume_ratio": volume_ratio, "atr": atr,
        "body_ratio": body_ratio, "spread_pct": spread_pct,
        "direction_timeframe": "15m", "market_bias_1h": h1,
    }


def completed_5m_entry_and_atr(coin, side):
    """Require a completed 5m breakout and return its 5m ATR for initial SL sizing."""
    rows, source = candles(coin, "5m")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 300000 <= now_ms]
    if len(closed) < 20:
        raise RuntimeError("5m entry/SL candles unavailable")
    last = closed[-1]
    if now_ms - (int(float(last[0])) + 300000) > 10 * 60 * 1000:
        raise RuntimeError("5m entry candle stale")
    op, high, low, close = (float(last[i]) for i in (1, 2, 3, 4))
    prior = closed[-4:-1]
    prior_high = max(float(x[2]) for x in prior)
    prior_low = min(float(x[3]) for x in prior)
    rng = high - low
    if rng <= 0:
        return None
    body = abs(close - op) / rng
    confirmed = (close > op and close > prior_high and body >= 0.35) if side == "C" else (close < op and close < prior_low and body >= 0.35)
    if not confirmed:
        return None
    trs = []
    for i in range(1, len(closed)):
        prev_close = float(closed[i-1][4])
        hi, lo = float(closed[i][2]), float(closed[i][3])
        trs.append(max(hi-lo, abs(hi-prev_close), abs(lo-prev_close)))
    atr5 = sum(trs[-14:]) / min(14, len(trs))
    return {"time": int(float(last[0])), "close": close, "atr": atr5, "source": source}


def best_jackpot_option(coin, direction, underlying, payload):
    """Choose liquid, live-quoted OTM contracts with positive executable premium; no upper cap."""
    source = str(payload.get("source") or "")
    # Use only the dashboard's known public option providers for each supported asset.
    # A contract still needs a valid live bid/ask and OI or volume below.
    allowed_sources = {
        # CoinSwitch DMA is the preferred provider when its authenticated
        # Options API returns live instruments and quotes. Keep existing
        # venue fallbacks for coins that use them when CoinSwitch is unavailable.
        "BTC": ("coinswitch", "deribit"),
        "ETH": ("coinswitch", "deribit"),
        "BNB": ("coinswitch", "gate.io"),
        "ZEC": ("coinswitch", "paradex", "derive"),
        "DOGE": ("coinswitch", "bybit", "binance", "gate.io"),
        "MNT": ("coinswitch", "bybit"),
    }
    if not any(provider in source.lower() for provider in allowed_sources.get(coin, ())):
        raise RuntimeError(f"{coin} के लिए अनुमत live option provider नहीं मिला: {source or 'unknown'}")
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise RuntimeError("Options gateway response में rows नहीं हैं")
    wanted_side = "C" if "CALL" in direction else "P"
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    candidates = []
    rejected = {"malformed_contract": 0, "invalid_expiry": 0, "expired": 0, "wrong_call_put_side": 0, "not_otm": 0, "bad_bid_ask_or_no_liquidity": 0, "spread_over_10pct": 0, "premium_below_₹0.01": 0}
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
        quote_is_usd = coin in ("DOGE", "MNT") and "bybit" in source.lower()
        bid_usd = bid if quote_is_usd else bid * underlying
        ask_usd = ask if quote_is_usd else ask * underlying
        premium_inr = ask_usd * 95.0
        if 1.0 <= premium_inr <= 2.0:
            premium_1_to_2_candidates += 1
        if premium_inr < 0.01:
            rejected["premium_below_₹0.01"] += 1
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


def classify_alert_status(option):
    """Separate watch alerts from paper-ready alerts using quote/Greeks quality."""
    checks = {
        "spread_ok": float(option.get("spread") or 0) <= 0.10,
        "gamma_available": float(option.get("gamma") or 0) > 0,
        "delta_valid": 0 < float(option.get("delta") or 0) < 1,
        "open_interest_available": float(option.get("oi") or 0) > 0,
        "volume_available": float(option.get("volume") or 0) > 0,
    }
    ready = all(checks.values())
    failed = [name for name, passed in checks.items() if not passed]
    return ("TRADE READY" if ready else "EARLY ALERT"), checks, failed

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
            signal = five_minute_reversal_signal(coin)
            if signal:
                print(coin + ": 5m reversal breakout overrides opposite 15m bias for early reversal capture")
            else:
                signal = strict_jackpot_signal(coin)
            if not signal:
                print(coin + ": no qualified 15m ignition or 5m reversal breakout")
                continue

            payload = get_json(OPTION_API.format(coin=coin), timeout=25)
            underlying = float(payload.get("underlying") or 0)
            if underlying <= 0:
                raise RuntimeError("Options gateway underlying price unavailable")

            side_code = "C" if "CALL" in signal["direction"] else "P"
            entry_5m = completed_5m_entry_and_atr(coin, side_code)
            if not entry_5m:
                print(coin + ": 15m direction ready; waiting for completed 5m entry breakout")
                continue
            option = best_jackpot_option(coin, signal["direction"], underlying, payload)
            key = "JACKPOT|" + coin + "|" + option["name"] + "|" + signal["direction"]
            stamp = str(signal["candle_time"])
            if state.get(key) == stamp:
                print(coin + ": Jackpot duplicate already sent for this closed candle")
                continue

            # 5m ATR sizes the initial stop; 15m ATR sizes profit targets.
            sl_risk_unit = entry_5m["atr"] * option["delta"]
            tp_risk_unit = signal["atr"] * option["delta"]
            if sl_risk_unit <= 0 or tp_risk_unit <= 0:
                raise RuntimeError("5m SL ATR or 15m TP ATR × option Delta unavailable; skip safely")
            option["sl"] = max(0.0, option["entry"] - sl_risk_unit)
            option["tp1"] = option["entry"] + 1.5 * tp_risk_unit
            option["tp2"] = option["entry"] + 2.5 * tp_risk_unit
            option["tp3"] = option["entry"] + 4.0 * tp_risk_unit
            quote_source = str(payload.get("source") or "unknown")
            alert_status, quality_checks, quality_failed = classify_alert_status(option)
            status_line = ("🟢 TRADE READY — PAPER ONLY" if alert_status == "TRADE READY"
                           else "🟡 EARLY ALERT — WAIT; TRADE NOT CONFIRMED")
            quality_line = ("Quote quality checks: spread ≤10%, Gamma, Delta, OI and volume passed"
                            if alert_status == "TRADE READY"
                            else "Early-alert reasons: " + ", ".join(quality_failed))
            side = "BUY CALL" if "CALL" in signal["direction"] else "BUY PUT"
            message = (
                "💎 GAMMA BLAST / ZERO HERO — " + signal["phase"] + " (15 मिनट की दिशा)\n"
                + "एंट्री: 5 मिनट की कैंडल से\n"
                + "स्टॉप लॉस (SL): 5 मिनट की कैंडल से\n"
                + "टारगेट (TP): 15 मिनट की कैंडल से\n"
                + status_line + "\n"
                + quality_line + "\n"
                + side + "\n"
                + "Contract: " + option["name"] + "\n"
                + f"Strike: {option['strike']:,.2f}\n"
                + f"Expiry: {option['expiry']}\n"
                + f"Underlying भाव: {underlying:,.2f} USD\n"
                + f"Option Bid: {option['bid']:.4f} USD\n"
                + f"Option Ask: {option['ask']:.4f} USD\n"
                + f"खरीद का संदर्भ भाव: {option['entry']:.4f} USD\n"
                + f"🛑 शुरुआती SL: {option['sl']:.4f} USD (5 मिनट ATR × Delta)\n"
                + f"🎯 TP1: {option['tp1']:.4f} USD (15 मिनट ATR × Delta)\n"
                + f"🎯 TP2: {option['tp2']:.4f} USD (15 मिनट ATR × Delta)\n"
                + f"🚀 TP3: {option['tp3']:.4f} USD (15 मिनट ATR × Delta)\n"
                + f"Spread: {option['spread']*100:.2f}% (अधिकतम 10%)\n"
                + "Contract स्थिति: OTM\n"
                + f"Gamma: {option['gamma']:.6g}\n"
                + f"Delta: {option['delta']:.4f}\n"
                + f"Risk Check: {option['risk_level']}\n"
                + f"₹1–₹2 वाले योग्य कॉन्ट्रैक्ट: {option['premium_1_to_2_candidates']}\n"
                + ("Risk notes: " + ", ".join(option["risk_notes"]) + "\n" if option["risk_notes"] else "Risk notes: कोई अतिरिक्त चेतावनी नहीं; नुकसान का जोखिम बना रहता है।\n")
                + f"RSI 14: {signal['rsi']:.1f}\n"
                + f"EMA 9: {signal['ema9']:.2f}\n"
                + f"EMA 21: {signal['ema21']:.2f}\n"
                + f"Volume: 20 कैंडल के औसत का {signal['volume_ratio']:.2f} गुना\n"
                + f"EMA अंतर: {signal['spread_pct']:.2f}%\n"
                + f"15 मिनट डेटा स्रोत: {signal['source']}\n"
                + f"Option डेटा स्रोत: {quote_source}\n"
                + format_gammaflip_context(coin, underlying) + "\n"
                + f"1 घंटे की दिशा (केवल जानकारी): {signal['market_bias_1h']}\n"
                + "यह केवल सूचना है। बाहरी venue का भाव CoinSwitch का execution price नहीं है।\n"
                + "10x लक्ष्य बहुत जोखिम वाला है; premium शून्य तक जा सकता है।\n"
                + "कोई ऑर्डर अपने-आप नहीं लगाया जाएगा।"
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
                    "entry_timeframe": "5m", "sl_timeframe": "5m", "tp_timeframe": "15m",
                    "sl_risk_unit": sl_risk_unit, "tp_risk_unit": tp_risk_unit,
                    "coin": coin,
                    "contract": option["name"],
                    "source": quote_source,
                    "entry": option["entry"],
                    "premium_inr": option["premium_inr"],
                    "gamma": option["gamma"],
                    "delta": option["delta"],
                    "sl": option["sl"],
                    "tp1": option["tp1"],
                    "tp2": option["tp2"],
                    "tp3": option["tp3"],
                    "peak": option["entry"],
                    "stage": 0,
                    "status": "PENDING_ENTRY",
                    "alert_status": alert_status,
                    "quality_checks": quality_checks,
                    "tracking_state": "WAITING_FOR_PAPER_ENTRY_LEVEL",
                    "entry_confirmed": False,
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
            # A stale/future candle is a coin-local safety skip, not a reason
            # to suppress valid scans for the other supported assets.
            if "15m market candle stale/future" in message:
                print(coin + ": SKIPPED — stale/future 15m candle; other coins continue")
                continue
            errors += 1
            print(coin + ": JACKPOT ERROR: " + message, file=sys.stderr)

    print(f"Jackpot completed. Alerts sent: {sent}; coin errors: {errors}")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
