#!/usr/bin/env python3
"""Read-only crypto paper outcome review. Never edits strategy rules or places orders."""
import json
import os
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone

PERF_PATH = "state/performance.json"
STATE_PATH = "state/signal_review_state.json"
REPORT_DIR = "reports"
MD_PATH = os.path.join(REPORT_DIR, "crypto-signal-review-latest.md")
JSON_PATH = os.path.join(REPORT_DIR, "crypto-signal-review-latest.json")
TOKENS = ("TELEGRAM_BOT_TOKEN", "TELEGRAMBOTTOKAN", "TELEGRAM_BOT_TOKAN", "TELEGRAM_BOT_FATHER")
WIN = {"TP2 HIT"}
LOSS = {"SL HIT"}
MIXED = {"SL AFTER TP1", "BREAKEVEN AFTER TP1", "AMBIGUOUS SL/TP SAME CANDLE", "AMBIGUOUS"}

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default

def pct(n, d):
    return round(100.0 * n / d, 1) if d else None

def classify(status):
    status = str(status or "UNKNOWN").upper()
    if status in WIN:
        return "WIN"
    if status in LOSS:
        return "LOSS"
    if status in MIXED or status == "TP1 HIT":
        return "MIXED_OR_UNRESOLVED"
    if status == "OPEN":
        return "OPEN"
    return "OTHER"

def telegram(message):
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    tokens = list(dict.fromkeys(os.getenv(k, "").strip() for k in TOKENS if os.getenv(k, "").strip()))
    if not chat or not tokens:
        print("Telegram credentials not available; report remains saved in repository.")
        return False
    for token in tokens:
        try:
            body = urllib.parse.urlencode({"chat_id": chat, "text": message}).encode()
            req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage", data=body)
            with urllib.request.urlopen(req, timeout=15) as response:
                if json.loads(response.read().decode("utf-8")).get("ok"):
                    return True
        except Exception as exc:
            print("Telegram delivery attempt failed:", str(exc)[:120])
    return False

def main():
    perf = load_json(PERF_PATH, {"trades": []})
    if not isinstance(perf, dict) or not isinstance(perf.get("trades"), list):
        raise SystemExit("performance.json schema invalid; refusing to overwrite or guess.")
    trades = [t for t in perf["trades"] if isinstance(t, dict)]
    # Join independent missed-move audit so review covers both failed alerts and moves with no signal.
    audit = load_json("state/signal_audit.json", {})
    market_moves = audit.get("market_moves", {}) if isinstance(audit, dict) else {}
    missed_moves = [m for m in market_moves.values()
                    if isinstance(m, dict) and m.get("status") == "MISSED_MOVE_NO_MATCHING_SIGNAL"]
    detected_moves = [m for m in market_moves.values() if isinstance(m, dict)]
    missed_by_coin = Counter(str(m.get("coin", "UNKNOWN")) for m in missed_moves)

    state = load_json(STATE_PATH, {"last_telegram_date": ""})
    if not isinstance(state, dict):
        raise SystemExit("review state schema invalid; refusing to reset.")
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()

    # A fresh report timestamp must not disguise an old performance ledger.
    trade_datetimes = []
    for trade in trades:
        raw_time = trade.get("createdAt") or trade.get("created_at")
        if not raw_time:
            continue
        try:
            parsed = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            trade_datetimes.append(parsed.astimezone(timezone.utc))
        except (TypeError, ValueError, OverflowError):
            continue
    earliest_trade_at = min(trade_datetimes).isoformat() if trade_datetimes else None
    latest_trade_dt = max(trade_datetimes) if trade_datetimes else None
    latest_trade_at = latest_trade_dt.isoformat() if latest_trade_dt else None
    latest_trade_age_hours = (
        round(max(0.0, (now - latest_trade_dt).total_seconds() / 3600.0), 1)
        if latest_trade_dt else None
    )
    timeframe_counts = Counter(
        str(t.get("timeframe") or t.get("interval") or "NOT_RECORDED").strip().upper()
        for t in trades
    )
    signal_type_counts = Counter(
        str(t.get("signalType") or t.get("signal_type") or "NOT_RECORDED").strip().upper()
        for t in trades
    )

    status_counts = Counter(str(t.get("status", "UNKNOWN")).upper() for t in trades)
    outcome_counts = Counter(classify(t.get("status")) for t in trades)
    closed = [t for t in trades if classify(t.get("status")) in ("WIN", "LOSS")]
    decisive = len(closed)
    wins = sum(classify(t.get("status")) == "WIN" for t in closed)
    losses = decisive - wins

    by_coin = defaultdict(Counter)
    by_side = defaultdict(Counter)
    for t in trades:
        outcome = classify(t.get("status"))
        by_coin[str(t.get("coin", "UNKNOWN"))][outcome] += 1
        by_side[str(t.get("side", "UNKNOWN"))][outcome] += 1

    suggestions = []
    if decisive < 10:
        suggestions.append("अभी निर्णायक TP2/SL परिणाम 10 से कम हैं; रणनीति बदलने के लिए नमूना छोटा है। डेटा जमा करें और मौजूदा नियम को baseline रखें।")
    else:
        wr = pct(wins, decisive)
        if wr < 40:
            suggestions.append("समग्र TP2 बनाम SL सफलता दर 40% से कम है। नए फ़िल्टर लागू न करें; पहले 1H trend, candle confirmation और live-entry slippage की अलग-अलग Paper Testing करें।")
        elif wr >= 60:
            suggestions.append("समग्र परिणाम अभी सकारात्मक दिख रहे हैं। मौजूदा नियम सुरक्षित रखें; किसी नए बदलाव को अलग Paper Test से तुलना किए बिना लाइव न करें।")
        else:
            suggestions.append("परिणाम मिश्रित हैं। Coin और BUY/SELL समूहों का नमूना बढ़ाएँ; अभी threshold बदलने का पर्याप्त प्रमाण नहीं है।")

    if latest_trade_age_hours is not None and latest_trade_age_hours > 24:
        suggestions.insert(
            0,
            f"Performance ledger का आखिरी signal {latest_trade_at} UTC है "
            f"({latest_trade_age_hours} घंटे पुराना); इसे आज की live accuracy न समझें।"
        )

    cohort_rows = []
    for label, groups in (("coin", by_coin), ("side", by_side)):
        for name, counts in sorted(groups.items()):
            n = counts["WIN"] + counts["LOSS"]
            if n >= 5:
                rate = pct(counts["WIN"], n)
                cohort_rows.append({"type": label, "name": name, "decisive": n,
                                    "wins": counts["WIN"], "losses": counts["LOSS"], "win_rate_pct": rate})
                if rate < 40:
                    suggestions.append(f"{name} ({label}) समूह में {n} निर्णायक परिणामों पर TP2 दर {rate}% है; इस समूह को अलग Paper Test/फिल्टर समीक्षा में रखें, लाइव नियम अभी न बदलें।")

    # Indicator-based comparisons only use new records that actually contain saved 1H metrics.
    feature_groups = defaultdict(lambda: Counter())
    for t in trades:
        m = t.get("signalMetrics") or {}
        outcome = classify(t.get("status"))
        if outcome not in ("WIN", "LOSS") or not isinstance(m, dict):
            continue
        try:
            rsi = float(m["rsi14"])
            bucket = "<50" if rsi < 50 else "50-60" if rsi < 60 else "60+"
            feature_groups[("RSI", bucket)][outcome] += 1
            vr = float(m["volumeRatio"])
            vb = "<1.0x" if vr < 1 else ">=1.0x"
            feature_groups[("Volume", vb)][outcome] += 1
            atr = float(m["atrPct"])
            ab = "<=1.5%" if atr <= 1.5 else ">1.5%"
            feature_groups[("ATR", ab)][outcome] += 1
        except (KeyError, TypeError, ValueError):
            continue
    feature_rows = []
    for (metric, bucket), counts in sorted(feature_groups.items()):
        n = counts["WIN"] + counts["LOSS"]
        if n >= 5:
            rate = pct(counts["WIN"], n)
            feature_rows.append({"metric": metric, "bucket": bucket, "decisive": n,
                                 "wins": counts["WIN"], "losses": counts["LOSS"], "win_rate_pct": rate})
            if rate < 40:
                suggestions.append(f"{metric} {bucket} समूह में {n} परिणामों पर TP2 दर {rate}% है; इसे संभावित कमजोरी मानकर और Paper Testing करें, इसे अभी hard filter न बनाएँ।")

    report = {
        "generated_at_utc": now.isoformat(),
        "total_signals": len(trades),
        "data_range_utc": {"first_trade": earliest_trade_at, "last_trade": latest_trade_at},
        "latest_trade_age_hours": latest_trade_age_hours,
        "performance_data_stale": bool(latest_trade_age_hours is not None and latest_trade_age_hours > 24),
        "timeframe_counts": dict(sorted(timeframe_counts.items())),
        "signal_type_counts": dict(sorted(signal_type_counts.items())),
        "missed_move_audit": {
            "detected_large_moves": len(detected_moves),
            "missed_moves_without_matching_signal": len(missed_moves),
            "by_coin": dict(missed_by_coin),
            "thresholds": {"15m_body_move_pct": 0.75, "15m_high_low_range_pct": 1.20}
        },
        "status_counts": dict(status_counts),
        "outcome_counts": dict(outcome_counts),
        "decisive_tp2_vs_sl": decisive,
        "tp2_wins": wins,
        "sl_losses": losses,
        "tp2_rate_pct_among_decisive": pct(wins, decisive),
        "open_signals": outcome_counts["OPEN"],
        "mixed_or_unresolved": outcome_counts["MIXED_OR_UNRESOLVED"],
        "by_coin": {k: dict(v) for k, v in sorted(by_coin.items())},
        "by_side": {k: dict(v) for k, v in sorted(by_side.items())},
        "cohort_comparisons": cohort_rows,
        "indicator_comparisons": feature_rows,
        "suggestions": suggestions,
        "limitations": [
            "TP2 vs SL दर केवल निर्णायक TP2 HIT और SL HIT रिकॉर्ड पर आधारित है; mixed/ambiguous/open परिणाम अलग रखे गए हैं।",
            "यह paper tracker का underlying spot outcome है, CoinSwitch option premium का वास्तविक P&L नहीं।",
            "Fees, spread, slippage और partial exits शामिल नहीं हैं; TP1 के बाद break-even रिकॉर्ड को जीत नहीं गिना गया।",
            "Indicator cohort में केवल नए signals शामिल होंगे जिनमें signalMetrics रिकॉर्ड है; पुराने records में यह डेटा नहीं है।",
            "कम-से-कम 5 परिणाम वाले समूह भी केवल समीक्षा संकेत हैं, प्रमाणित trading edge नहीं।",
            "Missed-move audit uses large completed 15m underlying candles and matching recorded paper signals; it may flag moves that were not realistically tradable after spread/slippage.",
            "The independent PRO diagnostic reports EMA/RSI/MACD blockers only; ADX and Supertrend remain unverified there and are never guessed."
        ]
    }

    os.makedirs(REPORT_DIR, exist_ok=True)
    with open(JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")

    lines = [
        "# Crypto Paper Signal Outcome Review", "",
        f"Report generated UTC: {report['generated_at_utc']}",
        f"Trade data range UTC: {earliest_trade_at or 'अज्ञात'} to {latest_trade_at or 'अज्ञात'}",
        f"Latest recorded signal age: {latest_trade_age_hours if latest_trade_age_hours is not None else 'अज्ञात'} hours",
        "",
        "## Data coverage (timeframe / signal type)", "",
        "| Recorded timeframe | Signals |",
        "|---|---:|"
    ]
    for label, count in sorted(timeframe_counts.items()):
        lines.append(f"| {label} | {count} |")
    lines += ["", "| Signal type | Signals |", "|---|---:|"]
    for label, count in sorted(signal_type_counts.items()):
        lines.append(f"| {label} | {count} |")
    if latest_trade_age_hours is not None and latest_trade_age_hours > 24:
        lines += ["", f"**पुराना डेटा:** आखिरी signal {latest_trade_age_hours} घंटे पुराना है; नीचे की दर live/current-day accuracy नहीं है।"]
    lines += ["", "## मुख्य परिणाम",
        f"- कुल सिग्नल: **{len(trades)}**",
        f"- निर्णायक परिणाम (TP2 या SL): **{decisive}**",
        f"- TP2 सफल: **{wins}**",
        f"- SL असफल: **{losses}**",
        f"- TP2 दर (केवल निर्णायक परिणाम): **{report['tp2_rate_pct_among_decisive'] if report['tp2_rate_pct_among_decisive'] is not None else 'अभी उपलब्ध नहीं'}%**",
        f"- अभी खुले: **{outcome_counts['OPEN']}**",
        f"- Mixed / ambiguous / unresolved: **{outcome_counts['MIXED_OR_UNRESOLVED']}**", "",
        "## Missed market movement audit",
        f"- Detected large completed 15m moves: **{len(detected_moves)}**",
        f"- No matching same-direction signal: **{len(missed_moves)}**",
        "- Detection threshold: 15m body move ≥0.75% or high-low range ≥1.20%.",
        "- These are missed-movement review flags, not proof that every move was safely tradable.", "",

        "## Coin के अनुसार परिणाम", "",
        "| Coin | TP2 | SL | Mixed/Unresolved | Open |",
        "|---|---:|---:|---:|---:|"
    ]
    for coin, c in sorted(by_coin.items()):
        lines.append(f"| {coin} | {c['WIN']} | {c['LOSS']} | {c['MIXED_OR_UNRESOLVED']} | {c['OPEN']} |")
    lines += ["", "## BUY / SELL परिणाम", "",
              "| Side | TP2 | SL | Mixed/Unresolved | Open |",
              "|---|---:|---:|---:|---:|"]
    for side, c in sorted(by_side.items()):
        lines.append(f"| {side} | {c['WIN']} | {c['LOSS']} | {c['MIXED_OR_UNRESOLVED']} | {c['OPEN']} |")
    lines += ["", "## संभावित सुधार सुझाव", ""]
    lines.extend("- " + s for s in suggestions)
    lines += ["", "## Indicator तुलना (कम-से-कम 5 निर्णायक परिणाम वाले समूह)", "",
              "| Indicator | Group | Sample | TP2 | SL | TP2 rate |",
              "|---|---|---:|---:|---:|---:|"]
    if feature_rows:
        for r in feature_rows:
            lines.append(f"| {r['metric']} | {r['bucket']} | {r['decisive']} | {r['wins']} | {r['losses']} | {r['win_rate_pct']}% |")
    else:
        lines.append("| अभी पर्याप्त metric records नहीं | — | 0 | 0 | 0 | — |")
    lines += ["", "## सावधानियाँ", ""]
    lines.extend("- " + x for x in report["limitations"])
    lines += ["", "**सुरक्षा नियम:** यह रिपोर्ट केवल विश्लेषण करती है। यह BUY/SELL thresholds, SL/TP, timeframe, expiry या exchange source अपने आप नहीं बदलती और कोई order नहीं लगाती।", ""]
    with open(MD_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"Review saved: {MD_PATH}, {JSON_PATH}; signals={len(trades)}; decisive={decisive}; TP2={wins}; SL={losses}")
    # One Telegram digest per India-local calendar date; UTC+5:30 is explicit and DST-free.
    india_day = (now.timestamp() + 19800)
    local_date = datetime.fromtimestamp(india_day, timezone.utc).date().isoformat()
    if state.get("last_telegram_date") != local_date:
        msg = ("📊 CRYPTO PAPER SIGNAL REVIEW\n"
               f"कुल सिग्नल: {len(trades)} | निर्णायक: {decisive}\n"
               f"TP2: {wins} | SL: {losses} | TP2 दर: {report['tp2_rate_pct_among_decisive'] if report['tp2_rate_pct_among_decisive'] is not None else 'N/A'}%\n"
               f"Open: {outcome_counts['OPEN']} | Mixed/Unresolved: {outcome_counts['MIXED_OR_UNRESOLVED']}\n"
               "सुझाव: " + suggestions[0] + "\n"
               "यह underlying paper-tracking रिपोर्ट है, option premium P&L नहीं। कोई live rule या order नहीं बदला गया।")
        if telegram(msg):
            state["last_telegram_date"] = local_date
            state["last_telegram_sent_at"] = now.isoformat()
        else:
            print("Daily Telegram digest not confirmed; it will retry on next run.")
    state["last_generated_at"] = now.isoformat()
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")

if __name__ == "__main__":
    main()
