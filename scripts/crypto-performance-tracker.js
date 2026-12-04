const fs = require('fs');

const tokenNames = ['TELEGRAM_BOT_TOKEN', 'TELEGRAMBOTTOKAN', 'TELEGRAM_BOT_TOKAN', 'TELEGRAM_BOT_FATHER'];
const tokens = [...new Set(tokenNames.map(name => String(process.env[name] || '').trim()).filter(Boolean))];
const chatId = process.env.TELEGRAM_CHAT_ID;
const file = 'state/performance.json';

let perf = { trades: [] };
if (fs.existsSync(file)) {
  try {
    perf = JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch (e) {
    console.error('Performance history is invalid; refusing to reset it: ' + e.message);
    process.exit(1);
  }
}
if (!perf || typeof perf !== 'object' || Array.isArray(perf) || !Array.isArray(perf.trades)) {
  console.error('Performance history must contain a trades array; refusing to reset it.');
  process.exit(1);
}

async function telegram(text) {
  if (!tokens.length || !chatId) throw new Error('Telegram configuration unavailable; no token values are printed.');
  const errors = [];
  for (const token of tokens) {
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const res = await fetch('https://api.telegram.org/bot' + token + '/sendMessage', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ chat_id: chatId, text }),
          signal: AbortSignal.timeout(15000)
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
          console.log('Telegram API accepted performance update');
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
  throw new Error('Telegram performance update failed: ' + errors.join(' | '));
}

async function candles(coin) {
  const symbol = coin + 'USDT';
  const sources = [
    {
      name: 'Binance Spot',
      url: 'https://api.binance.com/api/v3/klines?symbol=' + symbol + '&interval=1h&limit=100'
    },
    {
      name: 'Binance Vision Spot',
      url: 'https://data-api.binance.vision/api/v3/klines?symbol=' + symbol + '&interval=1h&limit=100'
    },
    {
      name: 'Bybit Spot',
      url: 'https://api.bybit.com/v5/market/kline?category=spot&symbol=' + symbol + '&interval=60&limit=100'
    }
  ];
  const errors = [];
  for (const source of sources) {
    try {
      const res = await fetch(source.url, { signal: AbortSignal.timeout(12000) });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const payload = await res.json();
      if (!Array.isArray(payload) && payload.retCode !== 0) {
        throw new Error(payload.retMsg || 'API error');
      }
      const data = Array.isArray(payload) ? payload : (payload.result?.list || []);
      if (!Array.isArray(data)) throw new Error('invalid candle rows');
      const normalized = data.map(x => Array.isArray(x)
        ? { t: +x[0], h: +x[2], l: +x[3], c: +x[4] }
        : { t: +x[0], h: +x[2], l: +x[3], c: +x[4] })
        .filter(x => Number.isFinite(x.t) && x.t > 0 && Number.isFinite(x.h) && Number.isFinite(x.l)
          && Number.isFinite(x.c) && x.h > 0 && x.l > 0 && x.c > 0)
        .sort((a, b) => a.t - b.t);
      const unique = [...new Map(normalized.map(x => [x.t, x])).values()];
      const closed = unique.filter(x => x.t + 3600000 <= Date.now());
      if (closed.length < 2) throw new Error('not enough completed 1h candles');
      const last = closed[closed.length - 1];
      const ageMs = Date.now() - (last.t + 3600000);
      if (ageMs < 0 || ageMs > 65 * 60 * 1000) {
        throw new Error('completed 1h candle stale (' + Math.round(ageMs / 60000) + 'm old)');
      }
      console.log(coin + ': fresh completed candles from ' + source.name);
      return closed;
    } catch (e) {
      errors.push(source.name + ': ' + e.message);
      console.log(coin + ' source failed: ' + e.message);
    }
  }
  throw new Error(coin + ': all 1h feeds unavailable: ' + errors.join(' | '));
}

(async () => {
  const changes = [];
  const dataErrors = [];
  // Match the sender's seven-coin coverage so every Telegram signal can be tracked.
  for (const coin of ['BTC', 'ETH', 'ZEC', 'BNB', 'SOL', 'DOGE', 'XRP']) {
    const open = perf.trades.filter(t => t.coin === coin && t.signalType === 'SPOT_DIRECTION' && t.timeframe === '1h' && t.telegramDelivered === true && ['OPEN', 'TP1 HIT'].includes(t.status));
    const quarantined = perf.trades.filter(t => t.coin === coin && ['OPEN', 'TP1 HIT'].includes(t.status) && !(t.signalType === 'SPOT_DIRECTION' && t.timeframe === '1h' && t.telegramDelivered === true));
    if (quarantined.length) console.log(coin + ': skipped ' + quarantined.length + ' legacy/unverified record(s); no confirmed Telegram-delivery proof or timeframe metadata');
    if (!open.length) continue;
    let rows;
    try {
      rows = await candles(coin);
    } catch (e) {
      dataErrors.push(e.message);
      console.error(e.message);
      continue;
    }
    for (const trade of open) {
      const signalCreatedAt = Date.parse(trade.createdAt || '') || (Number(trade.candleTime) + 3600000);
      // Only use 1h candles that opened after the alert was actually created.
      // This prevents pre-entry price movement inside the signal's 1h candle from being counted.
      const firstFullCandle = Math.ceil(signalCreatedAt / 3600000) * 3600000;
      const later = rows.filter(c => c.t >= firstFullCandle);
      for (const candle of later) {
        const buy = trade.side === 'BUY / LONG';
        // After TP1, the paper tracker moves its protective stop to entry (break-even).
        // Keep the original SL untouched for audit/history; trackingSl records the active test stop.
        const activeSl = trade.status === 'TP1 HIT' ? Number(trade.entry) : Number(trade.sl);
        const sl = buy ? candle.l <= activeSl : candle.h >= activeSl;
        const tp1 = buy ? candle.h >= Number(trade.tp1) : candle.l <= Number(trade.tp1);
        const tp2 = buy ? candle.h >= Number(trade.tp2) : candle.l <= Number(trade.tp2);
        // Do not re-process a candle already evaluated on an earlier workflow run.
        if (candle.t <= Number(trade.lastEvaluatedCandleTime || trade.candleTime || 0)) continue;
        const bothTouched = sl && (tp1 || tp2);
        const closedAt = new Date(candle.t + 3600000).toISOString();
        trade.lastEvaluatedCandleTime = candle.t;
        // OHLC cannot reveal which level traded first inside the same 1h candle.
        // Record ambiguity instead of silently counting a win or loss.
        if (bothTouched) {
          trade.status = 'AMBIGUOUS SL/TP SAME CANDLE';
          trade.ambiguousAt = closedAt;
          trade.ambiguousLevels = { sl: true, tp1, tp2 };
          trade.closedAt = closedAt;
          changes.push(trade.coin + ' SPOT DIRECTION ' + trade.side + ': AMBIGUOUS (SL and target touched in same 1h candle)');
          break;
        }
        if (sl) {
          if (trade.status === 'TP1 HIT') {
            trade.status = 'BREAKEVEN AFTER TP1';
            trade.trackingSl = Number(trade.entry);
            trade.breakEvenAt = closedAt;
          } else {
            trade.status = 'SL HIT';
          }
          trade.closedAt = closedAt;
          changes.push(trade.coin + ' SPOT DIRECTION ' + trade.side + ': ' + trade.status);
          break;
        }
        if (tp2) {
          trade.status = 'TP2 HIT';
          trade.closedAt = closedAt;
          changes.push(trade.coin + ' SPOT DIRECTION ' + trade.side + ': TP2 HIT');
          break;
        }
        if (tp1 && trade.status === 'OPEN') {
          trade.status = 'TP1 HIT';
          trade.tp1At = closedAt;
          trade.trackingSl = Number(trade.entry);
          trade.trackingSlMode = 'BREAK_EVEN_AFTER_TP1';
          changes.push(trade.coin + ' SPOT DIRECTION ' + trade.side + ': TP1 HIT — tracking SL moved to entry (break-even test)');
        }
      }
    }
  }
  fs.mkdirSync('state', { recursive: true });
  fs.writeFileSync(file, JSON.stringify(perf, null, 2) + '\n');
  if (changes.length) {
    await telegram('📊 SIGNAL PERFORMANCE UPDATE\n' + changes.join('\n')
      + '\nSPOT DIRECTION paper tracking only (1H candles; not an options trade). Only Telegram-accepted signals are eligible. If SL and target both fall inside one 1h candle, result is AMBIGUOUS because OHLC cannot reveal intrabar order.');
  }
  const totals = {};
  for (const trade of perf.trades) totals[trade.status] = (totals[trade.status] || 0) + 1;
  console.log('Performance tracking: ' + JSON.stringify(totals)
    + '; updates=' + changes.length + '; data errors=' + dataErrors.length);
  if (dataErrors.length) {
    console.error('Performance tracking incomplete; one or more active trades had no fresh completed candles.');
    process.exitCode = 1;
  }
})().catch(e => {
  console.error(e);
  process.exit(1);
});
