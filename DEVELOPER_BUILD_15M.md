# Developer build: 15-minute signal standard

Status: implementation branch; not deployed.

## Required behavior
- Directional BUY and SELL decisions must use the latest completed 15-minute candle.
- Apply to futures, standard options, and Zero Hero/Gamma Blast signal scanners.
- Do not mix 5-minute and 15-minute candle timestamps, close-boundary checks, stale-data thresholds, or duplicate-suppression keys.
- Keep market-data polling cadence independent from signal timeframe: polling may run more frequently, but a signal is emitted only after a new 15-minute candle closes.
- Use the same timeframe in Telegram text, dashboard metadata, audit logs, and position tracking.
- Dynamic SL/targets must use ATR calculated from the same completed 15-minute underlying candles and the contract's valid live quote/Greeks.
- Keep live bid/ask validation and liquidity checks. Never fabricate quotes or emit an actionable contract when quotes are invalid.
- No automatic order placement.

## Acceptance checks
1. Scanner fetches 15m candles from each provider and normalizes timestamps consistently.
2. In-progress candle is excluded from confirmed signals.
3. One signal per coin/contract/direction/closed 15m candle; no duplicate Telegram alerts.
4. A stale or unavailable feed fails closed and identifies the affected coin/provider.
5. Signal payload and Telegram message say 15m (not 5m).
6. Tests cover candle close boundaries, stale feeds, BUY, SELL, WAIT, and provider fallback.
7. Zero Hero/Gamma Blast early detector is separately reviewed so it cannot silently continue emitting 5m signals under a 15m-confirmed policy.
