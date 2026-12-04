# AI Auto-Repair Agent

This repository includes a cautious AI repair worker that runs from GitHub Actions.

## What it does
- Checks recent failed/timed-out GitHub Actions runs (last 6 hours).
- Retrieves their logs and the latest supervisor report.
- Asks an AI model to propose a narrowly scoped Python repair.
- Only permits replacements to existing Python files in a strict allowlist.
- Runs Python compilation, repository unit tests, and the inline-JavaScript check.
- Opens a **draft pull request** only when the patch passes all checks.

## What it never does
- Never merges a pull request or deploys a change.
- Never places, edits, or closes a trade/order.
- Never reads or sends repository secrets to the AI provider.
- Never changes workflows, dependencies, environment files, API credentials, or risk limits.
- Never applies a proposal when the model cannot identify a clear, evidence-backed fix.

## One-time setup
In GitHub, open Settings -> Secrets and variables -> Actions -> New repository secret:
- Name: OPENAI_API_KEY
- Value: an OpenAI API key created in the OpenAI API platform.

ChatGPT subscription and API billing are separate. Do not paste the key into a chat, commit it, or put it in a source file. GitHub Actions supplies GITHUB_TOKEN. In Settings -> Actions -> General, enable read/write workflow permissions and allow GitHub Actions to create pull requests. The workflow also reuses the repository's existing Telegram token aliases and TELEGRAM_CHAT_ID to notify when a tested draft PR is opened.

## Schedule and review
The worker checks every 30 minutes and can also be started from Actions -> AI Auto-Repair Agent -> Run workflow. If the API key is absent, it remains safely idle. Review every draft PR manually; merge only after confirming tests and signal/risk behavior.
