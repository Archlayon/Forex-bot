# Windows Read-Only Backtest Operator Checklist — PR #22

**Scope:** historical-data evidence for PR #22 only. This is not a runtime, EA, dashboard, demo-forward, or trading procedure.

## Before opening the repository

- [ ] Use a separate Windows user profile or isolated MT5 portable/profile directory.
- [ ] Confirm the terminal is not logged into any live account. If an account is required just to obtain historical data, use a dedicated non-trading profile and do not enable trading.
- [ ] Confirm AutoTrading is disabled and no EA is attached to any chart.
- [ ] Close the project dashboard, native desk, `Start_Trading_Desk.bat`, and any order-placement tools.
- [ ] Do not enter, copy, or save credentials in the repository, transcript, or PR.

**Stop immediately** if any order, trade ticket, login prompt for a live account, or execution-capable runtime appears.

## Clean validation setup

1. Check out `review/zero-trade-diagnostics-attribution` at commit `12392c8b362f0beab3675364a9c4b99d20b77be4`.
2. Create a fresh Python virtual environment and install the repository's documented Windows/development requirements.
3. Record the Windows build, Python version, MT5 terminal build, branch and commit in `windows_backtest_evidence_template.md`.
4. Start MT5 only long enough to make the required historical data locally available, then leave AutoTrading disabled.

## Evidence commands

Run these from the clean checkout and retain the raw output:

```text
python -m ruff check .
python -m unittest discover -s tests -v
python run_strategy_backtest.py > windows_backtest_PR22.txt 2>&1
```

Expected note: some Windows-specific tests may be documented as skipped. Record them exactly; do not convert skips into guesses.

## Acceptance checks

- [ ] Lint succeeds.
- [ ] Unit tests succeed, with only expected skips.
- [ ] The runner reads historical data and terminates without an order-placement attempt.
- [ ] The transcript identifies the tested symbol and timeframe(s).
- [ ] Diagnostic accounting reconciles:
  - evaluated bars = missing history + open position + exits + no signal
  - usable signals = bad ATR + spread rejected + entries
- [ ] Any non-zero mismatch has its exact raw totals copied into the evidence template, with no interpretation invented.

## Package the result

1. Complete `review-artifacts/windows_backtest_evidence_template.md`.
2. Keep `windows_backtest_PR22.txt` untouched.
3. Attach both to PR #22 or link their immutable review location.
4. State the outcome as **evidence collected**, never as permission to merge or demo-forward test.

## Gates that remain after a successful run

- Eligible independent review.
- Enforceable protection on `main` requiring CI and independent review.
- Separate demo-forward criteria and evidence.

Until all three are satisfied, keep the project in simulation-only mode.
