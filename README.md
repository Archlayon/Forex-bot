# Forex Trading Desk

A Windows desktop application for monitoring MetaTrader 5 accounts, reviewing multi-timeframe forex signals, validating strategies against historical data, and managing trades you explicitly authorize.

> **Trading risk:** This software can place and manage live orders through MetaTrader 5. Automated risk limits cannot prevent losses from gaps, slippage, execution delays, or broker errors. Start with a demo account, understand the strategy, and supervise it. Historical or simulated performance does not predict future results.

## Get started

### Requirements

- Windows
- Python 3.13
- MetaTrader 5 desktop terminal installed and signed in to the account you intend to monitor
- A Finnhub token for forex headlines (optional; configure it in the app's **Settings**)

### Install and launch

1. Open this project folder in VS Code.
2. Create the virtual environment and install dependencies from PowerShell:

   ```powershell
   py -3.13 -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. Sign in to MetaTrader 5 and keep the terminal running.
4. Double-click **Start_Native_Desk.vbs** to launch the desktop app without a console, or **Start_Native_Desk.bat** to see startup diagnostics.
5. In **Account Info**, confirm the connected account. Review the settings and risk limits before starting automation; order authorization is session-only and requires a separate confirmation.

For detailed setup, operating behavior, and strategy-validation limitations, see [NATIVE_DESK_SETUP.md](./NATIVE_DESK_SETUP.md).

The dashboard's **Test demo order** control sends one explicit BUY or SELL only after you confirm a verified demo account and choose a symbol and side. It is separate from strategy signals, uses a strict 0.1% equity risk cap with an ATR-based stop and 1:1 target, and attempts to close the test position immediately. It is unavailable while automation or another MT5 operation is running. If MT5 cannot confirm the close, the app blocks automation until a refresh verifies that the position is closed; close it in MT5 if needed. Demo spread or commission may still be recorded; this test does not prove live-account execution.

## Agentic capability layer

The desk is a **bounded, supervised decision system**, not an unrestricted self-modifying trading agent. Deterministic rules still own signal generation, sizing, risk limits and execution; the local LLM remains advisory-only. The following capabilities were added to close the gap between a semi-automated desk and a professional decision loop. All are offline/pure-Python unless noted, and every one is either read-only or gated by an existing risk/account check.

| Capability | Module | What it does |
| --- | --- | --- |
| Market regime + written thesis | `desk_market_state.py` | Classifies trend/range/volatility from real M5 candles, writes a thesis with explicit invalidation conditions, computes session liquidity and net currency exposure (real netting, not a count-based cap). |
| Dynamic strategy selection | `desk_runtime.py` → `strategy_selection.py` | Active per-pair strategy is now read from the persisted walk-forward selector and fed into analysis; Strategy Lab sweep/lab methods, realized per-account/strategy feedback and daily scheduling are wired. |
| Active exit management | `desk_exit_manager.py`, `mt5_demo.py` | Breakeven, trailing stops, partial exits, time exits and thesis-invalidation exits. Broker-side `TRADE_ACTION_SLTP` modification and genuine volume-limited partial closes; opt-in via `FOREX_EXIT_MANAGEMENT`. |
| Statistical proof of edge | `desk_evidence.py` | Sharpe, Sortino, bootstrap CI, Monte-Carlo ruin probability, p-value and deflated Sharpe over realized journal R-multiples, plus a plain-text caveat that in-sample evidence is not a profitability guarantee. |
| Episodic memory critic | `desk_journal.py` → `desk_runtime.py` | The documented veto is now enforced: 5+ scored comparable outcomes with ≥80% losses and negative total R halts new entries. |
| Durable order state | `desk_order_state.py`, `desk_order_result.py` | One-bar dedup survives restarts; gateway strings are parsed into typed results instead of ad-hoc regex. |
| Governance gate in code | `desk_evidence.DemoForwardGate` | `FOREX_ENFORCE_DEMO_FORWARD=1` blocks new entries until the review-only/demo-auto phase, trade cap, drawdown limit and frozen-config checks pass. Off by default. |
| Supervision | `desk_supervision.py`, `native_desk.py`, `start_native_desk.py` | Structured JSONL logs, atomic per-cycle heartbeat, clean `stopped` heartbeat on exit, stale-session detection on the next launch, and crash reporting (log-only by default; optional Telegram). |
| Bounded research worker | `desk_research_worker.py`, `run_research_worker.py` | Proposes a small whitelisted parameter grid into an isolated directory, validates offline against the evidence gate, requires an explicit human `approve`, then emits a promotion manifest. It **never** edits live source/config and **never** auto-promotes. |
| LLM multi-agent debate | `desk_llm_debate.py` | Four specialist agents (analyst, risk manager, strategist, coordinator) produce structured written reasoning per setup via a loopback-only local Ollama endpoint. Runs **after** the deterministic debate; attached to `PairAgentReport.llm_debate` and never approves or vetoes a trade. Requires `FOREX_LLM_DEBATE=1` and a local LLM. |
| Portfolio-level sizing | `desk_portfolio.py` | VaR/CVaR, max drawdown, Sharpe/Sortino, correlation and Kelly guidance. `optimize_position_size()` is **downward-only** and its result is clamped again by the coordinator before it reaches `_place_order`; attached to `PairAgentReport.portfolio_sizing`. Opt-in via `FOREX_PORTFOLIO_SIZING=1`. |
| Multi-source news | `desk_news_sources.py` | RSS/Atom feeds, central-bank sources and Finnhub, deduplicated and enriched with deterministic or LLM sentiment. Enriched articles add blocking context only (real publish timestamps); news *availability* is still decided solely by the primary feed so a dead Finnhub feed fails closed. Opt-in via `FOREX_MULTI_SOURCE_NEWS=1`, feeds via `FOREX_RSS_FEEDS`. |
| Automatic proposal trigger | `desk_runtime.py` → `desk_research_worker.py` | After 10 new closed trades with at least 10 scored outcomes, the coordinator writes at most 3 whitelisted proposals per cycle into an isolated directory. All remain `proposed` until a human validates and approves them. Opt-in via `FOREX_RESEARCH_WORKER=1`. |
| Realized edge-decay monitor | `desk_edge_decay.py`, `run_edge_decay.py` | Rolls up realized journal outcomes into win rate, net PnL, R-expectancy, baseline drift and losing streaks. `FOREX_EDGE_DECAY_MODE=review` (default) records findings but never blocks; `enforce` blocks **new entries only** while a sticky demotion is latched. Recovering numbers never clear a demotion — a human must reset it with `--reset --i-understand --by`. Corrupt state or unreadable outcomes fail closed. Attached to `PairAgentReport.edge_decay`. |
| Regime-conditional strategy selection | `desk_runtime.py` → `desk_market_state.py` | When `FOREX_REGIME_STRATEGY=1`, the M5 regime (classified **before** analysis) constrains the governed **demo** strategy to the `regime_strategy_map` whitelist. An explicitly selected non-baseline strategy is kept when allowed; the baseline counts as "no explicit preference" and selects the regime's first approved strategy. Live accounts, UNKNOWN regimes and store errors are never overridden (fail closed to baseline). |
| Session gate | `desk_runtime.py` → `desk_market_state.session_state` | `FOREX_SESSION_GATE=1` turns the existing session metadata into a hard **new-entry** block on weekends, late Friday and off-hours. Opposite-side closes, exit management, journal sync and all risk guards keep running. |
| Per-symbol strategy research playbook | `desk_strategy_playbook.py`, `desk_agents.py`, `run_strategy_playbook.py` | Each `PairResearchAgent` (XAUUSD, EURUSD, GBPUSD, USDJPY) owns a declarative catalog of testable hypotheses with UTC/Kampala/broker session windows, required inputs and caveats. Attached to `PairAnalysis` and `PairAgentReport` as **read-only annotations**. Hypothesis ids are deliberately **not** in `STRATEGY_CANDIDATES`, cannot be selected and can never reach `_place_order`. Promotion would require a tick-data backtest, walk-forward validation and explicit human approval. |
| Shared EA filters | `desk_strategy_playbook.py`, `desk_setup_limits.py`, `desk_runtime.py` | `FOREX_SHARED_FILTERS=1` adds a fail-closed **new-entry** gate: spread/ATR and ATR-percentile filters, high-impact news blackout, a durable max-2-attempts-per-UTC-day counter per account/symbol/governed strategy, and the Friday early close. Unknown ATR percentile or an unreadable counter blocks the entry. Daily loss/drawdown guards, break-even and partial take-profit remain owned by the existing deterministic modules. |
| Executable hypothesis detectors | `desk_hypothesis_engine.py`, `desk_hypothesis_replay.py` | Real signal logic for all 22 catalog hypotheses: London ORB, Judas swing, prior-day sweep reversal, session continuation, COMEX open sweep, gotobi, US10Y trend divergence, MoF intervention proximity, etc. `FOREX_PLAYBOOK_SIGNALS=1` attaches advisory detector output (e.g. `"eur_london_orb:BUY"`) to `PairAgentReport.playbook_signals` — **advisory only**, never consulted by the entry/action chain. Offline replay: `run_strategy_playbook.py --symbol EURUSD --replay data.csv --warmup-bars 120`. |
| Headless 24/5 service | `desk_headless.py` | Runs the same `run_cycle` without Tkinter, with supervised polling, exit management, JSONL logging, heartbeat, crash reporting, stale-session detection and graceful SIGINT/SIGTERM/stop-file shutdown. Honours the same capability flags as the desktop desk. |

Headless service (demo-only unless **both** `--live` and `FOREX_ALLOW_LIVE=1` are set):

```powershell
.\venv\Scripts\python.exe desk_headless.py --poll 60
.\venv\Scripts\python.exe desk_headless.py --live   # requires FOREX_ALLOW_LIVE=1 too
```

`FOREX_HEADLESS_STOP_FILE` points to a file whose existence requests a graceful shutdown. `FOREX_POLL_SECONDS` is clamped to a 10-second minimum; malformed numeric settings fall back to safe defaults rather than crashing the service. Live order authorization, the demo-forward gate, the kill switch and the deterministic risk guard apply identically in headless mode.

Research CLI (no MT5 connection, no network, no orders):

```powershell
.\venv\Scripts\python.exe run_research_worker.py list
.\venv\Scripts\python.exe run_research_worker.py propose
.\venv\Scripts\python.exe run_research_worker.py validate <id> --outcomes-from-journal <MT5 login>
.\venv\Scripts\python.exe run_research_worker.py approve <id> --approver "Risk Owner"
.\venv\Scripts\python.exe run_research_worker.py manifest <id>
```

Outcomes are realized R-multiples; `--outcomes-file <path>` accepts a JSON array instead of the journal. Validation refuses empty outcome sets. Applying a manifest is a **manual human action** that still requires walk-forward validation and the existing per-pair live approval.

Edge-decay CLI (offline; `--assess` and `--status` are read-only, no MT5 connection and no orders):

```powershell
.\venv\Scripts\python.exe run_edge_decay.py --status
.\venv\Scripts\python.exe run_edge_decay.py --assess
.\venv\Scripts\python.exe run_edge_decay.py --assess --account-login 123456
.\venv\Scripts\python.exe run_edge_decay.py --reset --i-understand --by "Risk Owner"
```

`--assess` exits with code `2` when the edge is decayed or a demotion is already latched, so a scheduled review can alert a human. It **never writes** the latch — only the running coordinator in `enforce` mode does that. Recovery in the numbers is deliberately insufficient to resume trading: the reset requires an explicit acknowledgement and records the human name. A demotion and the session gate never stop exits, closes or position management.

Strategy playbook CLI (strictly read-only: no MT5 connection, no network, no orders, no state changes, no promotion):

```powershell
.\venv\Scripts\python.exe run_strategy_playbook.py
.\venv\Scripts\python.exe run_strategy_playbook.py --symbol XAUUSD
.\venv\Scripts\python.exe run_strategy_playbook.py --symbol USDJPY --broker-offset-hours 2
.\venv\Scripts\python.exe run_strategy_playbook.py --shared-filters
.\venv\Scripts\python.exe run_strategy_playbook.py --json --symbol EURUSD
.\venv\Scripts\python.exe run_strategy_playbook.py --detectors
.\venv\Scripts\python.exe run_strategy_playbook.py --symbol EURUSD --replay ohlc.csv --warmup-bars 120
.\venv\Scripts\python.exe run_strategy_playbook.py --symbol EURUSD --replay ohlc.csv --json
```

`--detectors` lists every executable detector and its required inputs. `--replay` runs all detectors for one symbol against a CSV of OHLC bars (columns: `timestamp,open,high,low,close` plus optional `spread,us10y,event,multi_year_high`) and prints per-hypothesis signal output. Replay output is explicitly labelled as unvalidated research — it never connects to MT5, never places orders, and never changes state.

Every catalog item is an **unvalidated hypothesis**, not a live strategy and not a proven edge: validate with tick-data backtests, then walk-forward, then explicit human approval. All windows are UTC; Kampala is UTC+3 and MT5 candle timestamps use the broker's server time, so shift windows with `--broker-offset-hours` (including any DST rule) before research. USDJPY Ministry-of-Finance intervention risk is modelled as a risk filter, not an entry strategy. Enabling `FOREX_SHARED_FILTERS` does **not** enable any playbook hypothesis — the durable daily cap counts governed runtime strategy ids only.

News gating has three modes (`FOREX_NEWS_GATE_MODE`): `deterministic` (desktop default; offline keyword gate), `required` (local-LLM semantic gate with a deterministic high-impact floor; feed failure fails closed), and `off` (not recommended). The economic-calendar gate **always** fails closed when the calendar is unavailable, in every mode. Calendar unavailability is a hard safety invariant, not a mode-dependent preference.

Environment flags are documented in [`.env.example`](./.env.example): `FOREX_NEWS_GATE_MODE`, `FOREX_EXIT_MANAGEMENT`, `FOREX_ENFORCE_DEMO_FORWARD`, `FOREX_ENABLE_KRONOS`, `FOREX_SUPERVISION_ALERTS`, `FOREX_TELEGRAM_BOT_TOKEN`, `FOREX_TELEGRAM_CHAT_ID`, `FOREX_RESEARCH_CONFIG`, `FOREX_LLM_DEBATE`, `FOREX_PORTFOLIO_SIZING`, `FOREX_MULTI_SOURCE_NEWS`, `FOREX_RESEARCH_WORKER`, `FOREX_EDGE_DECAY`, `FOREX_EDGE_DECAY_MODE`, `FOREX_REGIME_STRATEGY`, `FOREX_SESSION_GATE`, `FOREX_SHARED_FILTERS`, `FOREX_PLAYBOOK_SIGNALS`, the headless-service settings and the local-LLM settings. Defaults keep new capabilities off or advisory-only except for exit management on the desktop app.

**Safety boundary:** no part of this system rewrites its own live trading source, expands its own permissions, or promotes a strategy change without a recorded human approval. Start on a demo account and supervise every cycle. Past or simulated performance does not predict future results.

## Daily journal

The native desk includes a **Journal** page for saving private daily notes next to a monthly calendar of realized MT5 P&L. Notes and trade history use the existing local SQLite journal under `%LOCALAPPDATA%\ForexTradingDesk`; selecting a calendar day loads that day's note. Trade reflections are generated locally from recorded facts and are used as a conservative entry critique; no journal data is sent to an LLM. This lightweight UI adapts the daily journaling and P&L calendar ideas from [LuxAlgo's open-source Trade Journal](https://github.com/LuxAlgo/trade-journal), rather than embedding its separate web application.

## Optional Telegram trade alerts

The native desk can send an optional Telegram message when it successfully opens a trade. Create a bot with [@BotFather](https://t.me/BotFather), open a chat with that bot, and send `/start` plus a short message. Run `python setup_telegram.py` from this project folder; it securely prompts for the replacement token, lists available chats, sends a test, and saves the settings in your Windows user environment. Automatic trade alerts are opt-in during setup. The bot token is not written to project files; Telegram receives it as part of each HTTPS Bot API request. Alerts contain only symbol, direction, and strategy, not account IDs, tickets, prices, balances, or credentials.

If a bot token is ever pasted into a chat, source file, screenshot, or log, revoke it with @BotFather and use the replacement token. Do not send bot tokens in support requests or commit them to source control.

## Strategy Lab and market data

The **Strategy Lab** compares five fixed per-pair strategies (multi-timeframe baseline, trend pullback, breakout, mean reversion, and a regime hybrid), shows walk-forward evidence and a separate holdout diagnostic, and keeps the existing manual historical test, holdout trade list, approximate lot sizing, and M5 playback. Historical signals use only higher-timeframe candles fully closed by the decision bar; an in-progress candle cannot influence a simulated entry. Candidate comparison runs once per UTC day for each pair only when a new completed M5 bar is available; it can also be started manually. Selection uses fixed walk-forward evidence thresholds, excludes holdout results from ranking, and makes no profitability guarantee. Three consecutive fully measured losing outcomes for a pair/strategy are fed back as a pause: demo may switch to another qualified candidate, while live new entries for that strategy pause until a different qualified strategy is approved. Open positions remain managed. If nothing qualifies, the current demo strategy remains selected but its loss-streak pause still applies. The candidate rules are not repeatedly optimized against the same history.

On a verified **demo** account, a qualified recommendation can become that pair's active strategy automatically when an evaluation runs while automation is stopped. Evaluations during active automation are read-only and do not switch the strategy mid-cycle. On a **live** account, each pair stays in WAIT until an eligible candidate has been explicitly approved in Strategy Lab for that MT5 account; changing that approval requires stopping automation. This approval is separate from the existing live-order authorization and risk safeguards. The current strategy-library version is stored with approvals, so a later strategy-rule version or a different live account requires a fresh approval. Strategy state is stored locally under `%LOCALAPPDATA%\ForexTradingDesk\data\strategy_selection.json`.

The entry review is a local role-based committee, not an LLM: the active strategy proposes a signal, an evidence agent checks confidence using strategy-appropriate rules, a risk manager can veto, and a coordinator approves only unanimous proposals. Its per-role rationale is shown in the EA Manager and trade details. Candidate backtests and performance-based strategy selection remain in Strategy Lab; the committee cannot select an unapproved live strategy, bypass the existing challenger/account/risk gates, or send orders by itself.

Read-only historical backtests, Strategy Lab runs, candidate evaluations, market-data research, and requested trade-learning reviews run in independent background tasks while the EA continues its scheduled checks. The dashboard's background-task monitor reports active work and failures. MT5 terminal API transactions are serialized because the Python MT5 connection is shared. Trade journaling stays in the order-cycle worker for reliable recording; CPU-side analysis and local-model commentary run as separate tasks. The local model can provide bounded troubleshooting suggestions for failures, but cannot execute commands, edit code/settings, or affect orders. Risk-baseline and kill-switch resets remain protected operations and require automation to be stopped.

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

The app's risk state, logs, and SQLite journal are stored under `%LOCALAPPDATA%\ForexTradingDesk`. API keys and credentials are not meant to be committed to this repository; configure the Finnhub token in the app. Local state, databases, logs, build outputs, and virtual environments are excluded by `.gitignore`.

## Development

Install the pinned dependencies as described above. Run the offline test suite with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

To build the native Windows executable, install the build dependency and run PyInstaller:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\venv\Scripts\pyinstaller.exe --clean --noconfirm InstitutionalQuantDesk.spec
```

The executable is written to `dist\`.
