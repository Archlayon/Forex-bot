# Native Forex Desk Setup

## First launch

1. Install Python 3.13 and the MetaTrader 5 desktop terminal.
2. Create and install the Windows environment:

   ```powershell
   py -3.13 -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   .\venv\Scripts\python.exe -m pip install -r requirements-windows.txt
   ```

3. Sign in to the MT5 **demo** account you intend to use and keep the terminal open.
4. Launch `Start_Native_Desk.vbs` or `Start_Native_Desk.bat`.
5. Let the initial read-only account, market, news, calendar, and journal refresh finish.
6. Confirm the account number and mode in **Account Info**, then review risk settings before starting automation.

The app and its local journal, risk state, logs, and demo-forward state are stored under `%LOCALAPPDATA%\ForexTradingDesk`. Do not delete this directory while the app is running.

## Starting and stopping

- **Refresh** reads the connected MT5 state; it does not place an order.
- **Start EA** requires a verified account and a separate confirmation. Keep `FOREX_ALLOW_LIVE=0` to block live orders.
- **Stop** halts new automated entries. Existing positions may still need management or manual attention if MT5 is disconnected.
- The desk manages positions carrying its own magic number only. It attaches broker-side stop-loss and take-profit levels on entry.
- The three-position limit, account checks, spread/news/calendar checks, risk limits, kill switch, and position-exit logic remain in effect.

The demo-forward gate is enabled by default. It records five review sessions, one per UTC day, for each MT5 login. With automation stopped and MT5 refreshed on the intended demo account, open **Settings** and choose **Record today's demo review**. It will not count a second session on the same UTC day. State is account-specific; an unreadable or unwritable gate state blocks new entries.

## Signals and WAIT reasons

The baseline strategy checks fully closed D1, H4, H1, M30, M15, and M5 candles. It can return **WAIT** if a timeframe is missing, if the higher-timeframe direction and lower-timeframe trigger do not align, or if a safety check blocks an entry. The app shows the timeframe states and saves the signal and block reasons in the journal. No random orders are generated to increase trade count.

Strategy Lab and historical validation are manual research tools. They use historical data and simplified execution assumptions; they cannot establish future profitability. Keep automation stopped while running a test that uses the shared MT5 terminal connection.

## Feeds and optional alerts

Finnhub headlines are optional in deterministic news mode; configure `FINNHUB_API_KEY` in the user environment or **Settings**. The FinanceCalendar event filter blocks entries if the required calendar data is unavailable or incomplete.

Telegram trade alerts are optional. Messages contain basic trade details; Telegram receives the bot token when alerts are sent. Store credentials outside the repository and revoke any exposed token.

## Troubleshooting and tests

- If account refresh fails, check that MT5 is open and logged in, then refresh again.
- If startup reports a risk-baseline/account mismatch, do not reset it unless the connected account is the intended one. For demo testing, switch MT5 to the intended demo login first.
- If the app says the demo-forward gate is blocked, read its displayed reason. Complete the required reviews or resolve the stated account/state issue; do not edit the gate JSON while the app is running.
- Test without connecting to a broker:

  ```powershell
  .\venv\Scripts\python.exe -m unittest discover -s tests -v
  .\venv\Scripts\python.exe -m ruff check .
  ```
