# Demo-forward criteria (tag: demo-forward-v2)

Run window: 2026-11-09 to 2026-11-23
Account: demo login REPLACE_WITH_YOUR_REAL_LOGIN  # set your real demo login before starting; the account-mismatch stop rule depends on this being correct

Frozen: entry rules, stop multiplier (1.0), risk percent (0.25%), thresholds, news-gate mode.
Any change to these starts a new sample.

Mode: review-only for 5 sessions, then auto-entries on demo at 0.25% fixed risk.

Pass (all required):
- at least 30 closed trades on this account
- max drawdown no worse than 3% of starting demo equity (measured on the equity curve including open positions)
- zero orders sent that a gate should have blocked
- zero unexplained blocks (every block has a logged reason code)
- zero kill-switch trips outside the planned drill

Stop immediately if:
- any account or login mismatch, or any order on an unexpected account
- the journal sync fails and entries are not blocked
- the bot trades while the news or calendar gate is unavailable

Review: daily at 09:00 UTC; weekly counts of WAIT and blocked reasons.
Trade-count rule: if fewer than 30 trades by 2026-11-23, extend the window — do not lower the count.
Run-window rule: if merges slip past 2026-11-09, correct the start date before starting — this sheet is frozen after merge.
Limits: 30 trades only shows the machinery works. It does not prove an edge,
and demo fills hide slippage and spread widening. No live trading from this result.
