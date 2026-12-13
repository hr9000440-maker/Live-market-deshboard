#!/usr/bin/env python3
"""Server-side premium monitor for contracts emitted by options_strong_signals.py.
Alert-only: never places or closes orders.
"""
import json, math, os, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timezone
from option_risk import resolve_option_delta

API = "https://live-market-deshboard.onrender.com/api/options/{coin}"
PATH = "state/option_positions.json"
TOKENS = ("TELEGRAM_BOT_TOKEN", "TELEGRAMBOTTOKAN", "TELEGRAM_BOT_TOKAN", "TELEGRAM_BOT_FATHER")

def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent":"live-market-dashboard/1.0","Accept":"application/json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())

def telegram(msg):
    tokens=list(dict.fromkeys(os.getenv(k,"").strip() for k in TOKENS if os.getenv(k,"").strip()))
    chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not tokens or not chat:
        raise RuntimeError("Telegram secrets missing")
    data=urllib.parse.urlencode({"chat_id":chat,"text":msg,"disable_web_page_preview":"true"}).encode()
    errors=[]
    for token in tokens:
        req=urllib.request.Request("https://api.telegram.org/bot"+token+"/sendMessage",data=data)
        try:
            with urllib.request.urlopen(req,timeout=20) as r:
                result=json.loads(r.read().decode())
            if result.get("ok"): return
            errors.append(str(result.get("description","Telegram error")))
        except urllib.error.HTTPError as e:
            errors.append("HTTP "+str(e.code))
            if e.code!=401: break
    raise RuntimeError("Telegram send failed: "+"; ".join(errors))

def runner_trailing_floor(entry, tp1, tp2, peak, previous_trail=0.0, stage=3, risk_unit=0.0):
    """Market-volatility trailing floor; ratchets only toward protection, never by a fixed percentage."""
    stage = int(stage)
    milestone_floor = entry if stage <= 1 else (tp1 if stage == 2 else tp2)
    volatility_floor = float(peak) - max(0.0, float(risk_unit or 0.0))
    return max(float(previous_trail or 0.0), float(entry), float(milestone_floor), volatility_floor)

def buy_option_levels_valid(entry, sl, tp1, tp2, tp3):
    """Validate BUY-option premium levels in one contract and one currency unit."""
    try:
        values = [float(value) for value in (entry, sl, tp1, tp2, tp3)]
    except (TypeError, ValueError, OverflowError):
        return False
    if not all(math.isfinite(value) for value in values):
        return False
    entry, sl, tp1, tp2, tp3 = values
    return 0 < sl < entry < tp1 < tp2 < tp3


def tighten_buy_option_stop(entry, existing_sl, candidate_sl):
    """Return a valid, monotonic BUY-option stop strictly below its entry."""
    entry = float(entry)
    candidate_sl = float(candidate_sl)
    try:
        existing_sl = float(existing_sl or 0.0)
    except (TypeError, ValueError, OverflowError):
        existing_sl = 0.0
    if not math.isfinite(entry) or not math.isfinite(candidate_sl) or entry <= 0:
        raise ValueError("BUY-option entry and candidate SL must be finite and positive")
    if candidate_sl <= 0 or candidate_sl >= entry:
        raise ValueError("BUY-option candidate SL must be strictly below entry")
    if not math.isfinite(existing_sl) or not (0 < existing_sl < entry):
        existing_sl = 0.0
    return max(existing_sl, candidate_sl) if existing_sl else candidate_sl




def contract_expiry_passed(contract, now=None):
    """Return True only when a recognizable Deribit-style expiry date is in the past."""
    parts = str(contract or "").split("-")
    if len(parts) < 2:
        return False
    try:
        expiry_date = datetime.strptime(parts[1].upper(), "%d%b%y").date()
    except ValueError:
        return False
    current = now or datetime.now(timezone.utc)
    # Deribit standard option expiry is 08:00 UTC on the contract date.
    expiry_at = datetime.combine(expiry_date, datetime.min.time(), tzinfo=timezone.utc).replace(hour=8)
    return current >= expiry_at


def main():
    try:
        with open(PATH,encoding="utf-8") as f: positions=json.load(f)
    except FileNotFoundError:
        positions=[]
    except json.JSONDecodeError as e:
        print("ERROR option positions ledger is invalid JSON; refusing to overwrite: " + str(e))
        raise SystemExit(1)
    changed=False
    cache={}
    # Share the latest warning timestamp across duplicate ledger entries for one contract.
    warning_time_by_contract={}
    for item in positions:
        if item.get("status") not in ("ACTIVE", "PENDING_ENTRY"):
            continue
        warning_key=str(item.get("coin",""))+"|"+str(item.get("contract",""))
        warning_value=item.get("last_data_warning_at")
        try:
            warning_dt=datetime.fromisoformat(str(warning_value).replace("Z","+00:00")) if warning_value else None
        except ValueError:
            warning_dt=None
        if warning_dt is not None:
            previous=warning_time_by_contract.get(warning_key)
            if previous is None or warning_dt > previous:
                warning_time_by_contract[warning_key]=warning_dt
    for p in positions:
        # Retry an undelivered Telegram result/risk alert, including for positions already closed.
        pending=p.get("pending_telegram")
        if pending:
            try:
                telegram(pending)
                p.pop("pending_telegram",None)
                changed=True
            except Exception as notify_error:
                print("WARN pending Telegram alert not delivered: "+str(notify_error))
                continue
        if p.get("status") not in ("ACTIVE", "PENDING_ENTRY", "RISK_LEVELS_UNAVAILABLE"): continue
        if p.get("status") == "RISK_LEVELS_UNAVAILABLE":
            # Retry legacy migration on each monitor cycle; market IV/Greeks may become available later.
            p["status"] = "ACTIVE" if (p.get("paper_entry_price") or p.get("entry_confirmed_at")) else "PENDING_ENTRY"
            changed = True
        coin=p["coin"]
        # Deribit removes expired contracts from its live instruments/summary APIs.
        # Stop tracking them as EXPIRED instead of repeatedly reporting a missing quote.
        if contract_expiry_passed(p.get("contract")):
            p["status"]="EXPIRED" if p.get("status") == "ACTIVE" else "EXPIRED_BEFORE_ENTRY"
            p["expired_at"]=datetime.now(timezone.utc).isoformat()
            p["monitor_note"]="Expiry date passed; live premium/SL tracking is no longer available."
            changed=True
            print(coin+" "+str(p.get("contract"))+": EXPIRED; live quote monitoring stopped")
            continue
        try:
            if coin not in cache: cache[coin]=get_json(API.format(coin=coin))
            payload=cache[coin]
            rows=payload.get("rows") or []
            row=next((x for x in rows if str(x.get("instrument_name") or "")==p["contract"]),None)
            if not row: raise RuntimeError("Contract quote unavailable")
            bid=float(row.get("bid_price") or 0)
            ask=float(row.get("ask_price") or 0)
            mark=float(row.get("mark_price") or 0)
            underlying=float(payload.get("underlying") or 0)
            if mark<=0: raise RuntimeError("Premium unavailable")
            # Never let an invalid/stale BUY-option stop reach the tracker or Telegram result logic.
            risk_anchor = float(p.get("paper_entry_price") or p.get("entry") or 0)
            if not buy_option_levels_valid(risk_anchor, p.get("sl"), p.get("tp1"), p.get("tp2"), p.get("tp3")):
                if "legacy_invalid_risk_levels" not in p:
                    p["legacy_invalid_risk_levels"] = {
                        "entry": risk_anchor, "sl": p.get("sl"), "tp1": p.get("tp1"),
                        "tp2": p.get("tp2"), "tp3": p.get("tp3")
                    }
                p["sl"] = p["tp1"] = p["tp2"] = p["tp3"] = None
                if p.get("signal_type") == "JACKPOT":
                    p["status"] = "RISK_LEVELS_UNAVAILABLE"
                    p["monitor_state"] = "LEGACY_JACKPOT_MARKET_LEVELS_UNAVAILABLE"
                    p["monitor_note"] = "Historical Jackpot record has no valid market-structure SL/TP; it is excluded from active paper tracking."
                    p["last_checked"] = datetime.now(timezone.utc).isoformat()
                    changed = True
                    print(coin + " " + str(p.get("contract")) + ": legacy Jackpot risk levels unavailable; marked non-active")
                    continue
                p.pop("risk_model", None)
                p["monitor_note"] = "Invalid BUY-option premium levels blocked; attempting safe risk-level rebuild. No trade-ready SL/TP is available."
                changed = True
                print(coin + " " + str(p.get("contract")) + ": invalid BUY-option risk levels blocked; attempting rebuild")
            # Migrate legacy fixed-percentage records to market-derived Delta-ATR levels.
            if p.get("signal_type") != "JACKPOT" and p.get("risk_model") not in ("DELTA_ATR_V1", "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE"):
                try:
                    signal_atr = float(p.get("signal_atr") or 0)
                except (TypeError, ValueError):
                    signal_atr = 0.0
                delta_info = resolve_option_delta(row, underlying)
                live_delta = float(delta_info["delta"]) if delta_info else float(p.get("delta") or 0)
                anchor = float(p.get("paper_entry_price") or p.get("entry") or 0)
                risk_unit = signal_atr * abs(live_delta)
                if anchor > 0 and signal_atr > 0 and 0 < live_delta <= 1 and 0 < risk_unit < anchor:
                    old_sl = float(p.get("sl") or 0)
                    p["delta"] = live_delta
                    if delta_info:
                        p["delta_source"] = delta_info["source"]
                    p["risk_unit"] = risk_unit
                    p["risk_model"] = "DELTA_ATR_V1"
                    # Never widen an existing stop during migration; keep the tighter level.
                    p["sl"] = tighten_buy_option_stop(anchor, old_sl, anchor - risk_unit)
                    p["tp1"] = anchor + 1.5 * risk_unit
                    p["tp2"] = anchor + 2.5 * risk_unit
                    p["tp3"] = anchor + 4.0 * risk_unit
                    p.pop("monitor_note", None)
                    p["monitor_state"] = "DELTA_ATR_LEVELS_REBUILT"
                    p["market_levels_rebuilt_at"] = datetime.now(timezone.utc).isoformat()
                    changed = True
                else:
                    p["status"] = "RISK_LEVELS_UNAVAILABLE"
                    p["legacy_fixed_levels"] = {
                        "sl": p.get("sl"), "tp1": p.get("tp1"),
                        "tp2": p.get("tp2"), "tp3": p.get("tp3")
                    }
                    p["sl"] = p["tp1"] = p["tp2"] = p["tp3"] = None
                    p["monitor_note"] = "Valid Delta-ATR risk inputs unavailable; fixed percentage levels are not reused."
                    p["last_checked"] = datetime.now(timezone.utc).isoformat()
                    changed = True
                    print(coin + " " + str(p.get("contract")) + ": Delta-ATR risk inputs unavailable; legacy fixed levels disabled")
                    continue
            # /api/options/{coin} normalizes every provider quote to underlying-coin
            # units; convert to USD once for all sources, including Paradex ZEC.
            premium=(bid if bid>0 else mark)*underlying
            if premium<=0: raise RuntimeError("USD premium conversion unavailable")
            ask_premium=ask*underlying if ask>0 else 0.0
            previous_premium=float(p.get("last_premium") or premium)
            extra_msgs=[]
            now=datetime.now(timezone.utc)
            snapshot_bucket=datetime.fromtimestamp(int(now.timestamp()) // 300 * 300, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            # New signals remain pending until public ASK reaches or exceeds the ABOVE trigger.
            # This is a simulated paper entry only; no exchange order or fill is claimed.
            if p.get("status") == "PENDING_ENTRY":
                if ask_premium > 0 and ask_premium >= float(p["entry"]):
                    if p.get("risk_model") == "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE":
                        # Re-anchor the already market-derived levels to the simulated ASK fill.
                        # Preserve their original distances; do not replace them with fixed R multiples.
                        planned_entry = float(p.get("entry") or ask_premium)
                        shift = ask_premium - planned_entry
                        prior_sl = float(p.get("sl") or 0) + shift
                        new_tp1 = float(p.get("tp1") or 0) + shift
                        new_tp2 = float(p.get("tp2") or 0) + shift
                        new_tp3 = float(p.get("tp3") or 0) + shift
                        risk_unit = ask_premium - prior_sl
                        if not (buy_option_levels_valid(ask_premium, prior_sl, new_tp1, new_tp2, new_tp3)
                                and risk_unit > 0):
                            p["status"] = "RISK_LEVELS_UNAVAILABLE"
                            p["monitor_state"] = "MARKET_STRUCTURE_LEVELS_INVALID_AT_FILL"
                            p["last_premium"] = premium
                            p["last_checked"] = datetime.now(timezone.utc).isoformat()
                            changed = True
                            print(coin + " " + str(p.get("contract")) + ": market-structure levels invalid at simulated fill; no paper entry activated")
                            continue
                        p["entry"] = ask_premium
                        p["sl"], p["tp1"], p["tp2"], p["tp3"] = prior_sl, new_tp1, new_tp2, new_tp3
                        p["risk_unit"] = risk_unit
                    elif p.get("signal_type") != "JACKPOT":
                        delta_info = resolve_option_delta(row, underlying)
                        live_delta = float(delta_info["delta"]) if delta_info else float(p.get("delta") or 0)
                        signal_atr = float(p.get("signal_atr") or 0)
                        risk_unit = signal_atr * abs(live_delta)
                        prior_sl = float(p.get("sl") or 0)
                        if not (signal_atr > 0 and 0 < live_delta <= 1 and 0 < risk_unit < ask_premium
                                and (prior_sl <= 0 or ask_premium > prior_sl)):
                            p["monitor_state"] = "DELTA_ATR_RISK_INPUT_UNAVAILABLE"
                            p["last_premium"] = premium
                            p["last_checked"] = datetime.now(timezone.utc).isoformat()
                            changed = True
                            print(coin + " " + str(p.get("contract")) + ": legacy risk inputs unavailable; paper entry not activated")
                            continue
                        p["delta"] = live_delta
                        if delta_info:
                            p["delta_source"] = delta_info["source"]
                        p["risk_unit"] = risk_unit
                        p["risk_model"] = "DELTA_ATR_V1"
                        p["sl"] = tighten_buy_option_stop(ask_premium, prior_sl, ask_premium - risk_unit)
                        p["tp1"] = ask_premium + 1.5 * risk_unit
                        p["tp2"] = ask_premium + 2.5 * risk_unit
                        p["tp3"] = ask_premium + 4.0 * risk_unit
                    p["status"] = "ACTIVE"
                    p["tracking_state"] = "LIVE_TRADE_TRACKING_PAPER"
                    p["entry_confirmed"] = True
                    p["paper_entry_price"] = ask_premium
                    p["planned_sl"] = p.get("sl")
                    p["planned_tp1"] = p.get("tp1")
                    p["planned_tp2"] = p.get("tp2")
                    p["planned_tp3"] = p.get("tp3")
                    p["entry_confirmed_at"] = datetime.now(timezone.utc).isoformat()
                    p["entry_fill_method"] = "SIMULATED_WHEN_PUBLIC_ASK_REACHED_LIMIT"
                    p["entry_level_alerted"] = True
                    extra_msgs.append(
                        f"🔵 LIVE TRADE TRACKING — PAPER ONLY; NOT A REAL ORDER\n{coin} {p['contract']}\n"
                        f"ABOVE trigger: {float(p['entry']):.4f} USD\nSimulated entry (ASK): {ask_premium:.4f} USD\n"
                        "Live quote monitoring starts now. This is a simulated paper entry; no exchange order was placed."
                    )
                else:
                    p["last_premium"] = premium
                    p["last_checked"] = datetime.now(timezone.utc).isoformat()
                    p["monitor_state"] = "WAITING_FOR_ENTRY_LEVEL"
                    changed = True
                    print(coin+" "+str(p.get("contract"))+": waiting for ASK >= ABOVE trigger")
                    continue
            # Paper/watch-only entry confirmation. ABOVE trigger is reached when live ASK >= suggested entry.
            # This is NOT an exchange fill and never claims a real order was executed.
            if not p.get("entry_level_alerted",False) and ask_premium>0 and ask_premium>=float(p["entry"]):
                extra_msgs.append(
                    f"🟢 PAPER ENTRY LEVEL REACHED — WATCH TRACKING ACTIVE\n{coin} {p['contract']}\n"
                    f"ABOVE trigger: {float(p['entry']):.4f} USD\nCurrent ASK: {ask_premium:.4f} USD\n"
                    "Limit level reached on public quote; actual order fill is NOT verified. No order placed."
                )
                p["entry_level_alerted"]=True
            # Report only actual sampled market quotes; never interpolate synthetic price rungs.
            suggested_entry=float(p["entry"])
            paper_entry=float(p.get("paper_entry_price") or suggested_entry)
            entry=paper_entry if p.get("status") == "ACTIVE" else suggested_entry
            peak=max(float(p.get("peak",entry)),premium)
            stage=int(p.get("stage",0)); p["peak"]=peak
            sl=float(p["sl"]); tp1=float(p["tp1"]); tp2=float(p["tp2"]); tp3=float(p["tp3"])
            msg=None
            rocket_msg=None
            move_pct=(premium/paper_entry-1.0)*100.0 if paper_entry>0 else 0.0
            jackpot = p.get("signal_type") == "JACKPOT"
            risk_unit = float(p.get("risk_unit") or 0.0)
            tp1_label = "market-structure TP1"
            tp2_label = "market-structure TP2"
            tp3_label = "market-structure TP3 / runner"
            # Once TP1 is reached, evaluate the live ratcheted trailing floor
            # before the original initial SL. This prevents a retracement from being
            # mislabeled as an initial-stop event and never lets the active stop widen.
            active_trail = 0.0
            if stage >= 1:
                active_trail = runner_trailing_floor(
                    entry, tp1, tp2, peak, p.get("trail", entry), stage=stage, risk_unit=risk_unit
                )
                p["trail"] = active_trail
            effective_stop = max(sl, active_trail) if stage >= 1 else sl
            if premium <= effective_stop:
                if stage >= 1:
                    msg=(f"📣 OPTION RESULT — 🔒 TRAILING SL HIT — EXIT\n"
                         f"Coin: {coin}\n"
                         f"Contract: {p['contract']}\n"
                         f"Entry: {entry:.4f} USD\n"
                         f"सबसे अच्छा Premium: {peak:.4f} USD\n"
                         f"अभी का Premium: {premium:.4f} USD\n"
                         f"Trailing SL: {effective_stop:.4f} USD\n"
                         f"Entry से बदलाव: {move_pct:+.2f}%\n"
                         "यह tracking में बंद हुआ है। कोई ऑर्डर नहीं लगाया गया।")
                    p["status"]="TRAIL_STOPPED"
                else:
                    msg=(f"📣 OPTION RESULT — 🛑 INITIAL SL HIT — EXIT\n"
                         f"Coin: {coin}\n"
                         f"Contract: {p['contract']}\n"
                         f"Entry: {entry:.4f} USD\n"
                         f"अभी का Premium: {premium:.4f} USD\n"
                         f"Stop Loss: {sl:.4f} USD\n"
                         f"Entry से बदलाव: {move_pct:+.2f}%\n"
                         "यह tracking में बंद हुआ है। कोई ऑर्डर नहीं लगाया गया।")
                    p["status"]="STOPPED"
                p["risk_stage"]=3
            elif premium>=tp3 and stage<3:
                # TP3 is a milestone, not the end of the trade: keep a runner open.
                # The trailing floor is monotonic and follows the peak; it never widens downward.
                p["stage"]=3
                trail=runner_trailing_floor(entry,tp1,tp2,peak,p.get("trail",entry),stage=3,risk_unit=risk_unit)
                p["trail"]=trail
                msg=(f"📣 OPTION RESULT — 🚀 TP3 HIT; RUNNER CONTINUES ({tp3_label})\n"
                     f"{coin} {p['contract']}\nEntry: {entry:.4f} USD\nCurrent Premium: {premium:.4f} USD\n"
                     f"TP3 milestone: {tp3:.4f} USD\nRunner trailing SL: {trail:.4f} USD\n"
                     f"Peak Premium: {peak:.4f} USD\nResult: {move_pct:+.2f}% premium change\n"
                     "No fixed final target; tracking continues until trailing SL is hit. No order was placed.")
            elif stage<2 and premium>=tp2:
                p["stage"]=2
                trail=runner_trailing_floor(entry,tp1,tp2,peak,entry,stage=2,risk_unit=risk_unit)
                p["trail"]=trail
                msg=f"📣 OPTION RESULT — 🎯 TP2 HIT ({tp2_label})\n{coin} {p['contract']}\nEntry: {entry:.4f} USD\nCurrent Premium: {premium:.4f} USD\nTP1: {tp1:.4f} | TP2: {tp2:.4f} USD\nResult: {move_pct:+.2f}% premium change\nTrailing SL activated: {trail:.4f} USD\nSignal only — no order placed."
            elif stage<1 and premium>=tp1:
                p["stage"]=1
                # At TP1 lock at break-even. If this same live quote has already
                # extended beyond TP1, ratchet immediately to the existing 85%-of-peak
                # runner floor; max() guarantees the stop never moves downward.
                trail = max(entry, peak - risk_unit) if peak > tp1 else entry
                p["trail"]=max(float(p.get("trail") or entry), trail)
                msg=(f"📣 OPTION RESULT — 🎯 TP1 HIT ({tp1_label})\n{coin} {p['contract']}\n"
                     f"Entry: {entry:.4f} USD\nCurrent Premium: {premium:.4f} USD\n"
                     f"TP1: {tp1:.4f} USD\nResult: {move_pct:+.2f}% premium change\n"
                     f"Trailing SL: {p['trail']:.4f} USD\nSignal only — no order placed.")
            elif stage>=1:
                # TP1/TP2/TP3 trailing floor only ratchets upward; stage 3 is an open-ended runner.
                trail=runner_trailing_floor(entry,tp1,tp2,peak,p.get("trail",entry),stage=stage,risk_unit=risk_unit)
                p["trail"]=trail
                if premium<=trail:
                    msg=f"📣 OPTION RESULT — 🔒 TRAILING SL HIT — EXIT\n{coin} {p['contract']}\nEntry: {entry:.4f} USD\nPeak Premium: {peak:.4f} USD\nCurrent Premium: {premium:.4f} USD\nTrailing SL: {trail:.4f} USD\nResult: {move_pct:+.2f}% premium change\nSignal closed for tracking. No order was placed."
                    p["status"]="TRAIL_STOPPED"
            # Advisory warnings are measured in fractions of the market-derived risk unit.
            if p.get("status")=="ACTIVE" and msg is None and not jackpot and risk_unit > 0:
                risk_stage=int(p.get("risk_stage",0))
                if premium <= entry - 0.90 * risk_unit and risk_stage < 2:
                    msg=f"⚠️ OPTION RISK WARNING — 0.9R FROM ENTRY\n{coin} {p['contract']}\nEntry: {entry:.4f} USD\nCurrent Bid/Mark: {premium:.4f} USD\nMarket SL: {sl:.4f} USD\nPlease review manually. No order was placed."
                    p["risk_stage"]=2
                elif premium <= entry - 0.70 * risk_unit and risk_stage < 1:
                    msg=f"⚠️ OPTION EARLY WARNING — 0.7R FROM ENTRY\n{coin} {p['contract']}\nEntry: {entry:.4f} USD\nCurrent Bid/Mark: {premium:.4f} USD\nMarket SL: {sl:.4f} USD\nPlease review manually. No order was placed."
                    p["risk_stage"]=1
            # One-time heads-up when premium covers 80% of the distance to each target.
            # Existing TP hit rules and trailing-stop logic remain unchanged.
            if p.get("status")=="ACTIVE" and msg is None:
                for target_no, target_value, target_label in (
                    (1, tp1, tp1_label), (2, tp2, tp2_label), (3, tp3, tp3_label)
                ):
                    near_key="tp"+str(target_no)+"_near_alerted"
                    threshold=entry+(target_value-entry)*0.80
                    if target_value>entry and not p.get(near_key,False) and premium>=threshold and premium<target_value:
                        progress=(premium-entry)/(target_value-entry)*100.0
                        msg=(f"🎯 OPTION TARGET APPROACH — TP{target_no} NEAR\n{coin} {p['contract']}\n"
                             f"Entry: {entry:.4f} USD\nCurrent Premium: {premium:.4f} USD\n"
                             f"TP{target_no}: {target_value:.4f} USD ({target_label})\n"
                             f"Target progress: {progress:.1f}%\n"
                             "Target is not yet hit. Review manually; no order was placed.")
                        p[near_key]=True
                        break
            # Extra momentum milestone is measured in market-derived R, not a fixed percent.
            if (not p.get("rocket_alerted",False)
                    and risk_unit > 0 and premium >= entry + 3.0 * risk_unit):
                rocket_msg=f"🚀 MOMENTUM ALERT — +3R PREMIUM MOVE\n{coin} {p['contract']}\nSimulated Entry: {entry:.4f} USD\nCurrent Premium: {premium:.4f} USD\nMove: {move_pct:+.2f}%\nSame signal — no new entry or order. Review the existing targets manually."
            if p.get("status") == "ACTIVE" and p.get("last_snapshot_bucket") != snapshot_bucket:
                movement = premium - previous_premium
                movement_pct = (movement / previous_premium * 100.0) if previous_premium > 0 else 0.0
                movement_word = "ऊपर" if movement > 0 else "नीचे" if movement < 0 else "स्थिर"
                extra_msgs.append(
                    f"🕔 OPTIONS 5-MIN LIVE UPDATE — {coin} {p['contract']}\\n"
                    f"Actual Bid Premium: {premium:.4f} USD | Ask Premium: {ask_premium:.4f} USD | Mark Premium: {mark*underlying:.4f} USD\\n"
                    f"पिछले snapshot से: {movement:+.4f} USD ({movement_pct:+.2f}%, {movement_word})\\n"
                    f"Paper Entry: {paper_entry:.4f} USD | P/L: {move_pct:+.2f}%\\n"
                    f"Active SL: {effective_stop:.4f} | TP1: {tp1:.4f} | TP2: {tp2:.4f} | TP3: {tp3:.4f} USD\\n"
                    f"Peak Premium: {peak:.4f} USD | Target stage: TP{int(p.get('stage',0))}\\n"
                    f"Quote source: Deribit/public reference feed | Slot UTC: {snapshot_bucket}\\n"
                    "Paper tracking only — no CoinSwitch order/fill is verified."
                )
                p["last_snapshot_bucket"] = snapshot_bucket
            p["last_premium"]=premium
            p["last_checked"]=now.isoformat()
            changed=True
            # Consolidate event alerts into one report; do not send a repetitive 5-minute heartbeat.
            if rocket_msg:
                extra_msgs.append(rocket_msg)
                p["rocket_alerted"]=True
            if p.get("status") == "ACTIVE" and (extra_msgs or msg or rocket_msg):
                report_entry=float(p.get("paper_entry_price") or entry)
                report_pct=(premium/report_entry-1.0)*100.0 if report_entry>0 else 0.0
                extra_msgs.append(
                    f"📋 PAPER TRACKING REPORT — {p.get('status','ACTIVE')}\n{coin} {p['contract']}\n"
                    f"Simulated Entry: {report_entry:.4f} USD | Current Bid/Mark: {premium:.4f} USD\n"
                    f"P/L: {report_pct:+.2f}% | SL: {sl:.4f} | TP1: {tp1:.4f} | TP2: {tp2:.4f} | TP3: {tp3:.4f} USD\n"
                    f"Target stage: TP{int(p.get('stage',0))} | Checked: {p.get('last_checked','—')}\n"
                    "Paper simulation only — no real order placed."
                )
            consolidated=[]
            # Do not send routine status snapshots. Only entry/TP/SL/rocket events
            # are user-facing; quote-health and repeated mark-to-market stay in logs.
            if extra_msgs: consolidated.extend(extra_msgs)
            if consolidated:
                report_text="\n\n".join(consolidated)
                try:
                    telegram(report_text)
                    print(coin+" "+p["contract"]+": tracking event report sent")
                except Exception as notify_error:
                    existing=str(p.get("pending_telegram") or "").strip()
                    p["pending_telegram"]=(existing+"\n\n"+report_text).strip()
                    print("WARN tracking report queued for retry "+coin+" "+p["contract"]+": "+str(notify_error))
        except Exception as e:
            print("WARN "+coin+" "+str(p.get("contract"))+": "+str(e))
            # If a legacy record's quote endpoint is temporarily down, its stored
            # signal ATR and Delta are still enough to migrate risk levels safely.
            if p.get("signal_type") != "JACKPOT" and p.get("risk_model") not in ("DELTA_ATR_V1", "UNDERLYING_MARKET_STRUCTURE_DELTA_ESTIMATE"):
                try:
                    signal_atr = float(p.get("signal_atr") or 0)
                    stored_delta = abs(float(p.get("delta") or 0))
                    anchor = float(p.get("paper_entry_price") or p.get("entry") or 0)
                    risk_unit = signal_atr * stored_delta
                    if anchor > 0 and signal_atr > 0 and 0 < stored_delta <= 1 and 0 < risk_unit < anchor:
                        old_sl = float(p.get("sl") or 0)
                        p["risk_unit"] = risk_unit
                        p["risk_model"] = "DELTA_ATR_V1"
                        p["sl"] = tighten_buy_option_stop(anchor, old_sl, anchor-risk_unit)
                        p["tp1"] = anchor + 1.5*risk_unit
                        p["tp2"] = anchor + 2.5*risk_unit
                        p["tp3"] = anchor + 4.0*risk_unit
                        p["monitor_state"] = "DELTA_ATR_LEVELS_REBUILT_FROM_STORED_GREEKS"
                        p["market_levels_rebuilt_at"] = datetime.now(timezone.utc).isoformat()
                        changed = True
                        print(coin+" "+str(p.get("contract"))+": legacy risk migrated from stored ATR/Delta despite quote outage")
                except (TypeError, ValueError):
                    pass
            # Keep quote outages in Actions logs; Telegram is reserved for trade signals/results.
            now=datetime.now(timezone.utc)
            warning_key=coin+"|"+str(p.get("contract",""))
            warning_time_by_contract[warning_key]=now
            p["last_data_warning_at"]=now.isoformat()
            changed=True
    if changed:
        os.makedirs("state",exist_ok=True)
        with open(PATH,"w",encoding="utf-8") as f:
            json.dump(positions,f,ensure_ascii=False,indent=2); f.write("\n")

if __name__=="__main__": main()
