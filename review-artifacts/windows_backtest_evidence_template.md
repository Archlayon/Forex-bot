# Windows Read-Only Backtest Evidence — PR #22

**PR:** #22 — Draft: correct zero-trade diagnostic attribution  
**Commit tested:** `12392c8b362f0beab3675364a9c4b99d20b77be4`  
**Run date/time (local):** _TBD_  
**Operator:** _TBD_  

## Safety attestation

- [ ] I used an isolated Windows/MT5 profile.
- [ ] No live trading account was logged in.
- [ ] No EA, dashboard, native desk, or order-placement workflow was running.
- [ ] The run used historical market data only.

If any box cannot be checked, **stop and do not treat this as backtest evidence**.

## Environment

| Item | Recorded value |
|---|---|
| Windows edition/build | _TBD_ |
| Python version | _TBD_ |
| MetaTrader 5 terminal build | _TBD_ |
| MT5 data source / profile identifier | _TBD_ |
| Repository remote | `Archlayon/Forex-bot` |
| Branch | `review/zero-trade-diagnostics-attribution` |
| Commit | `12392c8b362f0beab3675364a9c4b99d20b77be4` |

## Commands and results

```text
python -m ruff check .
# Result: TBD

python -m unittest discover -s tests -v
# Result: TBD
# Expected: Windows-only tests may be skipped where documented.

python run_strategy_backtest.py > windows_backtest_PR22.txt 2>&1
# Result: TBD
```

Attach the untouched `windows_backtest_PR22.txt` transcript with this completed template. Do not paste credentials, account numbers, tokens, or personal data.

## Historical-run outcome

| Check | Result | Evidence / notes |
|---|---|---|
| Historical data read succeeded | _TBD_ | _TBD_ |
| Symbol and timeframe(s) recorded | _TBD_ | _TBD_ |
| Lint passed | _TBD_ | _TBD_ |
| Unit suite passed | _TBD_ | _TBD_ |
| Expected skips recorded | _TBD_ | _TBD_ |
| Backtest completed without order placement | _TBD_ | _TBD_ |

## Diagnostic reconciliation

Record the raw totals reported by the runner and verify each identity. Leave a field blank rather than estimating.

| Accounting group | Components / total | Reconciles? |
|---|---|---|
| Evaluated bars | `missing history + open position + exits + no signal = total evaluated` | _TBD_ |
| Usable signals | `bad ATR + spread rejected + entries = total usable signals` | _TBD_ |
| Entries | `attempted / accepted / rejected` | _TBD_ |

**Raw totals and explanation of any mismatch:**

```text
TBD
```

## Result and gate decision

- [ ] Evidence is reproducible from the stated commit.
- [ ] Historical read-only run passed the acceptance checks above.
- [ ] No trading or runtime activation occurred.
- [ ] Transcript and this completed template are attached to PR #22.

**Decision:** _TBD — evidence only; not approval to merge or demo-forward test._

## Remaining gates

This evidence does **not** authorize a merge or demo-forward testing. PR #22 remains draft until:

1. an eligible independent reviewer approves;
2. `main` has enforceable required CI and independent-review protection; and
3. the project’s separate demo-forward criteria are satisfied.
