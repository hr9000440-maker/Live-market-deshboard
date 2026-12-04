# Dashboard Auto-Repair: Free Mode

The dashboard keeps running its no-paid-API supervisor from GitHub Actions.

## Free checks that run automatically
- Every 15 minutes, the Safe Auto-Repair Supervisor checks whether the Render backend and GitHub Pages respond.
- It runs Python compilation, unit tests, and inline-JavaScript checks.
- It inspects recent GitHub Actions failures and retries only allowlisted transient failures, at most once per failed run.
- It writes reports/auto-repair-latest.md and attempts a Telegram report using existing repository Telegram secrets.
- It never places trades, changes orders, edits strategy/risk rules, or automatically changes application source code.

## AI repair and costs
- The AI repair workflow is manual-only; it will not repeatedly start an idle AI job.
- No OpenAI API key is needed for the free supervisor.
- AI repair requires a separately billed model API key if manually enabled. A ChatGPT subscription does not include API usage.
- Do not add a paid API key or enable paid AI mode unless the owner explicitly chooses to do so.

## Where to see the report
Open the repository Actions tab and select Safe Auto-Repair Supervisor. The latest report is also committed at reports/auto-repair-latest.md.

## Safety limits
- Automatic actions are limited to diagnostics and one-time retries of allowlisted transient workflow failures.
- Persistent failures are reported for review; they are not blindly patched.
- Any source-code repair must be proposed separately, pass checks, and be reviewed before merging.
