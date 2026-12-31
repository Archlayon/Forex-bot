# Forex Trading Desk

A source-tree Windows application for monitoring MetaTrader 5 accounts, reviewing multi-timeframe forex signals, validating strategies against historical data, and managing trades you explicitly authorize. The **Native Forex Trading Desk** is order-capable; the separate **Streamlit dashboard** is read-only.

> **Demo-only / Windows validation:** This source package has not been validated on Windows. For this checkout, use an MT5 **demo account only** and do not enable live-order authorization. Before any demo operation, check **Account Info** and verify the account type is demo and the login is the intended one; stop if either is wrong or unclear. The native app can submit orders, and safeguards cannot prevent losses even on demo (including gaps, slippage, delays, or broker errors). Historical or simulated performance does not predict future results.

## Get started

### Requirements

- Windows
- Python 3.13
- MetaTrader 5 desktop terminal installed and signed in to the intended **demo** account (demo use only for this source package)
- A Finnhub token for forex headlines (optional; configure it in the app's **Settings**)

### Install and launch

1. Open this project folder in VS Code.
2. Create the virtual environment and install dependencies from PowerShell:

   ```powershell
   py -3.13 -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-windows.txt
   ```

3. Sign in to MetaTrader 5 and keep the terminal running.
4. Double-click **Start_Native_Desk.vbs** to launch the native desktop app without a console, or **Start_Native_Desk.bat** to see startup diagnostics. The native app is order-capable; this source setup is for demo use only.
5. In **Account Info**, verify that the connected account type is **demo** and the login is the intended demo account before any demo order or automation. Stop if the account is live or the type/login is unclear. Do not enable live-order authorization.

For detailed setup, operating behavior, and strategy-validation limitations, see [NATIVE_DESK_SETUP.md](./NATIVE_DESK_SETUP.md).

The native desk's **Test demo order** control sends one explicit BUY or SELL only after you confirm a verified demo account and choose a symbol and side. It is separate from strategy signals, uses a strict 0.1% equity risk cap with an ATR-based stop and 1:1 target, and attempts to close the test position immediately. It is unavailable while automation or another MT5 operation is running. If MT5 cannot confirm the close, the app blocks automation until a refresh verifies that the position is closed; close it in MT5 if needed. Demo spread or commission may still be recorded; this test does not prove live-account execution.

## Daily journal

The native desk includes a **Journal** page for saving private daily notes next to a monthly calendar of realized MT5 P&L. Notes and trade history use the existing local SQLite journal under `%LOCALAPPDATA%\ForexTradingDesk`; selecting a calendar day loads that day's note. Trade reflections are generated locally from recorded facts and are used as a conservative entry critique; no journal data is sent to an LLM. This lightweight UI adapts the daily journaling and P&L calendar ideas from [LuxAlgo's open-source Trade Journal](https://github.com/LuxAlgo/trade-journal), rather than embedding its separate web application.

## Optional Telegram trade alerts

The native desk can send an optional Telegram message when it successfully opens a trade. Create a bot with [@BotFather](https://t.me/BotFather), open a chat with that bot, and send `/start` plus a short message. Run `python setup_telegram.py` from this project folder; it securely prompts for the replacement token, lists available chats, sends a test, and saves the settings in your Windows user environment. Automatic trade alerts are opt-in during setup. The bot token is not written to project files; Telegram receives it as part of each HTTPS Bot API request. Alerts contain only symbol, direction, and strategy, not account IDs, tickets, prices, balances, or credentials.

If a bot token is ever pasted into a chat, source file, screenshot, or log, revoke it with @BotFather and use the replacement token. Do not send bot tokens in support requests or commit them to source control.

## Strategy Lab and market data

The **Strategy Lab** compares five fixed per-pair strategies (multi-timeframe baseline, trend pullback, breakout, mean reversion, and a regime hybrid), shows walk-forward evidence and a separate holdout diagnostic, and keeps the existing manual historical test, holdout trade list, approximate lot sizing, and M5 playback. Historical signals use only higher-timeframe candles fully closed by the decision bar; an in-progress candle cannot influence a simulated entry. Candidate comparison runs once per UTC day for each pair only when a new completed M5 bar is available; it can also be started manually. Selection uses fixed walk-forward evidence thresholds, excludes holdout results from ranking, and makes no profitability guarantee. Three consecutive fully measured losing outcomes for a pair/strategy are fed back as a pause: demo may switch to another qualified candidate, while live new entries for that strategy pause until a different qualified strategy is approved. Open positions remain managed. If nothing qualifies, the current demo strategy remains selected but its loss-streak pause still applies. The candidate rules are not repeatedly optimized against the same history.

On a verified **demo** account, a qualified recommendation can become that pair's active strategy automatically when an evaluation runs while automation is stopped. Evaluations during active automation are read-only and do not switch the strategy mid-cycle. On a **live** account, each pair stays in WAIT until an eligible candidate has been explicitly approved in Strategy Lab for that MT5 account; changing that approval requires stopping automation. This approval is separate from the existing live-order authorization and risk safeguards. The current strategy-library version is stored with approvals, so a later strategy-rule version or a different live account requires a fresh approval. Strategy state is stored locally under `%LOCALAPPDATA%\ForexTradingDesk\data\strategy_selection.json`.

The entry review is a local role-based committee, not an LLM: the active strategy proposes a signal, an evidence agent checks confidence using strategy-appropriate rules, a risk manager can veto, and a coordinator approves only unanimous proposals. Its per-role rationale is shown in the EA Manager and trade details. Candidate backtests and performance-based strategy selection remain in Strategy Lab; the committee cannot select an unapproved live strategy, bypass the existing challenger/account/risk gates, or send orders by itself.

Read-only historical backtests, Strategy Lab runs, candidate evaluations, market-data research, and requested trade-learning reviews run in independent background tasks while the EA continues its scheduled checks. The native desk's background-task monitor reports active work and failures. MT5 terminal API transactions are serialized because the Python MT5 connection is shared. Trade journaling stays in the order-cycle worker for reliable recording; CPU-side analysis and local-model commentary run as separate tasks. The local model can provide bounded troubleshooting suggestions for failures, but cannot execute commands, edit code/settings, or affect orders. Risk-baseline and kill-switch resets remain protected operations and require automation to be stopped.

Completed trades now generate deterministic post-trade reflections from their realized outcome, captured entry rationale, exit reason, event/session/regime tags, and tick-path metrics when available. The local SQLite episodic memory retrieves same-account, same-pair/strategy/side/regime outcomes and ranks session/event matches; it is structured retrieval, not a vector database or semantic embedding service. A memory critic blocks new entries only after at least five scored comparable outcomes show 80% or more losses and negative total R. This rule can veto, never place orders or modify strategy code. Existing walk-forward validation and per-pair live approval remain required for strategy changes.

An optional **localhost-only Ollama reviewer** can provide shadow commentary on directional setups, fixed Strategy Lab comparisons, recent completed-trade outcomes, and bounded operational errors. Setup reviews return separate bull and bear cases grounded only in the supplied signal, strategy, research summary, and timeframe context; they are skipped during active automation. It is disabled by default; enable it and save the model name and localhost URL in Settings. Install Ollama locally and run `ollama pull qwen2.5:3b` (or pull the model you select). Strategy Lab commentary is supplemental and cannot alter deterministic rankings; Trade Learning offers a manual review button scoped to the current account and requires at least five outcomes. Treat model commentary as unverified and check it against the fixed report and journal values. The reviewer accepts only loopback HTTP endpoints and cannot approve, size, or execute trades. Model calls run in background workers; invalid or unavailable model output is shown as unavailable, and existing deterministic rules remain authoritative. Only whitelisted, bounded market/strategy metrics, trade outcome tags, and error summaries are sent to the local model; account IDs, position identifiers, API keys, and full journal records are excluded.

The account-scoped portfolio kill-switch is evaluated during automated cycles after deal-history sync. Three consecutive completed losing positions pause new entries for the account until manually reset. For high-impact event windows, a symbol's spread is compared with its recent non-event baseline after ten samples: a spike at least 3x baseline pauses entries for that symbol until its spread falls to 1.5x baseline or less. These pauses do not close or prevent management of open positions. The Risk Protection panel shows the pause reason; **Reset portfolio kill-switch** clears the current pauses for the verified account and starts a fresh spread baseline, while a continuing spread spike may pause entries again after ten new baseline samples.

Forward testing is exposed separately and is restricted to a verified MT5 **demo** account. It requires confirmation, uses that pair's current demo-selected strategy and the existing risk controls, and shows desk positions plus closing deals recorded since that test began. Stop it from the Strategy Lab page; a live account is rejected by this control.

The **Market Data** page reads the public CFTC Commitments of Traders dataset through the Python reader in the included [LuxAlgo Market Trackers checkout](./market-trackers). CFTC currency-futures positioning is delayed research context, not a spot-FX signal, and it never affects order approval or sizing. The feed may be empty or stale; its published status and report date are shown in the page. Network access is needed to refresh this data.

## Optional Kronos research advisory

The included [Kronos](./Kronos) model can add an experimental next-hour close estimate to BUY/SELL research notes. It is disabled by default, does not change signals or approve/block orders, and has not been validated for forex trading.

To try it, install its optional dependencies into the app's virtual environment:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-kronos.txt
.\Start_Native_Desk.bat
```

Then open **Settings** and enable **Experimental next-hour close forecast**. This preference is saved locally. On a manual refresh while automation is stopped, the app loads the model; the first load downloads model files from Hugging Face and needs network access. Forecasting is skipped while automation is running so model loading cannot delay orders. The forecast remains advisory only; leave it disabled unless you are evaluating it with supervised research or backtesting.

## Applications

- **Native Forex Trading Desk** — the primary desktop app and the only supported order-capable application.
- **Read-only dashboard** — launch **Start_Trading_Desk.bat** to open the separate Streamlit viewer. It does not start MetaTrader trading.
- `desktop_app.py`, `run_desk.py`, and `tray_desk.pyw` are compatibility launchers for the native desk. The retired standalone `live_trader.py` refuses to send orders.

The app's risk state, logs, and SQLite journal are stored under `%LOCALAPPDATA%\ForexTradingDesk`. All source checkouts and packaged instances launched under the same Windows user profile share this runtime folder; there is no per-checkout isolation here, so do not run two copies concurrently or treat them as separate test environments. To isolate a test, use a dedicated Windows user profile or disposable VM with its own demo MT5 setup and a clean source folder. Do not delete or rename the existing `ForexTradingDesk` folder to isolate; preserve existing state and logs. A first launch may copy legacy project-folder state into the profile's app-data location and leaves the source files in place. API keys and credentials are not meant to be committed to this repository; configure the Finnhub token in the app. Local state, databases, logs, build outputs, and virtual environments are excluded by `.gitignore`.

## Development

Install the pinned runtime and Windows dependencies as described above. The test suite below runs offline; it does not validate the Windows source package or establish demo-readiness. Run it with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

To build the native Windows executable, install the build dependency and run PyInstaller:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-build.txt -r requirements-windows.txt
.\venv\Scripts\pyinstaller.exe --clean --noconfirm InstitutionalQuantDesk.spec
```

The executable is written to `dist\`. Building from this source checkout is also not Windows-validated; do not treat a successful local build as demo-readiness.
