# Demo-forward criteria (tag: demo-forward-v2)

Run window: <start date> to <end date>
Account: demo login <login>

Frozen: entry rules, stop multiplier (1.0), risk percent, thresholds, news-gate mode.
Any change to these starts a new sample.

Mode: review-only for 5 sessions, then auto-entries on demo at 0.25% fixed small risk.

Pass (all required):
- at least 30 closed trades on this account
- max drawdown no worse than 10% of starting demo equity
- zero orders sent that a gate should have blocked
- zero unexplained blocks (every block has a logged reason code)
- zero kill-switch trips outside the planned drill

Stop immediately if:
- any account or login mismatch, or any order on an unexpected account
- the journal sync fails and entries are not blocked
- the bot trades while the news or calendar gate is unavailable

Review: daily at 09:00 UTC; weekly counts of WAIT and blocked reasons.
Limits: 30 trades only shows the machinery works. It does not prove an edge,
and demo fills hide slippage and spread widening. No live trading from this result.
