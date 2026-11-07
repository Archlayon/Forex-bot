# Windows demo-only read-only backtest

Use this only after the normal local test suite is clean. It collects historical candles from the already-open MetaTrader 5 terminal and writes a local JSON review artifact. It does not launch the desk, enable automation, submit orders, alter risk limits or manage positions.

## Preconditions

- Windows host with Python 3.13, MetaTrader 5 and the project requirements installed.
- MetaTrader 5 is already signed into the intended **demo** account.
- The account login is known locally. Do not paste it into chat, issues or artifacts.
- The desk is closed and no automation session is active.

## Run

From the project folder in PowerShell:

```powershell
python -m unittest discover -s tests -v
python run_readonly_windows_backtest.py --symbol GBPUSD --bars 50000 --expected-login YOUR_DEMO_LOGIN
```

The run refuses a different account or any non-demo trade mode before it requests history. It writes a timestamped file under `review-artifacts/windows-backtests/`.

## Evidence to retain

- Exact command output, with the login value redacted if it appears.
- The JSON artifact for each tested symbol and period.
- For every strategy: train, holdout and each walk-forward fold, including trades, net R, expectancy, profit factor, drawdown, unresolved positions and skipped entries.
- The report warning, cost assumptions and ranking reason.

## Review standard

This is evidence only, not clearance to change the strategy, enable automation or trade. A result with sparse trades, missing history, warnings, no eligible candidate or poor holdout performance remains a stop condition until independently reviewed.
