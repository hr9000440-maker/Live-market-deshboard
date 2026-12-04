# Crypto 1H Signal Success / Failure Review

Generated UTC: 2026-12-04T18:58:43.955110+00:00

## मुख्य परिणाम
- कुल सिग्नल: **72**
- निर्णायक परिणाम (TP2 या SL): **51**
- TP2 सफल: **18**
- SL असफल: **33**
- TP2 दर (केवल निर्णायक परिणाम): **35.3%**
- अभी खुले: **3**
- Mixed / ambiguous / unresolved: **18**

## Missed market movement audit
- Detected large completed 15m moves: **596**
- No matching same-direction signal: **561**
- Detection threshold: 15m body move ≥0.75% or high-low range ≥1.20%.
- These are missed-movement review flags, not proof that every move was safely tradable.

## Coin के अनुसार परिणाम

| Coin | TP2 | SL | Mixed/Unresolved | Open |
|---|---:|---:|---:|---:|
| BNB | 2 | 4 | 1 | 1 |
| BTC | 2 | 5 | 5 | 1 |
| DOGE | 2 | 3 | 2 | 0 |
| ETH | 2 | 2 | 4 | 1 |
| SOL | 1 | 4 | 2 | 0 |
| XRP | 4 | 9 | 3 | 0 |
| ZEC | 5 | 6 | 1 | 0 |

## BUY / SELL परिणाम

| Side | TP2 | SL | Mixed/Unresolved | Open |
|---|---:|---:|---:|---:|
| BUY / LONG | 9 | 19 | 7 | 0 |
| SELL / SHORT | 9 | 14 | 11 | 3 |

## संभावित सुधार सुझाव

- समग्र TP2 बनाम SL सफलता दर 40% से कम है। नए फ़िल्टर लागू न करें; पहले 1H trend, candle confirmation और live-entry slippage की अलग-अलग Paper Testing करें।
- BNB (coin) समूह में 6 निर्णायक परिणामों पर TP2 दर 33.3% है; इस समूह को अलग Paper Test/फिल्टर समीक्षा में रखें, लाइव नियम अभी न बदलें।
- BTC (coin) समूह में 7 निर्णायक परिणामों पर TP2 दर 28.6% है; इस समूह को अलग Paper Test/फिल्टर समीक्षा में रखें, लाइव नियम अभी न बदलें।
- SOL (coin) समूह में 5 निर्णायक परिणामों पर TP2 दर 20.0% है; इस समूह को अलग Paper Test/फिल्टर समीक्षा में रखें, लाइव नियम अभी न बदलें।
- XRP (coin) समूह में 13 निर्णायक परिणामों पर TP2 दर 30.8% है; इस समूह को अलग Paper Test/फिल्टर समीक्षा में रखें, लाइव नियम अभी न बदलें।
- BUY / LONG (side) समूह में 28 निर्णायक परिणामों पर TP2 दर 32.1% है; इस समूह को अलग Paper Test/फिल्टर समीक्षा में रखें, लाइव नियम अभी न बदलें।
- SELL / SHORT (side) समूह में 23 निर्णायक परिणामों पर TP2 दर 39.1% है; इस समूह को अलग Paper Test/फिल्टर समीक्षा में रखें, लाइव नियम अभी न बदलें।

## Indicator तुलना (कम-से-कम 5 निर्णायक परिणाम वाले समूह)

| Indicator | Group | Sample | TP2 | SL | TP2 rate |
|---|---|---:|---:|---:|---:|
| अभी पर्याप्त metric records नहीं | — | 0 | 0 | 0 | — |

## सावधानियाँ

- TP2 vs SL दर केवल निर्णायक TP2 HIT और SL HIT रिकॉर्ड पर आधारित है; mixed/ambiguous/open परिणाम अलग रखे गए हैं।
- यह paper tracker का underlying spot outcome है, CoinSwitch option premium का वास्तविक P&L नहीं।
- Fees, spread, slippage और partial exits शामिल नहीं हैं; TP1 के बाद break-even रिकॉर्ड को जीत नहीं गिना गया।
- Indicator cohort में केवल नए signals शामिल होंगे जिनमें signalMetrics रिकॉर्ड है; पुराने records में यह डेटा नहीं है।
- कम-से-कम 5 परिणाम वाले समूह भी केवल समीक्षा संकेत हैं, प्रमाणित trading edge नहीं।
- Missed-move audit uses large completed 15m underlying candles and matching recorded paper signals; it may flag moves that were not realistically tradable after spread/slippage.
- The independent PRO diagnostic reports EMA/RSI/MACD blockers only; ADX and Supertrend remain unverified there and are never guessed.

**सुरक्षा नियम:** यह रिपोर्ट केवल विश्लेषण करती है। यह BUY/SELL thresholds, SL/TP, timeframe, expiry या exchange source अपने आप नहीं बदलती और कोई order नहीं लगाती।
