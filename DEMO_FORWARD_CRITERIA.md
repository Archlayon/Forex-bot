# Demo-forward criteria (tag: `demo-forward-v2`)

## Scope and non-negotiable boundary

This is a **demo-only** forward test. It authorizes neither live trading nor live credentials. No credential, login, account number, server name, token, or password belongs in this repository. Runtime configuration must use the approved secret store and must be redacted in logs.

**Run window:** 2026-11-09 to 2026-11-23. If release gates complete later than 2026-11-09, set a new start date before starting; do not silently backdate the sample.

## Preconditions: all must be true before the first session

- A fresh CI run on the exact release commit passes all six Ubuntu/Windows and Python 3.11–3.13 lanes, plus Gitleaks.
- The protected `main` branch requires pull requests and the CI checks above.
- The configured account is confirmed to be a demo account using an out-of-repository allowlist. Any account or login mismatch fails closed: no order may be sent.
- Live-trading execution remains disabled and has no usable credentials.
- The journal, kill switch, order gate, news/calendar gate, and account-mismatch block each have a documented dry-run or test result.
- An operator can stop the process and verify that no new order is placed after the stop.

## Frozen configuration

Freeze entry rules, stop multiplier (**1.0**), risk per trade (**0.25%**), thresholds, and news-gate mode for the whole sample. Any change starts a new sample with a new criteria record.

## Operating mode

1. **Review-only:** first 5 trading sessions. Produce signals and journal decisions, but place no orders.
2. **Demo auto-entry:** only after the review period is signed off against the preconditions above. Use the frozen 0.25% risk limit and the demo account only.
3. **Trade cap:** stop new entries after 30 closed trades. Thirty trades checks the machinery, not profitability; it does not establish an edge and demo fills do not model live slippage or spread widening.

## Pass criteria: all required

- 30 closed trades on the approved demo account.
- Maximum drawdown no worse than **3%** of starting demo equity, measured on the equity curve including open positions.
- Zero orders sent when a gate should have blocked them.
- Zero unexplained blocks: each block has a durable, searchable reason code.
- Zero kill-switch trips outside the planned drill.

## Stop immediately and investigate

- Any account or login mismatch, or an order on an unexpected account.
- Journal synchronisation fails while entries remain possible.
- News or calendar gate is unavailable while the bot can trade.
- Any missing or corrupt risk-state/journal data where the system does not fail closed.
- Any evidence of live execution, live credentials, or an unapproved configuration change.

## Review and release rule

Review daily at 09:00 UTC and weekly by reason code, including `WAIT` and blocked decisions. If fewer than 30 trades are closed by the end date, extend the demo window without lowering the trade count or changing the frozen configuration.

A completed demo sample does **not** approve live trading. Live trading requires a separate safety review and explicit approval after the P1 safeguards are implemented and verified.
