#!/usr/bin/env python3
import json, os, urllib.request
from gammaflip_public import format_gammaflip_context
from market_movement_engine import multi_timeframe_signal, market_structure_levels
COINS = ["BTC", "ETH", "ZEC", "BNB", "SOL", "DOGE", "XRP", "HYPE", "MNT", "ANT"]
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
STATE_FILE = "signal_state.json"
try:
    STATE=json.load(open(STATE_FILE))
except Exception:
    STATE={}

def save_state():
    with open(STATE_FILE,"w") as f: json.dump(STATE,f)

def candles(symbol, interval="15m"):
    """\nThe futures signal scan is independent from option scanning and keeps its own 15m closed-candle schedule.Return completed perpetual-futures candles for the requested timeframe."""
    if interval not in ("15m", "1h", "2h", "4h"):
        raise ValueError("Unsupported futures interval: " + str(interval))
    pair = symbol + "USDT"
    duration_ms = {"15m":900000,"1h":3600000,"2h":7200000,"4h":14400000}[interval]
    bybit_interval = {"15m":"15","1h":"60","2h":"120","4h":"240"}[interval]
    gate_interval = interval
    errors = []
    # Prefer the dashboard's verified CoinSwitch Futures V2 feed for MNT 15m candles.
    # The endpoint also exposes a fresh REST-history fallback when WebSocket history is short.
    if symbol == "MNT" and interval == "15m":
        try:
            endpoint = "https://live-market-deshboard.onrender.com/api/coinswitch/futures/klines"
            req = urllib.request.Request(endpoint, headers={"User-Agent": "market-alerts/1.0"})
            with urllib.request.urlopen(req, timeout=20) as response:
                snapshot = json.loads(response.read().decode("utf-8"))
            item = (snapshot.get("coins") or {}).get("MNT") or {}
            source_rows = item.get("candles") or []
            now_ms = int(__import__("time").time() * 1000)
            rows = []
            for row in source_rows:
                if not isinstance(row, dict) or not row.get("closed"):
                    continue
                ts = int(row.get("start_time") or 0)
                close_time = int(row.get("close_time") or 0)
                raw_values = [row.get(k) for k in ("open", "high", "low", "close", "volume")]
                # Ignore malformed nested values rather than aborting the whole MNT scan.
                if any(isinstance(value, (list, tuple, dict)) for value in raw_values):
                    continue
                op, high, low, close, volume = (float(value or 0) for value in raw_values)
                if ts <= 0 or close_time > now_ms or min(op, high, low, close) <= 0:
                    continue
                rows.append([ts, str(op), str(high), str(low), str(close), str(volume), close_time])
            rows.sort(key=lambda x: int(x[0]))
            if len(rows) >= 35:
                return rows[-300:]
            errors.append("CoinSwitch MNT Futures: fewer than 35 completed 15m candles")
        except Exception as exc:
            errors.append("CoinSwitch MNT Futures: " + str(exc)[:140])
    try:
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={pair}&interval={interval}&limit=100"
        req = urllib.request.Request(url, headers={"User-Agent": "market-alerts/1.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            rows = json.loads(r.read())
        if not isinstance(rows, list) or len(rows) < 35:
            raise ValueError("Binance Futures returned too few " + interval + " candles")
        rows = sorted(rows, key=lambda x: int(x[0]))
        return rows[:-1]
    except Exception as e:
        errors.append("Binance Futures " + interval + ": " + str(e)[:140])
    try:
        url = f"https://api.bybit.com/v5/market/kline?category=linear&symbol={pair}&interval={bybit_interval}&limit=100"
        req = urllib.request.Request(url, headers={"User-Agent": "market-alerts/1.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            payload = json.loads(r.read())
        result = payload.get("result", {}) if isinstance(payload, dict) else {}
        source_rows = result.get("list", [])
        if payload.get("retCode") != 0 or len(source_rows) < 35:
            raise ValueError("Bybit linear futures returned too few " + interval + " candles: " + str(payload.get("retMsg", "")))
        rows = []
        for x in source_rows:
            ts = int(x[0])
            rows.append([ts, str(x[1]), str(x[2]), str(x[3]), str(x[4]), str(x[5]), ts + duration_ms - 1])
        rows.sort(key=lambda x: int(x[0]))
        return rows[:-1]
    except Exception as e:
        errors.append("Bybit linear Futures " + interval + ": " + str(e)[:140])
    try:
        url = f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract={symbol}_USDT&interval={gate_interval}&limit=100"
        req = urllib.request.Request(url, headers={"User-Agent": "market-alerts/1.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read())
        if not isinstance(data, list) or len(data) < 35:
            raise ValueError("Gate.io futures returned too few " + interval + " candles")
        rows = []
        for x in data:
            if isinstance(x, dict):
                ts = int(x.get("t", 0)) * 1000
                rows.append([ts, str(x.get("o", 0)), str(x.get("h", 0)), str(x.get("l", 0)), str(x.get("c", 0)), str(x.get("v", 0)), ts + duration_ms - 1])
        rows.sort(key=lambda x: int(x[0]))
        if len(rows) < 35:
            raise ValueError("Gate.io Futures " + interval + " candle format unavailable")
        return rows[:-1]
    except Exception as e:
        errors.append("Gate.io Futures " + interval + ": " + str(e)[:140])
    raise RuntimeError("all " + interval + " perpetual futures feeds failed: " + " | ".join(errors))


def hourly_market_bias(symbol):
    """Read-only 1H trend context; never gates a 15m trade signal."""
    rows = candles(symbol, "1h")
    if len(rows) < 30:
        raise RuntimeError("1H trend context has too few completed candles")
    closes = [float(x[4]) for x in rows]
    price = closes[-1]
    e9, e21 = ema(closes[-100:], 9), ema(closes[-100:], 21)
    direction = "BULLISH" if price > e9 and e9 >= e21 else "BEARISH" if price < e9 and e9 <= e21 else "NEUTRAL"
    return {"direction": direction, "price": price, "ema9": e9, "ema21": e21}

def ema(values,period):
    k=2/(period+1); out=values[0]
    for v in values[1:]: out=v*k+out*(1-k)
    return out

def rsi(values,period=14):
    gains=[]; losses=[]
    for a,b in zip(values[-period-1:-1],values[-period:]):
      d=b-a; gains.append(max(d,0)); losses.append(max(-d,0))
    ag=sum(gains)/period; al=sum(losses)/period
    return 100 if al==0 else 100-100/(1+ag/al)

BUDGET_INR = 300
USD_INR_BUFFER = 95
EXCHANGE_RULES = None

def minimum_order_cost_inr(coin, entry):
    global EXCHANGE_RULES
    if EXCHANGE_RULES is None:
        req=urllib.request.Request("https://fapi.binance.com/fapi/v1/exchangeInfo",
                                  headers={"User-Agent":"market-alerts/1.0"})
        with urllib.request.urlopen(req,timeout=15) as r:
            payload=json.loads(r.read())
        EXCHANGE_RULES={x["symbol"]:x for x in payload.get("symbols",[])}
    info=EXCHANGE_RULES.get(coin+"USDT")
    if not info:
        raise RuntimeError(coin+"USDT futures rules unavailable; alert blocked")
    filters=info.get("filters",[])
    lot=next((x for x in filters if x.get("filterType")=="LOT_SIZE"),None)
    if not lot or float(lot.get("minQty",0))<=0:
        raise RuntimeError(coin+"USDT minimum quantity unavailable; alert blocked")
    min_notional=0.0
    for f in filters:
        if f.get("filterType") in ("MIN_NOTIONAL","NOTIONAL"):
            min_notional=max(min_notional,float(f.get("notional",f.get("minNotional",0)) or 0))
    minimum_usd=max(float(lot["minQty"])*float(entry),min_notional)
    return minimum_usd*USD_INR_BUFFER

def analyze(coin):
    """Weighted multi-timeframe movement read; indicators are evidence, not hard gates."""
    candles_by_tf = {tf: candles(coin, tf) for tf in ("15m", "1h", "2h", "4h")}
    movement = multi_timeframe_signal(candles_by_tf)
    rows = candles_by_tf["15m"]
    closes = [float(x[4]) for x in rows]
    opens = [float(x[1]) for x in rows]
    entry, previous_close = closes[-1], closes[-2]
    side, signal_class = movement["side"], movement["signal_class"]
    side_for_levels = side if side in ("BUY", "SELL") else movement["timeframes"]["15m"]["side"]
    levels = market_structure_levels(rows, side_for_levels, entry) if side_for_levels in ("BUY", "SELL") else None
    tradable = signal_class == "STRONG" and side in ("BUY", "SELL")
    early = signal_class == "EARLY" and side in ("BUY", "SELL")
    return {
      "side": ("BUY / LONG" if side == "BUY" else "SELL / SHORT") if tradable else "WAIT",
      "movement_side": side, "signal_class": signal_class, "early_alert": early,
      "entry": entry, "sl": levels["sl"] if levels else None,
      "tp1": levels["tp1"] if levels else None, "tp2": levels["tp2"] if levels else None,
      "tp3": levels["tp3"] if levels else None, "tp4": levels["tp4"] if levels else None,
      "atr": levels["atr"] if levels else movement["timeframes"]["15m"]["atr"],
      "move_pct": ((entry-previous_close)/max(previous_close,1e-12))*100,
      "rsi": movement["timeframes"]["15m"]["rsi"],
      "ema9": movement["timeframes"]["15m"]["ema9"], "ema21": movement["timeframes"]["15m"]["ema21"],
      "open": opens[-1], "previous_close": previous_close, "candle": int(rows[-1][0]),
      "interval": "15m", "market_bias_1h": movement["timeframes"]["1h"]["side"],
      "market_levels_method": levels["method"] if levels else "UNAVAILABLE",
      "timeframes": movement["timeframes"], "confidence": movement["confidence"],
      "adx": movement["timeframes"]["15m"]["adx"],
    }

def send(msg):
    names = ("TELEGRAM_BOT_TOKEN", "TELEGRAMBOTTOKAN", "TELEGRAM_BOT_TOKAN", "TELEGRAM_BOT_FATHER")
    tokens = list(dict.fromkeys(os.getenv(name, "").strip() for name in names if os.getenv(name, "").strip()))
    if not tokens or not CHAT:
      raise RuntimeError("Telegram token/chat ID secrets missing")
    body=json.dumps({"chat_id":CHAT,"text":msg}).encode()
    errors=[]
    for token in tokens:
      req=urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",data=body,headers={"Content-Type":"application/json"})
      try:
        with urllib.request.urlopen(req,timeout=15) as r: result=json.loads(r.read())
        if result.get("ok"): return True
        errors.append(str(result.get("description","Telegram send failed")))
      except urllib.error.HTTPError as e:
        detail=e.read().decode("utf-8","replace")
        errors.append(f"HTTP {e.code}: {detail[:120]}")
        if e.code == 401: continue
      except Exception as e:
        errors.append(type(e).__name__+": "+str(e)[:120])
    raise RuntimeError("Telegram delivery failed for all configured aliases: "+" | ".join(errors))

def record_future_signal(coin, chosen):
  """Persist each successfully delivered futures signal for the 15m live monitor."""
  path = "state/futures_positions.json"
  os.makedirs("state", exist_ok=True)
  try:
    with open(path, encoding="utf-8") as fh:
      positions = json.load(fh)
    if not isinstance(positions, list):
      raise ValueError("futures ledger must be a JSON list")
  except FileNotFoundError:
    positions = []
  candle = int(chosen["candle"])
  if any(str(p.get("coin")) == coin and int(p.get("signal_candle", -1)) == candle for p in positions):
    return
  positions.append({
    "id": f"{coin}-{candle}", "coin": coin, "symbol": coin + "USDT",
    "market": "USDT_PERPETUAL", "side": chosen["side"],
    "entry": float(chosen["entry"]), "sl": float(chosen["sl"]),
    "tp1": float(chosen["tp1"]), "tp2": float(chosen["tp2"]),
    "tp3": float(chosen["tp3"]), "tp4": float(chosen["tp4"]),
    "atr": float(chosen["atr"]), "signal_candle": candle,
    "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
    "status": "ACTIVE", "stage": 0, "last_snapshot_bucket": None,
    "last_snapshot_price": None, "peak_favorable_price": float(chosen["entry"]),
    "trail_sl": None
  })
  with open(path, "w", encoding="utf-8") as fh:
    json.dump(positions, fh, ensure_ascii=False, indent=2)
    fh.write("\n")

def main():
  sent_count = 0
  no_signal_coins = []
  error_coins = []
  for coin in COINS:
    try:
      signal15m=analyze(coin)
      # Direction is determined only from the latest CLOSED 15m candle.
      if signal15m["side"] == "WAIT":
        if signal15m.get("early_alert"):
          early_stamp = "EARLY|" + str(signal15m["movement_side"]) + "|" + str(signal15m["candle"])
          early_key = "early_" + coin
          if STATE.get(early_key) != early_stamp:
            tf = signal15m["timeframes"]
            early_msg = (f"👀 {coin} EARLY MOVEMENT ALERT — {signal15m['movement_side']}\n"
              f"4H {tf['4h']['side']} | 2H {tf['2h']['side']} | 1H {tf['1h']['side']} | 15M {tf['15m']['side']}\n"
              f"15m ADX {signal15m['adx']:.1f} | weighted confidence {signal15m['confidence']:.2f}\n"
              "सूचना मात्र — trade-ready signal नहीं। कोई order नहीं लगाया गया।")
            send(early_msg); STATE[early_key] = early_stamp; save_state()
        reason = f"{coin} NO TRADE — weighted multi-timeframe movement is not strong/aligned enough"
        no_signal_coins.append(reason)
        print(reason)
        continue
      chosen=signal15m
      # This workflow is signal-only and never places orders.
      # Exchange minimum-order metadata is deliberately not queried here:
      # it is venue/account-specific and Binance exchangeInfo may return HTTP 451
      # in restricted regions. Such metadata must never add noise or affect signals.
      budget_warning = "\nℹ️ Minimum order rules not checked (signal-only alert; no orders placed).";
      typ="MARKET MOVEMENT — MULTI-TIMEFRAME"
      stamp=f"{typ}|{chosen['side']}|{chosen['candle']}"
      key=f"signal_{coin}"
      if STATE.get(key)==stamp:
        print(f"{coin}: duplicate suppressed ({stamp})"); continue
      direction=chosen["side"]  # Futures alerts must never use CALL/PUT option labels.
      msg=(f"🚨 {coin} PERPETUAL FUTURES {typ} SIGNAL\nSignal: {direction}\nEntry: {chosen['entry']:.8g}\n"
           f"Market-structure SL: {chosen['sl']:.8g}\n"
           f"Market-structure TP1: {chosen['tp1']:.8g}\nMarket-structure TP2: {chosen['tp2']:.8g}\n"
           f"Market-structure TP3: {chosen['tp3']:.8g}\nRunner reference: {chosen['tp4']:.8g}\n"
           f"ATR 14: {chosen['atr']:.8g} | 15m move vs previous close: {chosen['move_pct']:.3f}%\n"
           f"RSI: {chosen['rsi']:.2f}\nEMA9: {chosen['ema9']:.8g} | EMA21: {chosen['ema21']:.8g}\n"
           f"4H/2H/1H/15M: {chosen['timeframes']['4h']['side']}/{chosen['timeframes']['2h']['side']}/{chosen['timeframes']['1h']['side']}/{chosen['timeframes']['15m']['side']}\nWeighted confidence: {chosen['confidence']:.2f} | ADX 15m: {chosen['adx']:.1f}\nClosed 15m candle UTC: {chosen['candle']}\n"
           + format_gammaflip_context(coin, chosen['entry']) + "\n"
           "SL/TP are based on market pivots and live volatility, not fixed percentages or fixed ATR multiples. Signal only; no orders." + budget_warning)
      one_line=(f"⚡ {coin} FUTURES {direction} | Entry {chosen['entry']:.8g} | "
                f"SL {chosen['sl']:.8g} | TP1 {chosen['tp1']:.8g} | TP4 {chosen['tp4']:.8g} | "
                f"15m move {chosen['move_pct']:.2f}%")
      print(one_line)
      print(msg); send(msg); record_future_signal(coin, chosen); sent_count += 1; STATE[key]=stamp; save_state()
    except Exception as e:
      err=f"⚠️ {coin} DATA ERROR\nBackground feed failed: {e}\nOther coins continue."
      print(err)
      # Rate-limit repeated errors to one per coin per hour.
      hour=str(int(__import__("time").time()//3600)); key=f"error_{coin}"
      if STATE.get(key)!=hour:
        try:
          send(err); STATE[key]=hour; save_state()
        except Exception as delivery_error:
          print(f"{coin}: Telegram error-alert delivery failed: {delivery_error}")

  # Report a quiet but healthy scan once per hour; never loosen trade filters.
  if sent_count == 0:
    hour = str(int(__import__("time").time() // 3600))
    if STATE.get("_no_signal_report_hour") != hour:
      lines = ["⏳ FUTURES SCANNER STATUS — RUNNING",
               "Completed 15m scan: no trade-ready signal this pass."]
      if no_signal_coins:
        lines.append("Conditions not met:")
        lines.extend("• " + item for item in no_signal_coins[:9])
      if error_coins:
        lines.append("Data errors (individual alerts/logs also recorded): " + ", ".join(error_coins))
      lines.append("1H is context only. No order was placed.")
      try:
        send("\n".join(lines))
        STATE["_no_signal_report_hour"] = hour
      except Exception as report_error:
        print("No-signal status Telegram delivery failed: " + str(report_error)[:160])
  save_state()

if __name__=="__main__": main()
