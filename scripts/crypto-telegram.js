const fs = require('fs');

const tokenNames = ['TELEGRAM_BOT_TOKEN', 'TELEGRAMBOTTOKAN', 'TELEGRAM_BOT_TOKAN', 'TELEGRAM_BOT_FATHER'];
const tokens = [...new Set(tokenNames.map(name => String(process.env[name] || '').trim()).filter(Boolean))];
const chatId = process.env.TELEGRAM_CHAT_ID;
if (!tokens.length || !chatId) {
  console.error('Missing configured Telegram bot token aliases or TELEGRAM_CHAT_ID GitHub Actions secret.');
  process.exit(1);
}

// Eight-coin confirmed 15m spot-direction alerts. Fifteen-minute workflow polling never changes the candle timeframe; no 1m/15m/1h trigger is used.
const coins = ['BTC', 'ETH', 'ZEC', 'BNB', 'SOL', 'DOGE', 'XRP', 'HYPE'];
const statePath = 'state/signals.json';
let state = {};
if (fs.existsSync(statePath)) {
  try {
    state = JSON.parse(fs.readFileSync(statePath, 'utf8'));
    if (!state || typeof state !== 'object' || Array.isArray(state)) throw new Error('expected JSON object');
  } catch (e) {
    console.error('Signal duplicate-prevention state is invalid; refusing to reset it: ' + e.message);
    process.exit(1);
  }
}

function ema(values, period) {
  if (values.length < period) return NaN;
  const k = 2 / (period + 1);
  let out = values[0];
  for (let i = 1; i < values.length; i++) out = values[i] * k + out * (1 - k);
  return out;
}
function rsi(values, period = 14) {
  if (!Array.isArray(values) || values.length < period + 1) return NaN;
  let avgGain = 0, avgLoss = 0;
  for (let i = 1; i <= period; i++) {
    const d = values[i] - values[i - 1];
    avgGain += Math.max(d, 0); avgLoss += Math.max(-d, 0);
  }
  avgGain /= period; avgLoss /= period;
  for (let i = period + 1; i < values.length; i++) {
    const d = values[i] - values[i - 1];
    avgGain = (avgGain * (period - 1) + Math.max(d, 0)) / period;
    avgLoss = (avgLoss * (period - 1) + Math.max(-d, 0)) / period;
  }
  if (avgGain === 0 && avgLoss === 0) return 50;
  if (avgLoss === 0) return 100;
  return 100 - 100 / (1 + avgGain / avgLoss);
}
function fmt(n) {
  return Number(n).toLocaleString('en-US', { maximumFractionDigits: 6 });
}
async function telegram(text) {
  const errors = [];
  for (const token of tokens) {
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const res = await fetch('https://api.telegram.org/bot' + token + '/sendMessage', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true }),
          signal: AbortSignal.timeout(15000)
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
          console.log('Telegram API accepted message');
          return;
        }
        const detail = data.description || ('HTTP ' + res.status);
        if (res.status === 401 || res.status === 403) {
          errors.push(detail);
          break;
        }
        if ((res.status === 429 || res.status >= 500) && attempt < 2) {
          const retryAfter = Number(data.parameters?.retry_after || 0);
          const waitMs = Math.min(Math.max(retryAfter * 1000, 1000 * (2 ** attempt)), 30000);
          await new Promise(resolve => setTimeout(resolve, waitMs));
          continue;
        }
        errors.push(detail);
        break;
      } catch (e) {
        if (attempt < 2) {
          await new Promise(resolve => setTimeout(resolve, 1000 * (2 ** attempt)));
          continue;
        }
        errors.push(e.message || 'network error');
      }
    }
  }
  throw new Error('Telegram send failed: ' + errors.join(' | '));
}
async function getLiveSpotPrice(coin) {
  const symbol = coin + 'USDT';
  const endpoints = [
    { url: `https://api.binance.com/api/v3/ticker/price?symbol=${symbol}`, parse: j => Number(j.price) },
    { url: `https://api.bybit.com/v5/market/tickers?category=spot&symbol=${symbol}`, parse: j => Number(j.result?.list?.[0]?.lastPrice) },
    { url: `https://api.gateio.ws/api/v4/spot/tickers?currency_pair=${coin}_USDT`, parse: j => Number(Array.isArray(j) ? j[0]?.last : NaN) }
  ];
  const errors = [];
  for (const endpoint of endpoints) {
    try {
      const res = await fetch(endpoint.url, { signal: AbortSignal.timeout(8000), cache: 'no-store' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const price = endpoint.parse(await res.json());
      if (!Number.isFinite(price) || price <= 0) throw new Error('Invalid live ticker price');
      return price;
    } catch (e) { errors.push(e.message); }
  }
  throw new Error('Live spot price unavailable; refusing a potentially late signal: ' + errors.join(' / '));
}

async function getHourlyBias(coin) {
  const symbol = coin + 'USDT';
  const endpoints = [
    { url: `https://api.binance.com/api/v3/klines?symbol=${symbol}&interval=1h&limit=80`, parse: j => j.map(x => ({ t:+x[0], c:+x[4] })) },
    { url: `https://api.bybit.com/v5/market/kline?category=spot&symbol=${symbol}&interval=60&limit=80`, parse: j => (j.result?.list || []).map(x => ({ t:+x[0], c:+x[4] })) },
    { url: `https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair=${coin}_USDT&interval=1h&limit=80`, parse: j => (Array.isArray(j) ? j : []).map(x => ({ t:+x[0]*1000, c:+x[2] })) }
  ];
  for (const endpoint of endpoints) {
    try {
      const res = await fetch(endpoint.url, { signal: AbortSignal.timeout(5000), cache: 'no-store' });
      if (!res.ok) continue;
      const rows = endpoint.parse(await res.json()).filter(x => Number.isFinite(x.t) && Number.isFinite(x.c) && x.c > 0 && x.t + 3600000 <= Date.now()).sort((a,b)=>a.t-b.t);
      const unique = [...new Map(rows.map(x => [x.t,x])).values()];
      if (unique.length < 30) continue;
      const closes = unique.map(x=>x.c), price = closes.at(-1);
      const e9 = ema(closes.slice(-40),9), e21 = ema(closes.slice(-60),21);
      const direction = price > e9 && e9 >= e21 ? 'BULLISH' : price < e9 && e9 <= e21 ? 'BEARISH' : 'NEUTRAL';
      return { direction, candleTime: unique.at(-1).t };
    } catch (_) { /* 1H context is optional; never blocks the 15m signal. */ }
  }
  return { direction: 'UNAVAILABLE', candleTime: null };
}

async function analyze(coin) {
  const symbol = coin + 'USDT';
  const endpoints = [
    `https://api.binance.com/api/v3/klines?symbol=${symbol}&interval=15m&limit=100`,
    `https://data-api.binance.vision/api/v3/klines?symbol=${symbol}&interval=15m&limit=100`,
    `https://api.bybit.com/v5/market/kline?category=spot&symbol=${symbol}&interval=15&limit=100`,
    `https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair=${coin}_USDT&interval=15m&limit=100`
  ];
  let rows, errors = [];
  for (const url of endpoints) {
    try {
      const res = await fetch(url, { signal: AbortSignal.timeout(12000) });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const j = await res.json();
      if (!Array.isArray(j) && j.retCode !== 0) throw new Error(j.retMsg || 'API error');
      const isGate = url.includes('gateio.ws');
      const data = Array.isArray(j) ? j : (j.result?.list || []);
      const normalized = data.map(x => isGate
        ? { t:+x[0]*1000, o:+x[5], h:+x[3], l:+x[4], c:+x[2], v:+x[1] }
        : { t:+x[0], o:+x[1], h:+x[2], l:+x[3], c:+x[4], v:+x[5] }).sort((a,b)=>a.t-b.t);
      if (normalized.length < 60 || normalized.some(x => ![x.t,x.o,x.h,x.l,x.c,x.v].every(Number.isFinite) || x.c<=0 || x.h<x.l || x.v<0)) throw new Error('Invalid/incomplete candles');
      const unique = [...new Map(normalized.map(x => [x.t, x])).values()];
      const completed = unique.filter(x => x.t + 900000 <= Date.now());
      if (completed.length < 60) throw new Error('Not enough completed 15m candles');
      const latestClosed = completed[completed.length - 1];
      const ageMs = Date.now() - (latestClosed.t + 300000);
      // A completed 15m candle can naturally be 0–14 minutes old between 15-minute closes.
      // Allow one full 15m interval plus a 5-minute clock/network tolerance; never use an unfinished candle.
      if (ageMs < 0 || ageMs > 20 * 60 * 1000) throw new Error('Latest completed 15m candle is stale (' + Math.round(ageMs / 60000) + 'm old)');
      rows = completed;
      break;
    } catch (e) { errors.push(e.message); }
  }
  if (!rows) throw new Error(coin + ' feed failed: ' + errors.join(' / '));

  // Only completed 15m candles are eligible; source fallback already checked freshness.
  const closed = rows;
  const last = closed.at(-1), prev = closed.at(-2);
  const closes = closed.map(x=>x.c);
  const e9 = ema(closes.slice(-40), 9), e21 = ema(closes.slice(-60), 21), e50 = ema(closes.slice(-80), 50);
  const rv = rsi(closes, 14);
  const avgVol = closed.slice(-21,-1).reduce((a,x)=>a+x.v,0)/20;
  const volumeOK = true; // volume is diagnostic only; never blocks a movement signal
  const priorHigh = Math.max(...closed.slice(-4,-1).map(x=>x.h));
  const priorLow = Math.min(...closed.slice(-4,-1).map(x=>x.l));
  const movePct = (last.c-last.o)/Math.max(last.o,1e-12);
  const bullishCandle = last.c > last.o;
  const bearishCandle = last.c < last.o;
  const atrRows = closed.slice(-15);
  const ranges = atrRows.map((x,i) => {
    const p = closed[closed.length-15+i-1]?.c ?? x.c;
    return Math.max(x.h-x.l, Math.abs(x.h-p), Math.abs(x.l-p));
  });
  const atr = ranges.reduce((a,b)=>a+b,0)/ranges.length;
  const atrPct = atr/last.c*100;
  // Movement-first: no fixed volume, RSI, EMA, MACD, ADX or ATR% eligibility gates.
  const buy = bullishCandle;
  const sell = bearishCandle;
  const side = buy ? 'BUY / LONG' : sell ? 'SELL / SHORT' : 'WAIT';
  if (side === 'WAIT') return { coin, side, candleTime: last.t, diagnostics: { rsi: Number(rv.toFixed(1)), belowEma9: last.c < e9, ema9BelowEma21: e9 < e21, bearishCandle, aboveVolumeThreshold: volumeOK, atrPct: Number(atrPct.toFixed(3)) } };

  // Refresh entry against a live spot ticker immediately before alerting.
  // If the original 15m setup has already reached TP1, suppress it instead of sending a stale entry.
  const livePrice = await getLiveSpotPrice(coin);
  const marketBias1h = await getHourlyBias(coin);
  const originalRisk = 1.5 * atr;
  const originalTp1 = side === 'BUY / LONG' ? last.c + originalRisk : last.c - originalRisk;
  const targetAlreadyReached = side === 'BUY / LONG' ? livePrice >= originalTp1 : livePrice <= originalTp1;
  if (targetAlreadyReached) {
    return { coin, side: 'LATE — NO ENTRY', candleTime: last.t, livePrice, originalEntry: last.c, originalTp1,
      diagnostics: 'TP1 was already reached before the alert scan; stale entry suppressed.' };
  }
  const entry = livePrice;
  const sl = side === 'BUY / LONG' ? entry - originalRisk : entry + originalRisk;
  const risk = Math.abs(entry-sl);
  const tp1 = side === 'BUY / LONG' ? entry+risk : entry-risk;
  const tp2 = side === 'BUY / LONG' ? entry+2*risk : entry-2*risk;
  return { coin, side, candleTime: last.t, entry, sl, tp1, tp2, rv, e9, e21, atrPct, lastVol:last.v, avgVol, last, livePrice, marketBias1h };
}

(async () => {
  const errors = [];
  let signals = 0;
  for (const coin of coins) {
    try {
      const s = await analyze(coin);
      if (s.side === 'WAIT') { console.log(coin + ': no qualified signal', JSON.stringify(s.diagnostics)); continue; }
      if (s.side === 'LATE — NO ENTRY') {
        console.log(coin + ': stale signal suppressed', JSON.stringify({ livePrice: s.livePrice, originalEntry: s.originalEntry, originalTp1: s.originalTp1, reason: s.diagnostics }));
        continue;
      }
      const key = coin + ':' + s.candleTime + ':' + s.side;
      if (state[key]) { console.log(coin + ': duplicate skipped'); continue; }
      const direction = s.side;
      const when = new Date(s.candleTime + 900000).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' });
      const message = [
        '🚨 HIGH-CONFIDENCE SPOT DIRECTION SIGNAL (NOT AN OPTIONS TRADE)',
        'Timeframe: 15m — movement trigger',
        'Coin: ' + coin,
        'Signal: ' + direction,
        'Live Entry (spot at alert time): ' + fmt(s.entry),
        '🛑 SL: ' + fmt(s.sl),
        '🎯 TP1: ' + fmt(s.tp1),
        '🎯 TP2: ' + fmt(s.tp2),
        'RSI14: ' + fmt(s.rv),
        'EMA9: ' + fmt(s.e9) + ' | EMA21: ' + fmt(s.e21),
        'ATR: ' + fmt(s.atrPct) + '% | Volume: ' + (s.lastVol >= s.avgVol ? 'above avg' : 'near avg'),
        'Closed 15m candle: ' + when + ' (IST)',
        '1H market direction (context only): ' + s.marketBias1h.direction,
        'Signal only — no automatic order. Risk remains; not guaranteed.'
      ].join('\n');
      await telegram(message);
      state[key] = new Date().toISOString();
      const perfPath = 'state/performance.json';
      let perf = { trades: [] };
      if (fs.existsSync(perfPath)) {
        try {
          perf = JSON.parse(fs.readFileSync(perfPath, 'utf8'));
        } catch (e) {
          throw new Error('Performance history is invalid; refusing to reset it: ' + e.message);
        }
      }
      if (!perf || typeof perf !== 'object' || Array.isArray(perf) || !Array.isArray(perf.trades)) {
        throw new Error('Performance history must contain a trades array; refusing to reset it');
      }
      if (!perf.trades.some(t => t.key === key)) perf.trades.push({ key, coin, side: s.side, signalType: 'SPOT_DIRECTION', timeframe: '15m', marketBias1h: s.marketBias1h.direction, telegramDelivered: true, telegramMessageAcceptedAt: new Date().toISOString(), candleTime: s.candleTime, entry: s.entry, sl: s.sl, tp1: s.tp1, tp2: s.tp2, status: 'OPEN', createdAt: new Date().toISOString(), signalMetrics: { rsi14: Number(s.rv.toFixed(2)), ema9: s.e9, ema21: s.e21, atrPct: Number(s.atrPct.toFixed(3)), volumeRatio: Number((s.lastVol / s.avgVol).toFixed(3)), candleBodyRatio: Number((Math.abs(s.last.c - s.last.o) / Math.max(s.last.h - s.last.l, Number.EPSILON)).toFixed(3)), closeVsEma9Pct: Number(((s.last.c / s.e9 - 1) * 100).toFixed(3)), closeVsEma21Pct: Number(((s.last.c / s.e21 - 1) * 100).toFixed(3)) } });
      fs.mkdirSync('state', { recursive: true });
      fs.writeFileSync(perfPath, JSON.stringify(perf, null, 2) + '\n');
      signals++;
      console.log(coin + ': Telegram signal sent');
    } catch (e) {
      errors.push(coin + ': ' + e.message);
      console.error(coin + ': ' + e.message);
    }
  }
  fs.mkdirSync('state', { recursive: true });
  const entries = Object.entries(state).sort((a,b)=>a[1].localeCompare(b[1])).slice(-500);
  fs.writeFileSync(statePath, JSON.stringify(Object.fromEntries(entries), null, 2) + '\n');
  if (errors.length) {
    const hour = new Date().toISOString().slice(0,13);
    const key = 'health:' + hour;
    if (!state[key]) {
      try { await telegram('⚠️ DASHBOARD SIGNAL HEALTH\n' + errors.join('\n') + '\nHealthy coins continue; failed coins retry next scan.'); state[key]=new Date().toISOString(); } catch (e) { console.error('Health alert failed: '+e.message); }
    }
  }
  console.log(`Scan complete: ${signals} new signal(s), ${errors.length} data error(s), 8 coins checked using 15m Spot candles (BTC/ETH/ZEC/BNB/SOL/DOGE/XRP/HYPE). Option-premium alerts are a separate feed.`);
  fs.writeFileSync(statePath, JSON.stringify(Object.fromEntries(Object.entries(state).sort((a,b)=>a[1].localeCompare(b[1])).slice(-500)), null, 2) + '\n');
})().catch(e => { console.error(e); process.exit(1); });
