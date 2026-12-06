# CoinSwitch DMA / HFT Options API Reference

This file records the DMA API routes and the read-only integration state used by Live Market Dashboard. It contains no API keys, secrets, signatures, account identifiers, or personal data.

## Relevant DMA / HFT routes

| Purpose | CoinSwitch route | Method / safety |
|---|---|---|
| Options instrument metadata | `/v5/market/instruments-info?category=option&limit=1000` | GET, read-only |
| Options market tickers | `/v5/market/tickers?category=option` | GET, read-only |
| Add or reduce position margin | `/v5/position/add-margin` | POST, account-changing |
| Closed PnL | `/v5/position/closed-pnl` | GET, read-only |
| HFT funds transfer | `/dma/api/v1/funds/transfer` | POST, moves funds; never run as a diagnostic |

The DMA mapping supplied for Add/Reduce Margin and Closed PnL references the equivalent Bybit V5 endpoints:
- Add/Reduce Margin: `https://dma.coinswitch.co/v5/position/add-margin`
- Closed PnL: `https://dma.coinswitch.co/v5/position/closed-pnl`

## Authentication used by the server

The server signs HFT requests using Ed25519. The signed message is:

`METHOD + path_with_query + epoch_milliseconds`

Headers:
- `X-AUTH-APIKEY`
- `X-AUTH-SIGNATURE`
- `X-AUTH-EPOCH`

Credentials are read only from Render environment variables. Never put credentials in this document, source files, logs, or Telegram messages.

## Access requirements are separate

1. HFT account provisioning/funding must be verified by CoinSwitch for the API key.
2. Options API access/allowlisting is a separate provider-side requirement for that same API key.
3. A visible Options wallet balance is not, by itself, proof that the HFT API account is provisioned or that the API key is allowlisted.
4. CoinSwitch support previously stated that invoking the HFT Balance Transfer API for Options would automatically whitelist Options. This is a conditional instruction, not proof that the API has already completed successfully.

## Current read-only diagnostic state (6 Dec 2026)

- The deployed dashboard uses signed GET requests to the two market endpoints above.
- The dedicated `/api/algo/coinswitch-options-live` diagnostic checks CoinSwitch only; it does not use alternate-exchange fallback data.
- Latest supplied diagnostic: all 8 checked underlyings had zero contracts and zero two-sided quotes. BTC reported an HFT account provisioning/funding requirement; the other underlyings were blocked by the shared HFT account requirement.
- The scheduled Zero Hero workflow did run successfully, but logged that BTC, ETH, BNB, and ZEC CoinSwitch quotes were not verified, so it correctly sent zero alerts. MNT returned HTTP 502.
- The dashboard's ordinary `/api/options/<coin>` route may return alternate-exchange fallback data. HTTP 200 on that route does not prove CoinSwitch connectivity.

## Safety

- Diagnostics must remain read-only.
- Do not call `POST /dma/api/v1/funds/transfer` automatically or repeat a transfer blindly.
- Do not submit orders or change positions.
- Resume CoinSwitch-only alerts only after live contracts and valid two-sided bid/ask quotes are verified from CoinSwitch.
- Futures/Crypto workflows and Options workflows must remain independently scheduled; do not create duplicate schedules when an Options workflow already exists.
