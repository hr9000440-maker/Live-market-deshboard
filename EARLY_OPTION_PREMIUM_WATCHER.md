# Early Option Premium Move Watcher

This adds an independent alert-only watcher for BTC, ETH, BNB and ZEC options.

- Tracks every contract with valid bid/ask quotes across the returned expiry set; it does not select only one near-ATM/OTM contract.
- Stores per-contract premium snapshots and compares the same contract on later runs.
- Sends a Telegram WATCH alert after premium rises at least 15%, with escalation levels at 35%, 75%, 150% and 300%.
- Allows spreads up to 15% for early observation, but always displays the spread. Wide-spread alerts are not trade entries.
- Runs every five minutes through GitHub Actions; this schedule is not a guaranteed exact five-minute real-time feed.
- First run seeds baselines and cannot calculate a change until the next run.
- No exchange order endpoints are used. It does not place trades or alter production BUY/SELL, SL/TP, or position sizing.

Limitations: a short-lived spike can occur between scans; missing/stale exchange quotes, API coverage, and workflow delays can still cause missed moves. Premium units are shown exactly as supplied by the configured options gateway; no INR/USD conversion is assumed. The reported premium change is a quote-to-quote movement, not proof of executable fill price.
