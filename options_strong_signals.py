#!/usr/bin/env python3
"""Server-side Telegram delivery for confirmed BTC/ETH/BNB/ZEC/DOGE option signals.

Signal rules, option quote filters, and budget gate mirror index.html.
Completed 5m candles trigger entries; completed 15m candles filter the broader trend. No order is ever placed.
"""
import json, math, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from option_risk import resolve_option_delta

COINS = ("BTC", "ETH", "BNB", "ZEC", "DOGE")
OPTION_API = "https://live-market-deshboard.onrender.com/api/options/{coin}"
BINANCE = "https://api.binance.com/api/v3/klines"
GATE = "https://api.gateio.ws/api/v4/spot/candlesticks"
USD_INR_BUFFER = 95.0
STATE_PATH = "state/option_telegram_signals.json"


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


def candles(coin):
    """Read 15m SPOT candles only. Options contracts/premiums still come from OPTION_API."""
    symbol = coin + "USDT"
    errors = []

    # KuCoin public SPOT candles: independent fallback when Binance returns 401/451.
    try:
        kucoin_symbol = coin + "-USDT"
        url = "https://api.kucoin.com/api/v1/market/candles?" + urllib.parse.urlencode({
            "symbol": kucoin_symbol, "type": "15min"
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
            rows.append([ts, str(op), str(high), str(low), str(close), str(volume), ts + 899999])
        rows.sort(key=lambda x: int(x[0]))
        if len(rows) >= 31:
            return rows, "KuCoin Spot"
        errors.append("KuCoin: 15m candles कम")
    except Exception as exc:
        errors.append("KuCoin: " + str(exc)[:160])

    for url, gate in (
        (BINANCE + "?" + urllib.parse.urlencode({"symbol": symbol, "interval": "15m", "limit": 60}), False),
        ("https://data-api.binance.vision/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "15m", "limit": 60}), False),
        (GATE + "?" + urllib.parse.urlencode({"currency_pair": coin + "_USDT", "interval": "15m", "limit": 60}), True),
    ):
        try:
            rows = get_json(url, timeout=15)
            if gate:
                rows = [[int(float(x[0]) * 1000), x[5], x[3], x[4], x[2], x[1], int(float(x[0]) * 1000 + 899999)] for x in rows]
                rows.sort(key=lambda x: int(x[0]))
            rows = [x for x in rows if isinstance(x, list) and len(x) >= 7 and all(float(x[i]) > 0 for i in (0, 1, 2, 3, 4))]
            if len(rows) >= 31:
                return rows, "Gate.io Spot" if gate else "Binance Spot"
            errors.append("candles कम")
        except Exception as exc:
            errors.append(str(exc)[:160])
    raise RuntimeError(coin + " 15m SPOT market data unavailable: " + " | ".join(errors))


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


def candles_5m(coin):
    """Fetch closed 5m spot candles for earlier entries; never place orders."""
    symbol = coin + "USDT"
    errors = []
    urls = (
        ("https://api.binance.com/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "5m", "limit": 60}), False),
        ("https://data-api.binance.vision/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "5m", "limit": 60}), False),
        ("https://api.gateio.ws/api/v4/spot/candlesticks?" + urllib.parse.urlencode({"currency_pair": coin + "_USDT", "interval": "5m", "limit": 60}), True),
    )
    for url, gate in urls:
        try:
            rows = get_json(url, timeout=15)
            if gate:
                rows = [[int(float(x[0]) * 1000), x[5], x[3], x[4], x[2], x[1], int(float(x[0]) * 1000 + 299999)] for x in rows]
                rows.sort(key=lambda x: int(x[0]))
            rows = [x for x in rows if isinstance(x, list) and len(x) >= 7
                    and all(float(x[i]) > 0 for i in (0, 1, 2, 3, 4))]
            if len(rows) >= 31:
                return rows, "Gate.io Spot" if gate else "Binance Spot"
            errors.append("5m candles कम")
        except Exception as exc:
            errors.append(str(exc)[:140])
    raise RuntimeError(coin + " 5m market data unavailable: " + " | ".join(errors))



def candles_1h(coin):
    """Fetch closed 1h spot candles; a failed feed must suppress, not weaken, the signal."""
    symbol = coin + "USDT"
    urls = (
        ("https://api.binance.com/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "1h", "limit": 300}), False),
        ("https://data-api.binance.vision/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "1h", "limit": 300}), False),
        (GATE + "?" + urllib.parse.urlencode({"currency_pair": coin + "_USDT", "interval": "1h", "limit": 300}), True),
    )
    errors = []
    for url, gate in urls:
        try:
            rows = get_json(url, timeout=15)
            if gate:
                rows = [[int(float(x[0]) * 1000), x[5], x[3], x[4], x[2], x[1], int(float(x[0]) * 1000 + 3599999)] for x in rows]
                rows.sort(key=lambda x: int(x[0]))
            rows = [x for x in rows if isinstance(x, list) and len(x) >= 7
                    and all(float(x[i]) > 0 for i in (0, 1, 2, 3, 4))]
            if len(rows) < 220:
                errors.append("PRO 1H के EMA200 के लिए 220 candles कम")
                continue
            now_ms = int(time.time() * 1000)
            closed = [x for x in rows if int(float(x[0])) + 3600000 <= now_ms]
            if len(closed) >= 220:
                return closed, "Gate.io Spot 1h" if gate else "Binance Spot 1h"
            errors.append("1h closed candles कम")
        except Exception as exc:
            errors.append(str(exc)[:140])
    raise RuntimeError(coin + " 1h trend data unavailable: " + " | ".join(errors))


def candles_1m(coin):
    """Fetch public 1m spot candles for fresh impulse detection; options quotes remain unchanged."""
    symbol = coin + "USDT"
    errors = []
    urls = (
        ("https://api.binance.com/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "1m", "limit": 100}), False),
        ("https://data-api.binance.vision/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "1m", "limit": 100}), False),
        (GATE + "?" + urllib.parse.urlencode({"currency_pair": coin + "_USDT", "interval": "1m", "limit": 100}), True),
    )
    for url, gate in urls:
        try:
            rows = get_json(url, timeout=15)
            if gate:
                rows = [[int(float(x[0]) * 1000), x[5], x[3], x[4], x[2], x[1], int(float(x[0]) * 1000 + 59999)] for x in rows]
                rows.sort(key=lambda x: int(x[0]))
            rows = [x for x in rows if isinstance(x, list) and len(x) >= 7
                    and all(float(x[i]) > 0 for i in (0, 1, 2, 3, 4))]
            if len(rows) >= 31:
                return rows, "Gate.io Spot" if gate else "Binance Spot"
            errors.append("1m candles कम")
        except Exception as exc:
            errors.append(str(exc)[:120])
    raise RuntimeError(coin + " 1m market data unavailable: " + " | ".join(errors))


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


def confirmed_signal(coin):
    """PRO 1H signal: every directional condition is evaluated on completed 1H candles only."""
    rows, source = candles_1h(coin)
    now_ms = int(time.time() * 1000)
    if len(rows) < 220:
        raise RuntimeError("PRO 1H: EMA200 के लिए पर्याप्त बंद 1H candles नहीं")
    latest_close_ms = int(float(rows[-1][0])) + 3600000
    if now_ms - latest_close_ms > 75 * 60 * 1000:
        raise RuntimeError("1H candle stale; signal safely paused")

    closed = [x for x in rows if int(float(x[0])) + 3600000 <= now_ms]
    if len(closed) < 220:
        raise RuntimeError("PRO 1H: 220 completed candles उपलब्ध नहीं")
    closes = [float(x[4]) for x in closed]
    highs = [float(x[2]) for x in closed]
    lows = [float(x[3]) for x in closed]
    volumes = [float(x[5]) for x in closed]
    close = closes[-1]
    e9, e21 = ema(closes[-220:], 9), ema(closes[-220:], 21)
    e50, e200 = ema(closes[-220:], 50), ema(closes[-220:], 200)
    rv = rsi(closes, 14)
    macd_line, macd_signal, macd_hist = macd(closes)
    adx_value, atr_value = trend_strength(highs, lows, closes)
    # Wilder ATR series is needed for the Supertrend direction.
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
    bullish_structure = (close > e9 > e21 > e50 > e200 and rv > 50
                         and macd_line > macd_signal and st_direction == "BUY")
    bearish_structure = (close < e9 < e21 < e50 < e200 and rv < 50
                         and macd_line < macd_signal and st_direction == "SELL")
    bullish = bullish_structure and adx_value > 25
    bearish = bearish_structure and adx_value > 25
    # Crash-capture path: use the completed 1H candle's actual downside impulse.
    # Do not let an oversold RSI, lagging Supertrend, ADX or EMA50/200 alignment
    # suppress the first confirmed breakdown. Live executable option quotes,
    # spread, liquidity and Greeks remain mandatory before an alert is sent.
    last_open = float(closed[-1][1])
    one_hour_drop = (last_open - close) / last_open if last_open > 0 else 0.0
    three_candle_move = (close / closes[-4] - 1.0) if len(closes) >= 4 and closes[-4] > 0 else 0.0
    fast_bearish = (
        close < e9 and rv < 55 and
        (one_hour_drop >= 0.002 or three_candle_move <= -0.005)
    )
    # Symmetric early upside path for low-latency CALL opportunities.
    one_hour_rise = (close - last_open) / last_open if last_open > 0 else 0.0
    fast_bullish = (
        close > e9 and rv > 45 and
        (one_hour_rise >= 0.002 or three_candle_move >= 0.005)
    )
    direction = ("STRONG BUY CALL" if bullish else
                 "STRONG BUY PUT" if bearish else
                 "EARLY BUY PUT" if fast_bearish else
                 "EARLY BUY CALL" if fast_bullish else None)
    # Separate non-trading early warning: keep the user's strict ADX>25 rule
    # for strong setups, and surface an aligned 1H structure while ADX builds.
    watch_direction = None
    if direction is None and 15 < adx_value <= 25:
        if bullish_structure:
            watch_direction = "WATCH BUY CALL"
        elif bearish_structure:
            watch_direction = "WATCH BUY PUT"
    if direction is None:
        failed = []
        if not (close > e9 > e21 > e50 > e200): failed.append("BUY EMA stack नहीं")
        if not (close < e9 < e21 < e50 < e200): failed.append("SELL EMA stack नहीं")
        if not (rv > 50 or rv < 50): failed.append("RSI direction unclear")
        if not (macd_line > macd_signal or macd_line < macd_signal): failed.append("MACD confirmation नहीं")
        if adx_value <= 25: failed.append(f"ADX {adx_value:.1f} ≤ 25")
        if st_direction not in ("BUY", "SELL"): failed.append("Supertrend confirmation नहीं")
        print(f"{coin}: PRO 1H signal WAIT | close={close:.6g} RSI={rv:.1f} ADX={adx_value:.1f} ST={st_direction} | " + "; ".join(failed))
    return {
        "direction": direction, "watch_direction": watch_direction, "price": close,
        "rsi": rv, "supertrend": st_direction,
        "ema9": e9, "ema21": e21, "ema50": e50, "ema200": e200,
        "volume_ratio": volume_ratio, "body_ratio": body_ratio,
        "macd": macd_line, "macd_signal": macd_signal, "macd_hist": macd_hist,
        "adx": adx_value, "atr": atr_value, "atr_pct": (atr_value / close * 100.0) if close else 0.0,
        "candle_time": int(float(closed[-1][0])), "source": source + " completed 1h PRO",
        "direction_timeframe": "1h", "entry_timeframe": "1h"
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
    errors = 0
    skipped = 0
    for coin in COINS:
        try:
            signal = confirmed_signal(coin)
            if not signal["direction"]:
                print(coin + ": no confirmed strong 1H setup; watch-only alerts suppressed")
                continue
            payload = get_json(OPTION_API.format(coin=coin), timeout=25)
                underlying = float(payload.get("underlying") or 0)
                if underlying <= 0:
                    raise RuntimeError("Options gateway underlying price unavailable")
                watch = best_option(coin, signal["watch_direction"], underlying, payload, signal_metrics=signal)
                watch_key = "__early_watch__|" + coin + "|" + signal["watch_direction"]
                watch_stamp = str(signal["candle_time"])
                if state.get(watch_key) == watch_stamp:
                    print(coin + ": early 1H watch already sent for this closed candle")
                    continue
                watch_side = "BUY CALL watch" if "CALL" in signal["watch_direction"] else "BUY PUT watch"
                watch_message = (
                    "🟡 EARLY 1H OPTION WATCH — TRADE नहीं\n"
                    f"Coin: {coin} | Direction: {watch_side}\n"
                    f"Contract: {watch['name']} | Strike: {watch['strike']:,.2f} | Expiry: {watch['expiry']}\n"
                    f"Live Bid: {watch['bid']:.4f} USD | Ask: {watch['ask']:.4f} USD | Spread: {watch['spread']*100:.2f}%\n"
                    f"1H RSI: {signal['rsi']:.1f} | ADX: {signal['adx']:.1f} (strong confirmation needs >25)\n"
                    f"EMA9/21/50/200 and MACD + Supertrend direction aligned; ADX is still building.\n"
                    "यह केवल शुरुआती चेतावनी है — STRONG BUY नहीं, entry आदेश नहीं, कोई order नहीं लगाया गया।"
                )
                telegram(watch_message)
                state[watch_key] = watch_stamp
                save_state(state)
                print(coin + ": Telegram sent early 1H WATCH " + signal["watch_direction"] + " " + watch["name"])
                continue
            payload = get_json(OPTION_API.format(coin=coin), timeout=25)
            source = str(payload.get("source") or "")
            if "coinswitch" not in source.lower():
                print(coin + ": CoinSwitch PRO option quotes are not verified; external reference source " + (source or "unknown") + " suppressed")
                continue
            underlying = float(payload.get("underlying") or 0)
            if underlying <= 0:
                raise RuntimeError("Options gateway underlying price unavailable")
            option = best_option(coin, signal["direction"], underlying, payload, signal_metrics=signal)
            key = coin + "|" + option["name"] + "|" + signal["direction"]
            stamp = str(signal["candle_time"])
            if state.get(key) == stamp:
                print(coin + ": duplicate signal already sent for this closed candle")
                continue
            # Send at most once for each newly closed 1H candle. Later candles may re-alert.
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
                ("🚨 STRONG OPTION TRADE SIGNAL\n" if signal["direction"].startswith("STRONG")
                 else "⚡ EARLY 1H OPTION SIGNAL\n")
                + f"Coin: {coin}\n{side}\nContract: {option['name']}\n"
                f"Strike: {option['strike']:,.2f} | Expiry: {option['expiry']}\n"
                f"Underlying: {underlying:,.2f} USD\n"
                f"Bid: {option['bid']:.4f} USD | Ask: {option['ask']:.4f} USD\n"
                f"Suggested LIMIT BUY: {option['entry']:.4f} USD\n"
                f"🛑 Market SL (1× Delta-ATR): {option['sl']:.4f} USD\n"
                f"🎯 TP1 (1.5R): {option['tp1']:.4f} USD\n"
                f"🎯 TP2 (2.5R): {option['tp2']:.4f} USD\n"
                f"🏁 Final target (4R): {option['tp3']:.4f} USD\n"
                f"Risk unit: {option['risk_unit']:.4f} USD | Delta: {option['delta']:.4f} ({option['delta_source']})\n"
                f"Spread: {option['spread']*100:.2f}% (max 10%) | {cost_line}\n"
                f"Option quote source: {quote_source} (CoinSwitch price not live-verified)\n"
                f"RSI 14: {signal['rsi']:.1f} | EMA9: {signal['ema9']:.2f} | EMA21: {signal['ema21']:.2f}\n"
                f"Quality: volume {signal['volume_ratio']:.2f}x average | candle body {signal['body_ratio']*100:.0f}%\n"
                f"MACD: {signal['macd']:.4f} | Signal: {signal['macd_signal']:.4f} | Histogram: {signal['macd_hist']:.4f}\\n"
                f"ADX 14: {signal['adx']:.1f} (trend strength) | ATR 14: {signal['atr']:.4f} ({signal['atr_pct']:.2f}% volatility)\\n"
                f"Confirmation: {confirmation}\\n"
                f"5m entry + completed 1h direction source: {signal['source']}\n"
                "LIMIT price is a suggestion at current ASK; quote may change. Signal only — कोई order अपने-आप place नहीं होगा।"
            )
            one_line = (f"⚡ {coin} OPTIONS {side} | {option['name']} | Entry {option['entry']:.4f} | "
                        f"SL {option['sl']:.4f} | TP1 {option['tp1']:.4f} | RSI {signal['rsi']:.1f}")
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
                    "source": quote_source, "entry": option["entry"],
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
            if "eligible" in message and "contract नहीं मिला" in message:
                skipped += 1
                print(coin + ": SKIPPED — no eligible live option quote; no alert sent: " + message)
                continue
            errors += 1
            print(coin + ": ERROR: " + message, file=sys.stderr)
            import traceback
            traceback.print_exc()
    print(f"Completed. Telegram alerts sent: {sent}; safely skipped: {skipped}; coin errors: {errors}")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
