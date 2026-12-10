#!/usr/bin/env python3
"""Server-side Telegram delivery for confirmed BTC/ETH/BNB/ZEC/DOGE option signals.

Signal rules, option quote filters, and budget gate mirror index.html.
Completed 15m candles determine direction, entry timing and risk metrics. CoinSwitch is preferred when executable quotes exist; supported public venues remain enabled for reference-only accuracy tracking. Completed 1H candles provide market-direction context only. No order is ever placed.
"""
import json, math, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from option_risk import resolve_option_delta
from gammaflip_public import format_gammaflip_context

COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE", "MNT")
OPTION_API = "https://live-market-deshboard.onrender.com/api/options/{coin}"
BINANCE = "https://api.binance.com/api/v3/klines"
GATE = "https://api.gateio.ws/api/v4/spot/candlesticks"
USD_INR_BUFFER = 95.0
STATE_PATH = "state/option_telegram_signals.json"  # persistent dedupe across fallback-provider accuracy scans


def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "live-market-dashboard/1.0", "Accept": "application/json"})
    errors = []
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
                # Some proxies wrap JSON payloads as a JSON string; unwrap once safely.
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except (TypeError, ValueError):
                        raise RuntimeError("Options gateway returned a JSON string instead of an object: " + payload[:120])
                return payload
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            errors.append("HTTP " + str(exc.code) + ": " + detail[:120])
            if exc.code not in (408, 425, 429) and exc.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            errors.append(type(exc).__name__ + ": " + str(exc)[:120])
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise RuntimeError("Public data request failed after retries: " + " | ".join(errors))


def ema(values, period):
    alpha = 2.0 / (period + 1)
    value = values[0]
    for item in values[1:]:
        value = item * alpha + value * (1 - alpha)
    return value


def rsi(values, period=14):
    if len(values) < period + 1:
        raise RuntimeError("RSI के लिए candles कम हैं")
    gains = losses = 0.0
    for i in range(1, period + 1):
        change = values[i] - values[i - 1]
        if change > 0:
            gains += change
        else:
            losses -= change
    avg_gain, avg_loss = gains / period, losses / period
    for i in range(period + 1, len(values)):
        change = values[i] - values[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(change, 0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-change, 0)) / period
    if avg_gain == 0 and avg_loss == 0:
        return 50.0
    if avg_loss == 0:
        return 100.0
    if avg_gain == 0:
        return 0.0
    return 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))


def candles(coin, interval="15m"):
    """Read SPOT candles; 15m drives signals and 1h is trend context only."""
    if interval not in ("1m", "5m", "15m", "1h"):
        raise ValueError("Unsupported candle interval: " + str(interval))
    symbol = coin + "USDT"
    duration_ms = {"1m": 60000, "5m": 300000, "15m": 900000, "1h": 3600000}[interval]
    kucoin_type = {"1m": "1min", "5m": "5min", "15m": "15min", "1h": "1hour"}[interval]
    errors = []
    try:
        url = "https://api.kucoin.com/api/v1/market/candles?" + urllib.parse.urlencode({
            "symbol": coin + "-USDT", "type": kucoin_type
        })
        payload = get_json(url, timeout=15)
        data = payload.get("data") if isinstance(payload, dict) else None
        if payload.get("code") != "200000" or not isinstance(data, list):
            raise RuntimeError("KuCoin response unavailable: " + str(payload.get("msg", payload.get("code", "unknown"))))
        rows = []
        for item in data:
            if not isinstance(item, list) or len(item) < 6:
                continue
            ts = int(float(item[0])) * 1000
            op, close, high, low, volume = (float(item[i]) for i in (1, 2, 3, 4, 5))
            if min(op, close, high, low) <= 0 or volume < 0:
                continue
            rows.append([ts, str(op), str(high), str(low), str(close), str(volume), ts + duration_ms - 1])
        rows.sort(key=lambda x: int(x[0]))
        if len(rows) >= 35:
            return rows, "KuCoin Spot " + interval
        errors.append("KuCoin: insufficient " + interval + " candles")
    except Exception as exc:
        errors.append("KuCoin: " + str(exc)[:160])
    for url, gate in (
        (BINANCE + "?" + urllib.parse.urlencode({"symbol": symbol, "interval": interval, "limit": 300}), False),
        ("https://data-api.binance.vision/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": interval, "limit": 300}), False),
        (GATE + "?" + urllib.parse.urlencode({"currency_pair": coin + "_USDT", "interval": interval, "limit": 300}), True),
    ):
        try:
            rows = get_json(url, timeout=15)
            if gate:
                rows = [[int(float(x[0]) * 1000), x[5], x[3], x[4], x[2], x[1],
                         int(float(x[0]) * 1000 + duration_ms - 1)] for x in rows]
                rows.sort(key=lambda x: int(x[0]))
            rows = [x for x in rows if isinstance(x, list) and len(x) >= 7
                    and all(float(x[i]) > 0 for i in (0, 1, 2, 3, 4))]
            if len(rows) >= 35:
                return rows, ("Gate.io Spot " if gate else "Binance Spot ") + interval
            errors.append("insufficient " + interval + " candles")
        except Exception as exc:
            errors.append(str(exc)[:160])
    raise RuntimeError(coin + " " + interval + " SPOT market data unavailable: " + " | ".join(errors))


def hourly_market_bias(coin):
    """Read-only 1H market direction; never confirms, blocks, or delays a 15m signal."""
    rows, source = candles(coin, "1h")
    now_ms = int(time.time() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 3600000 <= now_ms]
    if len(closed) < 30:
        raise RuntimeError("1H trend context unavailable: fewer than 30 completed candles")
    if now_ms - (int(float(closed[-1][0])) + 3600000) > 2 * 3600000:
        raise RuntimeError("1H trend context is stale")
    closes = [float(x[4]) for x in closed]
    price = closes[-1]
    e9, e21 = ema(closes[-100:], 9), ema(closes[-100:], 21)
    direction = "BULLISH" if price > e9 and e9 >= e21 else "BEARISH" if price < e9 and e9 <= e21 else "NEUTRAL"
    return {"direction": direction, "price": price, "ema9": e9, "ema21": e21,
            "candle_time": int(float(closed[-1][0])), "source": source}

def macd(values, fast=12, slow=26, signal=9):
    line = []
    for i in range(len(values)):
        sample = values[:i + 1]
        line.append(ema(sample, fast) - ema(sample, slow))
    signal_line = ema(line[-signal * 3:], signal)
    return line[-1], signal_line, line[-1] - signal_line


def trend_strength(highs, lows, closes, period=14):
    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, len(closes)):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm.append(max(up, 0.0) if up > down else 0.0)
        minus_dm.append(max(down, 0.0) if down > up else 0.0)
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    if len(trs) < period:
        return 0.0, 0.0
    dx_values = []
    for end in range(period, len(trs) + 1):
        tr_sum = sum(trs[end - period:end])
        if tr_sum <= 0:
            dx_values.append(0.0)
            continue
        pdi = 100.0 * sum(plus_dm[end - period:end]) / tr_sum
        mdi = 100.0 * sum(minus_dm[end - period:end]) / tr_sum
        denom = pdi + mdi
        dx_values.append(100.0 * abs(pdi - mdi) / denom if denom else 0.0)
    adx = sum(dx_values[-period:]) / min(period, len(dx_values))
    atr = sum(trs[-period:]) / period
    return adx, atr


def supertrend_direction(highs, lows, closes, atr_values, multiplier=3.0):
    """Return BUY/SELL using the same final-band direction convention as PRO 1H backtest."""
    upper, lower = [], []
    direction = 1
    for i, close in enumerate(closes):
        mid = (highs[i] + lows[i]) / 2.0
        raw_upper = mid + multiplier * atr_values[i]
        raw_lower = mid - multiplier * atr_values[i]
        if i == 0:
            upper.append(raw_upper)
            lower.append(raw_lower)
            continue
        upper.append(raw_upper if raw_upper < upper[i-1] or closes[i-1] > upper[i-1] else upper[i-1])
        lower.append(raw_lower if raw_lower > lower[i-1] or closes[i-1] < lower[i-1] else lower[i-1])
        if direction == -1 and close > upper[i]:
            direction = 1
        elif direction == 1 and close < lower[i]:
            direction = -1
    return "BUY" if direction == 1 else "SELL"



def five_minute_reversal_signal(coin):
    """Catch completed-5m reversal breakouts even while the 15m trend still points the other way."""
    try:
        rows5, source5 = candles(coin, "5m")
        now_ms = int(time.time() * 1000)
        closed5 = [x for x in rows5 if int(float(x[0])) + 300000 <= now_ms]
        if len(closed5) < 35 or now_ms - (int(float(closed5[-1][0])) + 300000) > 10 * 60 * 1000:
            return None
        closes = [float(x[4]) for x in closed5]
        highs = [float(x[2]) for x in closed5]
        lows = [float(x[3]) for x in closed5]
        last = closed5[-1]
        op, high, low, close = (float(last[i]) for i in (1, 2, 3, 4))
        rng = high - low
        if rng <= 0:
            return None
        body = abs(close - op) / rng
        prior_high, prior_low = max(highs[-4:-1]), min(lows[-4:-1])
        rsi_now = rsi(closes[-80:], 14)
        rsi_prev = rsi(closes[:-1][-80:], 14)
        m_line, m_sig, m_hist = macd(closes)
        prev_hist = macd(closes[:-1])[2]
        tr5 = [max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1])) for i in range(1, len(closed5))]
        atr5 = sum(tr5[-14:]) / min(14, len(tr5))
        # Movement-first 5m trigger: prior RSI oversold/overbought is not mandatory.
        # Require a completed breakout, improving RSI/MACD and a meaningful candle body.
        bullish = (rsi_now > rsi_prev and m_hist > prev_hist and close > op
                   and close > prior_high and body >= 0.35)
        bearish = (rsi_now < rsi_prev and m_hist < prev_hist and close < op
                   and close < prior_low and body >= 0.35)
        if not bullish and not bearish:
            return None
        rows15, source15 = candles(coin, "15m")
        closed15 = [x for x in rows15 if int(float(x[0])) + 900000 <= now_ms]
        if len(closed15) < 20:
            return None
        h15 = [float(x[2]) for x in closed15]
        l15 = [float(x[3]) for x in closed15]
        c15 = [float(x[4]) for x in closed15]
        tr15 = [max(h15[i]-l15[i], abs(h15[i]-c15[i-1]), abs(l15[i]-c15[i-1])) for i in range(1, len(c15))]
        atr15 = sum(tr15[-14:]) / min(14, len(tr15))
        if atr5 <= 0 or atr15 <= 0:
            return None
        side = "C" if bullish else "P"
        ml15, ms15, mh15 = macd(c15)
        h1 = "UNAVAILABLE"
        try:
            h1 = hourly_market_bias(coin).get("direction", "UNAVAILABLE")
        except Exception:
            pass
        return {
            "side": side, "direction": "REVERSAL BUY CALL" if bullish else "REVERSAL BUY PUT",
            "phase": "5M REVERSAL BREAKOUT", "price": close, "atr": atr15,
            "atr5": atr5, "rsi": rsi_now, "macd_hist": m_hist,
            "macd": ml15, "macd_signal": ms15, "adx": 0.0, "supertrend": "REVERSAL",
            "ema9": ema(c15[-50:], 9), "ema21": ema(c15[-50:], 21),
            "volume_ratio": 0.0, "body_ratio": body, "spread_pct": 0.0,
            "market_bias_1h": h1,
            "candle_time": int(float(last[0])), "timeframe": "5m",
            "source": source5 + " completed 5m / " + source15 + " completed 15m ATR",
            "sources": source5 + " completed 5m / " + source15 + " completed 15m ATR",
            "direction_timeframe": "5m reversal override", "entry_timeframe": "5m",
        }
    except Exception as exc:
        print(str(coin) + ": reversal scan unavailable; regular scan continues: " + str(exc)[:140])
        return None

def confirmed_signal(coin):
    """Option direction and risk use completed 15m candles; 1H is context only."""
    rows, source = candles(coin, "15m")
    now_ms = int(time.time() * 1000)
    closed = [x for x in rows if int(float(x[0])) + 900000 <= now_ms]
    if len(closed) < 35:
        raise RuntimeError("15m signal: कम-से-कम 35 completed 15m candles उपलब्ध नहीं")
    if now_ms - (int(float(closed[-1][0])) + 900000) > 30 * 60 * 1000:
        raise RuntimeError("15m candle stale; signal safely paused")
    closes = [float(x[4]) for x in closed]
    highs = [float(x[2]) for x in closed]
    lows = [float(x[3]) for x in closed]
    volumes = [float(x[5]) for x in closed]
    close = closes[-1]
    try:
        hourly_bias = hourly_market_bias(coin)
    except Exception as exc:
        hourly_bias = {"direction": "UNAVAILABLE", "source": "1H feed unavailable"}
        print(f"{coin}: 1H trend context unavailable; 15m signal continues: {str(exc)[:120]}")
    history = closes[-220:]
    # EMA/RSI/MACD/ADX are context only; short history must not block a directional 15m alert.
    e9, e21 = ema(history, 9), ema(history, 21)
    e50, e200 = ema(history, 50), ema(history, 200)
    rv = rsi(closes, 14)
    macd_line, macd_signal, macd_hist = macd(closes)
    adx_value, atr_value = trend_strength(highs, lows, closes)
    tr_values = []
    for i in range(len(closes)):
        tr_values.append(highs[i] - lows[i] if i == 0 else max(
            highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1])))
    atr_values = []
    period = 14
    seed = sum(tr_values[:period]) / period
    for i, tr in enumerate(tr_values):
        if i < period - 1:
            atr_values.append(seed)
        elif i == period - 1:
            atr_values.append(seed)
        else:
            seed = (seed * (period - 1) + tr) / period
            atr_values.append(seed)
    st_direction = supertrend_direction(highs, lows, closes, atr_values, 3.0)
    volume_avg = sum(volumes[-21:-1]) / 20.0 if len(volumes) >= 21 else 0.0
    volume_ratio = volumes[-1] / volume_avg if volume_avg > 0 else 0.0
    candle_range = max(highs[-1] - lows[-1], 1e-12)
    body_ratio = abs(close - float(closed[-1][1])) / candle_range
    last_open = float(closed[-1][1])
    prior_high=max(highs[-4:-1]); prior_low=min(lows[-4:-1])
    move = (close - last_open) / last_open if last_open > 0 else 0.0
    # Quality-first 15m setup: a green/red candle alone is NOT a trade signal.
    # 1H remains context only. Volume is reported but is deliberately not a hard gate.
    bullish_structure = close > last_open and close > closes[-2]
    bearish_structure = close < last_open and close < closes[-2]
    bullish_checks = {
        "price_above_ema9": close > e9,
        "ema9_above_ema21": e9 > e21,
        "macd_positive": macd_hist > 0,
        "adx_trending": adx_value >= 18,
        "candle_body": body_ratio >= 0.30,
        "breakout": close > prior_high,
    }
    bearish_checks = {
        "price_below_ema9": close < e9,
        "ema9_below_ema21": e9 < e21,
        "macd_negative": macd_hist < 0,
        "adx_trending": adx_value >= 18,
        "candle_body": body_ratio >= 0.30,
        "breakdown": close < prior_low,
    }
    bull_score = sum(bool(v) for v in bullish_checks.values())
    bear_score = sum(bool(v) for v in bearish_checks.values())
    # Require directional candle + MACD agreement + at least 4/6 quality checks.
    # This removes the old "every green/red candle" EARLY alert behavior.
    bullish = bullish_structure and macd_hist > 0 and bull_score >= 4
    bearish = bearish_structure and macd_hist < 0 and bear_score >= 4
    direction = "STRONG BUY CALL" if bullish else "STRONG BUY PUT" if bearish else None
    watch_direction = None
    if direction is None:
        if bullish_structure and macd_hist > 0 and bull_score >= 2:
            watch_direction = "WATCH BUY CALL — quality " + str(bull_score) + "/6"
        elif bearish_structure and macd_hist < 0 and bear_score >= 2:
            watch_direction = "WATCH BUY PUT — quality " + str(bear_score) + "/6"
    if direction is None:
        print(f"{coin}: 15m WATCH/WAIT | bull={bull_score}/6 bear={bear_score}/6 RSI={rv:.1f} ADX={adx_value:.1f} volume={volume_ratio:.2f}x")
    return {
        "direction": direction, "watch_direction": watch_direction, "price": close,
        "rsi": rv, "supertrend": st_direction, "ema9": e9, "ema21": e21,
        "ema50": e50, "ema200": e200, "volume_ratio": volume_ratio,
        "body_ratio": body_ratio, "macd": macd_line, "macd_signal": macd_signal,
        "macd_hist": macd_hist, "adx": adx_value, "atr": atr_value,
        "atr_pct": (atr_value / close * 100.0) if close else 0.0,
        "candle_time": int(float(closed[-1][0])), "source": source + " completed 15m",
        "quality_score": bull_score if bullish else bear_score,
        "quality_checks": bullish_checks if bullish else bearish_checks,
        "watch_direction": watch_direction,
        "direction_timeframe": "15m", "entry_timeframe": "15m", "market_bias_1h": hourly_bias["direction"], "market_bias_1h_source": hourly_bias["source"]
    }

def expiry_ms(value):
    value = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d%b%y", "%d%b%Y"):
        try:
            return int(datetime.strptime(value.upper(), fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except ValueError:
        pass
    try:
        n = int(value)
        return n if n > 10**12 else n * 1000
    except ValueError:
        return 0


def choose_expiry(rows):
    expiries = sorted({str(x.get("expiry") or x.get("instrument_name", "").split("-")[1]) for x in rows
                       if x.get("expiry") or len(x.get("instrument_name", "").split("-")) > 1})
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    today_ms = int(datetime(today.year, today.month, today.day, tzinfo=timezone.utc).timestamp() * 1000)
    for value in expiries:
        if expiry_ms(value) == today_ms:
            return value
    future = [x for x in expiries if expiry_ms(x) >= today_ms]
    return min(future, key=expiry_ms) if future else (expiries[0] if expiries else "")


def market_risk_levels(entry, atr, delta):
    """Build option-premium risk levels from underlying ATR multiplied by live/estimated Delta."""
    try:
        entry, atr, delta = float(entry), float(atr), abs(float(delta))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(x) for x in (entry, atr, delta)):
        return None
    if entry <= 0 or atr <= 0 or not 0 < delta <= 1:
        return None
    # Underlying ATR (USD) × option Delta = estimated option-premium risk (USD).
    # Reject entries where one R consumes the full premium; the separate Zero Hero
    # scanner handles very-low-premium contracts with its own convexity model.
    risk_unit = atr * delta
    if not math.isfinite(risk_unit) or risk_unit <= 0 or risk_unit >= entry:
        return None
    return {
        "delta": delta, "risk_unit": risk_unit,
        "sl": entry - risk_unit,
        "tp1": entry + 1.5 * risk_unit,
        "tp2": entry + 2.5 * risk_unit,
        "tp3": entry + 4.0 * risk_unit,
    }

def best_option(coin, signal, underlying, payload, signal_metrics=None):
    # 'signal' is the direction label; ATR and other indicators belong to signal_metrics.
    signal_metrics = signal_metrics if isinstance(signal_metrics, dict) else {}
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise RuntimeError("Options gateway response में rows नहीं हैं")
    # Some upstream chains can contain malformed string/error rows beside valid contracts.
    # Ignore malformed rows individually; never let one bad provider row stop BTC scanning.
    rows = [row for row in raw_rows if isinstance(row, dict)]
    malformed = len(raw_rows) - len(rows)
    if malformed:
        print(f"{coin}: ignored {malformed} malformed option-chain row(s)")
    if not rows:
        raise RuntimeError("Options chain में कोई valid contract row नहीं है")
    wanted_side = "C" if "CALL" in signal else "P"
    # Do not let an illiquid nearest expiry suppress a valid later-expiry contract.
    # Live two-sided quote is mandatory; require at least one liquidity measure. Spread cap is 10%.
    now = datetime.now(timezone.utc)
    today_ms = int(datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp() * 1000)
    expiry_rank = {}
    for row in rows:
        name = str(row.get("instrument_name") or "")
        parts = name.split("-")
        value = str(row.get("expiry") or (parts[1] if len(parts) > 1 else ""))
        stamp = expiry_ms(value)
        if value and stamp >= today_ms:
            expiry_rank[value] = stamp
    if not expiry_rank:
        raise RuntimeError("कोई current/future option expiry उपलब्ध नहीं")
    candidates = []
    for row in rows:
        name = str(row.get("instrument_name") or "")
        parts = name.split("-")
        expiry = str(row.get("expiry") or (parts[1] if len(parts) > 1 else ""))
        if not name or expiry not in expiry_rank:
            continue
        option_type = str(row.get("option_type") or "").upper()
        is_wanted = (option_type in (wanted_side, "CALL" if wanted_side == "C" else "PUT")
                     or name.endswith("-" + wanted_side)
                     or name.endswith("-" + ("CALL" if wanted_side == "C" else "PUT")))
        if not is_wanted:
            continue
        bid, ask, mark = (float(row.get(k) or 0) for k in ("bid_price", "ask_price", "mark_price"))
        oi, vol = float(row.get("open_interest") or 0), float(row.get("volume") or 0)
        strike = float(row.get("strike") or (parts[2] if len(parts) > 2 else 0) or 0)
        min_amount = float(row.get("min_trade_amount") or row.get("min_order_size") or row.get("order_size_increment") or 0)
        if not (bid > 0 and ask >= bid and strike > 0 and (oi > 0 or vol > 0)):
            continue
        mid = (bid + ask) / 2.0
        spread = (ask - bid) / mid if mid > 0 else 999
        if spread > 0.10:
            continue
        # /api/options/{coin} normalizes every provider quote to underlying-coin
        # units (including Paradex ZEC and Bybit/Binance DOGE). Convert once to USD.
        bid_usd = bid * underlying
        ask_usd = ask * underlying
        limit_usd = ask_usd
        # Keep the existing ATR/Greeks eligibility checks; calculate risk on this
        # same contract's USD premium using the configured percentage levels.
        delta_info = resolve_option_delta(row, underlying)
        if delta_info is None:
            continue
        levels = market_risk_levels(limit_usd, signal_metrics.get("atr"), delta_info["delta"])
        if levels is None:
            continue
        levels["delta_source"] = delta_info["source"]
        # Alert-only scanner: no affordability gate and no order submission.
        # CoinSwitch ETH options screen shows 1 lot = 0.1 ETH. The upstream
        # Deribit min_trade_amount is not the CoinSwitch lot multiplier, so
        # use the visible CoinSwitch lot size for the ETH INR estimate only.
        # This affects the displayed estimate, never signal eligibility/delivery.
        cost_quantity = 0.1 if coin == "ETH" else min_amount
        estimated_inr = limit_usd * cost_quantity * USD_INR_BUFFER if cost_quantity > 0 else None
        candidates.append({"name": name, "strike": strike, "expiry": expiry, "expiry_rank": expiry_rank[expiry], "bid": bid_usd,
                           "ask": ask_usd, "entry": limit_usd, "spread": spread,
                           **levels, "cost": estimated_inr})
    if not candidates:
        raise RuntimeError("किसी current/future expiry में 10% तक spread, live Bid/Ask और OI या volume वाला eligible " + wanted_side + " contract नहीं मिला")
    return min(candidates, key=lambda x: (x["expiry_rank"], abs(x["strike"] - underlying), x["spread"]))


def telegram(message):
    # Try configured token aliases and retry transient network / server failures.
    names = ("TELEGRAM_BOT_TOKEN", "TELEGRAMBOTTOKAN", "TELEGRAM_BOT_TOKAN", "TELEGRAM_BOT_FATHER")
    tokens = list(dict.fromkeys(os.getenv(name, "").strip() for name in names if os.getenv(name, "").strip()))
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not tokens or not chat_id:
        raise RuntimeError("Telegram token/chat ID repository secrets missing")
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": message, "disable_web_page_preview": "true"}).encode()
    errors = []
    for token in tokens:
        for attempt in range(3):
            req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage", data=data)
            try:
                with urllib.request.urlopen(req, timeout=25) as response:
                    result = json.loads(response.read().decode())
                if result.get("ok"):
                    return
                detail = str(result.get("description", "unknown Telegram API error"))
                errors.append(detail)
                if "retry" in detail.lower() or "timeout" in detail.lower():
                    time.sleep(2 ** attempt)
                    continue
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")
                errors.append("HTTP " + str(exc.code) + ": " + detail[:200])
                if exc.code == 401:
                    break
                if exc.code == 429 or exc.code >= 500:
                    time.sleep(2 ** attempt)
                    continue
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                errors.append(type(exc).__name__ + ": " + str(exc)[:160])
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                break
    raise RuntimeError("Telegram delivery failed after retries: " + " | ".join(errors))


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def main():
    state = load_state()
    sent = 0
    no_signal_reasons = []
    errors = 0
    skipped = 0
    for coin in COINS:
        try:
            signal = confirmed_signal(coin)
            if not signal["direction"]:
                no_signal_reasons.append(coin + ": 15m direction conditions not met")
                print(coin + ": no directional 15m movement in the latest closed candle")
                continue
            payload = get_json(OPTION_API.format(coin=coin), timeout=25)
            source = str(payload.get("source") or "")
            if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list) or not payload.get("rows"):
                raise RuntimeError("किसी उपलब्ध venue से option-chain rows नहीं मिलीं")
            underlying = float(payload.get("underlying") or 0)
            if underlying <= 0:
                raise RuntimeError("Options gateway underlying price unavailable")
            option = best_option(coin, signal["direction"], underlying, payload, signal_metrics=signal)
            key = coin + "|" + option["name"] + "|" + signal["direction"]
            stamp = str(signal["candle_time"])
            if state.get(key) == stamp:
                print(coin + ": duplicate signal already sent for this closed candle")
                continue
            # Send at most once for each newly closed 15m candle. Later candles may re-alert.
            side = "BUY CALL" if "CALL" in signal["direction"] else "BUY PUT"
            cost_line = (f"Estimated premium value (not margin): ₹{option['cost']:.0f}" if option["cost"] is not None
                         else "Estimated premium value: unavailable (lot metadata missing)")
            quote_source = str(payload.get("source") or "unknown")
            warnings = []
            if signal["adx"] < 20:
                warnings.append("ADX 20 से कम: trend कमजोर")
            if signal["volume_ratio"] < 1:
                warnings.append("Volume average से कम: participation कमजोर")
            if ("CALL" in signal["direction"] and signal["macd_hist"] <= 0) or ("PUT" in signal["direction"] and signal["macd_hist"] >= 0):
                warnings.append("MACD momentum signal की दिशा में confirm नहीं")
            confirmation = "CAUTION — " + "; ".join(warnings) if warnings else "GOOD — ADX/MACD/Volume aligned"
            message = (
                "🚀 ZERO TO HERO — CRYPTO OPTION SIGNAL\n"
                + f"{coin} {option['name']}\n"
                + f"{side}\n"
                + f"ENTRY ABOVE: {option['entry']:.4f} USD\n"
                + f"🎯 TARGET 1: {option['tp1']:.4f} USD\n"
                + f"🎯 TARGET 2: {option['tp2']:.4f} USD\n"
                + f"🏁 TARGET 3: {option['tp3']:.4f} USD\n"
                + f"🛑 STOP LOSS: {option['sl']:.4f} USD\n"
                + f"Underlying: {underlying:,.2f} USD | Strike: {option['strike']:,.2f} | Expiry: {option['expiry']}\n"
                + f"Bid: {option['bid']:.4f} USD | Ask: {option['ask']:.4f} USD | Spread: {option['spread']*100:.2f}%\n"
                + f"Delta: {option['delta']:.4f} ({option['delta_source']}) | Risk unit: {option['risk_unit']:.4f} USD\n"
                + f"RSI: {signal['rsi']:.1f} | ADX: {signal['adx']:.1f} | Volume: {signal['volume_ratio']:.2f}x\n"
                + f"MACD histogram: {signal['macd_hist']:.4f} | 1H direction (context only): {signal['market_bias_1h']}\n"
                + f"Option feed: {quote_source} — reference/paper tracking only; CoinSwitch execution not verified.\n"
                + format_gammaflip_context(coin, underlying) + "\n"
                + f"Confirmation: {confirmation}\n"
                + "ABOVE trigger तभी paper-entry माना जाएगा जब public ASK trigger तक पहुँचे/ऊपर जाए। कोई वास्तविक order नहीं लगाया जाएगा।"
            )
            one_line = (f"🚀 {coin} OPTIONS {side} | {option['name']} | ABOVE {option['entry']:.4f} | "
                        f"TGT {option['tp1']:.4f}/{option['tp2']:.4f}/{option['tp3']:.4f} | SL {option['sl']:.4f}")
            telegram(one_line)
            telegram(message)
            # Persist this exact contract for server-side premium / TP / SL monitoring.
            positions_path = "state/option_positions.json"
            try:
                with open(positions_path, "r", encoding="utf-8") as pf:
                    positions = json.load(pf)
                if not isinstance(positions, list):
                    positions = []
            except (OSError, ValueError):
                positions = []
            # Track every distinct confirmed-candle signal separately.
            # The Telegram dedupe key remains contract+direction, but re-signals
            # on later candles must never inherit an older entry/SL/TP record.
            position_id = key + "|" + stamp
            if not any(p.get("key") == position_id for p in positions):
                positions.append({
                    "key": position_id, "signal_key": key, "signal_candle_time": stamp,
                    "coin": coin, "contract": option["name"],
                    "signal_type": "NORMAL", "market_signal": signal["direction"],
                    "market_candle_time": signal["candle_time"],
                    "signal_rsi": signal["rsi"], "signal_ema9": signal["ema9"],
                    "signal_ema21": signal["ema21"],
                    "signal_volume_ratio": signal["volume_ratio"],
                    "signal_body_ratio": signal["body_ratio"],
                    "signal_macd": signal["macd"],
                    "signal_macd_signal": signal["macd_signal"],
                    "signal_macd_hist": signal["macd_hist"],
                    "signal_adx": signal["adx"],
                    "signal_atr": signal["atr"],
                    "signal_atr_pct": signal["atr_pct"],
                    "signal_confirmation": confirmation,
                    "market_data_source": signal["source"],
                    "source": quote_source, "execution_venue": "NOT COINSWITCH", "accuracy_tracking_only": True, "entry": option["entry"],
                    "sl": option["sl"], "tp1": option["tp1"],
                    "tp2": option["tp2"], "tp3": option["tp3"],
                    "delta": option["delta"], "delta_source": option["delta_source"],
                    "risk_unit": option["risk_unit"], "risk_model": "DELTA_ATR_V1",
                    "peak": option["entry"], "stage": 0,
                    "status": "PENDING_ENTRY", "monitor_state": "WAITING_FOR_ENTRY_LEVEL", "created_at": datetime.now(timezone.utc).isoformat()
                })
                os.makedirs("state", exist_ok=True)
                with open(positions_path, "w", encoding="utf-8") as pf:
                    json.dump(positions, pf, ensure_ascii=False, indent=2)
                    pf.write("\n")
            state[key] = stamp
            save_state(state)
            sent += 1
            print(coin + ": Telegram sent " + signal["direction"] + " " + option["name"])
        except Exception as exc:
            message = str(exc)
            # A listed options market can have no executable live quote for the
            # current direction/expiry. This is a safe skip, not a scanner crash:
            # never fabricate a bid/ask or block valid signals for other coins.
            provider_access_denied = (
                "HTTP Error 403: Forbidden" in message
                or "HTTP 403: Forbidden" in message
            )
            if ("eligible" in message and "contract नहीं मिला" in message) or provider_access_denied:
                skipped += 1
                reason = "provider access denied/unavailable" if provider_access_denied else "no eligible live option quote"
                no_signal_reasons.append(coin + ": " + reason)
                print(coin + ": SKIPPED — " + reason + "; no alert sent: " + message)
                continue
            # A transient per-coin public market-data outage must not cancel
            # scans for the remaining assets. Keep Telegram delivery failures fatal.
            isolated_feed_outage = (
                coin in ("MNT", "DOGE")
                and ("Public data request failed after retries" in message
                     or "HTTP 502" in message or "HTTP 503" in message
                     or "market data unavailable" in message.lower())
            )
            if isolated_feed_outage:
                skipped += 1
                no_signal_reasons.append(coin + ": temporary public market-data outage")
                print(coin + ": SKIPPED — temporary public market-data outage; other coins continue: " + message,
                      file=sys.stderr)
                continue
            errors += 1
            no_signal_reasons.append(coin + ": scanner error — " + message[:120])
            print(coin + ": ERROR: " + message, file=sys.stderr)
            import traceback
            traceback.print_exc()
    print(f"Completed. Telegram alerts sent: {sent}; safely skipped: {skipped}; coin errors: {errors}")
    # Explain an empty scan once per hour, without weakening contract or signal filters.
    if sent == 0:
        hour = str(int(time.time() // 3600))
        if state.get("_no_signal_report_hour") != hour:
            lines = ["⏳ OPTIONS SCANNER STATUS — RUNNING",
                     "Completed 15m scan: no trade-ready option signal this pass."]
            lines.extend("• " + item for item in no_signal_reasons[:8])
            lines.append("No synthetic bid/ask was used. Public-feed alerts are paper/reference only; no order placed.")
            try:
                telegram("\n".join(lines))
                state["_no_signal_report_hour"] = hour
                save_state(state)
            except Exception as report_error:
                print("No-signal status Telegram delivery failed: " + str(report_error)[:180])
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
