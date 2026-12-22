# Offline FX research controller

This repository contains a deterministic, offline backtester and bounded research controller. It has no broker, order-execution, or network integration. Nothing here establishes live-trading readiness or profitability.

## Development, warmup, and holdout protocol

- Training and validation are split chronologically; each development window is scored independently.
- `research_engine.run_backtest(..., prior_bars=...)` receives only bars strictly earlier than that window. `prior_bars` warm indicators only: they do not produce trades or equity points. The first training window is deliberately cold; later training windows warm from earlier training bars, validation windows warm from training and earlier validation bars, and no holdout bar is used by search or development cost stresses.
- The final holdout is warmed only from the preceding training and validation data. Its own bars are scored only after the candidate is frozen and `evaluate_final_holdout()` is explicitly called.
- Every scored segment starts with a flat position and fresh account equity. Indicator warmup is not account/position continuity; the preceding segment's position is never carried across a boundary. A signal from the last warmup bar may affect entry at the first scored bar's open.
- Validation is **selection data**, because candidate ranking and feasibility inspect it. It is not an untouched confirmation set. The report labels validation windows `selection_data` and states this in provenance; the final holdout is excluded from development ranking and stresses.
- The ledger durably marks the holdout attempt before evaluation. At most one attempt is allowed per intact ledger file, including after restart or evaluator failure. This is not a cross-copy, cryptographic, or tamper-resistance guarantee. Keep the ledger intact if relying on the one-attempt control.
- This warmup protocol changes research semantics and the ledger version was incremented; older ledgers are refused rather than silently resumed under the new protocol.

## Running

Run the standard-library test suite from this directory:

```sh
python -m unittest -v
```

The controller CLI reads a JSON array of bars from standard input and can consume the holdout only when explicitly requested with `--evaluate-holdout`. See `research_controller.py` for the bounded CLI and input schema.

## Proposal workflow and safety limits

`proposal_workflow.run_proposal_workflow` performs a bounded baseline search, gives a proposal provider an aggregate of **training windows only**, validates parameter-only JSON, and runs the bounded development search. It never evaluates the final holdout. Its built-in deterministic fallback requires no model or network and is not AI. A real model needs a separately supplied trusted JSON CLI adapter and an explicit opt-in. The adapter has access to the operating-system user's files and network; empty environment and process cleanup do **not** constitute a sandbox or guarantee a spend limit. Do not pass credentials or holdout data. On Linux a malicious process can detach from a process group. Run untrusted adapters only inside appropriate OS-level isolation.

A proposal receipt beside the ledger records provider identity, budgets, summary and exact proposals, and is reused or fails closed on restart. The integrity checksum is not a signature. Keep receipt and ledger together; neither prevents copied-file holdout reuse or malicious tampering. Ledger changes invalidate older versions. Test and research artifacts are not execution approval.

## Risk and data caveats

Intrabar adverse-equity drawdown is a conservative OHLC-based estimate; OHLC cannot reveal the exact sequence of every intrabar event. This simulator omits margin, financing, liquidity, market impact, broker-specific pricing and session/DST effects. Each scoring segment starts flat. Spread, slippage and commission must be justified from the intended market and nonzero when evaluating deployability. Obtain properly sourced historical OHLC with known price side and timestamp/timezone semantics and document data quality and thresholds **before** evaluation. Validation is selection data. An untouched holdout is a one-shot check, not permission to trade; additional forward testing requires its own isolated environment and elapsed market time.

No model provider, qualified historical dataset, broker interface or real order pathway is bundled. Research outputs are evidence only, not a guarantee of profit or readiness.

## Local data checks

`data_qualification.py` checks explicitly declared midpoint CSV semantics, timezones, cadence, OHLC integrity and cost assumptions without running a strategy. See `DATA_QUALITY.md` for its input format and strict limits. Its integrity-qualified status does not verify the source or costs and is not evidence of trading readiness. HistData bid/ask ticks are not supported by this importer.
