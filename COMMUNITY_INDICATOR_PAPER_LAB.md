# Community Indicator Paper Lab

This lab evaluates five community-indicator-inspired models on public BTCUSDT and ETHUSDT closed 1H candles: QQE MOD-style RSI regime, SSL Hybrid-style MA channel, Squeeze Momentum-style compression/momentum, UT Bot-style ATR trail, and AlphaTrend-style ATR/RSI channel.

## Important fidelity limitation
The code uses transparent formula approximations. It does **not** embed or reproduce the original authors' Pine scripts. Therefore the results must not be represented as the exact performance of QQE MOD by Mihkel00, SSL Hybrid, Squeeze Momentum by LazyBear, UT Bot by QuantNomad, or AlphaTrend by KivancOzbilgic. Use the original open-source TradingView scripts under their own license if exact replication is required.

## Safety
- Paper-only, read-only public candles.
- No exchange account APIs, keys, order endpoints, Telegram trade alerts, or live trade actions.
- Does not alter production BUY/SELL thresholds, SL/TP, position sizing, or existing signals.
- Uses next-candle open for entry and 12-hour forward close for exploratory direction scoring.
- Excludes fees, slippage, options IV, bid/ask spread, and expiry effects. Results are not option P&L and not a production accuracy estimate.

Run: `python scripts/community_indicator_paper_lab.py`

Reports: `reports/community-indicator-paper-latest.md` and JSON.
