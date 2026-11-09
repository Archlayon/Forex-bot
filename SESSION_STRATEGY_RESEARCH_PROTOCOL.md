# Session Strategy Research Protocol

## Status

Research-only. This document does not authorize credentials, demo or live orders, configuration changes, or a merge. Existing release and demo-forward gates remain controlling.

## What is already implemented

`desk_strategy.py` currently evaluates five generic, bar-based candidates: multi-timeframe SMA baseline, trend pullback recovery, trend range breakout, range RSI mean reversion, and a regime hybrid. None is a named session-specific XAUUSD/EURUSD sweep, London opening-range breakout, Gotobi, or news-retest implementation.

The current demo-forward evidence plan also requires a closed release gate, enforced governance, fail-closed safety drills, and five review-only sessions before any controlled demo auto-entry. Strategy research must therefore stay offline and simulation-only.

## Research queue

| Priority | Candidate | Instrument | Why first | Objective minimum definition |
|---|---|---|---|---|
| 1 | Asian-range sweep plus market-structure confirmation | XAUUSD, EURUSD | One shared engine can serve both | Frozen Asian range, London window, strict sweep threshold, fixed swing/MSS rule, entry/stop/exit rules |
| 2 | London opening-range breakout | XAUUSD, GBPUSD | Fully mechanical and easy to audit | Fixed 06:00-07:00 UTC range, first valid break only, ATR/spread filters, opposite-range stop |
| 3 | Higher-timeframe trend pullback | XAUUSD, EURUSD, USDJPY | Maps cleanly onto the existing trend-pullback candidate | H1/H4 trend rule, 20/50 EMA pullback rule, ATR stop and time exit |
| 4 | Tokyo range to London breakout | USDJPY | Session-defined and mechanically testable | Frozen Tokyo range, one London breakout rule, fixed cutoff and cost model |

Do not implement Gotobi, Judas swing, discretionary market-structure variants, yield alignment, or post-news retests in the first pass. Each needs external calendar/yield data or much more subjective definitions, which would make a first comparison fragile.

## Non-negotiable data contract

1. Use tick or at least bid/ask data for entry/exit simulation; do not score from mid prices alone.
2. Preserve UTC timestamps and record the broker-server offset and DST treatment for every data set.
3. Apply historical spread, slippage and commission assumptions before ranking a candidate.
4. Exclude or separately label high-impact-news windows; never quietly substitute missing calendar data.
5. Generate one immutable per-trade record: input data version, candidate/version, session boundary, signal time, entry/exit, costs, and rejection reason.

## Validation sequence

1. **Specification lock**: write the rule in parameters, not prose; no parameter changes after seeing out-of-sample results.
2. **Walk-forward**: roll train/test windows chronologically and report every test window, not just the aggregate.
3. **Robustness**: rerun with worse spreads/slippage, shifted session boundaries, and neighbouring parameters.
4. **Acceptance review**: require profitability after costs, bounded drawdown, adequate trade count, and no single period or instrument carrying the result.
5. **Read-only forward observation**: only candidates that pass offline testing may enter the existing five-session zero-order review gate.

## Comparison report required for every candidate

- Dataset source, coverage, UTC/server-time mapping, and missing-data treatment
- Frozen rule and parameter grid
- Trade count, net return after costs, profit factor, maximum drawdown, and per-period results
- Walk-forward results by window and by instrument
- Sensitivity to costs, time-boundary shifts, and parameter neighbours
- Clear verdict: reject, retain for research, or eligible for review-only observation

## First implementation ticket

Build a **session-range research harness**, not an execution strategy:

- accepts a named range, trade window, and a deterministic breakout/sweep predicate;
- emits auditable signal and rejection records only;
- supports XAUUSD and EURUSD with explicit UTC and broker-server offsets;
- plugs into the existing read-only backtest path;
- has tests for session boundaries, DST/offset conversion, cost application, and one-signal-per-session behaviour.

No order-routing or demo credentials belong in this ticket.
