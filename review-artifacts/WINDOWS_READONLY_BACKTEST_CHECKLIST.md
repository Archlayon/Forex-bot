# Windows read-only backtest checklist

Purpose: produce reproducible historical backtest evidence for the draft diagnostic PR. This checklist does **not** authorize demo or live orders.

## 1. Clean checkout
- [ ] Use a Windows PC or VM you control.
- [ ] Clone the private repository and check out `review/zero-trade-diagnostics-attribution`.
- [ ] Confirm the intended commit SHA in `git log -1 --oneline`.
- [ ] Create and activate a fresh virtual environment.

```powershell
git clone https://github.com/Archlayon/Forex-bot.git
cd Forex-bot
git checkout review/zero-trade-diagnostics-attribution
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install --upgrade pip
py -m pip install -r requirements-dev.txt
py -m pip install -r requirements-windows.txt
```

## 2. Read-only MT5 setup
- [ ] Install the desktop MetaTrader 5 terminal for the approved broker.
- [ ] Sign in only to the approved **demo** account. Do not add live-account credentials.
- [ ] Open `GBPUSD` and confirm sufficient historical M5/M15/H1 data is available for the configured 50,000-bar request.
- [ ] In MT5, disable one-click trading and automated trading for this run.
- [ ] Do not attach any EA, script, or signal copier.
- [ ] Keep the terminal open while the script reads history.

## 3. Confirm the run is non-trading
- [ ] Inspect `run_strategy_backtest.py`: it reads history through `MT5DemoGateway.read_backtest_pair`; it must not call any order-placement method.
- [ ] Start with no open positions and no pending orders in the demo account.
- [ ] Keep the Trade and History tabs visible during and after the run.

## 4. Verify the draft before data collection
- [ ] Run `py -m ruff check .`.
- [ ] Run `py -m unittest discover -s tests -v`.
- [ ] Record the exact pass/fail/skip summary. Windows-only skips require a written reason.
- [ ] Read `review-artifacts/diagnostic_review_brief.md` and inspect `zero_trade_diagnostics_corrections.patch`.

## 5. Run the historical backtest
- [ ] Capture the Git commit SHA, MT5 terminal version, Python version, and local timestamp.
- [ ] Run `py run_strategy_backtest.py | Tee-Object -FilePath backtest_output.txt`.
- [ ] Do not alter source constants, price history, or output after the run.
- [ ] Confirm the output shows separate train and holdout diagnostics.
- [ ] Confirm no terminal position or order changed.

## 6. Evidence to attach to PR #22
- [ ] `backtest_output.txt` with command, timestamp, commit SHA, and exit code.
- [ ] Ruff and unit-test output, including every skip reason.
- [ ] Screenshot or export showing no demo orders/positions before and after the run, with account numbers redacted.
- [ ] A concise note of available history range and symbol.
- [ ] Reviewer conclusion on: diagnostic attribution, train/holdout separation, and M5 truncation invariance.

## Stop conditions
Stop immediately and do not collect or publish a result if any condition occurs:
- MT5 asks to trade, enables an EA, or opens/changes an order.
- A non-demo or unknown account is selected.
- The branch/commit does not match the draft PR.
- Ruff or tests fail, or skips are unexplained.
- Historical data is incomplete, mismatched, or the script errors.

## Merge gates
This checklist does not satisfy merge approval. Before merge, require independent review, PR CI passing, and enforceable main-branch protection.
