# Independent review material: zero-trade diagnostic attribution

## Scope

This review is limited to diagnostic attribution and reporting in `desk_backtest.py`, `run_strategy_backtest.py`, and `tests/test_desk_backtest_playback.py`.

The raw patch is `review-artifacts/zero_trade_diagnostics_corrections.patch`.
The complete verbose local test transcript is `review-artifacts/full_test_output_with_skips.txt`.

Base CI (current `main`, commit `631b552`):
https://github.com/Archlayon/Forex-bot/actions/runs/42073505059

That run succeeded for Gitleaks and the six test jobs: Ubuntu and Windows on Python 3.11, 3.12, and 3.13. It is evidence for the base commit only, not this proposed change.

## Run from a clean checkout

```text
git clone https://github.com/Archlayon/Forex-bot.git
cd Forex-bot
git checkout review/zero-trade-diagnostics-attribution
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
python -m ruff check .
python -m unittest discover -s tests -v
```

On Windows, also install the declared Windows-only dependency before running the suite:

```text
python -m pip install -r requirements-windows.txt
```

To inspect skips exactly:

```text
python -m unittest discover -s tests -v 2>&1 | grep -i skipped | sort | uniq -c
```

## Local transcript details

The full verbose run completed with:

```text
Ran 253 tests in 1.868s
OK (skipped=47)
```

The 47 skips are platform-specific only:

```text
46  GUI tests require Windows
 1  launcher flags are Windows-only
```

No test was skipped for an unavailable dependency. `streamlit==1.66.1` is already declared in `requirements.txt`; the earlier local import failure happened because that sandbox had not installed the project requirements.

## Known limitations

- The deterministic diagnostics tests patch `strategy_signal`, `_atr`, and `SLOW_PERIOD`. They test attribution and aggregation, not strategy quality, profitability, or live/demo execution.
- An alignment/lookahead regression exists for `_simulate_window_trades`: appending future M5 bars must not change results for the original M5 prefix. It does not independently truncate future higher-timeframe series.
- No real-history output from `run_strategy_backtest.py` is included. An attempted local run stopped before history access because the `MetaTrader5` Python package/terminal is unavailable in this non-Windows environment.
- The patch makes no change to the demo-forward criteria, account/login allowlist, tag, strategy predicates, risk controls, execution, or runtime behavior.

## Review request

Please inspect and run the raw patch and commands above on a clean checkout. In particular, verify the stage-accounting identities, train/holdout separation, formatter output, and the M5 truncation-invariance test. Do not rely on this document as a conclusion.
