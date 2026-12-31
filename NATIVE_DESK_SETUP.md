# Native Forex Agent Desk

## Windows source checkout setup — not validated

This guide documents the intended source-checkout setup; the source package has **not been validated on Windows**. Do not treat these instructions or offline test results as Windows validation or demo-readiness. Use this checkout with an MT5 **demo account only**; do not enable live-order authorization.

The **Native Forex Trading Desk** is the order-capable desktop app. `Start_Trading_Desk.bat` opens a separate **read-only Streamlit dashboard** and does not start trading. Before any demo order or automation in the native app, verify in **Account Info** that the connected account type is demo and the login is the intended demo account. Stop if the type or login is wrong or unclear.

On Windows with Python 3.13, create the project environment and install both the base and Windows-specific dependencies (the latter supplies the pinned Windows-only MetaTrader5 package):

```powershell
py -3.13 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-windows.txt
```

All source checkouts and packaged instances under one Windows user profile share `%LOCALAPPDATA%\ForexTradingDesk` for app data and logs. There is no per-checkout runtime isolation: do not run multiple copies concurrently under the same profile as if they were separate test instances. For isolation, use a dedicated Windows user profile or disposable VM with its own demo MT5 setup and a clean source folder. Do not delete or rename existing app-data folders; existing state and logs may be valuable. A first launch can copy legacy project-folder state to the user profile and leaves the source files in place.

## Start the native app

1. Sign in to the intended MT5 **demo** account. Before any demo order or automation, verify in **Account Info** that the type is demo and the login is correct; stop if either is wrong or unclear. This setup is demo-only: do not enable live-order authorization.
2. Get a Finnhub token from [Finnhub](https://finnhub.io/register) for Forex headlines. Never send it in chat or commit it to the project. Enter it in **Settings**; it is saved in your Windows user environment, masked on screen, and can be tested for news access.
3. Double-click `Start_Native_Desk.vbs` to launch without a terminal window. Startup details are saved to `%LOCALAPPDATA%\ForexTradingDesk\logs\native_desk_launcher.log`; app output is saved to `%LOCALAPPDATA%\ForexTradingDesk\logs\native_desk.log`. For visible startup diagnostics, double-click `Start_Native_Desk.bat`; it does not require PowerShell and its console closes after a successful launch.
4. Close the app window or select **Minimize to tray** to keep it running in the Windows system tray. Use **Show Forex Trading Desk** to reopen it. **Exit app** stops automation and closes the desk.
5. Click **Refresh** to inspect MT5, news, calendar, and journal status. Use **EA Manager**, **Simulation**, **Strategy Lab**, **Market Data**, **Trade Monitor**, **Account Info**, **Risk Manager**, and **Settings** to review details before starting the EA.
6. The native desk's main view shows account cards, a candle chart with a moving average, open positions, recent activity, and a seven-day journal performance curve. Positions are labeled **DESK** or **OTHER**; only **DESK** positions are managed by automation.
7. Long pages such as **Settings** can be scrolled with the mouse wheel or a two-finger trackpad gesture over the page; use the vertical scrollbar if preferred.

Transient automated-cycle or worker-start failures are shown in the status bar and retried on the next scheduled poll after a fresh MT5 account and risk check. Daily candidate backtests are deferred until automation is stopped so they cannot occupy the refresh worker. Details are appended to `%LOCALAPPDATA%\ForexTradingDesk\logs\native_desk_runtime.log`. The desk intentionally stops automation if the verified MT5 account changes or live-order authorization is withdrawn; loss limits and other risk gates continue to block entries as designed. This retry behavior cannot keep Windows, MT5, or network services available if the machine sleeps or those services fail.

Risk state and the SQLite trade journal are stored in `%LOCALAPPDATA%\ForexTradingDesk\data`. On first launch, existing project-folder state and journal files are copied to that location and left in place as a backup. The native desk is the only supported order-capable application. `desktop_app.py`, `run_desk.py`, and `tray_desk.pyw` are compatibility launchers for it; the former standalone `live_trader.py` refuses to send orders. `Start_Trading_Desk.bat` remains a separate read-only Streamlit viewer and does not start MT5 trading.

Quotes and completed H4, H1, M30, M15, and M5 bars come from the connected MT5 terminal. Finnhub provides Forex headlines. The scheduled economic calendar comes from the keyless [FinanceCalendar API](https://www.financecalendar.com/api/); its documented free allowance is 2,000 requests per day per IP, which is ample for the app's one-hour calendar cache. Use **Test feeds** in Settings to test Finnhub news and FinanceCalendar independently.

## Optional Telegram alerts

Create a Telegram bot with [@BotFather](https://t.me/BotFather), open its chat, and send `/start` plus a short message. From the project folder run this helper:

```powershell
python setup_telegram.py
```

The helper hides token input, reads available chats from Telegram without printing their messages, lets you choose a destination, sends a test, and saves the token/chat ID in your Windows user environment. Choose whether to enable trade-open alerts when prompted. Restart the native desk afterward so it loads the saved settings. Messages include only symbol, direction, and strategy. The token is sent to Telegram's HTTPS Bot API when setup or an alert runs. If a token is exposed, revoke it with @BotFather and replace it before enabling notifications.

## Development

Use Python 3.13 on Windows. Create the environment and install the pinned base plus Windows-specific runtime dependencies:

```powershell
py -3.13 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-windows.txt
```

The offline tests below do not validate the source package on Windows or establish demo-readiness.

Run the offline test suite with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

To package the native desktop application, install the pinned runtime, Windows, and build dependencies, then run:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-build.txt -r requirements-windows.txt
.\venv\Scripts\pyinstaller.exe --clean --noconfirm InstitutionalQuantDesk.spec
```

The resulting build is not Windows-validated by this documentation or by the offline tests.

## Agent workflow

- A separate pair research agent is assigned to each of EURUSD, GBPUSD, USDJPY, and XAUUSD.
- Each pair has a fixed strategy library: multi-timeframe SMA baseline, trend pullback, breakout, mean reversion, and a regime-switching hybrid. The baseline uses 10/30 SMAs on closed candles: H4 sets the broad regime, H1 establishes direction, M30 and M15 confirm it, and an M5 crossover triggers an entry.
- Strategy Lab evaluates the fixed candidates per pair once per UTC day when a new completed M5 bar exists, and also offers a manual comparison. Recommendations use only the training-period walk-forward folds (minimum 30 walk-forward trades, trades in at least four folds, at least three positive folds, positive net R, and at least 0.02R expectancy per trade). The holdout is reported separately and never used to rank candidates. No repeated parameter search is run against the same holdout; if none qualifies, the current demo strategy is retained, subject to the realized-loss pause below.
- Closed trade outcomes are linked to the strategy ID/version, MT5 account, and pair when entry context is available. If the three most recent fully measured outcomes for a pair/strategy are all net losses, that strategy is excluded from new entries and candidate approval. Demo can switch automatically to another qualified candidate; live waits for a different qualified per-account/per-pair approval. This pause affects new entries only; existing positions remain subject to normal management and risk controls. Outcomes without complete measured net-R data are not used in this rule.
- A qualified recommendation may automatically become active for that pair on demo accounts. Live accounts remain in WAIT for any pair without an explicitly approved strategy; approve only a qualified candidate in Strategy Lab, while automation is stopped and the intended live account is refreshed. Approval is bound to the MT5 account and pair, and tied to the strategy-library version. It is not live-order authorization: the separate session confirmation, account verification, news/calendar, challenger, and risk gates still apply.
- BUY and SELL entries are mirrored. Stops use H1 ATR; targets use the configured reward/risk ratio. An opposite aligned entry signal closes a position opened by this desk; it does not reverse into a new position during the same cycle.
- The desk allows at most three of its own open positions across all four symbols.
- Equity-based loss stops include floating trade P/L. The daily stop defaults to 5% of the day's starting equity and blocks new entries until the next UTC weekday trading day. The overall stop defaults to 10% of equity captured on the first automated run; it persists across restarts and blocks entries until you stop automation and use **Reset overall baseline**. Resetting records current account equity and requires you to deliberately start automation again.
- The account-scoped portfolio kill-switch is evaluated during automated cycles after deal-history sync. Three consecutive completed losing positions pause new entries for the account until manually reset. For high-impact event windows, a symbol's spread is compared with its recent non-event baseline after ten samples: a spike at least 3x baseline pauses entries for that symbol until its spread falls to 1.5x baseline or less. These pauses do not close or prevent management of open positions. The Risk Protection panel shows the pause reason; **Reset portfolio kill-switch** clears current pauses for the verified account and starts a fresh spread baseline, while a continuing spread spike may pause entries again after ten new baseline samples.
- When a loss stop is hit, the desk closes its losing positions first, reads fresh account equity, and closes any remaining desk positions only if equity is still at or below a loss threshold. It never force-closes manual or other-system positions. If MT5 cannot confirm positions or a close fails, the app reports the failure and continues to block new entries.
- Loss limits are monitored on MT5 equity and trigger emergency close requests; they cannot guarantee a maximum realized loss because price gaps, execution delays, spread, or broker rejection can exceed the threshold.
- **Validate strategy on MT5 history** can test one symbol or the default **Portfolio (all 4)** scope. Portfolio mode loads each pair's own historical spread and broker tick specifications, aligns all four on their shared history window, and merges their fixed-rule trade paths chronologically. It compounds the configured risk percentage on then-current realized equity, enforces one position per symbol and the live three-position desk-wide cap, and blocks new simulated entries at the configured daily/overall equity stops. It reports trades skipped due to the portfolio cap/stops, return on starting equity, and realized-equity drawdown. Choose starting equity in account currency; the current risk and loss-stop settings are used. Training, holdout, and walk-forward windows each start from the same supplied equity and do not carry open positions across window boundaries.
- Portfolio validation is still an approximation, not an execution replay: each symbol's trade path is generated independently before portfolio slots are applied, so a skipped entry can affect later signals for that pair. Equity guards use closed-trade equity only; intratrade floating loss, forced liquidation, margin, and manual/external positions are not modeled. Historical news/calendar blocks, historical tick values, exact intrabar paths, broker execution rules, and triple-swap schedules are not reconstructed. Cost assumptions and the resulting out-of-sample results do not guarantee or predict future performance.
- The validator requires an available historical M5 spread and applies the live 15%-of-H1-ATR spread gate. It enters at the next M5 bar's open, applies the commission/slippage/swap assumptions entered in the dialog, and resolves a bar touching both stop and target as a stop. Gapped stops use the adverse M5 open. Its account-currency conversion uses current MT5 tick values; historical tick values, triple-swap schedules, and exact intrabar price paths are not reconstructed. Missing spreads, zero commission, or zero swaps are called out in the report.
- **Strategy Lab** displays a readable per-candidate evidence table and full comparison report, plus the single-symbol manual validation's holdout trades and M5 playback with entry, stop, and target levels. Estimated lots and P/L use current tick/volume specifications and are illustrative, not execution-grade historical sizing. Its **Start demo forward test** control rejects non-demo MT5 accounts, confirms before starting, and reports open desk positions and account-matched closing deals recorded since the test started. It uses the active demo-selected strategy and existing safeguards; stop it from the same page.
- **Market Data** reads the LuxAlgo Market Trackers public CFTC COT manifest and latest delta (with a full-snapshot fallback when the publisher has no latest delta). This external read is optional and requires network access. The dataset may be empty or stale; CFTC reports are weekly futures positioning and are not spot quotes or order signals.
- **Open trade journal** displays local SQLite records of pair decisions and deduplicated MT5 deal history for this desk's magic number. Deal history is reconciled over the most recent 30 days each refresh; the local journal persists longer. The journal stores signal/review/action context and MT5 deal components, not API keys.
- **Trade Learning** groups MT5 entry/exit deal components into completed positions by position ID, includes partial exits and trading costs, links captured entry rationale when the MT5 order ID matches, and summarizes winners, losers, net outcomes, and firm exit reasons. Older journal entries can be grouped, but their entry context may not be available. Completed trades receive deterministic local reflections; structured SQLite memory retrieves same-account/pair/strategy/side/regime outcomes, with session and event context used to rank matches. This is not a vector database or an LLM. A memory critic vetoes new entries only after at least five scored comparable positions show at least 80% losses and negative total R. It cannot place orders or change strategy rules; candidate changes still require full chronological holdout/walk-forward validation and explicit approval.
- On refresh, the desk reviews up to three newly completed positions for tick-path evidence. It verifies the active MT5 account login, reads UTC tick history in bounded daily chunks, and caps each path at 250,000 ticks and 90 days. Complete paths show maximum favorable/adverse excursion (MFE/MAE), time to each extreme, actual net R when entry risk-sizing data was captured, and two explicitly hypothetical exits. A missing, truncated, or incomplete path is labeled partial/unavailable and is not used to estimate alternatives. Hypothetical exits are gross-R comparisons, not broker fills, and exclude costs and slippage. These reviews do not change live strategy rules.
- The FinanceCalendar event filter blocks a new entry for a high-impact event in a pair's currencies from 30 minutes before through 20 minutes after a timed event. Events with only a date and no reliable time block entries for that entire UTC date. An unavailable, stale, truncated, or incomplete calendar blocks new entries. FinanceCalendar states its source coverage varies and does not guarantee every event is present; verify critical releases with their linked official publishers. XAUUSD uses USD events.
- The news worker retrieves Forex headlines. The challenger blocks entries when fresh news or the calendar is unavailable, an applicable high-impact event is near, spreads are unusually wide, data is incomplete, or a recent currency-related macro/geopolitical headline needs review.
- Live signal agreement is calculated by the explicitly approved per-pair strategy using the same fixed strategy logic as historical validation. The chart selector and historical validator cover all five timeframes.
- The scenario worker is a separate, simplified H1 simulation. It can show relevant headlines as qualitative context; it cannot estimate how news will move a price.
- The **Simulation** tab presents each pair's current signal and rationale, timeframe checks, challenge blockers, indicative SL/TP levels, historical scenario results, matched headlines, relevant near-term high-impact events, and feed status. Its simple scenario statistics are context only; the fixed-rule validator is the tool that tests the full H4/H1/M30/M15/M5 strategy chronologically.
- Position volume is calculated from the connected account's equity, the selected risk percentage, MT5 tick values, broker lot steps, and the ATR-based stop. Current UTC session is displayed; session volatility affects the rolling ATR, without assuming that any session is profitable.
- The entry committee is a transparent local role-based workflow, not a generative AI model: strategy proposal, evidence review, memory critique, risk veto, and coordinator opinions are shown in the EA Manager and trade details. Candidate backtests remain in Strategy Lab; the committee cannot approve live strategies or bypass existing order safeguards. A historical simulation is not a forecast or a promise of results.
- Optional Ollama shadow commentary can be enabled in Settings after installing Ollama and pulling the configured model (default `qwen2.5:3b`). It reviews directional setups and fixed Strategy Lab evidence; Trade Learning also has a manual, current-account review button that requires at least five completed outcomes. Treat the natural-language output as unverified and check it against the fixed report and journal values. The reviewer accepts loopback HTTP only and runs in background workers only while automation and forward testing are stopped. Its output is advisory only: it cannot change deterministic candidate rankings, strategy rules, risk controls, approvals, or orders. Only bounded strategy metrics and outcome tags go to the local model; account IDs, tickets, credentials, and full journal contents are excluded. Leave it disabled if Ollama is unavailable; deterministic desk behavior does not depend on it.

## Safety behavior

- Automation and live authorization are off when the app opens. Starting automation requires a deliberate click and confirmation; live-account authorization additionally requires enabling the session-only setting and confirming the real-money warning.
- The connected account type is shown in **Account Info**. The app verifies account type and login before allowing orders; live orders and closes require explicit authorization, and every live order rechecks the account type and login immediately before submission.
- The app manages only positions carrying its own magic number. Broker-side stop-loss and take-profit are attached to each new entry.
- Missing Finnhub news credentials/data, an unavailable or incomplete FinanceCalendar feed, a near high-impact calendar event, missing quotes, fewer than 31 completed bars on any required timeframe, excessive spread, invalid risk sizing, and a reached daily loss limit prevent new entries. Errors are shown in the app.
- Defaults are 0.25% equity risk per trade, 2R target, 5% daily equity stop, and 10% persistent overall equity stop. Adjust them before starting automation; the daily and overall limits cannot be set above 5% and 10%, respectively. Risk limits and broker stops cannot guarantee a maximum realized loss.
