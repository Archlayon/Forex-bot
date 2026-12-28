# Forex Trading Desk

A Windows desktop app for monitoring an MT5 account, reviewing multi-timeframe signals, testing strategies on historical data, and managing trades you explicitly authorize.

> **Trading risk:** This software can place and manage orders. Trading can lose money; risk controls cannot prevent losses from gaps, slippage, delays, or broker errors. Use a demo account first. Historical results do not prove future profitability.

## Install

1. Install Python 3.13 and the MetaTrader 5 desktop terminal.
2. Open this folder in PowerShell and run:

   ```powershell
   py -3.13 -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   .\venv\Scripts\python.exe -m pip install -r requirements-windows.txt
   ```

3. Sign in to a MetaTrader 5 **demo** account and leave the terminal open.
4. Start `Start_Native_Desk.vbs` (quiet) or `Start_Native_Desk.bat` (shows startup messages).
5. Refresh the account, check the account number and risk limits, then start the EA only when ready.

See [NATIVE_DESK_SETUP.md](./NATIVE_DESK_SETUP.md) for operating details.

## What the app does

- Uses the fixed multi-timeframe strategy on closed D1, H4, H1, M30, M15, and M5 candles.
- Shows the signal, the timeframe-by-timeframe reason, and any challenge or risk blocks.
- Provides historical validation and a Strategy Lab; those results are diagnostics, not a promise of profit.
- Keeps the local journal, account checks, risk limits, broker-side stops, kill switch, and position exits.
- Does not use a local language model or automatically change its live strategy.

**WAIT is a valid result.** It means the required timeframes did not align or a safety check blocked an entry. The reason is shown in the Simulation and EA Manager pages and saved in the journal. The bot must not place random trades just to appear active.

## Demo-only by default

The app starts with live authorization off. `FOREX_ALLOW_LIVE=0` blocks live orders even if someone changes the UI checkbox. Keep it at `0` while testing.

The demo-forward gate is on by default. It requires five review sessions, each recorded on a separate UTC day for the verified demo account, before allowing automated demo entries. To record a session, stop automation, refresh MT5 on the intended demo account, then use **Settings → Record today's demo review**. The gate also enforces its trade and drawdown limits; a state-write or account-verification failure blocks new entries.

The **Test demo order** button is separate from strategy trading. It can submit one confirmed order on a verified demo account and attempts to close it immediately. It does not prove that the strategy is profitable.

## Configuration and development

Copy `.env.example` to `.env`. Keep `.env` private and untracked. The main options are news mode, exit management, demo-forward enforcement, optional risk filters, and `FOREX_ALLOW_LIVE`.

Protective strategy controls are `FOREX_EDGE_DECAY`, `FOREX_EDGE_DECAY_MODE`, `FOREX_REGIME_STRATEGY`, `FOREX_SESSION_GATE`, and `FOREX_SHARED_FILTERS`. They can block new entries; they do not increase trade frequency or change the core strategy.

Run tests and lint:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
.\venv\Scripts\python.exe -m ruff check .
```

The native desktop package can be built with `requirements-build.txt` and `InstitutionalQuantDesk.spec`.

Optional Telegram alerts send a short trade notification to Telegram. Never paste bot tokens into chat or commit them.
