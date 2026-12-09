"""Read-only institutional context aligned to completed 1H candles.

Option OI is reported as positioning context only: it cannot identify buyer/seller.
No trade orders, guessed Greeks, or fabricated institutional identity.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

COINS = ("BTC", "ETH", "BNB", "ZEC", "MNT")


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    for item in values[period:]:
        value = item * alpha + value * (1.0 - alpha)
    return value


def _rsi(values, period=14):
    if len(values) < period + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0.0) for x in changes[-period:]]
    losses = [max(-x, 0.0) for x in changes[-period:]]
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _one_hour(fetch_json, coin):
    errors = []
    urls = (
        ("https://api.binance.com/api/v3/klines?symbol=" + coin + "USDT&interval=1h&limit=80", "Binance Spot 1H"),
        ("https://data-api.binance.vision/api/v3/klines?symbol=" + coin + "USDT&interval=1h&limit=80", "Binance Vision Spot 1H"),
    )
    rows, source = [], None
    for url, label in urls:
        try:
            payload = fetch_json(url, timeout=8, retries=1)
            if not isinstance(payload, list):
                raise RuntimeError("invalid candle response")
            rows = [x for x in payload if isinstance(x, list) and len(x) >= 7]
            if rows:
                source = label
                break
        except Exception as exc:
            errors.append(label + ": " + str(exc)[:90])
    if not rows:
        try:
            payload = fetch_json("https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair=" + coin + "_USDT&interval=1h&limit=80", timeout=8, retries=1)
            if isinstance(payload, list):
                rows = [[int(float(x[0]) * 1000), x[5], x[3], x[4], x[2], x[1], int(float(x[0]) * 1000 + 3599999)] for x in payload if isinstance(x, list) and len(x) >= 6]
                rows.sort(key=lambda x: x[0])
                source = "Gate.io Spot 1H"
        except Exception as exc:
            errors.append("Gate.io: " + str(exc)[:90])
    if not rows:
        raise RuntimeError("1H candle feed unavailable: " + " | ".join(errors))
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    closed = [r for r in rows if int(r[6]) < now_ms]
    if len(closed) < 25:
        raise RuntimeError("not enough completed 1H candles")
    closes = [float(r[4]) for r in closed]
    if any(x <= 0 for x in closes):
        raise RuntimeError("invalid 1H close")
    latest_close_ms = int(closed[-1][6])
    age_minutes = max(0, (now_ms - latest_close_ms) / 60000.0)
    if age_minutes > 75:
        raise RuntimeError("latest completed 1H candle is stale (" + str(round(age_minutes)) + "m)")
    e21 = _ema(closes[-50:], 21)
    previous_e21 = _ema(closes[:-1][-50:], 21)
    price = closes[-1]
    direction = "UP" if price > e21 and e21 > previous_e21 else ("DOWN" if price < e21 and e21 < previous_e21 else "MIXED")
    return {
        "direction": direction, "price": price, "ema21": e21,
        "rsi14": _rsi(closes, 14), "candle_close_time": latest_close_ms,
        "age_minutes": round(age_minutes, 1), "source": source,
    }


def _option_quality(payload):
    rows = payload.get("rows") or []
    call_oi = float((payload.get("chain_analysis") or {}).get("call_open_interest") or 0)
    put_oi = float((payload.get("chain_analysis") or {}).get("put_open_interest") or 0)
    quoted = []
    for row in rows:
        try:
            bid, ask = float(row.get("bid_price") or 0), float(row.get("ask_price") or 0)
            if bid > 0 and ask >= bid:
                quoted.append((ask - bid) / ((ask + bid) / 2.0) * 100.0)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return {
        "source": payload.get("source"), "contracts": len(rows),
        "quoted_contracts": len(quoted),
        "quote_coverage_pct": round(100.0 * len(quoted) / len(rows), 1) if rows else 0,
        "median_spread_pct": round(sorted(quoted)[len(quoted)//2], 3) if quoted else None,
        "call_open_interest": call_oi, "put_open_interest": put_oi,
        "put_call_oi_ratio": round(put_oi / call_oi, 3) if call_oi > 0 else None,
        "note": "OI केवल outstanding contracts है; इससे buyer/seller या institutional side सिद्ध नहीं होती।",
    }


def _coin(fetch_json, coin, option_payload, flow):
    result = {"coin": coin, "status": "DATA INCOMPLETE", "mode": "READ_ONLY"}
    try:
        result["one_hour"] = _one_hour(fetch_json, coin)
    except Exception as exc:
        result["one_hour_error"] = str(exc)[:180]
        result["note"] = "1H डेटा उपलब्ध/ताज़ा नहीं; कोई directional alignment नहीं दिखाया जाएगा।"
        return result
    try:
        result["options"] = _option_quality(option_payload or {})
    except Exception as exc:
        result["options_error"] = str(exc)[:140]
        result["options"] = {"contracts": 0, "quoted_contracts": 0, "quote_coverage_pct": 0}
    flow = flow or {}
    bias = flow.get("bias", "DATA INCOMPLETE")
    score = int(flow.get("score", 0) or 0)
    result["futures_flow"] = {"bias": bias, "score": score}
    hour = result["one_hour"]["direction"]
    quotes_ok = result["options"].get("quoted_contracts", 0) > 0
    if not quotes_ok:
        result["status"] = "WAIT — OPTIONS QUOTES MISSING"
    elif hour == "UP" and bias == "BUY PRESSURE" and score >= 48:
        result["status"] = "1H + FUTURES FLOW ALIGNED UP"
    elif hour == "DOWN" and bias == "SELL PRESSURE" and score <= -48:
        result["status"] = "1H + FUTURES FLOW ALIGNED DOWN"
    elif hour == "MIXED":
        result["status"] = "WAIT — 1H TREND MIXED"
    else:
        result["status"] = "WAIT — 1H / FLOW NOT ALIGNED"
    result["note"] = "यह alignment watchlist है, BUY/SELL trade signal नहीं। Option OI दिशा नहीं बताता; quoted contracts की मौजूदगी केवल data-quality check है।"
    return result


def build_report(fetch_json, options_payloads, flow_report):
    flow_coins = (flow_report or {}).get("coins") or {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            coin: pool.submit(_coin, fetch_json, coin, (options_payloads or {}).get(coin), flow_coins.get(coin))
            for coin in COINS
        }
        reports = {}
        for coin, future in futures.items():
            try:
                reports[coin] = future.result()
            except Exception as exc:
                reports[coin] = {"coin": coin, "status": "DATA UNAVAILABLE", "error": str(exc)[:160]}
    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "timeframe": "1H COMPLETED CANDLE",
        "mode": "READ_ONLY_NO_ORDERS",
        "coins": reports,
        "disclaimer": "यह institutional identity detector या guaranteed trading signal नहीं है। Futures flow और 1H trend alignment केवल market context है।",
    }
