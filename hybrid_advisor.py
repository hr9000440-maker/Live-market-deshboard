"""Read-only hybrid market advisor. No order execution and no guessed option Greeks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


COINS = ("BTC", "ETH", "BNB", "ZEC", "MNT")
BASE = "https://api.bybit.com"


def _num(value):
    try:
        n = float(value)
        return n if n == n and abs(n) != float("inf") else None
    except (TypeError, ValueError, OverflowError):
        return None


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = value * alpha + result * (1.0 - alpha)
    return result


def _rsi(values, period=14):
    if len(values) < period + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0.0) for x in changes[-period:]]
    losses = [max(-x, 0.0) for x in changes[-period:]]
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _market_structure(closed):
    """Descriptive 15m market-structure context; never gates a trade signal."""
    highs = [_num(row[2]) for row in closed]
    lows = [_num(row[3]) for row in closed]
    closes = [_num(row[4]) for row in closed]
    if len(closed) < 12 or any(x is None for x in highs + lows + closes):
        return {"status": "DATA INCOMPLETE", "note": "Swing structure के लिए पर्याप्त closed candles नहीं।"}

    # Confirmed 2-left / 2-right swing points; exclude the newest two bars
    # because their pivots are not yet confirmed.
    swing_highs, swing_lows = [], []
    for i in range(2, len(closed) - 2):
        if highs[i] >= max(highs[i-2:i]) and highs[i] > max(highs[i+1:i+3]):
            swing_highs.append((i, highs[i]))
        if lows[i] <= min(lows[i-2:i]) and lows[i] < min(lows[i+1:i+3]):
            swing_lows.append((i, lows[i]))

    last_high = swing_highs[-1] if swing_highs else None
    last_low = swing_lows[-1] if swing_lows else None
    latest_close = closes[-1]
    prior_breaks = []
    for i in range(max(2, len(closed) - 30), len(closed) - 1):
        earlier_highs = [p[1] for p in swing_highs if p[0] < i]
        earlier_lows = [p[1] for p in swing_lows if p[0] < i]
        if earlier_highs and closes[i] > earlier_highs[-1]:
            prior_breaks.append("UP")
        elif earlier_lows and closes[i] < earlier_lows[-1]:
            prior_breaks.append("DOWN")
    prior_direction = prior_breaks[-1] if prior_breaks else None

    event = "NONE"
    direction = None
    broken_level = None
    if last_high and latest_close > last_high[1]:
        direction, broken_level = "UP", last_high[1]
    elif last_low and latest_close < last_low[1]:
        direction, broken_level = "DOWN", last_low[1]
    if direction:
        event = "CHoCH" if prior_direction and prior_direction != direction else "BOS"

    # Most recent three-candle fair-value gap, using completed candles only.
    gaps = []
    for i in range(max(2, len(closed) - 20), len(closed)):
        if lows[i] > highs[i-2]:
            gaps.append({"type": "BULLISH", "lower": highs[i-2], "upper": lows[i], "candle_close_time": int(closed[i][6])})
        elif highs[i] < lows[i-2]:
            gaps.append({"type": "BEARISH", "lower": highs[i], "upper": lows[i-2], "candle_close_time": int(closed[i][6])})

    # Candidate order block: last opposite-colour candle before the detected break.
    order_block = None
    if direction:
        for j in range(len(closed) - 2, max(-1, len(closed) - 8), -1):
            op, cl = _num(closed[j][1]), closes[j]
            opposite = (direction == "UP" and op > cl) or (direction == "DOWN" and cl > op)
            if opposite:
                order_block = {
                    "type": "BULLISH" if direction == "UP" else "BEARISH",
                    "low": lows[j], "high": highs[j],
                    "candle_close_time": int(closed[j][6]),
                    "definition": "last opposite-colour candle in the recent 5-candle lookback; candidate only"
                }
                break

    return {
        "status": "AVAILABLE",
        "structure": event,
        "direction": direction,
        "broken_level": broken_level,
        "last_swing_high": last_high[1] if last_high else None,
        "last_swing_low": last_low[1] if last_low else None,
        "fair_value_gap": gaps[-1] if gaps else None,
        "order_block": order_block,
        "method": "15m completed candles; 2-left/2-right confirmed swings; descriptive only, not a trade trigger"
    }


def _technical(fetch_json, coin, interval, limit=100):
    interval_code = {"1m": "1", "5m": "5", "15m": "15"}.get(interval, interval)
    rows = []
    data_source = "Bybit V5"
    try:
        url = f"https://api.bybit.com/v5/market/kline?category=linear&symbol={coin}USDT&interval={interval_code}&limit={limit}"
        payload = fetch_json(url, timeout=8, retries=1)
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            raise RuntimeError("Bybit candle API: " + str((payload or {}).get("retMsg", "invalid response")))
        # Bybit returns newest first; convert to ascending rows.
        raw_rows = (payload.get("result") or {}).get("list") or []
        for row in reversed(raw_rows):
            if not isinstance(row, list) or len(row) < 6:
                continue
            start_ms = int(row[0])
            close_ms = start_ms + (int(interval_code) * 60_000) - 1
            rows.append([start_ms, row[1], row[2], row[3], row[4], row[5], close_ms, row[6] if len(row) > 6 else "0"])
        if not rows:
            raise RuntimeError("Bybit returned no candles")
    except Exception as primary_error:
        # Public Binance USD-M futures candles are a read-only fallback if Bybit is blocked/unavailable.
        try:
            binance_interval = {"1": "1m", "5": "5m", "15": "15m"}[str(interval_code)]
            url = f"https://fapi.binance.com/fapi/v1/klines?symbol={coin}USDT&interval={binance_interval}&limit={limit}"
            raw_rows = fetch_json(url, timeout=8, retries=1)
            if not isinstance(raw_rows, list) or not raw_rows:
                raise RuntimeError("Binance returned no candles")
            rows = [row for row in raw_rows if isinstance(row, list) and len(row) >= 6]
            data_source = "Binance USD-M Futures (Bybit fallback)"
        except Exception as fallback_error:
            raise RuntimeError("Bybit failed: " + str(primary_error)[:90] + " | Binance fallback failed: " + str(fallback_error)[:90])
    if not rows:
        raise RuntimeError("Bybit returned no candles")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    closed = [r for r in rows if int(r[6]) < now_ms]
    if len(closed) < 25:
        raise RuntimeError("Not enough closed candles")
    closes = [_num(r[4]) for r in closed]
    highs = [_num(r[2]) for r in closed]
    lows = [_num(r[3]) for r in closed]
    volumes = [_num(r[5]) for r in closed]
    if any(x is None for x in closes + highs + lows + volumes):
        raise RuntimeError("Invalid candle values")
    ema9, ema21 = _ema(closes, 9), _ema(closes, 21)
    rsi = _rsi(closes, 14)
    true_ranges = []
    for i in range(1, len(closed)):
        true_ranges.append(max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1])))
    atr = sum(true_ranges[-14:]) / 14 if len(true_ranges) >= 14 else None
    recent_vol = sum(volumes[-5:]) / 5
    prior_vol = sum(volumes[-25:-5]) / 20 if len(volumes) >= 25 else None
    volume_ratio = recent_vol / prior_vol if prior_vol and prior_vol > 0 else None
    last = closes[-1]
    direction = "UP" if last > ema9 > ema21 else ("DOWN" if last < ema9 < ema21 else "MIXED")
    return {
        "direction": direction, "price": last, "ema9": ema9, "ema21": ema21,
        "rsi14": rsi, "atr14": atr, "volume_ratio": volume_ratio,
        "candle_close_time": int(closed[-1][6]), "data_source": data_source,
        "range_high": max(highs[-15:]), "range_low": min(lows[-15:]),
        **({"market_structure": _market_structure(closed)} if interval == "15m" else {}),
    }


def _coin(fetch_json, coin, flow):
    result = {"coin": coin, "status": "DATA UNAVAILABLE", "technical": {}, "flow": flow or {}}
    errors = []
    technical = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {tf: pool.submit(_technical, fetch_json, coin, tf) for tf in ("1m", "5m", "15m")}
        for tf, future in futures.items():
            try:
                technical[tf] = future.result()
            except Exception as exc:
                errors.append(tf + ": " + str(exc)[:100])
    result["technical"] = technical
    result["errors"] = errors
    if len(technical) != 3:
        result["note"] = "तीनों timeframe का बंद candle data उपलब्ध नहीं; कोई entry signal नहीं।"
        return result

    dirs = {tf: technical[tf]["direction"] for tf in ("1m", "5m", "15m")}
    rsi5 = technical["5m"]["rsi14"]
    flow_bias = (flow or {}).get("bias", "DATA INCOMPLETE")
    flow_score = int((flow or {}).get("score", 0) or 0)
    flow_ok_up = flow_bias == "BUY PRESSURE" and flow_score >= 48
    flow_ok_down = flow_bias == "SELL PRESSURE" and flow_score <= -48
    aligned_up = all(dirs[x] == "UP" for x in ("1m", "5m", "15m"))
    aligned_down = all(dirs[x] == "DOWN" for x in ("1m", "5m", "15m"))
    early_up = dirs["1m"] == "UP" and dirs["5m"] == "UP"
    early_down = dirs["1m"] == "DOWN" and dirs["5m"] == "DOWN"

    if aligned_up and flow_ok_up and rsi5 is not None and 45 <= rsi5 <= 75:
        result["status"], result["direction"] = "CONFIRMED BUY / LONG", "UP"
    elif aligned_down and flow_ok_down and rsi5 is not None and 25 <= rsi5 <= 55:
        result["status"], result["direction"] = "CONFIRMED SELL / SHORT", "DOWN"
    elif early_up or early_down:
        result["status"] = "EARLY ALERT — WAIT FOR 15m + FLOW"
        result["direction"] = "UP" if early_up else "DOWN"
    else:
        result["status"], result["direction"] = "WAIT — NO ALIGNMENT", "MIXED"

    result["data_coverage"] = "3/3 timeframes"
    result["options_greeks"] = {
        "status": "NOT AVAILABLE",
        "note": "इस feed में option-contract Greeks नहीं हैं; Delta/Gamma/Theta/Vega अनुमान से नहीं भरे गए।"
    }
    result["entry_levels"] = {
        "price_reference": technical["5m"]["price"],
        "atr_5m": technical["5m"]["atr14"],
        "support": technical["15m"]["range_low"],
        "resistance": technical["15m"]["range_high"],
        "note": "यह reference data है, executable entry/SL/TP recommendation नहीं।"
    }
    result["flow_confirmation"] = {
        "bias": flow_bias, "score": flow_score,
        "confirmed": bool((aligned_up and flow_ok_up) or (aligned_down and flow_ok_down))
    }
    return result


def build_hybrid_report(fetch_json):
    from big_player_advisor import build_big_player_report
    flow_report = build_big_player_report(fetch_json)
    flow_coins = flow_report.get("coins") or {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {coin: pool.submit(_coin, fetch_json, coin, flow_coins.get(coin)) for coin in COINS}
        reports = {}
        for coin, future in futures.items():
            try:
                reports[coin] = future.result()
            except Exception as exc:
                reports[coin] = {"coin": coin, "status": "DATA UNAVAILABLE", "errors": [str(exc)[:160]]}
    return {
        "source": "Bybit V5 public linear candles + Bybit public flow metrics",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "refresh_seconds": 60,
        "mode": "READ_ONLY_RULE_BASED_HYBRID",
        "coins": reports,
        "disclaimer": "यह पारदर्शी rule-based multi-factor advisor है, AI model नहीं। यह संभावित दबाव दिखाता है, whale identity या guaranteed prediction नहीं। Options Greeks उपलब्ध नहीं हैं, इसलिए उन्हें अनुमान से नहीं दिखाया जाता। कोई order place नहीं होता।"
    }
