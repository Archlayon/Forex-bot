# Native Forex Agent Desk

## Start the app

1. Sign in to the MetaTrader 5 account you intend to monitor. The connected account type is shown in **Account Info**. Order authorization is session-only and requires a separate confirmation when automation starts.
2. Get a Finnhub token from [Finnhub](https://finnhub.io/register) for Forex headlines. Never send it in chat or commit it to the project. Enter it in **Settings**; it is saved in your Windows user environment, masked on screen, and can be tested for news access.
3. Double-click `Start_Native_Desk.vbs` to launch without a terminal window. Startup details are saved to `%LOCALAPPDATA%\ForexTradingDesk\logs\native_desk_launcher.log`; app output is saved to `%LOCALAPPDATA%\ForexTradingDesk\logs\native_desk.log`. For visible startup diagnostics, double-click `Start_Native_Desk.bat`; it does not require PowerShell and its console closes after a successful launch.
4. Close the app window or select **Minimize to tray** to keep it running in the Windows system tray. Use **Show Forex Trading Desk** to reopen it. **Exit app** stops automation and closes the desk.
5. Click **Refresh** to inspect MT5, news, calendar, and journal status. Use **EA Manager**, **Simulation**, **Trade Monitor**, **Account Info**, **Risk Manager**, and **Settings** to review details before starting the EA.
6. The dashboard shows account cards, a candle chart with a moving average, open positions, recent activity, and a seven-day journal performance curve. Positions are labeled **DESK** or **OTHER**; only **DESK** positions are managed by automation.

Risk state and the SQLite trade journal are stored in `%LOCALAPPDATA%\ForexTradingDesk\data`. On first launch, existing project-folder state and journal files are copied to that location and left in place as a backup. The native desk is the only supported order-capable application. `desktop_app.py`, `run_desk.py`, and `tray_desk.pyw` are compatibility launchers for it; the former standalone `live_trader.py` refuses to send orders. `Start_Trading_Desk.bat` remains a separate read-only Streamlit viewer and does not start MT5 trading.

Quotes and completed H4, H1, M30, M15, and M5 bars come from the connected MT5 terminal. Finnhub provides Forex headlines. The scheduled economic calendar comes from the keyless [FinanceCalendar API](https://www.financecalendar.com/api/); its documented free allowance is 2,000 requests per day per IP, which is ample for the app's one-hour calendar cache. Use **Test feeds** in Settings to test Finnhub news and FinanceCalendar independently.

## Development

Use Python 3.13 on Windows. Create the environment and install the pinned runtime dependencies:

```powershell
py -3.13 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

Run the offline test suite with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

To package the native desktop application, install the pinned runtime and build dependencies from `requirements-build.txt`, then run:

```powershell
.\venv\Scripts\pyinstaller.exe --clean --noconfirm InstitutionalQuantDesk.spec
```

## Agent workflow

- A separate pair research agent is assigned to each of EURUSD, GBPUSD, USDJPY, and XAUUSD.
- The entry strategy uses 10/30 SMAs on closed candles: H4 sets the broad regime, H1 establishes direction, M30 and M15 confirm the same direction, and a fresh M5 crossover triggers the entry. All four higher timeframes must agree; any conflict/flat bias or missing M5 trigger means WAIT.
- BUY and SELL entries are mirrored. Stops use H1 ATR; targets use the configured reward/risk ratio. An opposite aligned entry signal closes a position opened by this desk; it does not reverse into a new position during the same cycle.
- The desk allows at most three of its own open positions across all four symbols.
- Equity-based loss stops include floating trade P/L. The daily stop defaults to 5% of the day's starting equity and blocks new entries until the next UTC weekday trading day. The overall stop defaults to 10% of equity captured on the first automated run; it persists across restarts and blocks entries until you stop automation and use **Reset overall baseline**. Resetting records current account equity and requires you to deliberately start automation again.
- When a loss stop is hit, the desk closes its losing positions first, reads fresh account equity, and closes any remaining desk positions only if equity is still at or below a loss threshold. It never force-closes manual or other-system positions. If MT5 cannot confirm positions or a close fails, the app reports the failure and continues to block new entries.
- Loss limits are monitored on MT5 equity and trigger emergency close requests; they cannot guarantee a maximum realized loss because price gaps, execution delays, spread, or broker rejection can exceed the threshold.
- **Validate strategy on MT5 history** can test one symbol or the default **Portfolio (all 4)** scope. Portfolio mode loads each pair's own historical spread and broker tick specifications, aligns all four on their shared history window, and merges their fixed-rule trade paths chronologically. It compounds the configured risk percentage on then-current realized equity, enforces one position per symbol and the live three-position desk-wide cap, and blocks new simulated entries at the configured daily/overall equity stops. It reports trades skipped due to the portfolio cap/stops, return on starting equity, and realized-equity drawdown. Choose starting equity in account currency; the current risk and loss-stop settings are used. Training, holdout, and walk-forward windows each start from the same supplied equity and do not carry open positions across window boundaries.
- Portfolio validation is still an approximation, not an execution replay: each symbol's trade path is generated independently before portfolio slots are applied, so a skipped entry can affect later signals for that pair. Equity guards use closed-trade equity only; intratrade floating loss, forced liquidation, margin, and manual/external positions are not modeled. Historical news/calendar blocks, historical tick values, exact intrabar paths, broker execution rules, and triple-swap schedules are not reconstructed. Cost assumptions and the resulting out-of-sample results do not guarantee or predict future performance.
- The validator requires an available historical M5 spread and applies the live 15%-of-H1-ATR spread gate. It enters at the next M5 bar's open, applies the commission/slippage/swap assumptions entered in the dialog, and resolves a bar touching both stop and target as a stop. Gapped stops use the adverse M5 open. Its account-currency conversion uses current MT5 tick values; historical tick values, triple-swap schedules, and exact intrabar price paths are not reconstructed. Missing spreads, zero commission, or zero swaps are called out in the report.
- **Open trade journal** displays local SQLite records of pair decisions and deduplicated MT5 deal history for this desk's magic number. Deal history is reconciled over the most recent 30 days each refresh; the local journal persists longer. The journal stores signal/review/action context and MT5 deal components, not API keys.
- **Trade Learning** groups MT5 entry/exit deal components into completed positions by position ID, includes partial exits and trading costs, links captured entry rationale when the MT5 order ID matches, and summarizes winners, losers, net outcomes, and firm exit reasons. Older journal entries can be grouped, but their entry context may not be available. Learning is review-only: no strategy setting or live order behavior is changed automatically. Candidate changes require full chronological holdout/walk-forward validation and explicit approval.
- On refresh, the desk reviews up to three newly completed positions for tick-path evidence. It verifies the active MT5 account login, reads UTC tick history in bounded daily chunks, and caps each path at 250,000 ticks and 90 days. Complete paths show maximum favorable/adverse excursion (MFE/MAE), time to each extreme, actual net R when entry risk-sizing data was captured, and two explicitly hypothetical exits. A missing, truncated, or incomplete path is labeled partial/unavailable and is not used to estimate alternatives. Hypothetical exits are gross-R comparisons, not broker fills, and exclude costs and slippage. These reviews do not change live strategy rules.
- The FinanceCalendar event filter blocks a new entry for a high-impact event in a pair's currencies from 30 minutes before through 20 minutes after a timed event. Events with only a date and no reliable time block entries for that entire UTC date. An unavailable, stale, truncated, or incomplete calendar blocks new entries. FinanceCalendar states its source coverage varies and does not guarantee every event is present; verify critical releases with their linked official publishers. XAUUSD uses USD events.
- The news worker retrieves Forex headlines. The challenger blocks entries when fresh news or the calendar is unavailable, an applicable high-impact event is near, spreads are unusually wide, data is incomplete, or a recent currency-related macro/geopolitical headline needs review.
- Live signal agreement now requires the H4 regime, H1 direction, M30/M15 confirmations, and a matching M5 crossover. The chart selector and historical validator cover all five timeframes.
- The scenario worker is a separate, simplified H1 simulation. It can show relevant headlines as qualitative context; it cannot estimate how news will move a price.
- The **Simulation** tab presents each pair's current signal and rationale, timeframe checks, challenge blockers, indicative SL/TP levels, historical scenario results, matched headlines, relevant near-term high-impact events, and feed status. Its simple scenario statistics are context only; the fixed-rule validator is the tool that tests the full H4/H1/M30/M15/M5 strategy chronologically.
- Position volume is calculated from the connected account's equity, the selected risk percentage, MT5 tick values, broker lot steps, and the ATR-based stop. Current UTC session is displayed; session volatility affects the rolling ATR, without assuming that any session is profitable.
- All workers are transparent rule-based code, not generative AI models. A historical simulation is not a forecast or a promise of results.

## Safety behavior

- Automation and live authorization are off when the app opens. Starting automation requires a deliberate click and confirmation; live-account authorization additionally requires enabling the session-only setting and confirming the real-money warning.
- The connected account type is shown in **Account Info**. The app verifies account type and login before allowing orders; live orders and closes require explicit authorization, and every live order rechecks the account type and login immediately before submission.
- The app manages only positions carrying its own magic number. Broker-side stop-loss and take-profit are attached to each new entry.
- Missing Finnhub news credentials/data, an unavailable or incomplete FinanceCalendar feed, a near high-impact calendar event, missing quotes, fewer than 31 completed bars on any required timeframe, excessive spread, invalid risk sizing, and a reached daily loss limit prevent new entries. Errors are shown in the app.
- Defaults are 0.25% equity risk per trade, 2R target, 5% daily equity stop, and 10% persistent overall equity stop. Adjust them before starting automation; the daily and overall limits cannot be set above 5% and 10%, respectively. Risk limits and broker stops cannot guarantee a maximum realized loss.
