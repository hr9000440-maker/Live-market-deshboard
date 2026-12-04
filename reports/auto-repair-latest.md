# Dashboard Auto-Repair Report

- Checked (UTC): 2026-12-04T10:58:58.444153+00:00
- Mode: safe diagnostics + one-time retry of allowlisted failed workflows
- Application source changes: NOT performed automatically
- Real orders/trades: NEVER

## Result
- PASS: 3 | WARN: 0 | INFO: 0

- [PASS] Render backend reachable (HTTP 200)
- [PASS] GitHub Pages reachable (HTTP 200)
- [PASS] Local regression checks: success

## Repair policy
- Transient failures in the option, futures, premium-watch, and health pipelines may be retried once.
- Successful scans with zero valid signals are diagnosed as market/filter outcomes, not blindly rerun as trades.
- Repeated code/configuration failures are reported, not patched blindly.
- A code repair must be proposed on a separate branch, pass tests, and be reviewed before merge.
- Telegram delivery status is recorded separately; SENT means Telegram API accepted the message.

- Telegram delivery: SENT: Telegram accepted report (message_id=2455)
