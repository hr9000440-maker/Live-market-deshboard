"""Market-movement engine shared by options and futures signal scanners.

Indicators are weighted evidence, not independent hard gates. Higher timeframes
set context; the closed 15m candle times entries. Risk levels come from recent
market structure and volatility, never fixed percentages or fixed reward multiples.
"""
import math


def _ema(values, period):
    if len(values) < period:
        return values[-1] if values else 0.0
    alpha = 2.0 / (period + 1.0)
    value = float(values[0])
    for item in values[1:]:
        value = float(item) * alpha + value * (1.0 - alpha)
    return value


def _rsi(values, period=14):
    if len(values) < period + 1:
        return 50.0
    gains, losses = [], []
    for a, b in zip(values[-period-1:-1], values[-period:]):
        change = float(b) - float(a)
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def _macd_hist(values):
    if len(values) < 35:
        return 0.0
    line = [_ema(values[:i + 1], 12) - _ema(values[:i + 1], 26) for i in range(len(values))]
    return line[-1] - _ema(line[-27:], 9)


def _true_ranges(highs, lows, closes):
    out = []
    for i in range(len(closes)):
        out.append(float(highs[i]) - float(lows[i]) if i == 0 else max(
            float(highs[i]) - float(lows[i]),
            abs(float(highs[i]) - float(closes[i-1])),
            abs(float(lows[i]) - float(closes[i-1]))))
    return out


def _adx_di(highs, lows, closes, period=14):
    if len(closes) < period + 2:
        return 0.0, 0.0, 0.0
    trs, plus, minus = [], [], []
    for i in range(1, len(closes)):
        up = float(highs[i]) - float(highs[i-1])
        down = float(lows[i-1]) - float(lows[i])
        plus.append(max(up, 0.0) if up > down else 0.0)
        minus.append(max(down, 0.0) if down > up else 0.0)
        trs.append(max(float(highs[i])-float(lows[i]),
                       abs(float(highs[i])-float(closes[i-1])),
                       abs(float(lows[i])-float(closes[i-1]))))
    tr_sum = sum(trs[-period:])
    if tr_sum <= 0:
        return 0.0, 0.0, 0.0
    pdi = 100.0 * sum(plus[-period:]) / tr_sum
    mdi = 100.0 * sum(minus[-period:]) / tr_sum
    dx = 100.0 * abs(pdi-mdi) / (pdi+mdi) if pdi+mdi else 0.0
    # Smooth recent directional movement; ADX is strength, DI supplies direction.
    dx_values = []
    for end in range(period, len(trs)+1):
        tr = sum(trs[end-period:end])
        p = 100.0 * sum(plus[end-period:end]) / tr if tr else 0.0
        m = 100.0 * sum(minus[end-period:end]) / tr if tr else 0.0
        dx_values.append(100.0 * abs(p-m) / (p+m) if p+m else 0.0)
    adx = sum(dx_values[-period:]) / min(period, len(dx_values))
    return adx, pdi, mdi


def _supertrend_side(highs, lows, closes, atr):
    """Calculate Supertrend direction from final bands and a Wilder-style ATR series."""
    if len(closes) < 2 or atr <= 0:
        return "NEUTRAL"
    trs = _true_ranges(highs, lows, closes)
    period = 14
    seed = sum(trs[:period]) / min(period, len(trs))
    atr_values = []
    current = seed
    for i, tr in enumerate(trs):
        if i >= period:
            current = (current * (period - 1) + tr) / period
        atr_values.append(current)
    upper, lower = [], []
    direction = 1
    for i, close in enumerate(closes):
        midpoint = (float(highs[i]) + float(lows[i])) / 2.0
        raw_upper = midpoint + 3.0 * atr_values[i]
        raw_lower = midpoint - 3.0 * atr_values[i]
        if i == 0:
            upper.append(raw_upper)
            lower.append(raw_lower)
            continue
        upper.append(raw_upper if raw_upper < upper[i-1] or float(closes[i-1]) > upper[i-1] else upper[i-1])
        lower.append(raw_lower if raw_lower > lower[i-1] or float(closes[i-1]) < lower[i-1] else lower[i-1])
        if direction < 0 and float(close) > upper[i]:
            direction = 1
        elif direction > 0 and float(close) < lower[i]:
            direction = -1
    return "BUY" if direction > 0 else "SELL"

def analyze_rows(rows):
    """Rows are standard exchange kline arrays [ts, open, high, low, close, volume, ...]."""
    valid = [r for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6]
    if len(valid) < 35:
        raise ValueError("कम-से-कम 35 completed candles चाहिए")
    op = [float(r[1]) for r in valid]
    hi = [float(r[2]) for r in valid]
    lo = [float(r[3]) for r in valid]
    cl = [float(r[4]) for r in valid]
    vol = [max(0.0, float(r[5])) for r in valid]
    price = cl[-1]
    atr_values = _true_ranges(hi, lo, cl)
    atr = sum(atr_values[-14:]) / min(14, len(atr_values))
    adx, pdi, mdi = _adx_di(hi, lo, cl)
    e9, e21, e50, e200 = (_ema(cl[-220:], p) for p in (9, 21, 50, 200))
    rv, mh = _rsi(cl), _macd_hist(cl)
    st = _supertrend_side(hi, lo, cl, atr)
    typical = [(hi[i]+lo[i]+cl[i])/3.0 for i in range(len(cl))]
    vwap_den = sum(vol[-20:])
    vwap = sum(typical[-20+i]*vol[-20+i] for i in range(20))/vwap_den if vwap_den > 0 else price
    avg_vol = sum(vol[-21:-1])/20.0 if len(vol) >= 21 else 0.0
    vol_ratio = vol[-1]/avg_vol if avg_vol > 0 else 0.0
    prior_high, prior_low = max(hi[-5:-1]), min(lo[-5:-1])
    bull, bear = 0.0, 0.0
    # Weights represent relative evidence; no single indicator is a mandatory gate.
    if e9 > e21: bull += 2.0
    elif e9 < e21: bear += 2.0
    if price > e50: bull += 1.5
    elif price < e50: bear += 1.5
    if price > e200: bull += 1.5
    elif price < e200: bear += 1.5
    if rv > 55: bull += 1.0
    elif rv < 45: bear += 1.0
    if mh > 0: bull += 1.5
    elif mh < 0: bear += 1.5
    if st == "BUY": bull += 1.0
    elif st == "SELL": bear += 1.0
    if pdi > mdi: bull += 1.5
    elif mdi > pdi: bear += 1.5
    if adx > 25.0:
        if pdi > mdi: bull += 0.5
        elif mdi > pdi: bear += 0.5
    if price > vwap: bull += 0.75
    elif price < vwap: bear += 0.75
    if price > prior_high: bull += 1.0
    elif price < prior_low: bear += 1.0
    if vol_ratio >= 1.2:
        if cl[-1] >= op[-1]: bull += 0.5
        else: bear += 0.5
    total = bull + bear
    confidence = max(bull, bear) / total if total else 0.5
    side = "BUY" if bull > bear else "SELL" if bear > bull else "NEUTRAL"
    return {
        "side": side, "bull_score": round(bull, 2), "bear_score": round(bear, 2),
        "confidence": round(confidence, 3), "price": price, "atr": atr,
        "adx": adx, "plus_di": pdi, "minus_di": mdi, "rsi": rv,
        "macd_hist": mh, "ema9": e9, "ema21": e21, "ema50": e50,
        "ema200": e200, "supertrend": st, "vwap": vwap,
        "volume_ratio": vol_ratio, "prior_high": prior_high, "prior_low": prior_low,
        "last_open": op[-1], "last_close": cl[-1],
    }


def multi_timeframe_signal(candles_by_tf):
    """Weighted consensus: 4H/2H context, 1H confirmation, 15m entry timing."""
    weights = {"4h": 4.0, "2h": 3.0, "1h": 2.0, "15m": 3.0}
    states = {tf: analyze_rows(rows) for tf, rows in candles_by_tf.items()}
    if any(tf not in states for tf in weights):
        raise ValueError("15m, 1h, 2h और 4h candle data सभी चाहिए")
    buy = sum(weights[tf] * states[tf]["bull_score"] for tf in weights)
    sell = sum(weights[tf] * states[tf]["bear_score"] for tf in weights)
    denom = buy + sell
    side = "BUY" if buy > sell else "SELL" if sell > buy else "NEUTRAL"
    strength = max(buy, sell) / denom if denom else 0.5
    short_side = states["15m"]["side"]
    htf_support = sum(weights[tf] for tf in ("4h", "2h", "1h") if states[tf]["side"] == side)
    # 15m starts the move; higher-timeframe agreement raises quality but doesn't veto it.
    all_aligned = side != "NEUTRAL" and all(states[tf]["side"] == side for tf in weights)
    if all_aligned and short_side == side and strength >= 0.57:
        label = "STRONG"
    elif short_side in ("BUY", "SELL") and (side == short_side or strength < 0.57):
        side, label = short_side, "EARLY"
    else:
        side, label = "NO_TRADE", "NO_TRADE"
    return {
        "side": side, "signal_class": label, "confidence": round(strength, 3),
        "timeframes": states, "weighted_buy": round(buy, 2), "weighted_sell": round(sell, 2),
        "adx_strong": states["15m"]["adx"] > 25.0,
    }


def market_structure_levels(rows, side, entry=None):
    """Derive stop and progressively distant targets from pivots and live volatility."""
    valid = [r for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6]
    if len(valid) < 20 or side not in ("BUY", "SELL"):
        raise ValueError("Market structure unavailable")
    highs = [float(r[2]) for r in valid]
    lows = [float(r[3]) for r in valid]
    closes = [float(r[4]) for r in valid]
    price = float(entry if entry is not None else closes[-1])
    atrs = _true_ranges(highs, lows, closes)
    atr = sum(atrs[-14:]) / min(14, len(atrs))
    # Confirmed local pivots; use only candles already closed in the supplied rows.
    supports, resistances = [], []
    for i in range(2, len(valid)-2):
        if lows[i] <= min(lows[i-2:i] + lows[i+1:i+3]):
            supports.append(lows[i])
        if highs[i] >= max(highs[i-2:i] + highs[i+1:i+3]):
            resistances.append(highs[i])
    if side == "BUY":
        below = [x for x in supports if x < price]
        above = sorted(set(x for x in resistances if x > price))
        stop = max(below) - 0.12*atr if below else price - 1.15*atr
        targets = above[:4]
        cursor = targets[-1] if targets else price
        while len(targets) < 4:
            cursor = max(cursor + 0.9*atr, price + 0.9*atr)
            targets.append(cursor)
    else:
        above = [x for x in resistances if x > price]
        below = sorted({x for x in supports if x < price}, reverse=True)
        stop = min(above) + 0.12*atr if above else price + 1.15*atr
        targets = below[:4]
        cursor = targets[-1] if targets else price
        while len(targets) < 4:
            cursor = min(cursor - 0.9*atr, price - 0.9*atr)
            targets.append(cursor)
    # Keep targets in travel order and stop on the protective side.
    if side == "BUY":
        targets = sorted(set(x for x in targets if x > price))
        while len(targets) < 3:
            targets.append((targets[-1] if targets else price) + 0.9*atr)
        targets = targets[:4]
        stop = min(stop, price - max(atr*0.05, 1e-12))
    else:
        targets = sorted(set(x for x in targets if x < price), reverse=True)
        while len(targets) < 3:
            targets.append((targets[-1] if targets else price) - 0.9*atr)
        targets = targets[:4]
        stop = max(stop, price + max(atr*0.05, 1e-12))
    return {"sl": stop, "tp1": targets[0], "tp2": targets[1], "tp3": targets[2], "tp4": targets[3],
            "atr": atr, "support": max(supports) if supports else None,
            "resistance": min(resistances) if resistances else None,
            "method": "PIVOT_STRUCTURE_PLUS_LIVE_ATR_BUFFER"}
