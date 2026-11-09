from __future__ import annotations

import bisect
import json
import logging
import math
import os
import queue
import sqlite3
import sys
import threading
import webbrowser

if sys.platform == "win32":
    import tkinter as tk
    from tkinter import messagebox, ttk

    import pystray
    from PIL import Image, ImageDraw
else:
    tk = None
    messagebox = None
    ttk = None
    pystray = None
    Image = None
    ImageDraw = None
if sys.platform == "win32":
    import winreg
else:
    winreg = None
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import Any, Callable

from desk_agents import (
    FinanceCalendarAgent,
    NewsResearchAgent,
    calculate_volume,
    relevant_high_impact_events,
)
from desk_backtest import BacktestCosts, BacktestTrade
from desk_paths import APP_DATA_DIRECTORY, HEARTBEAT_PATH, LOG_DIRECTORY
from desk_runtime import (
    SYMBOLS,
    DeskAgentCoordinator,
    DeskCycle,
    DeskLiveQuote,
    DeskPairQuote,
    StrategyLabResult,
    StrategySweepResult,
    latest_completed_bar_timestamp,
)
from desk_strategy import STRATEGY_CANDIDATES, STRATEGY_LABELS
from desk_supervision import CrashReporter, Heartbeat, configure_logging
from local_llm_advisor import (
    DEFAULT_LOCAL_LLM_MODEL,
    DEFAULT_LOCAL_LLM_URL,
    LocalLLMReviewer,
)
from local_llm_trader import LLMTradeDecision, LocalLLMTrader, TraderContext
from market_tracker_integration import (
    MarketTrackerSnapshot,
    fetch_currency_positioning,
)
from mt5_demo import DESK_MAGIC, AccountSnapshot, PositionSnapshot
from native_desk_theme import COLORS
from native_desk_views import (
    build_daily_journal_page,
    build_learning_page,
    build_positions_page,
    build_risk_page,
    configure_pnl_tags,
    pnl_tag,
)
from telegram_alerts import send_telegram_status, validate_telegram_credentials

POLL_SECONDS = 60
KRONOS_SETTINGS_PATH = APP_DATA_DIRECTORY / "desk_settings.json"
LOGGER = logging.getLogger(__name__)
RUNTIME_LOG_PATH = APP_DATA_DIRECTORY.parent / "logs" / "native_desk_runtime.log"


def _configure_runtime_logging() -> None:
    # Structured JSONL logs (heartbeats, crashes, supervision events) live
    # beside the existing human-readable runtime log. Failure here must never
    # prevent the desk from starting.
    try:
        configure_logging(LOG_DIRECTORY)
    except Exception as error:  # pragma: no cover - filesystem dependent
        LOGGER.warning("Structured desk logging unavailable: %s", error)
    if any(isinstance(handler, RotatingFileHandler) for handler in LOGGER.handlers):
        return
    try:
        RUNTIME_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            RUNTIME_LOG_PATH,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
    except OSError as error:
        LOGGER.addHandler(logging.StreamHandler())
        LOGGER.setLevel(logging.INFO)
        LOGGER.warning(
            "Could not open runtime log %s: %s",
            RUNTIME_LOG_PATH,
            error,
        )
        return
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


def build_supervision() -> tuple[Heartbeat, CrashReporter]:
    """Create liveness + crash-reporting helpers for one desktop process."""
    heartbeat = Heartbeat(
        HEARTBEAT_PATH, stale_after_seconds=POLL_SECONDS * 3.0
    )
    reporter = CrashReporter(
        bot_token=os.environ.get("FOREX_TELEGRAM_BOT_TOKEN", "").strip() or None,
        chat_id=os.environ.get("FOREX_TELEGRAM_CHAT_ID", "").strip() or None,
        enabled=os.environ.get("FOREX_SUPERVISION_ALERTS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
    )
    # Structured logging is already installed by _configure_runtime_logging;
    # this call is idempotent and also covers direct NativeDesk construction.
    try:
        configure_logging(LOG_DIRECTORY)
        reporter.install_excepthook()
    except Exception as error:  # pragma: no cover - filesystem dependent
        LOGGER.warning("Desk supervision partially unavailable: %s", error)
    return heartbeat, reporter


class NativeDesk:
    def __init__(
        self,
        root: tk.Tk,
        *,
        heartbeat: Heartbeat | None = None,
        crash_reporter: CrashReporter | None = None,
    ):
        self.root = root
        self.heartbeat = heartbeat
        self.crash_reporter = crash_reporter
        self.root.title("Trade Smart · Grow Steady")
        self.root.geometry("1220x780")
        self.root.minsize(900, 600)
        self.root.configure(bg=COLORS["background"])
        self.kronos_enabled_var = tk.BooleanVar(value=False)
        self.kronos_status = tk.StringVar(value="Kronos is disabled.")
        kronos_enabled = self._load_kronos_setting()
        self.kronos_enabled_var.set(kronos_enabled)
        self.local_llm_enabled_var = tk.BooleanVar(value=False)
        self.local_llm_url_var = tk.StringVar(value=DEFAULT_LOCAL_LLM_URL)
        self.local_llm_model_var = tk.StringVar(value=DEFAULT_LOCAL_LLM_MODEL)
        self.local_llm_status = tk.StringVar(value="Local LLM reviewer is disabled.")
        self.local_llm_trader_enabled_var = tk.BooleanVar(value=False)
        self.local_llm_trader_max_pos_var = tk.IntVar(value=3)
        self.local_llm_trader_risk_var = tk.DoubleVar(value=0.25)
        self.local_llm_trader_max_loss_var = tk.DoubleVar(value=5.0)
        self.local_llm_trader_status = tk.StringVar(value="Local LLM trader is disabled.")
        self.local_llm_trader_decision = tk.StringVar(value="No decision yet.")
        telegram_enabled, telegram_token, telegram_chat_id = (
            self._load_telegram_settings()
        )
        self.telegram_enabled_var = tk.BooleanVar(value=telegram_enabled)
        self.telegram_token_var = tk.StringVar(value=telegram_token)
        self.telegram_chat_id_var = tk.StringVar(value=telegram_chat_id)
        self.telegram_status = tk.StringVar(
            value=(
                "Telegram alerts enabled."
                if telegram_enabled
                else "Telegram alerts are disabled."
            )
        )
        local_llm_enabled, local_llm_url, local_llm_model = (
            self._load_local_llm_settings()
        )
        self.local_llm_enabled_var.set(local_llm_enabled)
        self.local_llm_url_var.set(local_llm_url)
        self.local_llm_model_var.set(local_llm_model)
        if not self.local_llm_status.get().startswith(
            ("Could not", "Saved local LLM")
        ):
            self.local_llm_status.set(
                "Enabled; model reviews run separately and cannot change trade decisions."
                if local_llm_enabled
                else "Local LLM reviewer is disabled."
            )
        trader_enabled, trader_max_pos, trader_risk, trader_max_loss = (
            self._load_local_llm_trader_settings()
        )
        self.local_llm_trader_enabled_var.set(trader_enabled)
        self.local_llm_trader_max_pos_var.set(trader_max_pos)
        self.local_llm_trader_risk_var.set(trader_risk)
        self.local_llm_trader_max_loss_var.set(trader_max_loss)
        if kronos_enabled and not self.kronos_status.get().startswith("Could not"):
            self.kronos_status.set(
                "Enabled; forecasts run on manual refreshes while automation is stopped."
            )
        self.coordinator = DeskAgentCoordinator(
            enable_kronos=kronos_enabled,
            # The desktop app runs the offline deterministic news gate by
            # default; the library/API default stays fail-closed "required".
            news_gate_mode=os.environ.get("FOREX_NEWS_GATE_MODE", "deterministic"),
            enable_exit_management=os.environ.get(
                "FOREX_EXIT_MANAGEMENT", "1"
            ).strip().lower() in {"1", "true", "yes", "on"},
            enforce_demo_forward_gate=os.environ.get(
                "FOREX_ENFORCE_DEMO_FORWARD", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            local_llm_reviewer=LocalLLMReviewer(
                enabled=local_llm_enabled,
                base_url=local_llm_url,
                model=local_llm_model,
            ),
            local_llm_trader=LocalLLMTrader(
                enabled=trader_enabled,
                base_url=local_llm_url,
                model=local_llm_model,
                max_positions=trader_max_pos,
                risk_percent_per_trade=trader_risk,
                max_daily_loss_percent=trader_max_loss,
            ),
            # Agentic capabilities (all opt-in via env, all advisory or
            # safety-bounded). See .env.example for documentation.
            enable_llm_debate=os.environ.get(
                "FOREX_LLM_DEBATE", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            enable_portfolio_sizing=os.environ.get(
                "FOREX_PORTFOLIO_SIZING", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            enable_multi_source_news=os.environ.get(
                "FOREX_MULTI_SOURCE_NEWS", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            enable_research_worker=os.environ.get(
                "FOREX_RESEARCH_WORKER", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            # Realized-edge monitoring and regime/session wiring. All opt-in;
            # the edge gate defaults to review-only and never manages
            # existing positions. See .env.example.
            enable_edge_decay=os.environ.get(
                "FOREX_EDGE_DECAY", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            edge_decay_mode=os.environ.get("FOREX_EDGE_DECAY_MODE", "review"),
            enable_regime_strategy=os.environ.get(
                "FOREX_REGIME_STRATEGY", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            enforce_session_gate=os.environ.get(
                "FOREX_SESSION_GATE", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            # Shared EA filters: per-symbol research playbooks are always
            # attached as read-only annotations, but the runtime gate that
            # enforces spread/ATR, news blackout, the per-setup daily cap
            # and the Friday early close is opt-in. It blocks NEW ENTRIES
            # only and fails closed on unreadable state. See .env.example.
            enforce_shared_filters=os.environ.get(
                "FOREX_SHARED_FILTERS", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
            # Advisory research detector annotations — visible on the
            # PairAgentReport but never consulted by the entry/action chain.
            enable_playbook_signals=os.environ.get(
                "FOREX_PLAYBOOK_SIGNALS", "0"
            ).strip().lower() in {"1", "true", "yes", "on"},
        )
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker: threading.Thread | None = None
        self.demo_order_test_worker: threading.Thread | None = None
        self.demo_order_test_busy = False
        self.demo_order_test_requires_close = False
        self.demo_order_test_symbol: str | None = None
        self.demo_order_test_login: int | None = None
        self.telegram_worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.stop_event.set()
        self.busy = False
        self.cycle_busy = False
        self.auto_after_id: str | None = None
        self.tray_icon: Any = None
        self.exit_pending = False
        self.selected_symbol = "EURUSD"
        self.chart_timeframe = "M15"
        self.chart_visible_bars = 65
        self.chart_offset = 0
        self.chart_cursor: tuple[int, int] | None = None
        self.chart_drag_start: tuple[int, int, int] | None = None
        self.chart_candles: tuple[Any, ...] = ()
        self.chart_live_bid: float | None = None
        self.last_cycle: DeskCycle | None = None
        self.current_page = "Dashboard"
        self.strategy_symbol = tk.StringVar(value="EURUSD")
        self.strategy_status = tk.StringVar(value="No historical validation has been run.")
        self.strategy_result: StrategyLabResult | None = None
        self.strategy_sweep_result: StrategySweepResult | None = None
        self.strategy_sweep_status = tk.StringVar(
            value="No multi-strategy evaluation has been saved."
        )
        self.strategy_sweep_busy = False
        self.strategy_lab_busy = False
        self.backtest_busy = False
        self.learning_review_busy = False
        self.diagnostic_busy = False
        self.background_tasks: dict[str, str] = {}
        self.background_task_issue = ""
        self.background_task_status = tk.StringVar(value="Background tasks idle.")
        self.learning_llm_review_status = tk.StringVar(
            value="Local model review has not been run."
        )
        self.strategy_candidate_ids_by_label = {
            f"{STRATEGY_LABELS[strategy_id]} ({strategy_id})": strategy_id
            for strategy_id in STRATEGY_CANDIDATES
        }
        self.strategy_approval_choice = tk.StringVar(
            value=next(iter(self.strategy_candidate_ids_by_label))
        )
        self.strategy_trade_rows: dict[str, BacktestTrade] = {}
        self.strategy_playback_index = 0
        self.strategy_playing = False
        self.strategy_playback_after_id: str | None = None
        self.forward_test_active = False
        self.forward_test_started_at: int | None = None
        self.forward_test_status = tk.StringVar(
            value="Stopped. Forward testing is available on a verified MT5 demo account only."
        )
        self.market_tracker_snapshot: MarketTrackerSnapshot | None = None
        self.market_tracker_status = tk.StringVar(
            value="Public CFTC positioning has not been loaded."
        )
        self.market_tracker_busy = False
        self.live_session_approved = False
        self.session_account_login: int | None = None
        self.session_trade_mode: int | None = None
        self.finnhub_key_var = tk.StringVar(value=self._load_finnhub_key())
        self.allow_live_var = tk.BooleanVar(value=False)
        self.finnhub_test_status = tk.StringVar(
            value="Finnhub news and FinanceCalendar event feeds have not been tested."
        )
        self.metric_labels: dict[str, tk.Label] = {}
        self.metric_detail_labels: dict[str, tk.Label] = {}
        self.agent_labels: dict[str, tk.Label] = {}
        self.performance_labels: dict[str, tk.Label] = {}
        self.live_price_labels: dict[str, tk.Label] = {}
        self.live_quotes: dict[str, DeskPairQuote] = {}
        self.live_account: AccountSnapshot | None = None
        self.live_ticker_busy = False
        self.live_ticker_after_id: str | None = None
        self.live_ticker_enabled = False
        self.live_ticker_var = tk.StringVar(
            value="Live price feed is off."
        )

        self.risk_percent = tk.StringVar(value="0.25")
        self.reward_risk = tk.StringVar(value="2")
        self.daily_loss_limit = tk.StringVar(value="5")
        self.overall_loss_limit = tk.StringVar(value="10")
        self.backtest_symbol = tk.StringVar(value="Portfolio (all 4)")
        self.backtest_bars = tk.StringVar(value="50000")
        self.backtest_starting_equity = tk.StringVar(value="10000")
        self.backtest_commission = tk.StringVar(value="0")
        self.backtest_slippage = tk.StringVar(value="1")
        self.backtest_swap_long = tk.StringVar(value="0")
        self.backtest_swap_short = tk.StringVar(value="0")
        self.account_status = tk.StringVar(value="MT5: not checked")
        self.bot_status = tk.StringVar(value="Stopped — no orders will be sent.")
        self.header_status = tk.StringVar(value="●  EA STATUS: STOPPED")
        self.news_status = tk.StringVar(value="Finnhub headlines not checked.")
        self.calendar_status = tk.StringVar(value="FinanceCalendar not checked.")
        self.journal_status = tk.StringVar(value="Trade journal not checked.")

        self._configure_theme()
        self._build_ui()
        self.active_page_scroll_canvas: tk.Canvas | None = None
        self.root.bind_all("<MouseWheel>", self._on_page_mousewheel, add="+")
        self._start_tray_icon()
        self.root.after(150, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self._minimize_to_tray)

    def _configure_theme(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            ".",
            background=COLORS["background"],
            foreground=COLORS["text"],
            fieldbackground=COLORS["panel"],
            bordercolor=COLORS["border"],
            font=("Segoe UI", 9),
        )
        style.configure("TFrame", background=COLORS["background"])
        style.configure("Card.TFrame", background=COLORS["panel"], relief="flat")
        style.configure("TLabel", background=COLORS["background"], foreground=COLORS["text"])
        style.configure("Muted.TLabel", foreground=COLORS["muted"])
        style.configure("Title.TLabel", font=("Segoe UI", 19, "bold"), foreground="#f2f6fa")
        style.configure("Status.TLabel", font=("Segoe UI", 10, "bold"), foreground=COLORS["green"])
        style.configure("TButton", padding=(8, 5), background=COLORS["panel_alt"])
        style.configure(
            "Primary.TButton",
            padding=(8, 5),
            background="#0f9f67",
            foreground="#04140d",
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "TButton",
            background=[("active", "#173228"), ("disabled", COLORS["panel"])],
            foreground=[("disabled", COLORS["muted"])],
        )
        style.map(
            "Primary.TButton",
            background=[("active", COLORS["green"]), ("disabled", COLORS["panel"])],
        )
        style.configure(
            "Treeview",
            background=COLORS["panel"],
            fieldbackground=COLORS["panel"],
            foreground=COLORS["text"],
            rowheight=25,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background=COLORS["panel_alt"],
            foreground="#afc2d2",
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Treeview", background=[("selected", "#174b3a")])

    def _build_ui(self) -> None:
        self.root.geometry("1380x860")
        self.root.minsize(1000, 680)
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(1, weight=1)

        sidebar = tk.Frame(self.root, bg=COLORS["sidebar"], width=184)
        sidebar.grid(row=0, column=0, sticky="ns")
        sidebar.grid_propagate(False)
        tk.Label(
            sidebar,
            text="↗",
            justify="left",
            bg=COLORS["sidebar"],
            fg=COLORS["green"],
            font=("Segoe UI", 36, "bold"),
            padx=14,
            pady=14,
        ).pack(anchor="w")
        tk.Label(
            sidebar,
            text="MARKETS · RISK · EXECUTION",
            bg=COLORS["sidebar"],
            fg=COLORS["muted"],
            font=("Segoe UI", 7, "bold"),
        ).pack(anchor="w", padx=14, pady=(0, 15))

        nav_items = (
            ("⌂", "Dashboard", self._nav_dashboard),
            ("◈", "EA Manager", self._nav_agents),
            ("◌", "Simulation", self._nav_simulation),
            ("▣", "Strategy Lab", self._nav_strategy_lab),
            ("◍", "Market Data", self._nav_market_data),
            ("◎", "Learning", self._nav_learning),
            ("▦", "Journal", self._nav_journal),
            ("▤", "Trade Monitor", self._nav_positions),
            ("⬟", "Risk Manager", self._nav_risk),
            ("♙", "Account Info", self._nav_account),
            ("▥", "Performance", self._open_journal),
            ("▧", "Reports", self._open_backtest_dialog),
            ("⚙", "Settings", self._nav_settings),
            ("⌘", "Tools", self._nav_tools),
        )
        self.nav_buttons: dict[str, tk.Button] = {}
        for icon, title, command in nav_items:
            button = tk.Button(
                sidebar,
                text=f"{icon}   {title}",
                command=lambda name=title, action=command: self._navigate(name, action),
                anchor="w",
                padx=13,
                pady=9,
                relief="flat",
                bd=0,
                bg=COLORS["sidebar"],
                fg="#a6b5c3",
                activebackground=COLORS["green_dim"],
                activeforeground=COLORS["green"],
                font=("Segoe UI", 9),
                cursor="hand2",
            )
            button.pack(fill="x", padx=6, pady=1)
            self.nav_buttons[title] = button
        tk.Label(
            sidebar,
            text="ORDER SAFEGUARDS\nOrders are checked against\nthe connected account",
            bg="#0b271e",
            fg=COLORS["green"],
            justify="left",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=12,
        ).pack(side="bottom", fill="x", padx=8, pady=10)

        content = tk.Frame(self.root, bg=COLORS["background"])
        content.grid(row=0, column=1, sticky="nsew", padx=(0, 8))
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(3, weight=1)
        content.grid_rowconfigure(4, weight=1)

        header = tk.Frame(content, bg=COLORS["background"])
        header.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 8))
        header.grid_columnconfigure(1, weight=1)
        tk.Label(
            header,
            text="Trade Smart · Grow Steady",
            bg=COLORS["background"],
            fg=COLORS["text"],
            font=("Segoe UI", 19, "bold"),
        ).grid(row=0, column=0, sticky="w")
        self.status_indicator = tk.Label(
            header,
            textvariable=self.header_status,
            bg=COLORS["background"],
            fg=COLORS["green"],
            font=("Segoe UI", 9, "bold"),
            anchor="e",
        )
        self.status_indicator.grid(row=0, column=1, sticky="e", padx=12)
        header_actions = tk.Frame(header, bg=COLORS["background"])
        header_actions.grid(row=0, column=2, sticky="e")
        self.tray_button = ttk.Button(
            header_actions,
            text="Minimize to tray",
            command=self._minimize_to_tray,
        )
        self.tray_button.pack(side="left", padx=3)
        self.refresh_button = ttk.Button(
            header_actions, text="Refresh", command=self.refresh
        )
        self.refresh_button.pack(side="left", padx=3)
        self.demo_order_test_button = ttk.Button(
            header_actions,
            text="Test demo order",
            command=self.open_demo_order_test,
        )
        self.demo_order_test_button.pack(side="left", padx=3)
        self.start_button = ttk.Button(
            header_actions,
            text="Start EA",
            command=self.start_auto,
            style="Primary.TButton",
        )
        self.start_button.pack(side="left", padx=3)
        self.stop_button = ttk.Button(
            header_actions,
            text="Stop",
            command=self.stop_auto,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=3)
        self.live_toggle_button = ttk.Button(
            header_actions,
            text="Live Feed",
            command=self.toggle_live_ticker,
        )
        self.live_toggle_button.pack(side="left", padx=3)
        self.live_status_label = tk.Label(
            header_actions,
            textvariable=self.live_ticker_var,
            bg=COLORS["background"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8, "bold"),
        )
        self.live_status_label.pack(side="left", padx=6)

        metrics = tk.Frame(content, bg=COLORS["background"])
        metrics.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))
        for column in range(5):
            metrics.grid_columnconfigure(column, weight=1, uniform="metric")
        metric_titles = (
            ("balance", "BALANCE"),
            ("equity", "EQUITY"),
            ("free_margin", "FREE MARGIN"),
            ("margin_level", "MARGIN LEVEL"),
            ("today_pnl", "TODAY · REALIZED"),
        )
        for column, (key, title) in enumerate(metric_titles):
            card = self._card(metrics)
            card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 5, 0))
            tk.Label(
                card,
                text=title,
                bg=COLORS["panel"],
                fg=COLORS["muted"],
                font=("Segoe UI", 8, "bold"),
            ).pack(anchor="w", padx=10, pady=(9, 2))
            value = tk.Label(
                card,
                text="—",
                bg=COLORS["panel"],
                fg=COLORS["text"],
                font=("Segoe UI", 15, "bold"),
            )
            value.pack(anchor="w", padx=10, pady=(0, 1))
            self.metric_labels[key] = value
            detail = tk.Label(
                card,
                text="",
                bg=COLORS["panel"],
                fg=COLORS["muted"],
                font=("Segoe UI", 8),
            )
            detail.pack(anchor="w", padx=10, pady=(0, 8))
            self.metric_detail_labels[key] = detail

        toolbar = tk.Frame(content, bg=COLORS["background"])
        toolbar.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 7))
        tk.Label(
            toolbar,
            textvariable=self.account_status,
            bg=COLORS["background"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8),
        ).pack(side="left")
        self.journal_status_label = tk.Label(
            toolbar,
            textvariable=self.journal_status,
            bg=COLORS["background"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8),
        )
        self.journal_status_label.pack(side="right")
        tk.Label(
            toolbar,
            textvariable=self.background_task_status,
            bg=COLORS["background"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(14, 0))

        dashboard = ttk.Panedwindow(content, orient=tk.VERTICAL)
        dashboard.grid(
            row=3,
            column=0,
            rowspan=2,
            sticky="nsew",
            padx=12,
            pady=(0, 8),
        )
        main = ttk.Panedwindow(dashboard, orient=tk.HORIZONTAL)
        bottom = ttk.Panedwindow(dashboard, orient=tk.HORIZONTAL)
        dashboard.add(main, weight=3)
        dashboard.add(bottom, weight=2)

        chart_card = self._card(main, "MARKET CHART")
        main.add(chart_card, weight=3)
        chart_header = tk.Frame(chart_card, bg=COLORS["panel"])
        chart_header.pack(fill="x", padx=10, pady=(7, 4))
        tk.Label(
            chart_header,
            text="MARKET",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, 8))
        self.pair_buttons: dict[str, tk.Button] = {}
        for symbol in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
            button = tk.Button(
                chart_header,
                text=symbol,
                command=lambda pair=symbol: self._select_symbol(pair),
                relief="flat",
                bd=0,
                padx=7,
                pady=4,
                bg=COLORS["panel"],
                fg=COLORS["muted"],
                activebackground=COLORS["panel_alt"],
                activeforeground=COLORS["text"],
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
            )
            button.pack(side="left", padx=2)
            self.pair_buttons[symbol] = button
        self.chart_summary = tk.Label(
            chart_header,
            text="Awaiting MT5 market data",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8),
        )
        self.chart_summary.pack(side="right")
        timeframes = tk.Frame(chart_card, bg=COLORS["panel"])
        timeframes.pack(fill="x", padx=10, pady=(0, 4))
        self.timeframe_buttons: dict[str, tk.Button] = {}
        for timeframe in ("M5", "M15", "M30", "H1", "H4"):
            button = tk.Button(
                timeframes,
                text=timeframe,
                command=lambda value=timeframe: self._select_timeframe(value),
                relief="flat",
                bd=0,
                padx=8,
                pady=3,
                bg=COLORS["panel_alt"],
                fg=COLORS["muted"],
                activebackground=COLORS["blue"],
                activeforeground="white",
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
            )
            button.pack(side="right", padx=2)
            self.timeframe_buttons[timeframe] = button
        self.chart_controls: dict[str, tk.Button] = {}
        for label, command in (
            ("−", self._zoom_chart_in),
            ("+", self._zoom_chart_out),
            ("LIVE", self._reset_chart_view),
        ):
            button = tk.Button(
                timeframes,
                text=label,
                command=command,
                relief="flat",
                bd=0,
                padx=7,
                pady=3,
                bg=COLORS["panel_alt"],
                fg=COLORS["muted"],
                activebackground=COLORS["blue"],
                activeforeground="white",
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
            )
            button.pack(side="left", padx=2)
            self.chart_controls[label] = button
        tk.Label(
            timeframes,
            text="Drag to pan · Wheel to zoom · Hover to inspect",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 7),
        ).pack(side="left", padx=(7, 0))
        self.chart = tk.Canvas(
            chart_card,
            bg="#080f16",
            highlightthickness=0,
            height=270,
        )
        self.chart.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.chart.bind("<Configure>", lambda event: self._on_chart_resize(event))
        self.chart.bind("<MouseWheel>", self._on_chart_wheel)
        self.chart.bind("<Button-4>", self._on_chart_wheel)
        self.chart.bind("<Button-5>", self._on_chart_wheel)
        self.chart.bind("<ButtonPress-1>", self._on_chart_drag_start)
        self.chart.bind("<B1-Motion>", self._on_chart_drag)
        self.chart.bind("<ButtonRelease-1>", self._on_chart_drag_end)
        self.chart.bind("<Motion>", self._on_chart_motion)
        self.chart.bind("<Leave>", self._on_chart_leave)
        self.market_context = tk.Label(
            chart_card,
            text="Pair research and challenge details appear here after refresh.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=900,
            font=("Segoe UI", 8),
        )
        self.market_context.pack(fill="x", padx=10, pady=(0, 8))
        self._select_symbol(self.selected_symbol)
        self._select_timeframe(self.chart_timeframe)

        side = tk.Frame(main, bg=COLORS["background"])
        main.add(side, weight=1)
        side.grid_columnconfigure(0, weight=1)
        agent_card = self._card(side, "EA MANAGER  ·  PAIR AGENTS")
        agent_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.agent_status = tk.Label(
            agent_card,
            text="Workers are idle until data is refreshed.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
            justify="left",
            wraplength=245,
            font=("Segoe UI", 8),
        )
        self.agent_status.pack(fill="x", padx=10, pady=(2, 7))
        for symbol in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
            row = tk.Frame(agent_card, bg=COLORS["panel"])
            row.pack(fill="x", padx=10, pady=4)
            tk.Label(
                row,
                text=f"◈  {symbol}",
                bg=COLORS["panel"],
                fg=COLORS["text"],
                font=("Segoe UI", 9, "bold"),
            ).pack(side="left")
            value = tk.Label(
                row,
                text="WAIT",
                bg=COLORS["panel"],
                fg=COLORS["muted"],
                font=("Segoe UI", 8, "bold"),
            )
            value.pack(side="right")
            self.agent_labels[symbol] = value

        risk_card = self._card(side, "RISK PROTECTION")
        risk_card.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        risk_fields = (
            ("Risk / trade %", self.risk_percent),
            ("Target R:R", self.reward_risk),
            ("Daily stop %", self.daily_loss_limit),
            ("Overall stop %", self.overall_loss_limit),
        )
        for label, variable in risk_fields:
            row = tk.Frame(risk_card, bg=COLORS["panel"])
            row.pack(fill="x", padx=10, pady=3)
            tk.Label(
                row,
                text=label,
                bg=COLORS["panel"],
                fg=COLORS["muted"],
                font=("Segoe UI", 8),
            ).pack(side="left")
            entry = ttk.Entry(row, textvariable=variable, width=7)
            entry.pack(side="right")
            if variable is self.daily_loss_limit:
                self.daily_loss_limit_entry = entry
        self.reset_baseline_button = ttk.Button(
            risk_card,
            text="Reset overall baseline",
            command=self.reset_overall_baseline,
        )
        self.reset_baseline_button.pack(fill="x", padx=10, pady=(6, 9))
        self.reset_portfolio_kill_switch_button = ttk.Button(
            risk_card,
            text="Reset portfolio kill-switch",
            command=self.reset_portfolio_kill_switch,
        )
        self.reset_portfolio_kill_switch_button.pack(fill="x", padx=10, pady=(0, 9))
        self.baseline_buttons = [
            self.reset_baseline_button,
            self.reset_portfolio_kill_switch_button,
        ]

        news_card = self._card(side, "NEWS & CALENDAR")
        news_card.grid(row=2, column=0, sticky="nsew")
        side.grid_rowconfigure(2, weight=1)
        self.news_summary = tk.Label(
            news_card,
            text="Finnhub headlines not checked.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=245,
            font=("Segoe UI", 8),
        )
        self.news_summary.pack(fill="x", padx=10, pady=(2, 4))
        self.calendar_summary = tk.Label(
            news_card,
            text="FinanceCalendar not checked.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=245,
            font=("Segoe UI", 8),
        )
        self.calendar_summary.pack(fill="x", padx=10, pady=(0, 4))
        self.news_text = self._text_area(news_card, height=4)

        positions_card = self._card(bottom, "OPEN POSITIONS")
        bottom.add(positions_card, weight=3)
        self.positions_table = ttk.Treeview(
            positions_card,
            columns=("ticket", "symbol", "side", "volume", "sl", "tp", "pnl", "owner", "action"),
            show="headings",
            height=5,
        )
        for key, title, width in (
            ("ticket", "Ticket", 58),
            ("symbol", "Pair", 62),
            ("side", "Side", 48),
            ("volume", "Lots", 46),
            ("sl", "SL", 62),
            ("tp", "TP", 62),
            ("pnl", "P/L", 72),
            ("owner", "Owner", 65),
            ("action", "Close", 48),
        ):
            self.positions_table.heading(key, text=title)
            self.positions_table.column(key, width=width, minwidth=38, anchor="center")
        configure_pnl_tags(self.positions_table)
        self.positions_table.pack(fill="both", expand=True, padx=7, pady=(0, 7))
        self.positions_table.bind(
            "<Double-1>", self._on_positions_table_double_click
        )
        position_buttons = tk.Frame(positions_card, bg=COLORS["panel"])
        position_buttons.pack(fill="x", padx=7, pady=(0, 7))
        ttk.Button(
            position_buttons,
            text="Close Selected",
            command=self._close_selected_position,
        ).pack(side="left", padx=(0, 5))
        ttk.Button(
            position_buttons,
            text="Partial Close 50%",
            command=self._partial_close_selected_position,
        ).pack(side="left", padx=(0, 5))
        ttk.Button(
            position_buttons,
            text="Close All DESK",
            command=self._close_all_desk_positions,
        ).pack(side="left")

        performance_card = self._card(bottom, "PERFORMANCE OVERVIEW · 7D")
        bottom.add(performance_card, weight=2)
        performance_summary = tk.Frame(performance_card, bg=COLORS["panel"])
        performance_summary.pack(fill="x", padx=8, pady=(2, 0))
        for key, title in (
            ("net", "7D NET"),
            ("win_rate", "POSITION WIN RATE"),
            ("closed", "CLOSED DEALS"),
        ):
            item = tk.Frame(performance_summary, bg=COLORS["panel"])
            item.pack(side="left", fill="x", expand=True)
            tk.Label(
                item,
                text=title,
                bg=COLORS["panel"],
                fg=COLORS["muted"],
                font=("Segoe UI", 7, "bold"),
            ).pack(anchor="w")
            value = tk.Label(
                item,
                text="—",
                bg=COLORS["panel"],
                fg=COLORS["text"],
                font=("Segoe UI", 10, "bold"),
            )
            value.pack(anchor="w", pady=(1, 0))
            self.performance_labels[key] = value
        self.performance_chart = tk.Canvas(
            performance_card,
            bg=COLORS["panel"],
            highlightthickness=0,
            height=104,
        )
        self.performance_chart.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.performance_history: tuple[tuple[int, float], ...] = ()
        self.performance_chart.bind("<Configure>", self._on_performance_resize)

        activity_card = self._card(bottom, "RECENT ACTIVITY")
        bottom.add(activity_card, weight=2)
        activity_header = tk.Frame(activity_card, bg=COLORS["panel"])
        activity_header.pack(fill="x", padx=8, pady=(4, 0))
        ttk.Button(
            activity_header,
            text="Open journal",
            command=self._open_journal,
        ).pack(side="right")
        self.activity_text = self._text_area(activity_card, height=5)

        self.dashboard_widgets = (dashboard,)
        self.page_container = tk.Frame(content, bg=COLORS["background"])
        self.page_container.grid(
            row=3,
            column=0,
            rowspan=2,
            sticky="nsew",
            padx=12,
            pady=(0, 8),
        )
        self.page_container.grid_remove()

        footer = tk.Frame(self.root, bg="#081820", height=28)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew")
        footer.grid_columnconfigure(1, weight=1)
        self.connection_status = tk.Label(
            footer,
            text="●  MT5 not connected",
            bg="#081820",
            fg=COLORS["muted"],
            font=("Segoe UI", 8, "bold"),
        )
        self.connection_status.grid(row=0, column=0, sticky="w", padx=12, pady=6)
        self.footer_status = tk.Label(
            footer,
            text="Automation is opt-in  ·  Orders can lose money; risk controls cannot guarantee maximum loss",
            bg="#081820",
            fg=COLORS["muted"],
            font=("Segoe UI", 8),
        )
        self.footer_status.grid(row=0, column=1, sticky="w", padx=10, pady=6)
        self.clock_label = tk.Label(
            footer,
            text="",
            bg="#081820",
            fg=COLORS["muted"],
            font=("Segoe UI", 8),
        )
        self.clock_label.grid(row=0, column=2, sticky="e", padx=12, pady=6)
        self._update_clock()

    @staticmethod
    def _card(parent: tk.Misc, title: str | None = None) -> tk.Frame:
        card = tk.Frame(
            parent,
            bg=COLORS["panel"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            bd=0,
        )
        if title:
            tk.Label(
                card,
                text=title,
                bg=COLORS["panel"],
                fg=COLORS["text"],
                font=("Segoe UI", 9, "bold"),
                anchor="w",
            ).pack(fill="x", padx=10, pady=(8, 5))
        return card

    def _navigate(self, title: str, action) -> None:
        for name, button in self.nav_buttons.items():
            button.configure(
                bg=COLORS["green_dim"] if name == title else COLORS["sidebar"],
                fg=COLORS["green"] if name == title else "#a6b5c3",
            )
        action()

    def _nav_dashboard(self) -> None:
        self._show_page("Dashboard")

    def _nav_agents(self) -> None:
        self._show_page("EA Manager")

    def _nav_simulation(self) -> None:
        self._show_page("Simulation")

    def _nav_strategy_lab(self) -> None:
        self._show_page("Strategy Lab")

    def _nav_market_data(self) -> None:
        self._show_page("Market Data")

    def _nav_learning(self) -> None:
        self._show_page("Learning")

    def _nav_journal(self) -> None:
        self._show_page("Journal")

    def _nav_positions(self) -> None:
        self._show_page("Trade Monitor")

    def _nav_risk(self) -> None:
        self._show_page("Risk Manager")

    def _nav_account(self) -> None:
        self._show_page("Account Info")

    def _nav_settings(self) -> None:
        self._show_page("Settings")

    def _nav_tools(self) -> None:
        self._open_backtest_dialog()

    def _show_page(self, title: str) -> None:
        self._stop_strategy_playback()
        previous_title = self.current_page
        previous_canvas = getattr(self, "active_page_scroll_canvas", None)
        previous_scroll_position = (
            previous_canvas.yview()[0]
            if title == previous_title and previous_canvas is not None
            else 0.0
        )
        self.active_page_scroll_canvas = None
        self.current_page = title
        self.footer_status.configure(
            text=(
                "Automation is opt-in. Orders can lose money; risk controls cannot guarantee maximum loss."
                if title == "Dashboard"
                else f"{title} · Account values update when you refresh."
            )
        )
        if title == "Dashboard":
            self.page_container.grid_remove()
            for widget in self.dashboard_widgets:
                widget.grid()
            return

        for widget in self.dashboard_widgets:
            widget.grid_remove()
        self.page_container.grid()
        for child in self.page_container.winfo_children():
            child.destroy()

        page = tk.Frame(self.page_container, bg=COLORS["background"])
        page.pack(fill="both", expand=True)
        if title == "Strategy Lab":
            page_content = page
        else:
            page_content = self._create_scrollable_page(page)
        if title == "EA Manager":
            self._build_agents_page(page_content)
        elif title == "Simulation":
            self._build_simulation_page(page_content)
        elif title == "Strategy Lab":
            self._build_strategy_lab_page(page_content)
        elif title == "Market Data":
            self._build_market_data_page(page_content)
        elif title == "Learning":
            build_learning_page(self, page_content)
        elif title == "Journal":
            build_daily_journal_page(self, page_content)
        elif title == "Trade Monitor":
            build_positions_page(self, page_content)
        elif title == "Risk Manager":
            build_risk_page(self, page_content)
        elif title == "Account Info":
            self._build_account_page(page_content)
        elif title == "Settings":
            self._build_settings_page(page_content)
        if (
            title == previous_title
            and previous_scroll_position > 0
            and self.active_page_scroll_canvas is not None
        ):
            scroll_canvas = self.active_page_scroll_canvas
            self.root.after_idle(
                lambda: scroll_canvas.yview_moveto(previous_scroll_position)
            )

    def _create_scrollable_page(self, parent: tk.Misc) -> tk.Frame:
        viewport = tk.Frame(parent, bg=COLORS["background"])
        viewport.pack(fill="both", expand=True)
        canvas = tk.Canvas(
            viewport,
            bg=COLORS["background"],
            highlightthickness=0,
            yscrollincrement=32,
        )
        scrollbar = ttk.Scrollbar(
            viewport,
            orient="vertical",
            command=canvas.yview,
        )
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        content = tk.Frame(canvas, bg=COLORS["background"])
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind(
            "<Configure>",
            lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(window_id, width=event.width),
        )
        self.active_page_scroll_canvas = canvas
        return content

    def _on_page_mousewheel(self, event: tk.Event) -> str | None:
        if not event.delta:
            return None
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
        except tk.TclError:
            return None
        target_scroll: Callable[[int, str], object] | None = None
        in_page = False
        while widget is not None:
            if widget is self.page_container:
                in_page = True
                break
            yview = getattr(widget, "yview", None)
            yview_scroll = getattr(widget, "yview_scroll", None)
            if callable(yview) and callable(yview_scroll):
                try:
                    view_range = yview()
                except tk.TclError:
                    view_range = ()
                if (
                    not isinstance(view_range, tuple)
                    or len(view_range) != 2
                    or not all(
                        isinstance(value, (int, float))
                        for value in view_range
                    )
                ):
                    widget = getattr(widget, "master", None)
                    continue
                first, last = view_range
                can_scroll = (
                    (event.delta > 0 and first > 0)
                    or (event.delta < 0 and last < 1)
                )
                if can_scroll and target_scroll is None:
                    target_scroll = yview_scroll
            widget = getattr(widget, "master", None)
        if not in_page:
            return None
        units = max(1, round(abs(event.delta) / 40))
        direction = -units if event.delta > 0 else units
        if target_scroll is not None:
            target_scroll(direction, "units")
        elif self.active_page_scroll_canvas is not None:
            self.active_page_scroll_canvas.yview_scroll(direction, "units")
        else:
            return None
        return "break"

    def _page_title(self, parent: tk.Misc, title: str, subtitle: str) -> None:
        tk.Label(
            parent,
            text=title,
            bg=COLORS["background"],
            fg=COLORS["text"],
            font=("Segoe UI", 16, "bold"),
        ).pack(anchor="w", pady=(6, 2))
        tk.Label(
            parent,
            text=subtitle,
            bg=COLORS["background"],
            fg=COLORS["muted"],
            font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(0, 10))

    def _build_agents_page(self, parent: tk.Misc) -> None:
        self._page_title(
            parent,
            "EA Manager",
            "Pair research and a local strategy/evidence/risk committee; final execution remains gated.",
        )
        toolbar = tk.Frame(parent, bg=COLORS["background"])
        toolbar.pack(fill="x", pady=(0, 8))
        ttk.Button(toolbar, text="Refresh agents", command=self.refresh).pack(side="left")
        ttk.Button(toolbar, text="Start EA", command=self.start_auto).pack(side="left", padx=6)
        ttk.Button(toolbar, text="Stop", command=self.stop_auto).pack(side="left")

        reports = {
            report.analysis.symbol: report
            for report in self.last_cycle.reports
        } if self.last_cycle else {}
        grid = tk.Frame(parent, bg=COLORS["background"])
        grid.pack(fill="both", expand=True)
        for column in range(2):
            grid.grid_columnconfigure(column, weight=1, uniform="agent")
        for index, symbol in enumerate(("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")):
            report = reports.get(symbol)
            card = self._card(grid, f"{symbol}  ·  PAIR AGENT")
            card.grid(row=index // 2, column=index % 2, sticky="nsew", padx=4, pady=4)
            if report is None:
                detail = "No analysis yet. Refresh to load market data and agent decisions."
            else:
                analysis = report.analysis
                challenge = report.challenge
                detail = (
                    f"Signal: {analysis.signal}   |   Review: {challenge.verdict}\n"
                    f"Timeframes: {' · '.join(analysis.timeframe_status) or 'Unavailable'}\n"
                    f"Research: {analysis.reason}\n"
                    f"Memory critic: {report.memory_review.message}\n"
                    f"Agent committee: {report.agent_verdict.rationale}\n"
                    f"Local LLM shadow review: {report.llm_advisory.display_summary or report.llm_advisory.status}"
                    + (
                        f" | Cautions: {'; '.join(report.llm_advisory.cautions)}"
                        if report.llm_advisory.cautions
                        else ""
                    )
                    + "\n"
                    f"Challenge: {'; '.join(challenge.reasons) or 'Checks passed.'}\n"
                    f"Action: {report.action}\n"
                    f"Scenario: {report.simulation.message}"
                )
            tk.Label(
                card,
                text=detail,
                bg=COLORS["panel"],
                fg=COLORS["text"],
                justify="left",
                anchor="nw",
                wraplength=500,
                font=("Segoe UI", 9),
            ).pack(fill="both", expand=True, padx=12, pady=(2, 12))

        news = tk.Frame(parent, bg=COLORS["background"])
        news.pack(fill="x", pady=(8, 0))
        for title, status in (
            ("NEWS", self.news_status.get()),
            ("FINANCECALENDAR", self.calendar_status.get()),
        ):
            card = self._card(news, title)
            card.pack(side="left", fill="both", expand=True, padx=4)
            tk.Label(
                card,
                text=status,
                bg=COLORS["panel"],
                fg=COLORS["muted"],
                justify="left",
                anchor="w",
                wraplength=480,
                font=("Segoe UI", 9),
            ).pack(fill="x", padx=10, pady=(2, 10))

    def _build_simulation_page(self, parent: tk.Misc) -> None:
        self._page_title(
            parent,
            "Simulation",
            "Review the current route, historical scenario results, and news/calendar context for each pair.",
        )
        toolbar = tk.Frame(parent, bg=COLORS["background"])
        toolbar.pack(fill="x", pady=(0, 8))
        ttk.Button(toolbar, text="Refresh simulation", command=self.refresh).pack(side="left")

        tk.Label(
            parent,
            text=(
                "This is evidence and historical scenario analysis, not a forecast. "
                "The historical test uses H1 bullish SMA crossovers with ATR stops and a 2R target; "
                "it does not simulate the live multi-timeframe entry rules, short trades, or event-driven price moves. "
                "The challenger uses news and calendar data to block or allow entries; those feeds do not predict price."
            ),
            bg=COLORS["panel"],
            fg=COLORS["yellow"],
            justify="left",
            anchor="w",
            wraplength=980,
            font=("Segoe UI", 9),
            padx=12,
            pady=10,
        ).pack(fill="x", pady=(0, 8))

        cycle = self.last_cycle
        news_status = cycle.news_status if cycle else self.news_status.get()
        calendar_status = cycle.calendar_status if cycle else self.calendar_status.get()
        tk.Label(
            parent,
            text=f"News feed: {news_status}\nCalendar feed: {calendar_status}",
            bg=COLORS["panel_alt"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=980,
            font=("Segoe UI", 8),
            padx=10,
            pady=6,
        ).pack(fill="x", pady=(0, 6))

        reports = {
            report.analysis.symbol: report
            for report in cycle.reports
        } if cycle else {}

        # === Projected trade path charts ===
        chart_grid = tk.Frame(parent, bg=COLORS["background"])
        chart_grid.pack(fill="x", pady=(0, 8))
        for column in range(2):
            chart_grid.grid_columnconfigure(column, weight=1, uniform="simchart")
        for index, symbol in enumerate(("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")):
            report = reports.get(symbol)
            card = self._card(chart_grid, f"{symbol}  ·  PROJECTED TRADE PATH")
            card.grid(
                row=index // 2,
                column=index % 2,
                sticky="nsew",
                padx=4,
                pady=4,
            )
            self._render_projection_chart(card, report)

        # === Route analysis table ===
        tk.Label(
            parent,
            text="ROUTE ANALYSIS",
            bg=COLORS["background"],
            fg=COLORS["text"],
            anchor="w",
            font=("Segoe UI", 10, "bold"),
        ).pack(fill="x", padx=0, pady=(10, 4))

        grid = tk.Frame(parent, bg=COLORS["background"])
        grid.pack(fill="both", expand=True)
        for column in range(2):
            grid.grid_columnconfigure(column, weight=1, uniform="simulation")
        for index, symbol in enumerate(("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")):
            report = reports.get(symbol)
            card = self._card(grid, f"{symbol}  ·  ROUTE ANALYSIS")
            card.grid(
                row=index // 2,
                column=index % 2,
                sticky="nsew",
                padx=4,
                pady=4,
            )
            if report is None or cycle is None:
                detail = "No simulation data yet. Refresh to load market data and analysis."
            else:
                analysis = report.analysis
                snapshot = report.snapshot
                tp = report.trade_projection
                getattr(report, 'trader_decision', None)
                challenge = report.challenge
                agent_verdict = getattr(report, 'agent_verdict', None)
                memory_review = getattr(report, 'memory_review', None)
                llm_advisory = getattr(report, 'llm_advisory', None)
                if analysis.signal == "BUY":
                    reference_price = snapshot.ask
                elif analysis.signal == "SELL":
                    reference_price = snapshot.bid
                else:
                    reference_price = None
                planned_levels = "Not available without a valid signal, quote, and ATR stop."
                if (
                    analysis.signal in {"BUY", "SELL"}
                    and reference_price is not None
                    and analysis.stop_distance is not None
                    and snapshot.digits is not None
                ):
                    try:
                        reward_risk = float(self.reward_risk.get())
                    except ValueError:
                        reward_risk = 0
                    if 1 <= reward_risk <= 5:
                        sign = 1 if analysis.signal == "BUY" else -1
                        stop = round(
                            reference_price - sign * analysis.stop_distance,
                            snapshot.digits,
                        )
                        target = round(
                            reference_price
                            + sign * analysis.stop_distance * reward_risk,
                            snapshot.digits,
                        )
                        planned_levels = (
                            f"Indicative entry {reference_price:g} · SL {stop:g} · "
                            f"TP {target:g} · {reward_risk:g}R"
                        )
                events = relevant_high_impact_events(
                    symbol,
                    cycle.calendar_events,
                )
                event_text = (
                    "; ".join(
                        f"{event.country} {event.event}"
                        + (
                            " (all day UTC)"
                            if event.all_day
                            else " (within entry filter window)"
                        )
                        for event in events
                    )
                    or "No relevant high-impact event in the current filter window."
                )
                headline_text = (
                    "; ".join(item.headline for item in report.matched_news)
                    or "No recent pair-matched headlines."
                )
                history = report.simulation
                projection_line = ""
                if tp:
                    (
                        COLORS["green"]
                        if tp.outcome == "WIN"
                        else COLORS["red"]
                        if tp.outcome == "LOSS"
                        else COLORS["muted"]
                    )
                    projection_line = (
                        f"\nProjected outcome: {tp.outcome} · {tp.net_r:+.2f}R · "
                        f"MFE {tp.max_favorable_r:+.2f}R · MAE {tp.max_adverse_r:+.2f}R"
                    )
                    if tp.time_to_target_seconds is not None:
                        projection_line += (
                            f" · Target in {tp.time_to_target_seconds // 60}m "
                            f"{tp.time_to_target_seconds % 60}s"
                        )
                    if tp.alternative_exits:
                        projection_line += (
                            f" · Alt: {'; '.join(tp.alternative_exits)}"
                        )
                detail = (
                    f"Strategy: {STRATEGY_LABELS.get(analysis.strategy_id, analysis.strategy_id)}\n"
                    f"Current route: {analysis.signal} · {challenge.verdict}\n"
                    f"Decision rationale: {analysis.reason}\n"
                    f"Memory critic: {getattr(memory_review, 'message', 'N/A')}\n"
                    f"Agent committee: {getattr(agent_verdict, 'rationale', 'N/A')[:80]}\n"
                    f"Local LLM shadow review: {getattr(llm_advisory, 'display_summary', getattr(llm_advisory, 'status', 'N/A'))}"
                    + (
                        f" | Cautions: {'; '.join(getattr(llm_advisory, 'cautions', ()))}"
                        if getattr(llm_advisory, 'cautions', None)
                        else ""
                    )
                    + "\n"
                    f"Timeframes: {' · '.join(analysis.timeframe_status) or 'Unavailable'}\n"
                    f"Decision checks: {'; '.join(challenge.reasons) or 'No blockers reported.'}\n"
                    f"Entry check/action: {report.action}\n"
                    f"Indicative order levels: {planned_levels}"
                    + projection_line
                    + f"\nHistorical H1 scenario: {history.trades} trades · {history.wins} wins · "
                    f"{history.losses} losses · {history.net_r:+g}R\n"
                    f"Scenario limits: {history.message}\n"
                    f"Matched news: {headline_text}\n"
                    f"Calendar: {event_text}"
                )
            tk.Label(
                card,
                text=detail,
                bg=COLORS["panel"],
                fg=COLORS["text"],
                justify="left",
                anchor="nw",
                wraplength=470,
                font=("Segoe UI", 9),
            ).pack(fill="both", expand=True, padx=12, pady=(2, 12))

        # === Trade log & learning ===
        self._build_trade_log_panel(parent)

    def _render_projection_chart(self, card: tk.Misc, report) -> None:
        """Draw a small sparkline chart showing projected trade path."""
        import tkinter as tk

        tp = report.trade_projection if report else None
        canvas = tk.Canvas(
            card,
            width=440,
            height=120,
            bg=COLORS["panel"],
            highlightthickness=0,
        )
        canvas.pack(fill="x", padx=10, pady=(8, 10))

        if not tp:
            canvas.create_text(
                220,
                60,
                text="No projected trade path",
                fill=COLORS["muted"],
                font=("Segoe UI", 9),
            )
            return

        # Draw zero line, entry, stop, target
        path = tp.path
        if not path:
            canvas.create_text(
                220,
                60,
                text="No path data",
                fill=COLORS["muted"],
                font=("Segoe UI", 9),
            )
            return

        # Normalize R values for vertical positioning
        r_values = [p.move_r for p in path]
        min_r = min(0.0, min(r_values), tp.max_adverse_r * -1 if tp.max_adverse_r else 0)
        max_r = max(0.0, max(r_values), tp.max_favorable_r)
        r_range = max_r - min_r if max_r != min_r else 1.0

        canvas_width = 440
        canvas_height = 120
        zero_y = canvas_height - (0.0 - min_r) / r_range * (canvas_height - 40) - 20
        entry_x = 40
        stop_y = canvas_height - (-1.0 - min_r) / r_range * (canvas_height - 40) - 20
        target_y = canvas_height - (tp.reward_risk - min_r) / r_range * (canvas_height - 40) - 20

        # Draw horizontal reference lines
        canvas.create_line(30, zero_y, canvas_width - 10, zero_y, fill="#3a3a3a", dash=(2, 2))
        canvas.create_text(15, zero_y - 8, text="0R", fill=COLORS["muted"], font=("Segoo UI", 7), anchor="e")
        canvas.create_line(30, stop_y, canvas_width - 10, stop_y, fill=COLORS["red"], dash=(2, 2))
        canvas.create_text(15, stop_y - 8, text="-1R (SL)", fill=COLORS["red"], font=("Segoo UI", 7), anchor="e")
        canvas.create_line(30, target_y, canvas_width - 10, target_y, fill=COLORS["green"], dash=(2, 2))
        canvas.create_text(15, target_y - 8, text=f"+{tp.reward_risk:g}R (TP)", fill=COLORS["green"], font=("Segoo UI", 7), anchor="e")

        # Draw path
        points = []
        for i, p in enumerate(path):
            x = entry_x + (i / max(len(path) - 1, 1)) * (canvas_width - 50)
            y = canvas_height - (p.move_r - min_r) / r_range * (canvas_height - 40) - 20
            points.append((x, y))

        if len(points) >= 2:
            canvas.create_line(points, fill=COLORS["blue"], width=2, smooth=True)

        # Draw entry point
        canvas.create_oval(
            entry_x - 4, zero_y - 4, entry_x + 4, zero_y + 4,
            fill=COLORS["yellow"], outline=COLORS["text"],
        )
        canvas.create_text(entry_x, zero_y - 12, text="ENTRY", fill=COLORS["yellow"], font=("Segoo UI", 7), anchor="s")

        # Outcome label
        outcome_color = (
            COLORS["green"] if tp.outcome == "WIN" else COLORS["red"] if tp.outcome == "LOSS" else COLORS["muted"]
        )
        canvas.create_text(
            canvas_width - 10, 15,
            text=f"{tp.outcome} {tp.net_r:+.2f}R",
            fill=outcome_color,
            font=("Segoe UI", 9, "bold"),
            anchor="e",
        )
        canvas.create_text(
            canvas_width - 10, 30,
            text=f"{tp.strategy_label}",
            fill=COLORS["muted"],
            font=("Segoe UI", 7),
            anchor="e",
        )

    def _build_trade_log_panel(self, parent: tk.Misc) -> None:
        """Build the trade log and learning panel at the bottom of Simulation."""
        import tkinter as tk
        from tkinter import ttk

        log_card = self._card(parent, "TRADE LOG & LEARNING")
        log_card.pack(fill="both", expand=True, pady=(10, 0))

        # Notebook for log / lessons / learned setups
        notebook = ttk.Notebook(log_card)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)

        # --- Trade Log tab ---
        log_tab = tk.Frame(notebook, bg=COLORS["panel"])
        notebook.add(log_tab, text="Trade Log")

        columns = ("time", "symbol", "side", "strategy", "outcome", "net_r", "projected_r", "lesson")
        self.trade_log_tree = ttk.Treeview(
            log_tab,
            columns=columns,
            show="headings",
            height=6,
        )
        widths = {"time": 150, "symbol": 70, "side": 50, "strategy": 120, "outcome": 70, "net_r": 70, "projected_r": 80, "lesson": 300}
        for col in columns:
            self.trade_log_tree.heading(col, text=col.upper())
            self.trade_log_tree.column(col, width=widths.get(col, 100), anchor="w")
        self.trade_log_tree.pack(fill="both", expand=True, padx=6, pady=6)

        # Populate from learned setups
        store = self.coordinator.learned_setups
        for setup in store.recent(20):
            self.trade_log_tree.insert(
                "", "end", values=(
                    __import__("datetime").datetime.fromtimestamp(setup.created_at).strftime("%Y-%m-%d %H:%M"),
                    setup.symbol,
                    setup.side,
                    setup.strategy_label,
                    setup.outcome,
                    f"{setup.actual_net_r:+.2f}R",
                    f"{setup.projected_net_r:+.2f}R",
                    (setup.improvement_note[:80] + "…") if len(setup.improvement_note) > 80 else setup.improvement_note,
                )
            )

        # --- Lessons Learned tab ---
        lessons_tab = tk.Frame(notebook, bg=COLORS["panel"])
        notebook.add(lessons_tab, text="Lessons Learned")

        self.lessons_text = tk.Text(
            lessons_tab,
            bg=COLORS["panel"],
            fg=COLORS["text"],
            wrap="word",
            font=("Segoe UI", 9),
            height=10,
        )
        self.lessons_text.pack(fill="both", expand=True, padx=6, pady=6)

        lessons = []
        for setup in store.recent(20):
            if setup.lessons_learned:
                lessons.append(f"[{setup.symbol} {setup.side} · {setup.strategy_label}]")
                for lesson in setup.lessons_learned:
                    lessons.append(f"  • {lesson}")
                lessons.append("")
        if lessons:
            self.lessons_text.insert("1.0", "\n".join(lessons))
        else:
            self.lessons_text.insert("1.0", "No lessons learned yet. Complete some trades to generate reviews.")
        self.lessons_text.configure(state="disabled")

        # --- Learned Setups tab ---
        setups_tab = tk.Frame(notebook, bg=COLORS["panel"])
        notebook.add(setups_tab, text="Learned Setups")

        setup_columns = ("symbol", "side", "strategy", "outcome", "net_r", "mfe", "mae", "source")
        self.setups_tree = ttk.Treeview(
            setups_tab,
            columns=setup_columns,
            show="headings",
            height=8,
        )
        setup_widths = {"symbol": 70, "side": 50, "strategy": 120, "outcome": 70, "net_r": 70, "mfe": 60, "mae": 60, "source": 80}
        for col in setup_columns:
            self.setups_tree.heading(col, text=col.upper())
            self.setups_tree.column(col, width=setup_widths.get(col, 100), anchor="w")
        self.setups_tree.pack(fill="both", expand=True, padx=6, pady=6)

        for setup in store.recent(30):
            self.setups_tree.insert(
                "", "end", values=(
                    setup.symbol,
                    setup.side,
                    setup.strategy_label,
                    setup.outcome,
                    f"{setup.actual_net_r:+.2f}R",
                    f"{setup.mfe_r:+.2f}R" if setup.mfe_r is not None else "—",
                    f"{setup.mae_r:+.2f}R" if setup.mae_r is not None else "—",
                    setup.source,
                )
            )

        # --- Blocked Trades tab ---
        blocked_tab = tk.Frame(notebook, bg=COLORS["panel"])
        notebook.add(blocked_tab, text="Blocked Trades")

        blocked_columns = ("time", "symbol", "side", "strategy", "blocker", "confluence", "reason")
        self.blocked_tree = ttk.Treeview(
            blocked_tab,
            columns=blocked_columns,
            show="headings",
            height=8,
        )
        blocked_widths = {"time": 150, "symbol": 70, "side": 50, "strategy": 100, "blocker": 80, "confluence": 80, "reason": 300}
        for col in blocked_columns:
            self.blocked_tree.heading(col, text=col.upper())
            self.blocked_tree.column(col, width=blocked_widths.get(col, 100), anchor="w")
        self.blocked_tree.pack(fill="both", expand=True, padx=6, pady=6)

        # Populate from blocked trades store
        blocked_store = self.coordinator.blocked_trades
        for block in blocked_store.recent(30):
            confl = f"{block.confluence_score:.2f}" if block.confluence_score is not None else "—"
            reason = (block.block_reasons[0][:100] + "…") if block.block_reasons and len(block.block_reasons[0]) > 100 else (block.block_reasons[0] if block.block_reasons else "—")
            self.blocked_tree.insert(
                "", "end", values=(
                    __import__("datetime").datetime.fromtimestamp(block.timestamp).strftime("%Y-%m-%d %H:%M"),
                    block.symbol,
                    block.side,
                    block.strategy_id,
                    block.blocked_by,
                    confl,
                    reason,
                )
            )



    def _build_strategy_lab_page(self, parent: tk.Misc) -> None:
        viewport = tk.Frame(parent, bg=COLORS["background"])
        viewport.pack(fill="both", expand=True)
        scroll_canvas = tk.Canvas(
            viewport,
            bg=COLORS["background"],
            highlightthickness=0,
        )
        scrollbar = ttk.Scrollbar(
            viewport,
            orient="vertical",
            command=scroll_canvas.yview,
        )
        scroll_canvas.configure(yscrollcommand=scrollbar.set)
        scroll_canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        page_body = tk.Frame(scroll_canvas, bg=COLORS["background"])
        body_window = scroll_canvas.create_window(
            (0, 0), window=page_body, anchor="nw"
        )
        page_body.bind(
            "<Configure>",
            lambda _event: scroll_canvas.configure(
                scrollregion=scroll_canvas.bbox("all")
            ),
        )
        scroll_canvas.bind(
            "<Configure>",
            lambda event: scroll_canvas.itemconfigure(body_window, width=event.width),
        )
        parent = page_body
        self._page_title(
            parent,
            "Strategy Lab",
            "Chronological out-of-sample validation, replay, and supervised demo forward testing.",
        )
        selection_card = self._card(parent, "PER-PAIR STRATEGY LIBRARY")
        selection_card.pack(fill="x", pady=(0, 7))
        selection_controls = tk.Frame(selection_card, bg=COLORS["panel"])
        selection_controls.pack(fill="x", padx=9, pady=(7, 4))
        ttk.Button(
            selection_controls,
            text="Evaluate all candidates",
            command=self._start_strategy_sweep,
            style="Primary.TButton",
        ).pack(side="left")
        ttk.Label(selection_controls, text="Live approval").pack(
            side="left", padx=(12, 4)
        )
        self.strategy_approval_combo = ttk.Combobox(
            selection_controls,
            textvariable=self.strategy_approval_choice,
            values=tuple(self.strategy_candidate_ids_by_label),
            state="readonly",
            width=37,
        )
        self.strategy_approval_combo.pack(side="left", padx=(0, 5))
        ttk.Button(
            selection_controls,
            text="Approve selected for live",
            command=self._approve_strategy_for_live,
        ).pack(side="left")
        self.strategy_sweep_status_label = tk.Label(
            selection_card,
            textvariable=self.strategy_sweep_status,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
            justify="left",
            wraplength=1100,
            font=("Segoe UI", 8),
        )
        self.strategy_sweep_status_label.pack(fill="x", padx=10, pady=(2, 5))
        self.strategy_candidate_table = ttk.Treeview(
            selection_card,
            columns=("walk", "folds", "expectancy", "drawdown", "holdout", "status"),
            show="tree headings",
            height=5,
        )
        self.strategy_candidate_table.heading("#0", text="Fixed strategy")
        self.strategy_candidate_table.column("#0", width=230, anchor="w")
        for key, title, width in (
            ("walk", "WF trades", 82),
            ("folds", "Positive folds", 95),
            ("expectancy", "Expectancy / trade", 112),
            ("drawdown", "Max fold DD", 90),
            ("holdout", "Holdout diagnostic", 135),
            ("status", "Evidence / status", 360),
        ):
            self.strategy_candidate_table.heading(key, text=title)
            self.strategy_candidate_table.column(key, width=width, anchor="w")
        self.strategy_candidate_table.pack(fill="x", padx=8, pady=(0, 5))
        self.strategy_account_status = tk.Label(
            selection_card,
            text="Demo can use a qualified recommendation automatically. Live requires explicit per-pair approval.",
            bg=COLORS["panel"],
            fg=COLORS["yellow"],
            anchor="w",
            justify="left",
            wraplength=1100,
            font=("Segoe UI", 8),
        )
        self.strategy_account_status.pack(fill="x", padx=10, pady=(0, 8))
        self.strategy_symbol.trace_add(
            "write", lambda *_args: self._render_strategy_selection()
        )
        controls = tk.Frame(parent, bg=COLORS["background"])
        controls.pack(fill="x", pady=(0, 7))
        ttk.Label(controls, text="Symbol").pack(side="left", padx=(0, 5))
        ttk.Combobox(
            controls,
            textvariable=self.strategy_symbol,
            values=("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"),
            state="readonly",
            width=10,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            controls,
            text="Run historical validation",
            command=self._start_strategy_lab,
            style="Primary.TButton",
        ).pack(side="left")
        self.strategy_report_button = ttk.Button(
            controls,
            text="Full report",
            command=self._show_strategy_report,
            state="disabled",
        )
        self.strategy_report_button.pack(side="left", padx=5)
        tk.Label(
            controls,
            textvariable=self.strategy_status,
            bg=COLORS["background"],
            fg=COLORS["muted"],
            anchor="e",
        ).pack(side="right", fill="x", expand=True, padx=(8, 0))

        report_card = self._card(parent, "OUT-OF-SAMPLE RESULTS")
        report_card.pack(fill="x", pady=(0, 6))
        self.strategy_summary = tk.Label(
            report_card,
            text="Run a test to view train, holdout, and walk-forward metrics.",
            bg=COLORS["panel"],
            fg=COLORS["text"],
            justify="left",
            anchor="w",
            font=("Segoe UI", 9),
        )
        self.strategy_summary.pack(fill="x", padx=10, pady=(3, 5))
        self.strategy_warning = tk.Label(
            report_card,
            text="Historical results are not forecasts. The test sends no orders.",
            bg=COLORS["panel"],
            fg=COLORS["yellow"],
            justify="left",
            anchor="w",
            wraplength=1050,
            font=("Segoe UI", 8),
        )
        self.strategy_warning.pack(fill="x", padx=10, pady=(0, 7))

        replay_card = self._card(parent, "HOLDOUT PLAYBACK · M5")
        replay_card.pack(fill="both", expand=True, pady=(0, 6))
        self.strategy_replay = tk.Canvas(
            replay_card,
            bg="#080f16",
            highlightthickness=0,
            height=190,
        )
        self.strategy_replay.pack(fill="both", expand=True, padx=7, pady=(5, 2))
        self.strategy_replay.bind(
            "<Configure>", lambda _event: self._draw_strategy_replay()
        )
        replay_controls = tk.Frame(replay_card, bg=COLORS["panel"])
        replay_controls.pack(fill="x", padx=9, pady=(0, 5))
        self.strategy_play_button = ttk.Button(
            replay_controls,
            text="Play",
            command=self._toggle_strategy_playback,
        )
        self.strategy_play_button.pack(side="left", padx=(0, 8))
        self.strategy_playback_scale = ttk.Scale(
            replay_controls,
            from_=0,
            to=1,
            orient="horizontal",
            command=self._on_strategy_playback,
        )
        self.strategy_playback_scale.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.strategy_playback_label = tk.Label(
            replay_controls,
            text="No playback data",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            width=32,
            anchor="e",
            font=("Segoe UI", 8),
        )
        self.strategy_playback_label.pack(side="right")

        trades_card = self._card(parent, "HOLDOUT TRADES · APPROXIMATE SIZING")
        trades_card.pack(fill="x", pady=(0, 6))
        self.strategy_trades = ttk.Treeview(
            trades_card,
            columns=("entry", "exit", "side", "lots", "net_r", "pnl", "reason"),
            show="headings",
            height=4,
        )
        for key, title, width in (
            ("entry", "Entry · UTC", 125),
            ("exit", "Exit · UTC", 125),
            ("side", "Side", 48),
            ("lots", "Est. lots", 70),
            ("net_r", "Net R", 65),
            ("pnl", "Est. P/L", 85),
            ("reason", "Exit reason", 190),
        ):
            self.strategy_trades.heading(key, text=title)
            self.strategy_trades.column(key, width=width, minwidth=42, anchor="center")
        self.strategy_trades.pack(fill="x", padx=7, pady=(0, 6))
        self.strategy_trades.bind(
            "<<TreeviewSelect>>", lambda _event: self._select_strategy_trade()
        )

        forward_card = self._card(parent, "FORWARD TEST · MT5 DEMO ONLY")
        forward_card.pack(fill="x")
        forward_toolbar = tk.Frame(forward_card, bg=COLORS["panel"])
        forward_toolbar.pack(fill="x", padx=9, pady=(6, 3))
        self.forward_test_button = ttk.Button(
            forward_toolbar,
            text="Start demo forward test",
            command=self._toggle_demo_forward_test,
            style="Primary.TButton",
        )
        self.forward_test_button.pack(side="left")
        ttk.Button(
            forward_toolbar,
            text="Stop",
            command=self.stop_auto,
        ).pack(side="left", padx=5)
        tk.Label(
            forward_toolbar,
            textvariable=self.forward_test_status,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
        ).pack(side="left", fill="x", expand=True, padx=(7, 0))
        tables = tk.Frame(forward_card, bg=COLORS["panel"])
        tables.pack(fill="x", padx=7, pady=(0, 7))
        tables.grid_columnconfigure(0, weight=1)
        tables.grid_columnconfigure(1, weight=1)
        self.forward_positions = ttk.Treeview(
            tables,
            columns=("symbol", "side", "volume", "pnl"),
            show="headings",
            height=3,
        )
        for key, title, width in (
            ("symbol", "Open pair", 90),
            ("side", "Side", 55),
            ("volume", "Lots", 70),
            ("pnl", "Floating P/L", 100),
        ):
            self.forward_positions.heading(key, text=title)
            self.forward_positions.column(key, width=width, anchor="center")
        self.forward_positions.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.forward_deals = ttk.Treeview(
            tables,
            columns=("time", "symbol", "side", "volume", "pnl"),
            show="headings",
            height=3,
        )
        for key, title, width in (
            ("time", "Recent · UTC", 125),
            ("symbol", "Pair", 65),
            ("side", "Side", 50),
            ("volume", "Lots", 60),
            ("pnl", "Net P/L", 80),
        ):
            self.forward_deals.heading(key, text=title)
            self.forward_deals.column(key, width=width, anchor="center")
        self.forward_deals.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self._render_strategy_lab()
        self._render_strategy_selection()

    def _build_market_data_page(self, parent: tk.Misc) -> None:
        self._page_title(
            parent,
            "Market Data · CFTC positioning",
            "Read-only weekly currency-futures positioning via LuxAlgo Market Trackers public dumps.",
        )
        toolbar = tk.Frame(parent, bg=COLORS["background"])
        toolbar.pack(fill="x", pady=(0, 7))
        ttk.Button(
            toolbar,
            text="Refresh public data",
            command=self._load_market_tracker_data,
        ).pack(side="left")
        tk.Label(
            toolbar,
            textvariable=self.market_tracker_status,
            bg=COLORS["background"],
            fg=COLORS["muted"],
            anchor="e",
        ).pack(side="right", fill="x", expand=True, padx=(8, 0))
        warning = self._card(parent, "CONTEXT ONLY · NOT A TRADE SIGNAL")
        warning.pack(fill="x", pady=(0, 7))
        tk.Label(
            warning,
            text=(
                "CFTC futures positioning is weekly and may lag spot FX. These figures are "
                "research context only; they never authorize, size, or block an order."
            ),
            bg=COLORS["panel"],
            fg=COLORS["yellow"],
            justify="left",
            anchor="w",
            wraplength=1050,
        ).pack(fill="x", padx=10, pady=(3, 8))
        card = self._card(parent, "LATEST AVAILABLE CURRENCY FUTURES")
        card.pack(fill="both", expand=True)
        self.market_tracker_table = ttk.Treeview(
            card,
            columns=("date", "currency", "net", "long", "short", "oi_pct", "market"),
            show="headings",
            height=14,
        )
        for key, title, width in (
            ("date", "Report date", 105),
            ("currency", "Currency", 75),
            ("net", "Non-commercial net", 125),
            ("long", "Long", 95),
            ("short", "Short", 95),
            ("oi_pct", "Net · % OI", 90),
            ("market", "CFTC market", 400),
        ):
            self.market_tracker_table.heading(key, text=title)
            self.market_tracker_table.column(key, width=width, minwidth=55, anchor="center")
        self.market_tracker_table.pack(fill="both", expand=True, padx=7, pady=(0, 5))
        self.market_tracker_table.bind(
            "<Double-1>", lambda _event: self._open_selected_market_source()
        )
        tk.Label(
            card,
            text="Double-click a row to open its published CFTC source record.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
            font=("Segoe UI", 8),
        ).pack(fill="x", padx=9, pady=(0, 7))
        self._render_market_tracker_data()

    def _strategy_sweep_settings(self) -> tuple[int, float, float, float, BacktestCosts]:
        bars = int(self.backtest_bars.get())
        if not 1_000 <= bars <= 100_000:
            raise ValueError("Historical M5 bar count must be between 1,000 and 100,000.")
        reward_risk = float(self.reward_risk.get())
        starting_equity = float(self.backtest_starting_equity.get())
        risk_percent = float(self.risk_percent.get())
        costs = BacktestCosts(
            commission_per_lot_round_turn=float(self.backtest_commission.get()),
            slippage_points_per_side=float(self.backtest_slippage.get()),
            swap_long_per_lot_night=float(self.backtest_swap_long.get()),
            swap_short_per_lot_night=float(self.backtest_swap_short.get()),
        )
        costs.validate()
        if not 1 <= reward_risk <= 5:
            raise ValueError("Target reward/risk ratio must be from 1:1 through 1:5.")
        if not math.isfinite(starting_equity) or starting_equity <= 0:
            raise ValueError("Starting equity must be a positive number.")
        if not math.isfinite(risk_percent) or not 0 < risk_percent <= 2:
            raise ValueError("Risk per trade must be above 0% and no higher than 2%.")
        return bars, reward_risk, starting_equity, risk_percent, costs

    def _start_strategy_sweep(self) -> None:
        if self.strategy_sweep_busy:
            messagebox.showinfo(
                "Candidate evaluation unavailable",
                "Wait for the current protected account operation or candidate evaluation to finish.",
                parent=self.root,
            )
            return
        symbol = self.strategy_symbol.get()
        if symbol not in {"EURUSD", "GBPUSD", "USDJPY", "XAUUSD"}:
            messagebox.showerror(
                "Invalid symbol", "Select one of the supported symbols.", parent=self.root
            )
            return
        try:
            settings = self._strategy_sweep_settings()
        except ValueError as error:
            messagebox.showerror("Invalid candidate settings", str(error), parent=self.root)
            return
        account_login = (
            self.last_cycle.account.login
            if self.last_cycle is not None
            else None
        )
        auto_select_demo = (
            self.last_cycle is not None and self.last_cycle.account.is_demo
        )
        self._launch_strategy_sweep(
            (symbol,),
            settings,
            account_login=account_login,
            auto_select_demo=auto_select_demo,
        )

    def _launch_strategy_sweep(
        self,
        symbols: tuple[str, ...],
        settings: tuple[int, float, float, float, BacktestCosts],
        *,
        account_login: int | None = None,
        auto_select_demo: bool = False,
        allow_llm_review: bool = True,
    ) -> None:
        if self.strategy_sweep_busy:
            return
        auto_select_demo = auto_select_demo and self.stop_event.is_set()
        bars, reward_risk, starting_equity, risk_percent, costs = settings
        self.strategy_sweep_busy = True
        self._mark_background_task_started(
            "strategy_sweep",
            f"Strategy evaluation ({', '.join(symbols)})",
        )
        selection_note = (
            "A qualified demo selection may be applied."
            if auto_select_demo
            else "Active strategy selection will not change during this evaluation."
        )
        self.strategy_sweep_status.set(
            f"Comparing {len(STRATEGY_CANDIDATES)} fixed candidates for "
            f"{', '.join(symbols)} alongside other desk tasks. {selection_note} "
            "This read-only process sends no orders."
        )

        def work() -> None:
            results: list[StrategySweepResult] = []
            failures: list[str] = []
            for symbol in symbols:
                try:
                    results.append(
                        self.coordinator.run_strategy_sweep(
                            symbol,
                            reward_risk=reward_risk,
                            costs=costs,
                            bars=bars,
                            starting_equity=starting_equity,
                            risk_percent=risk_percent,
                            account_login=account_login,
                            auto_select_demo=auto_select_demo,
                            allow_llm_review=allow_llm_review,
                        )
                    )
                except Exception as error:
                    failures.append(f"{symbol}: {error}")
            self.events.put(("strategy_sweep", tuple(results)))
            if failures:
                self.events.put(
                    (
                        "strategy_sweep_error",
                        RuntimeError(
                            "Some candidate evaluations failed: "
                            + " | ".join(failures)
                            + (" Successful pair results were saved." if results else ""),
                        ),
                    )
                )

        try:
            threading.Thread(
                target=work,
                name="desk-strategy-sweep",
                daemon=True,
            ).start()
        except RuntimeError as error:
            self.strategy_sweep_busy = False
            self._mark_background_task_finished("strategy_sweep", error)
            self.strategy_sweep_status.set(f"Candidate evaluation could not start: {error}")

    def _approve_strategy_for_live(self) -> None:
        if self.busy or not self.stop_event.is_set() or self.auto_after_id is not None:
            messagebox.showinfo(
                "Stop automation first",
                "Stop automation before changing the approved live strategy.",
                parent=self.root,
            )
            return
        symbol = self.strategy_symbol.get()
        account = self.last_cycle.account if self.last_cycle is not None else None
        if account is None or account.login is None or not account.is_real:
            messagebox.showerror(
                "Verified live account required",
                "Refresh with the intended live MT5 account connected before approving a strategy. "
                "Approval is bound to that account and does not authorize orders.",
                parent=self.root,
            )
            return
        strategy_id = self.strategy_candidate_ids_by_label.get(
            self.strategy_approval_choice.get()
        )
        if strategy_id is None:
            messagebox.showerror(
                "Select a strategy", "Choose a strategy from the list.", parent=self.root
            )
            return
        try:
            if not messagebox.askyesno(
                "Approve strategy for live use",
                (
                    f"Approve {STRATEGY_LABELS[strategy_id]} for {symbol}? "
                    "This does not authorize live orders; the separate live-order confirmation "
                    "and risk safeguards still apply."
                ),
                parent=self.root,
            ):
                return
            self.coordinator.strategy_selection.approve_live(
                symbol,
                strategy_id,
                account.login,
            )
        except (RuntimeError, ValueError) as error:
            messagebox.showerror("Live approval unavailable", str(error), parent=self.root)
            return
        self.strategy_sweep_status.set(
            f"{STRATEGY_LABELS[strategy_id]} explicitly approved for live use on {symbol}. "
            "The separate live-order authorization is still required."
        )
        self._render_strategy_selection()

    def _render_strategy_selection(self) -> None:
        if self.current_page != "Strategy Lab":
            return
        table = getattr(self, "strategy_candidate_table", None)
        if table is None:
            return
        try:
            if not table.winfo_exists():
                return
            for item in table.get_children():
                table.delete(item)
        except tk.TclError:
            return
        symbol = self.strategy_symbol.get()
        account = self.last_cycle.account if self.last_cycle is not None else None
        account_login = account.login if account is not None else None
        scoped_login = (
            account_login
            if account is not None and (account.is_demo or account.is_real)
            else None
        )
        try:
            evaluation = self.coordinator.strategy_selection.latest_evaluation(
                symbol,
                scoped_login,
            )
            demo_strategy = self.coordinator.strategy_selection.demo_strategy(
                symbol,
                account_login if account is not None and account.is_demo else None,
            )
            live_strategy = self.coordinator.strategy_selection.live_strategy(
                symbol,
                account_login if account is not None and account.is_real else None,
            )
        except (RuntimeError, OSError) as error:
            self.strategy_sweep_status.set(f"Saved strategy state unavailable: {error}")
            self.strategy_account_status.configure(fg=COLORS["red"])
            return
        if evaluation is None:
            self.strategy_sweep_status.set(
                f"No candidate evaluation saved for {symbol} on the current MT5 account. "
                "Manual evaluation or the daily data check will populate it."
            )
            self.strategy_account_status.configure(
                text=(
                    (
                        f"Demo active: {STRATEGY_LABELS[demo_strategy]}. "
                        "Live approval is account-scoped."
                        if account is not None and account.is_demo
                        else "Demo selection is account-scoped. "
                        "Live: no strategy explicitly approved for this pair."
                    )
                ),
                fg=COLORS["yellow"],
            )
            return
        recommendation = evaluation.get("recommendation")
        reason = evaluation.get("reason")
        evaluated_at = evaluation.get("evaluated_at")
        candidates = evaluation.get("candidates")
        if not isinstance(candidates, list):
            self.strategy_sweep_status.set(
                f"Saved candidate evaluation for {symbol} is malformed."
            )
            self.strategy_account_status.configure(fg=COLORS["red"])
            return
        self.strategy_sweep_status.set(
            f"{symbol} · last evaluated {evaluated_at} · "
            f"{reason or 'No recommendation saved.'}"
        )
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            strategy_id = candidate.get("strategy_id")
            if not isinstance(strategy_id, str) or strategy_id not in STRATEGY_LABELS:
                continue
            eligible = candidate.get("eligible") is True
            status = (
                "RECOMMENDED · walk-forward only"
                if strategy_id == recommendation
                else str(candidate.get("reason", "Not qualified"))
            )
            realized_trades = candidate.get("realized_trades", 0)
            realized_net_r = candidate.get("realized_net_r", 0.0)
            if realized_trades:
                status += (
                    f" · realized {realized_trades} trades / "
                    f"{realized_net_r:+.2f}R"
                )
            table.insert(
                "",
                "end",
                text=STRATEGY_LABELS[strategy_id],
                values=(
                    candidate.get("trades", 0),
                    f"{candidate.get('positive_folds', 0)}/"
                    f"{candidate.get('nonempty_folds', 0)}",
                    f"{candidate.get('expectancy_r', 0.0):+.3f}R",
                    f"{candidate.get('max_drawdown_r', 0.0):.2f}R",
                    f"{candidate.get('holdout_trades', 0)} trades / "
                    f"{candidate.get('holdout_net_r', 0.0):+.2f}R",
                    status if eligible or strategy_id == recommendation else f"Not qualified: {status}",
                ),
            )
        live_text = (
            f"{STRATEGY_LABELS[live_strategy]} (approved for account {account_login})"
            if live_strategy is not None
            else "no strategy explicitly approved for this account"
        )
        demo_text = (
            f"Demo active: {STRATEGY_LABELS[demo_strategy]}. "
            if account is not None and account.is_demo
            else "Demo selection is account-scoped. "
        )
        self.strategy_account_status.configure(
            text=(
                f"{demo_text}Live for {symbol}: {live_text}. "
                "Live approval does not grant live-order authorization."
            ),
            fg=COLORS["yellow"] if live_strategy is None else COLORS["text"],
        )
        table.tag_configure("qualified", foreground=COLORS["green"])

    def _start_strategy_lab(self) -> None:
        if self.strategy_lab_busy:
            messagebox.showinfo(
                "Strategy Lab unavailable",
                "Wait for the current protected account operation or Strategy Lab run to finish.",
                parent=self.root,
            )
            return
        try:
            bars = int(self.backtest_bars.get())
            if not 1_000 <= bars <= 100_000:
                raise ValueError("Historical M5 bar count must be between 1,000 and 100,000.")
            reward_risk = float(self.reward_risk.get())
            starting_equity = float(self.backtest_starting_equity.get())
            risk_percent = float(self.risk_percent.get())
            costs = BacktestCosts(
                commission_per_lot_round_turn=float(self.backtest_commission.get()),
                slippage_points_per_side=float(self.backtest_slippage.get()),
                swap_long_per_lot_night=float(self.backtest_swap_long.get()),
                swap_short_per_lot_night=float(self.backtest_swap_short.get()),
            )
            costs.validate()
            if not 1 <= reward_risk <= 5:
                raise ValueError("Target reward/risk ratio must be from 1:1 through 1:5.")
            if not math.isfinite(starting_equity) or starting_equity <= 0:
                raise ValueError("Starting equity must be a positive number.")
            if not math.isfinite(risk_percent) or not 0 < risk_percent <= 2:
                raise ValueError("Risk per trade must be above 0% and no higher than 2%.")
        except ValueError as error:
            messagebox.showerror("Invalid Strategy Lab settings", str(error), parent=self.root)
            return
        symbol = self.strategy_symbol.get()
        if symbol not in {"EURUSD", "GBPUSD", "USDJPY", "XAUUSD"}:
            messagebox.showerror(
                "Invalid symbol", "Select one of the supported symbols.", parent=self.root
            )
            return
        self.strategy_lab_busy = True
        self._mark_background_task_started(
            "strategy_lab",
            f"Strategy Lab ({symbol})",
        )
        self.strategy_status.set(
            f"Loading {bars:,} historical M5 bars for {symbol}; automation continues independently…"
        )

        def work() -> None:
            try:
                result = self.coordinator.run_strategy_lab(
                    symbol,
                    reward_risk=reward_risk,
                    costs=costs,
                    bars=bars,
                    starting_equity=starting_equity,
                    risk_percent=risk_percent,
                )
                self.events.put(("strategy_lab", result))
            except Exception as error:
                self.events.put(("strategy_lab_error", error))

        try:
            threading.Thread(
                target=work,
                name="desk-strategy-lab",
                daemon=True,
            ).start()
        except RuntimeError as error:
            self.strategy_lab_busy = False
            self._mark_background_task_finished("strategy_lab", error)
            self.strategy_status.set(f"Strategy Lab could not start: {error}")

    def _render_strategy_lab(self) -> None:
        if not hasattr(self, "strategy_trades"):
            return
        self._stop_strategy_playback()
        for table in (self.strategy_trades, self.forward_positions, self.forward_deals):
            for item in table.get_children():
                table.delete(item)
        self.strategy_trade_rows.clear()
        result = self.strategy_result
        if result is None:
            self.strategy_summary.configure(
                text="Run a test to view train, holdout, and walk-forward metrics."
            )
            self.strategy_warning.configure(
                text="Historical results are not forecasts. The test sends no orders."
            )
            self.strategy_replay.delete("all")
            self.strategy_replay.create_text(
                15,
                15,
                text="No holdout playback loaded",
                fill=COLORS["muted"],
                anchor="nw",
            )
            self.strategy_playback_scale.configure(from_=0, to=1)
            self.strategy_playback_label.configure(text="No playback data")
        else:
            train = result.report.train
            holdout = result.report.holdout
            self.strategy_summary.configure(
                text=(
                    f"{result.symbol} · {result.report.bars:,} M5 bars · "
                    f"train {train.trades} trades / {train.net_r:+.2f}R / "
                    f"{train.win_rate_percent:.1f}% wins · "
                    f"holdout {holdout.trades} trades / {holdout.net_r:+.2f}R / "
                    f"{holdout.win_rate_percent:.1f}% wins / {holdout.expectancy_r:+.2f}R expectancy · "
                    f"{len(result.report.walk_forward_folds)} walk-forward folds"
                )
            )
            self.strategy_warning.configure(
                text=(
                    f"Approximate sizing uses {result.starting_equity:,.2f} account-currency "
                    f"starting equity and current broker specifications. "
                    f"{result.report.warning}\n{result.report.cost_summary}"
                )
            )
            if result.candles:
                self.strategy_playback_index = max(
                    result.report.holdout_start_index, len(result.candles) - 1
                )
                self.strategy_playback_scale.configure(
                    from_=result.report.holdout_start_index,
                    to=max(result.report.holdout_start_index, len(result.candles) - 1),
                )
                self.strategy_playback_scale.set(self.strategy_playback_index)
            for index, trade in enumerate(result.report.holdout_trades):
                entry_lot, projected_pnl = self._estimate_backtest_trade(trade)
                item_id = str(index)
                self.strategy_trade_rows[item_id] = trade
                self.strategy_trades.insert(
                    "",
                    "end",
                    iid=item_id,
                    values=(
                        datetime.fromtimestamp(trade.entry_time, timezone.utc).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                        datetime.fromtimestamp(trade.exit_time, timezone.utc).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                        trade.side,
                        entry_lot,
                        f"{trade.net_r:+.2f}R",
                        projected_pnl,
                        trade.exit_reason,
                    ),
                )
            self._draw_strategy_replay()
        self.forward_test_button.configure(
            text="Stop demo forward test" if self.forward_test_active else "Start demo forward test",
            state="normal",
        )
        self.strategy_report_button.configure(
            state="normal" if result is not None else "disabled"
        )
        self._render_forward_test_tables()

    def _show_strategy_report(self) -> None:
        if self.strategy_result is None:
            return
        self._show_validation_report(self.strategy_result.report_text)

    def _estimate_backtest_trade(self, trade: BacktestTrade) -> tuple[str, str]:
        result = self.strategy_result
        if (
            result is None
            or trade.stop_distance is None
            or trade.stop_distance <= 0
        ):
            return "—", "—"
        volume, _ = calculate_volume(
            equity=result.starting_equity,
            risk_percent=result.risk_percent,
            stop_distance=trade.stop_distance,
            tick_size=result.tick_size,
            tick_value=result.tick_value,
            volume_min=result.volume_min,
            volume_max=result.volume_max,
            volume_step=result.volume_step,
        )
        if volume is None:
            return "Not tradable", "—"
        risk_per_lot = trade.stop_distance / result.tick_size * result.tick_value
        projected_pnl = trade.net_r * risk_per_lot * volume
        return f"{volume:g}", f"{projected_pnl:+,.2f}"

    def _on_strategy_playback(self, value: str) -> None:
        if self.strategy_result is None:
            return
        index = int(float(value))
        index = max(
            self.strategy_result.report.holdout_start_index,
            min(index, len(self.strategy_result.candles) - 1),
        )
        self.strategy_playback_index = index
        self._draw_strategy_replay()

    def _select_strategy_trade(self) -> None:
        if self.strategy_result is None:
            return
        selected = self.strategy_trades.selection()
        if not selected:
            return
        trade = self.strategy_trade_rows.get(selected[0])
        if trade is None:
            return
        candle_times = [bar.timestamp for bar in self.strategy_result.candles]
        index = bisect.bisect_left(candle_times, trade.entry_time)
        index = max(
            self.strategy_result.report.holdout_start_index,
            min(index, len(candle_times) - 1),
        )
        self.strategy_playback_scale.set(index)
        self._on_strategy_playback(str(index))

    def _toggle_strategy_playback(self) -> None:
        if self.strategy_result is None or not self.strategy_result.candles:
            return
        if self.strategy_playing:
            self._stop_strategy_playback()
            return
        self.strategy_playing = True
        self.strategy_play_button.configure(text="Pause")
        self._advance_strategy_playback()

    def _stop_strategy_playback(self) -> None:
        self.strategy_playing = False
        if self.strategy_playback_after_id is not None:
            self.root.after_cancel(self.strategy_playback_after_id)
            self.strategy_playback_after_id = None
        play_button = getattr(self, "strategy_play_button", None)
        if play_button is not None and play_button.winfo_exists():
            play_button.configure(text="Play")

    def _advance_strategy_playback(self) -> None:
        self.strategy_playback_after_id = None
        result = self.strategy_result
        if (
            not self.strategy_playing
            or self.current_page != "Strategy Lab"
            or result is None
        ):
            self._stop_strategy_playback()
            return
        last_index = len(result.candles) - 1
        if self.strategy_playback_index >= last_index:
            self._stop_strategy_playback()
            return
        step = max(
            1,
            (len(result.candles) - result.report.holdout_start_index) // 500,
        )
        self._on_strategy_playback(
            str(min(last_index, self.strategy_playback_index + step))
        )
        self.strategy_playback_scale.set(self.strategy_playback_index)
        self.strategy_playback_after_id = self.root.after(
            60, self._advance_strategy_playback
        )

    def _draw_strategy_replay(self) -> None:
        if not hasattr(self, "strategy_replay"):
            return
        canvas = self.strategy_replay
        canvas.delete("all")
        result = self.strategy_result
        if result is None or not result.candles:
            return
        index = max(
            result.report.holdout_start_index,
            min(self.strategy_playback_index, len(result.candles) - 1),
        )
        self.strategy_playback_index = index
        candles = result.candles[max(result.report.holdout_start_index, index - 89) : index + 1]
        width = max(canvas.winfo_width(), 2)
        height = max(canvas.winfo_height(), 2)
        top, bottom = 10.0, float(height - 22)
        low = min(bar.low for bar in candles)
        high = max(bar.high for bar in candles)
        if high <= low:
            high = low + 1e-8
        price_range = high - low
        x_step = width / max(len(candles), 1)
        candle_width = max(2.0, min(8.0, x_step * 0.6))

        def y_for(price: float) -> float:
            return bottom - (price - low) / price_range * (bottom - top)

        first_timestamp = candles[0].timestamp
        last_timestamp = candles[-1].timestamp
        for trade in result.report.holdout_trades:
            if first_timestamp <= trade.entry_time <= last_timestamp:
                entry_index = bisect.bisect_left(
                    [bar.timestamp for bar in candles], trade.entry_time
                )
                x = (entry_index + 0.5) * x_step
                canvas.create_oval(x - 3, 3, x + 3, 9, fill=COLORS["blue"], outline="")
            if first_timestamp <= trade.exit_time <= last_timestamp:
                exit_index = bisect.bisect_left(
                    [bar.timestamp for bar in candles], trade.exit_time
                )
                x = (exit_index + 0.5) * x_step
                canvas.create_rectangle(x - 3, 3, x + 3, 9, fill=COLORS["yellow"], outline="")
        for candle_index, bar in enumerate(candles):
            x = (candle_index + 0.5) * x_step
            color = COLORS["green"] if bar.close >= bar.open else COLORS["red"]
            canvas.create_line(x, y_for(bar.high), x, y_for(bar.low), fill=color)
            y_open = y_for(bar.open)
            y_close = y_for(bar.close)
            canvas.create_rectangle(
                x - candle_width / 2,
                min(y_open, y_close),
                x + candle_width / 2,
                max(y_open, y_close) + 1,
                fill=color,
                outline=color,
            )

        current = result.candles[index]
        open_trade = next(
            (
                trade
                for trade in result.report.holdout_trades
                if trade.entry_time <= current.timestamp < trade.exit_time
            ),
            None,
        )
        if (
            open_trade is not None
            and open_trade.entry_price is not None
            and open_trade.stop_distance is not None
        ):
            estimated_lots, _ = self._estimate_backtest_trade(open_trade)
            canvas.create_text(
                7,
                10,
                text=f"{open_trade.side} · estimated {estimated_lots} lots",
                fill=COLORS["text"],
                anchor="nw",
                font=("Segoe UI", 8, "bold"),
            )
            for price, color, label in (
                (open_trade.entry_price, COLORS["blue"], "ENTRY"),
                (
                    open_trade.entry_price
                    - open_trade.stop_distance
                    if open_trade.side == "BUY"
                    else open_trade.entry_price + open_trade.stop_distance,
                    COLORS["red"],
                    "STOP",
                ),
                (
                    open_trade.entry_price
                    + open_trade.stop_distance * result.reward_risk
                    if open_trade.side == "BUY"
                    else open_trade.entry_price
                    - open_trade.stop_distance * result.reward_risk,
                    COLORS["green"],
                    "TARGET",
                ),
            ):
                y = y_for(price)
                canvas.create_line(0, y, width, y, fill=color, dash=(3, 3))
                canvas.create_text(
                    width - 5,
                    y - 2,
                    text=f"{label} {price:.5g}",
                    fill=color,
                    anchor="se",
                    font=("Segoe UI", 7),
                )
        stamp = datetime.fromtimestamp(current.timestamp, timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        canvas.create_text(
            7,
            height - 4,
            text=(
                f"{result.symbol} · {stamp} · O {current.open:.5g} "
                f"H {current.high:.5g} L {current.low:.5g} C {current.close:.5g}"
            ),
            fill=COLORS["muted"],
            anchor="sw",
            font=("Segoe UI", 8),
        )
        self.strategy_playback_label.configure(
            text=f"{index - result.report.holdout_start_index + 1:,} / "
            f"{len(result.candles) - result.report.holdout_start_index:,}"
        )

    def _render_forward_test_tables(self) -> None:
        if not hasattr(self, "forward_positions"):
            return
        if self.last_cycle is None:
            return
        account = self.last_cycle.account
        if self.forward_test_active:
            self.forward_test_status.set(
                f"Active on verified DEMO account {account.login}; "
                f"last broker sync: {datetime.now(timezone.utc):%H:%M:%S} UTC."
            )
        for report in self.last_cycle.reports:
            for position in report.snapshot.positions:
                if position.magic != DESK_MAGIC:
                    continue
                self.forward_positions.insert(
                    "",
                    "end",
                    values=(
                        position.symbol,
                        position.side,
                        f"{position.volume:g}",
                        f"{position.profit:+,.2f}",
                    ),
                )
        if account.login is None:
            self.forward_test_status.set(
                "Could not load forward-test journal: MT5 account login is unavailable."
            )
            return
        try:
            entries = self.coordinator.journal.recent_deals_for_account(
                account.login,
                since_timestamp=self.forward_test_started_at or 0,
                limit=100,
            )
        except (OSError, RuntimeError, sqlite3.Error) as error:
            self.forward_test_status.set(f"Could not load forward-test journal: {error}")
            return
        for entry in entries[:10]:
            self.forward_deals.insert(
                "",
                "end",
                values=(
                    datetime.fromtimestamp(entry.timestamp, timezone.utc).strftime(
                        "%Y-%m-%d %H:%M"
                    ),
                    entry.symbol,
                    entry.side,
                    f"{entry.volume:g}" if entry.volume is not None else "—",
                    f"{entry.pnl:+,.2f}" if entry.pnl is not None else "—",
                ),
            )

    def _toggle_demo_forward_test(self) -> None:
        if self.forward_test_active:
            self.stop_auto()
        else:
            self.start_auto(demo_forward_test=True)

    def _load_market_tracker_data(self) -> None:
        if self.market_tracker_busy:
            return
        self.market_tracker_busy = True
        self._mark_background_task_started("market_data", "Market-data research")
        self.market_tracker_status.set("Fetching the public manifest and latest CFTC delta…")

        def work() -> None:
            try:
                snapshot = fetch_currency_positioning()
            except Exception as error:
                self.events.put(("market_tracker_error", error))
            else:
                self.events.put(("market_tracker", snapshot))

        try:
            threading.Thread(
                target=work,
                name="market-trackers-read",
                daemon=True,
            ).start()
        except RuntimeError as error:
            self.market_tracker_busy = False
            self._mark_background_task_finished("market_data", error)
            self.market_tracker_status.set(f"Market data task could not start: {error}")

    def _render_market_tracker_data(self) -> None:
        if not hasattr(self, "market_tracker_table"):
            return
        for item in self.market_tracker_table.get_children():
            self.market_tracker_table.delete(item)
        snapshot = self.market_tracker_snapshot
        if snapshot is None:
            return
        self.market_tracker_sources: dict[str, str] = {}
        for index, row in enumerate(snapshot.positions):
            item_id = f"cot-{index}"
            self.market_tracker_sources[item_id] = row.source_url
            self.market_tracker_table.insert(
                "",
                "end",
                iid=item_id,
                values=(
                    row.report_date,
                    row.currency,
                    f"{row.net_position:+,}",
                    f"{row.noncommercial_long:,}",
                    f"{row.noncommercial_short:,}",
                    f"{row.net_percent_open_interest:+.2f}%",
                    row.market_name,
                ),
            )
        date = max((row.report_date for row in snapshot.positions), default="unknown")
        freshness = " · marked stale by publisher" if snapshot.stale else ""
        if snapshot.positions:
            self.market_tracker_status.set(
                f"{len(snapshot.positions)} currency contracts · latest report {date} · "
                f"{snapshot.dataset_rows:,} dataset rows{freshness} · generated {snapshot.generated_at}"
            )
        else:
            freshness = "stale" if snapshot.stale else "current"
            self.market_tracker_status.set(
                f"Publisher reports no COT rows ({freshness}) · "
                f"generated {snapshot.generated_at}."
            )

    def _open_selected_market_source(self) -> None:
        if not hasattr(self, "market_tracker_table"):
            return
        selected = self.market_tracker_table.selection()
        if not selected:
            return
        source_url = getattr(self, "market_tracker_sources", {}).get(selected[0], "")
        if source_url:
            webbrowser.open(source_url)

    def _build_account_page(self, parent: tk.Misc) -> None:
        self._page_title(parent, "Account Info", "Live account metrics from the connected MetaTrader 5 terminal.")
        ttk.Button(parent, text="Refresh account", command=self.refresh).pack(anchor="w", pady=(0, 8))
        card = self._card(parent, "CONNECTED ACCOUNT")
        card.pack(fill="x", pady=(0, 10))
        account_grid = tk.Frame(card, bg=COLORS["panel"])
        account_grid.pack(fill="x")
        account = self.last_cycle.account if self.last_cycle else None
        values = (
            ("Account", str(account.login) if account and account.login is not None else "Not loaded"),
            ("Server", account.server if account and account.server else "Unavailable"),
            (
                "Mode",
                "LIVE" if account and account.is_real
                else "PRACTICE" if account and account.is_demo
                else "Unknown",
            ),
            ("Currency", account.currency if account else "Not loaded"),
            ("Balance", f"{account.balance:,.2f}" if account else "Not loaded"),
            ("Equity", f"{account.equity:,.2f}" if account else "Not loaded"),
            ("Used margin", f"{account.margin:,.2f}" if account and account.margin is not None else "Unavailable"),
            ("Free margin", f"{account.free_margin:,.2f}" if account and account.free_margin is not None else "Unavailable"),
            ("Margin level", f"{account.margin_level:,.2f}%" if account and account.margin_level is not None else "Unavailable"),
        )
        for index, (label, value) in enumerate(values):
            row = index // 3
            column = index % 3
            cell = tk.Frame(account_grid, bg=COLORS["panel_alt"], padx=12, pady=10)
            cell.grid(row=row, column=column, sticky="ew", padx=5, pady=5)
            account_grid.grid_columnconfigure(column, weight=1)
            tk.Label(cell, text=label.upper(), bg=COLORS["panel_alt"], fg=COLORS["muted"],
                     font=("Segoe UI", 8, "bold")).pack(anchor="w")
            tk.Label(cell, text=value, bg=COLORS["panel_alt"], fg=COLORS["green"] if label == "Mode" and account and account.is_real else COLORS["text"],
                     font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(4, 0))

    def _build_settings_page(self, parent: tk.Misc) -> None:
        self._page_title(
            parent,
            "Settings",
            "Research options, local news access, shadow AI review, and order authorization.",
        )
        kronos_card = self._card(parent, "KRONOS · RESEARCH-ONLY FORECAST")
        kronos_card.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(
            kronos_card,
            text="Enable experimental next-hour close forecast",
            variable=self.kronos_enabled_var,
            command=self._on_kronos_setting_change,
        ).pack(anchor="w", padx=12, pady=(5, 6))
        tk.Label(
            kronos_card,
            text=(
                "When enabled, Kronos adds an estimate to BUY/SELL research notes after refresh. "
                "Forecasts are skipped while automation is running so model loading cannot delay "
                "orders. It does not change signals, order approval, or risk controls. Install "
                "requirements-kronos.txt first; initial use downloads model files from Hugging Face."
            ),
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=12, pady=(0, 6))
        tk.Label(
            kronos_card,
            textvariable=self.kronos_status,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(fill="x", padx=12, pady=(0, 9))

        local_llm_card = self._card(parent, "LOCAL LLM · SHADOW REVIEW ONLY")
        local_llm_card.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(
            local_llm_card,
            text="Enable optional Ollama review for directional setups",
            variable=self.local_llm_enabled_var,
        ).pack(anchor="w", padx=12, pady=(5, 6))
        tk.Label(
            local_llm_card,
            text=(
                "Install Ollama and pull the selected model first (default: "
                "`ollama pull qwen2.5:3b`). Only a whitelisted setup summary is sent "
                "to this computer's loopback endpoint. The model cannot approve trades "
                "or affect orders. Setup reviews stay off during active automation; "
                "learning reviews and issue diagnostics use separate background tasks. "
                "The model cannot edit code or settings, and deterministic rules remain authoritative."
            ),
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=12, pady=(0, 6))
        local_llm_row = tk.Frame(local_llm_card, bg=COLORS["panel"])
        local_llm_row.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Label(local_llm_row, text="Loopback URL").pack(side="left")
        ttk.Entry(
            local_llm_row,
            textvariable=self.local_llm_url_var,
            width=34,
        ).pack(side="left", padx=(5, 14))
        ttk.Label(local_llm_row, text="Model").pack(side="left")
        ttk.Entry(
            local_llm_row,
            textvariable=self.local_llm_model_var,
            width=24,
        ).pack(side="left", padx=5)
        ttk.Button(
            local_llm_card,
            text="Save local LLM settings",
            command=self._save_local_llm_settings,
        ).pack(anchor="w", padx=12, pady=(0, 6))
        tk.Label(
            local_llm_card,
            textvariable=self.local_llm_status,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(fill="x", padx=12, pady=(0, 9))

        trader_card = self._card(parent, "LOCAL LLM TRADER · ACTIVE TRADE MANAGEMENT")
        trader_card.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(
            trader_card,
            text="Enable local Ollama trader (can suggest or auto-execute trades)",
            variable=self.local_llm_trader_enabled_var,
        ).pack(anchor="w", padx=12, pady=(5, 3))
        tk.Label(
            trader_card,
            text=(
                "The local model reads multi-timeframe candles, open positions, "
                "account equity, spread, and recent news, then returns a decision: "
                "BUY, SELL, WAIT, FLATTEN, or REDUCE. Advisory-only: the model "
                "suggests; deterministic rules own sizing and execution. "
                "Deterministic spread, calendar, and news checks still gate every order."
            ),
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=12, pady=(0, 6))
        trader_row1 = tk.Frame(trader_card, bg=COLORS["panel"])
        trader_row1.pack(fill="x", padx=12, pady=(0, 3))
        ttk.Label(trader_row1, text="Max positions").pack(side="left")
        ttk.Spinbox(
            trader_row1,
            from_=1,
            to=10,
            width=5,
            textvariable=self.local_llm_trader_max_pos_var,
        ).pack(side="left", padx=(5, 14))
        ttk.Label(trader_row1, text="Risk per trade %").pack(side="left")
        ttk.Spinbox(
            trader_row1,
            from_=0.01,
            to=2.0,
            increment=0.01,
            width=6,
            textvariable=self.local_llm_trader_risk_var,
            format="%.2f",
        ).pack(side="left", padx=(5, 14))
        ttk.Label(trader_row1, text="Max daily loss %").pack(side="left")
        ttk.Spinbox(
            trader_row1,
            from_=1.0,
            to=50.0,
            increment=0.5,
            width=6,
            textvariable=self.local_llm_trader_max_loss_var,
            format="%.1f",
        ).pack(side="left", padx=5)
        trader_row2 = tk.Frame(trader_card, bg=COLORS["panel"])
        trader_row2.pack(fill="x", padx=12, pady=(3, 6))
        ttk.Button(
            trader_row2,
            text="Save local LLM trader settings",
            command=self._save_local_llm_trader_settings,
        ).pack(side="left")
        ttk.Button(
            trader_row2,
            text="Request decision now",
            command=self._request_trader_decision,
        ).pack(side="left", padx=8)
        tk.Label(
            trader_card,
            textvariable=self.local_llm_trader_status,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(fill="x", padx=12, pady=(0, 3))
        tk.Label(
            trader_card,
            textvariable=self.local_llm_trader_decision,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=850,
            font=("Segoe UI", 9, "bold"),
        ).pack(fill="x", padx=12, pady=(0, 9))

        card = self._card(parent, "FINNHUB NEWS · FINANCECALENDAR EVENTS")
        card.pack(fill="x", pady=(0, 10))
        tk.Label(
            card,
            text=(
                "Finnhub is used for news only. Its token is saved in your Windows user "
                "environment and is never shown in logs. Economic events use the free "
                "FinanceCalendar API (keyless: 2,000 requests/day per IP). Coverage varies; "
                "date-only high-impact events block entries for the full UTC day."
            ),
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            wraplength=840,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=12, pady=(2, 8))
        key_row = tk.Frame(card, bg=COLORS["panel"])
        key_row.pack(fill="x", padx=12)
        key_entry = ttk.Entry(key_row, textvariable=self.finnhub_key_var, show="*", width=70)
        key_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(key_row, text="Save key", command=self._save_finnhub_key).pack(side="left", padx=6)
        ttk.Button(key_row, text="Test feeds", command=self._test_finnhub_key).pack(side="left")
        self.finnhub_test_label = tk.Label(
            card,
            textvariable=self.finnhub_test_status,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=850,
            font=("Segoe UI", 9),
        )
        self.finnhub_test_label.pack(fill="x", padx=12, pady=8)

        telegram_card = self._card(parent, "TELEGRAM · OPTIONAL TRADE ALERTS")
        telegram_card.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(
            telegram_card,
            text="Send Telegram alerts when this desk successfully opens a trade",
            variable=self.telegram_enabled_var,
        ).pack(anchor="w", padx=12, pady=(5, 6))
        tk.Label(
            telegram_card,
            text=(
                "The bot token is stored in your Windows user environment, not the "
                "project settings file. Alerts include pair, direction, and strategy "
                "only; they omit account IDs, tickets, prices, balances, and credentials. "
                "Sending a test or trade alert sends its message and bot token to Telegram."
            ),
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=12, pady=(0, 6))
        telegram_token_row = tk.Frame(telegram_card, bg=COLORS["panel"])
        telegram_token_row.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Label(telegram_token_row, text="Bot token").pack(side="left")
        ttk.Entry(
            telegram_token_row,
            textvariable=self.telegram_token_var,
            show="*",
            width=48,
        ).pack(side="left", fill="x", expand=True, padx=(5, 12))
        ttk.Label(telegram_token_row, text="Chat ID").pack(side="left")
        ttk.Entry(
            telegram_token_row,
            textvariable=self.telegram_chat_id_var,
            width=20,
        ).pack(side="left", padx=(5, 0))
        telegram_button_row = tk.Frame(telegram_card, bg=COLORS["panel"])
        telegram_button_row.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Button(
            telegram_button_row,
            text="Save Telegram settings",
            command=self._save_telegram_settings,
        ).pack(side="left")
        ttk.Button(
            telegram_button_row,
            text="Send test message",
            command=self._test_telegram,
        ).pack(side="left", padx=6)
        self.telegram_status_label = tk.Label(
            telegram_card,
            textvariable=self.telegram_status,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            anchor="w",
            wraplength=850,
            font=("Segoe UI", 9),
        )
        self.telegram_status_label.pack(fill="x", padx=12, pady=(0, 9))

        live_card = self._card(parent, "ORDER AUTHORIZATION")
        live_card.pack(fill="x")
        ttk.Checkbutton(
            live_card,
            text="Allow automated orders when connected-account checks pass for this session",
            variable=self.allow_live_var,
            command=self._on_live_authorization_change,
        ).pack(anchor="w", padx=12, pady=(4, 6))
        tk.Label(
            live_card,
            text="This setting resets when the app closes. Starting automation requires a separate confirmation. "
            "Orders can involve real funds and can lose money; the bot does not guarantee returns or a maximum loss.",
            bg=COLORS["panel"],
            fg=COLORS["yellow"],
            justify="left",
            wraplength=850,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=12, pady=(0, 10))

    def _load_kronos_setting(self) -> bool:
        try:
            settings = json.loads(KRONOS_SETTINGS_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            self.kronos_status.set(f"Could not load saved Kronos setting; it remains off: {error}")
            return False
        if not isinstance(settings, dict):
            self.kronos_status.set("Saved settings have an invalid format; Kronos remains off.")
            return False
        return settings.get("kronos_enabled") is True

    def _on_kronos_setting_change(self) -> None:
        enabled = self.kronos_enabled_var.get()
        try:
            settings: dict[str, object] = {}
            try:
                loaded = json.loads(KRONOS_SETTINGS_PATH.read_text(encoding="utf-8"))
            except FileNotFoundError:
                loaded = {}
            if not isinstance(loaded, dict):
                raise ValueError("Saved settings have an invalid format.")
            settings.update(loaded)
            settings["kronos_enabled"] = enabled
            KRONOS_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = KRONOS_SETTINGS_PATH.with_suffix(".tmp")
            temporary_path.write_text(
                json.dumps(settings, indent=2),
                encoding="utf-8",
            )
            temporary_path.replace(KRONOS_SETTINGS_PATH)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            self.kronos_enabled_var.set(not enabled)
            self.kronos_status.set(f"Could not save Kronos setting: {error}")
            return

        self.coordinator.kronos_enabled = enabled
        self.kronos_status.set(
            "Enabled; forecasts run on manual refreshes while automation is stopped."
            if enabled
            else "Disabled. This preference is saved on this computer."
        )

    def _load_local_llm_settings(self) -> tuple[bool, str, str]:
        try:
            settings = json.loads(KRONOS_SETTINGS_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False, DEFAULT_LOCAL_LLM_URL, DEFAULT_LOCAL_LLM_MODEL
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            self.local_llm_status.set(
                f"Could not load local LLM settings; reviewer remains off: {error}"
            )
            return False, DEFAULT_LOCAL_LLM_URL, DEFAULT_LOCAL_LLM_MODEL
        if not isinstance(settings, dict):
            self.local_llm_status.set(
                "Saved settings have an invalid format; local LLM remains off."
            )
            return False, DEFAULT_LOCAL_LLM_URL, DEFAULT_LOCAL_LLM_MODEL
        enabled = settings.get("local_llm_enabled") is True
        endpoint = settings.get("local_llm_url", DEFAULT_LOCAL_LLM_URL)
        model = settings.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL)
        if (
            not isinstance(endpoint, str)
            or not LocalLLMReviewer._is_loopback_url(endpoint)
            or not isinstance(model, str)
            or not model.strip()
            or len(model) > 120
        ):
            self.local_llm_status.set(
                "Saved local LLM configuration is invalid; reviewer remains off."
            )
            return False, DEFAULT_LOCAL_LLM_URL, DEFAULT_LOCAL_LLM_MODEL
        return enabled, endpoint, model

    def _save_local_llm_settings(self) -> None:
        enabled = self.local_llm_enabled_var.get()
        endpoint = self.local_llm_url_var.get().strip()
        model = self.local_llm_model_var.get().strip()
        if not LocalLLMReviewer._is_loopback_url(endpoint):
            self.local_llm_status.set(
                "Settings not saved: endpoint must use HTTP on localhost or a loopback IP."
            )
            return
        if not model or len(model) > 120:
            self.local_llm_status.set(
                "Settings not saved: model name must be 1-120 characters."
            )
            return
        try:
            try:
                loaded = json.loads(KRONOS_SETTINGS_PATH.read_text(encoding="utf-8"))
            except FileNotFoundError:
                loaded = {}
            if not isinstance(loaded, dict):
                raise ValueError("Saved settings have an invalid format.")
            settings = dict(loaded)
            settings.update(
                {
                    "local_llm_enabled": enabled,
                    "local_llm_url": endpoint,
                    "local_llm_model": model,
                }
            )
            KRONOS_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = KRONOS_SETTINGS_PATH.with_suffix(".tmp")
            temporary_path.write_text(
                json.dumps(settings, indent=2),
                encoding="utf-8",
            )
            temporary_path.replace(KRONOS_SETTINGS_PATH)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            self.local_llm_status.set(f"Could not save local LLM settings: {error}")
            return

        self.coordinator.local_llm_reviewer = LocalLLMReviewer(
            enabled=enabled,
            base_url=endpoint,
            model=model,
        )
        self.local_llm_status.set(
            f"{'Enabled' if enabled else 'Disabled'}; model commentary is advisory only "
            "and runs in a separate background task. It cannot change code, risk settings, "
            "or trade decisions."
        )

    def _load_local_llm_trader_settings(
        self,
    ) -> tuple[bool, bool, int, float, float]:
        try:
            settings = json.loads(KRONOS_SETTINGS_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False, False, 3, 0.25, 5.0
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            self.local_llm_trader_status.set(
                f"Could not load local LLM trader settings; trader remains off: {error}"
            )
            return False, False, 3, 0.25, 5.0
        if not isinstance(settings, dict):
            self.local_llm_trader_status.set(
                "Saved settings have an invalid format; local LLM trader remains off."
            )
            return False, False, 3, 0.25, 5.0
        enabled = settings.get("local_llm_trader_enabled") is True
        max_pos = settings.get("local_llm_trader_max_positions", 3)
        risk = settings.get("local_llm_trader_risk_percent", 0.25)
        max_loss = settings.get("local_llm_trader_max_daily_loss", 5.0)
        if not isinstance(max_pos, int) or not (1 <= max_pos <= 10):
            max_pos = 3
        if not isinstance(risk, (int, float)) or not (0.01 <= float(risk) <= 2.0):
            risk = 0.25
        if not isinstance(max_loss, (int, float)) or not (1.0 <= float(max_loss) <= 50.0):
            max_loss = 5.0
        return enabled, max_pos, float(risk), float(max_loss)

    def _save_local_llm_trader_settings(self) -> None:
        enabled = self.local_llm_trader_enabled_var.get()
        max_pos = self.local_llm_trader_max_pos_var.get()
        risk = self.local_llm_trader_risk_var.get()
        max_loss = self.local_llm_trader_max_loss_var.get()
        if not (1 <= max_pos <= 10):
            self.local_llm_trader_status.set(
                "Settings not saved: max positions must be between 1 and 10."
            )
            return
        if not (0.01 <= risk <= 2.0):
            self.local_llm_trader_status.set(
                "Settings not saved: risk per trade must be between 0.01% and 2.0%."
            )
            return
        if not (1.0 <= max_loss <= 50.0):
            self.local_llm_trader_status.set(
                "Settings not saved: max daily loss must be between 1.0% and 50.0%."
            )
            return
        try:
            try:
                loaded = json.loads(KRONOS_SETTINGS_PATH.read_text(encoding="utf-8"))
            except FileNotFoundError:
                loaded = {}
            if not isinstance(loaded, dict):
                raise ValueError("Saved settings have an invalid format.")
            settings = dict(loaded)
            settings.update(
                {
                    "local_llm_trader_enabled": enabled,
                    "local_llm_trader_max_positions": max_pos,
                    "local_llm_trader_risk_percent": risk,
                    "local_llm_trader_max_daily_loss": max_loss,
                }
            )
            KRONOS_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = KRONOS_SETTINGS_PATH.with_suffix(".tmp")
            temporary_path.write_text(
                json.dumps(settings, indent=2),
                encoding="utf-8",
            )
            temporary_path.replace(KRONOS_SETTINGS_PATH)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            self.local_llm_trader_status.set(
                f"Could not save local LLM trader settings: {error}"
            )
            return

        self.coordinator.local_llm_trader = LocalLLMTrader(
            enabled=enabled,
            base_url=self.local_llm_url_var.get().strip(),
            model=self.local_llm_model_var.get().strip(),
            auto_execute=enabled,
            max_positions=max_pos,
            risk_percent_per_trade=risk,
            max_daily_loss_percent=max_loss,
        )
        self.local_llm_trader_status.set(
            f"{'Enabled' if enabled else 'Disabled'}; "
            f"{'Auto-execute' if enabled else 'Advisory-only'} mode. "
            "The local model can suggest or execute trades within your risk limits. "
            "Deterministic spread, calendar, and news checks still gate every order."
        )

    def _request_trader_decision(self) -> None:
        if self.cycle_busy:
            self.local_llm_trader_decision.set(
                "Desk is busy running a cycle; please wait and try again."
            )
            return
        trader = self.coordinator.local_llm_trader
        if not trader.enabled:
            self.local_llm_trader_decision.set(
                "Local LLM trader is disabled. Enable it in Settings first."
            )
            return
        self.cycle_busy = True
        self.local_llm_trader_decision.set("Requesting local LLM trader decision…")
        self._mark_background_task_started("trader_decision", "Local LLM trader decision")

        def work() -> None:
            try:
                broker = self.coordinator.gateway.read_snapshot((self.selected_symbol,))
                pair = broker.pairs[0] if broker.pairs else None
                if pair is None or pair.error is not None:
                    self.events.put(
                        (
                            "trader_decision",
                            f"Could not load market data for {self.selected_symbol}: "
                            f"{pair.error if pair else 'no data'}",
                        )
                    )
                    return
                h1_candles = pair.candles_by_timeframe.get("H1", ())
                m15_candles = pair.candles_by_timeframe.get("M15", ())
                m5_candles = pair.candles_by_timeframe.get("M5", ())
                h1_closes = trader._extract_closes(h1_candles)
                m15_closes = trader._extract_closes(m15_candles)
                m5_closes = trader._extract_closes(m5_candles)
                from desk_strategy import crossover_direction, trend_direction

                h1_bias = (
                    trend_direction(h1_closes, len(h1_closes) - 1) if h1_closes else "FLAT"
                )
                m15_bias = (
                    trend_direction(m15_closes, len(m15_closes) - 1)
                    if m15_closes
                    else "FLAT"
                )
                m5_cross = (
                    crossover_direction(m5_closes, len(m5_closes) - 1)
                    if m5_closes
                    else "NONE"
                )
                atr_points = trader._atr_from_candles(m5_candles)
                positions = tuple(p for p in pair.positions if p.magic == DESK_MAGIC)
                context = TraderContext(
                    symbol=pair.requested_symbol,
                    candles_by_timeframe=pair.candles_by_timeframe,
                    positions=positions,
                    account_equity=broker.account.equity,
                    account_balance=broker.account.balance,
                    spread_points=pair.spread,
                    atr_points=atr_points,
                    h1_bias=h1_bias,
                    m15_bias=m15_bias,
                    m5_crossover=m5_cross,
                    confluence_score=None,
                    news_headlines=tuple(
                        item.headline for item in self.coordinator.news_agent.fetch()[0]
                    ),
                )
                decision = trader.decide(context)
                self.events.put(("trader_decision", decision))
            except Exception as error:
                self.events.put(("trader_decision", f"Trader request failed: {error}"))
            finally:
                self.cycle_busy = False
                self._mark_background_task_finished("trader_decision")

        threading.Thread(target=work, name="desk-llm-trader-decision", daemon=True).start()

    def review_learning_memory(self) -> None:
        if self.learning_review_busy:
            self.learning_llm_review_status.set(
                "Wait for the protected account operation or current local-model review to finish."
            )
            return
        reviewer = self.coordinator.local_llm_reviewer
        if not reviewer.enabled:
            self.learning_llm_review_status.set(
                "Enable and save the local model in Settings before requesting a review."
            )
            return
        account_login = (
            self.last_cycle.account.login if self.last_cycle is not None else None
        )
        if not isinstance(account_login, int) or account_login <= 0:
            self.learning_llm_review_status.set(
                "Refresh the desk with a verified MT5 account before reviewing its trades."
            )
            return
        self.learning_review_busy = True
        self._mark_background_task_started(
            "learning_review",
            "Local LLM trade review",
        )
        self.learning_llm_review_status.set(
            "Reviewing recent completed outcomes in the background; automation continues…"
        )

        def work() -> None:
            try:
                reflections = self.coordinator.journal.recent_trade_reflections(
                    limit=10,
                    account_login=account_login,
                )
                if not reflections:
                    self.events.put(
                        (
                            "llm_learning_review",
                            "No reflected completed trades were found for the current account.",
                        )
                    )
                    return
                advisory = reviewer.review_trade_outcomes(
                    tuple(
                        {
                            "symbol": item.symbol,
                            "side": item.side,
                            "strategy": item.strategy_id,
                            "session": item.session,
                            "regime": item.market_regime,
                            "high_impact_event": item.high_impact_event,
                            "net_pnl": item.net_pnl,
                            "net_r": item.actual_net_r,
                        }
                        for item in reflections
                    )
                )
                if advisory.available:
                    text = (
                        "Local model reflection (verify against journal metrics): "
                        f"{advisory.summary}\n"
                        + "\n".join(
                            f"Caution: {caution}" for caution in advisory.cautions
                        )
                    )
                else:
                    text = f"Local model review unavailable: {advisory.status}"
                self.events.put(("llm_learning_review", text))
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
                self.events.put(
                    ("llm_learning_review_error", error)
                )

        try:
            threading.Thread(
                target=work,
                name="desk-local-llm-learning-review",
                daemon=True,
            ).start()
        except RuntimeError as error:
            self.learning_review_busy = False
            self._mark_background_task_finished("learning_review", error)
            self.learning_llm_review_status.set(f"Trade review could not start: {error}")

    def _on_live_authorization_change(self) -> None:
        if self.allow_live_var.get():
            return
        self.live_session_approved = False
        if not self.stop_event.is_set():
            self.stop_auto()

    @staticmethod
    def _load_telegram_settings() -> tuple[bool, str, str]:
        values: dict[str, str] = {}
        for name in (
            "TELEGRAM_ALERTS_ENABLED",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
        ):
            value = os.environ.get(name, "")
            if not value:
                try:
                    with winreg.OpenKey(
                        winreg.HKEY_CURRENT_USER, "Environment"
                    ) as key:
                        value, _ = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    value = ""
            if isinstance(value, str):
                values[name] = value.strip()
            else:
                values[name] = ""
            if values[name]:
                os.environ[name] = values[name]
        enabled = values["TELEGRAM_ALERTS_ENABLED"].lower() in {
            "1",
            "true",
            "yes",
        }
        return (
            enabled,
            values["TELEGRAM_BOT_TOKEN"],
            values["TELEGRAM_CHAT_ID"],
        )

    def _save_telegram_settings(self) -> None:
        enabled = bool(self.telegram_enabled_var.get())
        token = self.telegram_token_var.get().strip()
        chat_id = self.telegram_chat_id_var.get().strip()
        credential_error = validate_telegram_credentials(token, chat_id)
        if (enabled or token or chat_id) and credential_error:
            self.telegram_status.set(
                credential_error
            )
            return
        if len(token) > 256 or len(chat_id) > 128:
            self.telegram_status.set("Token or chat ID exceeds its supported length.")
            return

        values = {
            "TELEGRAM_ALERTS_ENABLED": "1" if enabled else "0",
            "TELEGRAM_BOT_TOKEN": token,
            "TELEGRAM_CHAT_ID": chat_id,
        }
        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                "Environment",
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                for name, value in values.items():
                    if value:
                        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
                    else:
                        try:
                            winreg.DeleteValue(key, name)
                        except FileNotFoundError:
                            pass
        except OSError as error:
            self.telegram_status.set(
                f"Could not save Telegram settings in your Windows user profile: {error}"
            )
            return

        for name, value in values.items():
            if value:
                os.environ[name] = value
            else:
                os.environ.pop(name, None)
        self.telegram_status.set(
            "Telegram settings saved locally. "
            + (
                "Trade-open alerts are enabled."
                if enabled
                else "Trade-open alerts are disabled."
            )
        )

    def _test_telegram(self) -> None:
        token = self.telegram_token_var.get().strip()
        chat_id = self.telegram_chat_id_var.get().strip()
        if not token or not chat_id:
            self.telegram_status.set(
                "Enter the bot token and chat ID, then save before testing."
            )
            return
        worker = getattr(self, "telegram_worker", None)
        if worker is not None and worker.is_alive():
            self.telegram_status.set("A Telegram request is already in progress.")
            return
        self.telegram_status.set("Sending an explicit test message to Telegram…")

        def work() -> None:
            result = send_telegram_status(
                "Forex Desk test message. Telegram connection is working.",
                token,
                chat_id,
            )
            self.events.put(("telegram_test", result))

        self.telegram_worker = threading.Thread(
            target=work,
            name="desk-telegram-test",
            daemon=True,
        )
        self.telegram_worker.start()

    def _queue_telegram_trade_alerts(self, cycle: DeskCycle) -> None:
        if os.environ.get("TELEGRAM_ALERTS_ENABLED", "").lower() not in {
            "1",
            "true",
            "yes",
        }:
            return
        opened = [
            report
            for report in cycle.reports
            if "filled;" in report.action.lower()
        ]
        if not opened:
            return
        message = "\n".join(
            (
                "Forex Desk: trade opened",
                *(
                    f"{report.analysis.signal} {report.snapshot.requested_symbol} · "
                    f"strategy {report.analysis.strategy_id}"
                    for report in opened
                ),
            )
        )

        def work() -> None:
            result = send_telegram_status(message)
            self.events.put(("telegram_alert", result))

        self.telegram_worker = threading.Thread(
            target=work,
            name="desk-telegram-trade-alert",
            daemon=True,
        )
        self.telegram_worker.start()

    @staticmethod
    def _load_finnhub_key() -> str:
        token = os.environ.get("FINNHUB_API_KEY", "").strip()
        if token:
            return token
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                token, _ = winreg.QueryValueEx(key, "FINNHUB_API_KEY")
        except FileNotFoundError:
            return ""
        if isinstance(token, str):
            os.environ["FINNHUB_API_KEY"] = token.strip()
            return token.strip()
        return ""

    def _save_finnhub_key(self) -> None:
        token = self.finnhub_key_var.get().strip()
        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                "Environment",
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                if token:
                    winreg.SetValueEx(key, "FINNHUB_API_KEY", 0, winreg.REG_SZ, token)
                else:
                    try:
                        winreg.DeleteValue(key, "FINNHUB_API_KEY")
                    except FileNotFoundError:
                        pass
        except OSError as error:
            self.finnhub_test_status.set(f"Could not save Finnhub key: {error}")
            return

        if token:
            os.environ["FINNHUB_API_KEY"] = token
            self.finnhub_test_status.set(
                "Finnhub news key saved locally. Test both the news and FinanceCalendar feeds."
            )
        else:
            os.environ.pop("FINNHUB_API_KEY", None)
            self.finnhub_test_status.set("Saved Finnhub key was removed from this Windows user profile.")

    def _test_finnhub_key(self) -> None:
        token = self.finnhub_key_var.get().strip()
        if not token:
            self.finnhub_test_status.set("Enter your Finnhub key before testing.")
            return
        if getattr(self, "finnhub_test_worker", None) and self.finnhub_test_worker.is_alive():
            return

        self.finnhub_test_status.set(
            "Checking Finnhub news and FinanceCalendar event access…"
        )

        def work() -> None:
            try:
                _, news_status = NewsResearchAgent(cache_seconds=0).fetch(api_key=token)
                _, calendar_status = FinanceCalendarAgent().fetch()
            except Exception as error:
                self.events.put(
                    ("finnhub_test", (False, f"Unexpected {type(error).__name__}.", "Test stopped."))
                )
                return
            news_ok = news_status.startswith("Finnhub:") and "unavailable" not in news_status.lower()
            calendar_ok = calendar_status.startswith("FinanceCalendar:")
            self.events.put(("finnhub_test", (news_ok and calendar_ok, news_status, calendar_status)))

        self.finnhub_test_worker = threading.Thread(
            target=work,
            name="finnhub-credential-test",
            daemon=True,
        )
        self.finnhub_test_worker.start()

    def _select_symbol(self, symbol: str) -> None:
        if symbol != self.selected_symbol:
            self._reset_chart_navigation()
        self.selected_symbol = symbol
        for name, button in self.pair_buttons.items():
            selected = name == symbol
            button.configure(
                bg=COLORS["green_dim"] if selected else COLORS["panel"],
                fg=COLORS["green"] if selected else COLORS["muted"],
            )
        self._draw_chart()
        self._update_market_context()

    def _select_timeframe(self, timeframe: str) -> None:
        if timeframe != self.chart_timeframe:
            self._reset_chart_navigation()
        self.chart_timeframe = timeframe
        for name, button in self.timeframe_buttons.items():
            selected = name == timeframe
            button.configure(
                bg=COLORS["blue"] if selected else COLORS["panel_alt"],
                fg="white" if selected else COLORS["muted"],
            )
        self._draw_chart()

    def _draw_chart(self) -> None:
        if not hasattr(self, "chart"):
            return
        self.chart.delete("all")
        width = max(1, self.chart.winfo_width())
        height = max(1, self.chart.winfo_height())
        left, right, top, bottom = 10, width - 58, 12, height - 23
        if right <= left or bottom <= top:
            return
        report = next(
            (
                item
                for item in self.last_cycle.reports
                if item.analysis.symbol == self.selected_symbol
            ),
            None,
        ) if self.last_cycle else None
        candles = (
            report.snapshot.candles_by_timeframe.get(self.chart_timeframe, ())
            if report
            else ()
        )
        if self.chart_offset and len(candles) > len(self.chart_candles):
            self.chart_offset += len(candles) - len(self.chart_candles)
        self.chart_candles = tuple(candles)
        if len(candles) < 2:
            self.chart_offset = 0
            self.chart.create_text(
                width / 2,
                height / 2,
                text="Refresh research to load completed MT5 candles",
                fill=COLORS["muted"],
                font=("Segoe UI", 10),
            )
            self.chart_summary.configure(text="Awaiting MT5 market data")
            return
        visible_count = min(self.chart_visible_bars, len(candles))
        max_offset = max(0, len(candles) - visible_count)
        self.chart_offset = min(max(self.chart_offset, 0), max_offset)
        end_index = len(candles) - self.chart_offset
        start_index = max(0, end_index - visible_count)
        candles = candles[start_index:end_index]
        low = min(bar.low for bar in candles)
        high = max(bar.high for bar in candles)
        live_bid = getattr(self, "chart_live_bid", None)
        if live_bid is not None:
            low = min(low, live_bid)
            high = max(high, live_bid)
        margin = max((high - low) * 0.1, abs(high) * 0.00005)
        low -= margin
        high += margin
        plot_height = bottom - top
        plot_width = right - left

        def y_at(price: float) -> float:
            return bottom - (price - low) / (high - low) * plot_height

        for index in range(5):
            y = top + index * plot_height / 4
            self.chart.create_line(left, y, right, y, fill="#192630", dash=(2, 4))
            level = high - index * (high - low) / 4
            self.chart.create_text(
                right + 31,
                y,
                text=f"{level:.5f}" if abs(level) < 100 else f"{level:.2f}",
                fill=COLORS["muted"],
                font=("Segoe UI", 7),
            )
        spacing = plot_width / len(candles)
        body_width = max(2, min(9, spacing * 0.58))
        averages: list[tuple[float, float]] = []
        for index, bar in enumerate(candles):
            x = left + (index + 0.5) * spacing
            color = COLORS["green"] if bar.close >= bar.open else COLORS["red"]
            self.chart.create_line(x, y_at(bar.high), x, y_at(bar.low), fill=color, width=1)
            y_open = y_at(bar.open)
            y_close = y_at(bar.close)
            self.chart.create_rectangle(
                x - body_width / 2,
                min(y_open, y_close),
                x + body_width / 2,
                max(y_open, y_close, min(y_open, y_close) + 1),
                fill=color,
                outline=color,
            )
            window = candles[max(0, index - 19):index + 1]
            averages.append((x, y_at(sum(item.close for item in window) / len(window))))
        if len(averages) > 1:
            self.chart.create_line(
                *(coordinate for point in averages for coordinate in point),
                fill=COLORS["blue"],
                width=2,
                smooth=True,
            )
        self.chart.create_line(left, bottom, right, bottom, fill="#45535f")
        self.chart.create_text(
            left + 2,
            height - 9,
            anchor="w",
            text=datetime.fromtimestamp(candles[0].timestamp, timezone.utc).strftime(
                "%d %b %H:%M UTC"
            ),
            fill=COLORS["muted"],
            font=("Segoe UI", 7),
        )
        self.chart.create_text(
            right,
            height - 9,
            anchor="e",
            text=datetime.fromtimestamp(candles[-1].timestamp, timezone.utc).strftime(
                "%d %b %H:%M UTC"
            ),
            fill=COLORS["muted"],
            font=("Segoe UI", 7),
        )
        latest = candles[-1].close
        self.chart.create_line(
            left,
            y_at(latest),
            right,
            y_at(latest),
            fill=COLORS["green"],
            dash=(3, 3),
        )
        self.chart.create_rectangle(
            right + 1,
            y_at(latest) - 8,
            right + 56,
            y_at(latest) + 8,
            fill=COLORS["green"],
            outline="",
        )
        self.chart.create_text(
            right + 28,
            y_at(latest),
            text=f"{latest:g}",
            fill="#04080c",
            font=("Segoe UI", 7, "bold"),
        )
        if live_bid is not None:
            live_y = y_at(live_bid)
            self.chart.create_line(
                left,
                live_y,
                right,
                live_y,
                fill=COLORS["yellow"],
                dash=(2, 2),
            )
            self.chart.create_rectangle(
                right + 1,
                live_y - 8,
                right + 56,
                live_y + 8,
                fill=COLORS["yellow"],
                outline="",
            )
            self.chart.create_text(
                right + 28,
                live_y,
                text=f"{live_bid:g}",
                fill="#04080c",
                font=("Segoe UI", 7, "bold"),
            )
        signal = report.analysis.signal if report else "WAIT"
        self.chart_summary.configure(
            text=(
                f"{self.selected_symbol} · {self.chart_timeframe} · {signal} "
                f"· {latest:g} · live {live_bid:g}"
                if live_bid is not None
                else f"{self.selected_symbol} · {self.chart_timeframe} · {signal} · {latest:g}"
            )
        )
        self._draw_chart_crosshair(
            candles,
            spacing,
            left,
            right,
            top,
            bottom,
            low,
            high,
        )

    def _reset_chart_navigation(self) -> None:
        self.chart_visible_bars = 65
        self.chart_offset = 0
        self.chart_cursor = None
        self.chart_drag_start = None
        self.chart_candles = ()

    def _reset_chart_view(self) -> None:
        self._reset_chart_navigation()
        self._draw_chart()

    def _zoom_chart_in(self) -> None:
        self._change_chart_zoom(0.8)

    def _zoom_chart_out(self) -> None:
        self._change_chart_zoom(1.25)

    def _change_chart_zoom(self, factor: float, anchor_x: int | None = None) -> None:
        total = len(self.chart_candles)
        if total < 2:
            return
        width = max(1, self.chart.winfo_width())
        left, right = 10, width - 58
        plot_width = max(1, right - left)
        fraction = (
            min(1.0, max(0.0, (anchor_x - left) / plot_width))
            if anchor_x is not None
            else 0.5
        )
        old_count = min(self.chart_visible_bars, total)
        old_start = max(0, total - self.chart_offset - old_count)
        anchor_index = old_start + fraction * old_count
        new_count = min(200, max(8, round(self.chart_visible_bars * factor)))
        new_start = round(anchor_index - fraction * min(new_count, total))
        new_start = min(max(new_start, 0), max(0, total - new_count))
        self.chart_visible_bars = new_count
        self.chart_offset = max(0, total - new_count - new_start)
        self._draw_chart()

    def _on_chart_wheel(self, event: tk.Event) -> str:
        delta = getattr(event, "delta", 0)
        if delta:
            zoom_in = delta > 0
        else:
            zoom_in = getattr(event, "num", 0) == 4
        self._change_chart_zoom(0.8 if zoom_in else 1.25, getattr(event, "x", None))
        return "break"

    def _on_chart_drag_start(self, event: tk.Event) -> None:
        bar_count = max(1, min(self.chart_visible_bars, len(self.chart_candles)))
        self.chart_drag_start = (
            event.x,
            self.chart_offset,
            max(1, self.chart.winfo_width() - 68) // bar_count,
        )
        self.chart_cursor = (event.x, event.y)

    def _on_chart_drag(self, event: tk.Event) -> None:
        if self.chart_drag_start is None:
            return
        start_x, start_offset, spacing = self.chart_drag_start
        visible_count = min(self.chart_visible_bars, len(self.chart_candles))
        max_offset = max(0, len(self.chart_candles) - visible_count)
        self.chart_offset = min(
            max(start_offset + round((start_x - event.x) / spacing), 0),
            max_offset,
        )
        self.chart_cursor = (event.x, event.y)
        self._draw_chart()

    def _on_chart_drag_end(self, event: tk.Event) -> None:
        self.chart_drag_start = None
        self.chart_cursor = (event.x, event.y)
        self._draw_chart()

    def _on_chart_motion(self, event: tk.Event) -> None:
        self.chart_cursor = (event.x, event.y)
        self._draw_chart()

    def _on_chart_leave(self, _event: tk.Event) -> None:
        if self.chart_drag_start is not None:
            return
        self.chart_cursor = None
        self._draw_chart()

    def _draw_chart_crosshair(
        self,
        candles: tuple[Any, ...] | list[Any],
        spacing: float,
        left: int,
        right: int,
        top: int,
        bottom: int,
        low: float,
        high: float,
    ) -> None:
        if self.chart_cursor is None:
            return
        x, y = self.chart_cursor
        if not (left <= x <= right and top <= y <= bottom):
            return
        index = min(len(candles) - 1, max(0, int((x - left) / spacing)))
        candle = candles[index]
        price = high - (y - top) / (bottom - top) * (high - low)
        crosshair_x = left + (index + 0.5) * spacing
        self.chart.create_line(
            crosshair_x, top, crosshair_x, bottom, fill="#7b8995", dash=(3, 3)
        )
        self.chart.create_line(
            left, y, right, y, fill="#7b8995", dash=(3, 3)
        )
        self.chart.create_rectangle(
            right + 1, y - 8, right + 56, y + 8, fill=COLORS["panel_alt"], outline=""
        )
        self.chart.create_text(
            right + 28,
            y,
            text=f"{price:.5f}" if abs(price) < 100 else f"{price:.2f}",
            fill=COLORS["text"],
            font=("Segoe UI", 7, "bold"),
        )
        self.chart.create_rectangle(
            max(left, min(right - 102, crosshair_x - 51)),
            bottom + 1,
            max(left, min(right - 102, crosshair_x - 51)) + 102,
            bottom + 17,
            fill=COLORS["panel_alt"],
            outline="",
        )
        self.chart.create_text(
            max(left, min(right - 102, crosshair_x - 51)) + 51,
            bottom + 9,
            text=datetime.fromtimestamp(candle.timestamp, timezone.utc).strftime(
                "%d %b %H:%M"
            ),
            fill=COLORS["text"],
            font=("Segoe UI", 7),
        )
        self.chart_summary.configure(
            text=(
                f"{self.selected_symbol} · {self.chart_timeframe} · "
                f"O {candle.open:g}  H {candle.high:g}  "
                f"L {candle.low:g}  C {candle.close:g}"
            )
        )

    def _draw_performance_chart(
        self,
        history: tuple[tuple[int, float], ...],
    ) -> None:
        if not hasattr(self, "performance_chart"):
            return
        canvas = self.performance_chart
        canvas.delete("all")
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        if width < 80 or height < 50:
            return
        if not history:
            canvas.create_text(
                width / 2,
                height / 2,
                text="Journal performance unavailable",
                fill=COLORS["muted"],
                font=("Segoe UI", 8),
            )
            return

        cumulative = [0.0]
        for _, net in history:
            cumulative.append(cumulative[-1] + net)
        low = min(cumulative)
        high = max(cumulative)
        padding = max((high - low) * 0.15, 0.5)
        low -= padding
        high += padding
        left, right, top, bottom = 28, width - 8, 8, height - 19
        if right <= left or bottom <= top:
            return

        def y_at(value: float) -> float:
            return bottom - (value - low) / (high - low) * (bottom - top)

        for fraction in (0, 0.5, 1):
            y = top + (bottom - top) * fraction
            canvas.create_line(
                left,
                y,
                right,
                y,
                fill="#16262d",
                dash=(2, 4),
            )
            value = high - (high - low) * fraction
            canvas.create_text(
                2,
                y,
                anchor="w",
                text=f"{value:+.0f}",
                fill=COLORS["muted"],
                font=("Segoe UI", 7),
            )

        points = [
            (
                left + index * (right - left) / (len(cumulative) - 1),
                y_at(value),
            )
            for index, value in enumerate(cumulative)
        ]
        fill_color = "#103321" if cumulative[-1] >= 0 else "#35191d"
        canvas.create_polygon(
            *(coordinate for point in points for coordinate in point),
            right,
            y_at(0),
            left,
            y_at(0),
            fill=fill_color,
            outline="",
        )
        line_color = COLORS["green"] if cumulative[-1] >= 0 else COLORS["red"]
        canvas.create_line(
            *(coordinate for point in points for coordinate in point),
            fill=line_color,
            width=2,
            smooth=True,
        )
        for index, (timestamp, _) in enumerate(history, start=1):
            x, y = points[index]
            canvas.create_oval(
                x - 2,
                y - 2,
                x + 2,
                y + 2,
                fill=line_color,
                outline=line_color,
            )
            canvas.create_text(
                x,
                height - 7,
                text=datetime.fromtimestamp(timestamp, timezone.utc).strftime("%a"),
                fill=COLORS["muted"],
                font=("Segoe UI", 7),
            )

    def _on_performance_resize(self, event: tk.Event) -> None:
        _ = event
        self._draw_performance_chart(self.performance_history)

    def _update_market_context(self) -> None:
        if not hasattr(self, "market_context"):
            return
        report = next(
            (
                item
                for item in self.last_cycle.reports
                if item.analysis.symbol == self.selected_symbol
            ),
            None,
        ) if self.last_cycle else None
        if report is None:
            return
        challenge = "; ".join(report.challenge.reasons) or "All challenger checks passed."
        self.market_context.configure(
            text=(
                f"{report.analysis.reason}  ·  "
                f"Memory critic: {report.memory_review.message}  ·  "
                f"Agent committee: {report.agent_verdict.rationale}  ·  "
                f"Local LLM: {report.llm_advisory.display_summary or report.llm_advisory.status}  ·  "
                f"Challenge: {challenge}  ·  "
                f"Volume: {report.lot_note}  ·  "
                f"Scenario: {report.simulation.message}"
            )
        )

    def _on_chart_resize(self, event: tk.Event) -> None:
        _ = event
        self._draw_chart()

    def _update_clock(self) -> None:
        if not self.root.winfo_exists():
            return
        self.clock_label.configure(
            text=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        )
        self.root.after(1000, self._update_clock)

    @staticmethod
    def _create_tray_image() -> Image.Image:
        image = Image.new("RGBA", (64, 64), COLORS["sidebar"])
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((5, 5, 59, 59), radius=13, fill="#0b1c16", outline=COLORS["green"], width=2)
        draw.line((15, 44, 26, 33, 34, 39, 49, 19), fill=COLORS["green"], width=5, joint="curve")
        draw.polygon(((43, 18), (51, 15), (50, 24)), fill=COLORS["green"])
        return image

    def _start_tray_icon(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("Show Forex Trading Desk", self._tray_restore, default=True),
            pystray.MenuItem("Minimize to tray", self._tray_minimize),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit app", self._tray_exit),
        )
        self.tray_icon = pystray.Icon(
            "ForexTradingDesk",
            self._create_tray_image(),
            "Forex Trading Desk",
            menu,
        )
        try:
            self.tray_icon.run_detached()
        except Exception as error:
            self.tray_icon = None
            messagebox.showerror(
                "System tray unavailable",
                f"Could not create the system-tray icon: {error}\n"
                "The app will close normally when you click its close button.",
                parent=self.root,
            )

    def _tray_restore(self, icon: Any, item: Any) -> None:
        _ = icon, item
        self.events.put(("tray_restore", ""))

    def _tray_minimize(self, icon: Any, item: Any) -> None:
        _ = icon, item
        self.events.put(("tray_minimize", ""))

    def _tray_exit(self, icon: Any, item: Any) -> None:
        _ = icon, item
        self.events.put(("tray_exit", ""))

    def _restore_from_tray(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    def _minimize_to_tray(self) -> None:
        if self.tray_icon is None:
            self._request_exit()
            return
        self.root.withdraw()
        if self.tray_icon:
            self.tray_icon.title = "Forex Trading Desk · Click to restore"

    def _request_exit(self) -> None:
        if self.exit_pending:
            return
        self._restore_from_tray()
        if not self.stop_event.is_set():
            if not messagebox.askyesno(
                "Exit Forex Trading Desk?",
                "This stops automated trading and exits the app. "
                "The current MT5 check will finish before the app closes.",
                parent=self.root,
            ):
                return
            self.stop_auto()
        self.exit_pending = True
        if self.busy:
            self.root.after(150, self._wait_for_exit)
        else:
            self._finish_exit()

    def _wait_for_exit(self) -> None:
        if self.busy:
            self.root.after(150, self._wait_for_exit)
            return
        self._finish_exit()

    def _finish_exit(self) -> None:
        heartbeat = getattr(self, "heartbeat", None)
        if heartbeat is not None:
            try:
                # A clean "stopped" record distinguishes a deliberate exit
                # from a crash / wedged process on the next launch.
                heartbeat.beat(status="stopped", detail="user exit")
            except Exception:
                LOGGER.exception("Could not record shutdown heartbeat")
        if self.tray_icon is not None:
            self.tray_icon.stop()
        self.root.destroy()

    @staticmethod
    def _text_area(parent: tk.Misc, height: int = 12) -> tk.Text:
        text = tk.Text(
            parent,
            wrap="word",
            height=height,
            bg=COLORS["panel"],
            fg="#dce6ef",
            insertbackground="#ffffff",
            relief="flat",
            padx=8,
            pady=8,
            font=("Consolas", 9),
            highlightthickness=0,
        )
        text.pack(fill="both", expand=True)
        text.configure(state="disabled")
        return text

    def _settings(self) -> tuple[float, float, float, float]:
        try:
            risk = float(self.risk_percent.get())
            reward = float(self.reward_risk.get())
            daily = float(self.daily_loss_limit.get())
            overall = float(self.overall_loss_limit.get())
        except ValueError as error:
            raise ValueError("Risk, R:R, daily stop, and overall stop must be numbers.") from error
        if not 0 < risk <= 2:
            raise ValueError("Risk per trade must be above 0 and no higher than 2%.")
        if not 1 <= reward <= 5:
            raise ValueError("Target R:R must be from 1:1 through 1:5.")
        if not 0 < daily <= 5:
            raise ValueError("Daily equity-loss stop must be above 0 and no higher than 5%.")
        if not 0 < overall <= 10:
            raise ValueError("Overall equity-loss stop must be above 0 and no higher than 10%.")
        return risk, reward, daily, overall

    def _refresh_task_supervisor_status(self) -> None:
        running = tuple(getattr(self, "background_tasks", {}).values())
        if running:
            status = f"Background running: {', '.join(running)} · EA runs independently"
        else:
            status = getattr(self, "background_task_issue", "") or "Background tasks idle."
        self.background_task_status.set(status)

    def _mark_background_task_started(self, task_id: str, label: str) -> None:
        self.background_tasks[task_id] = label
        LOGGER.info("Background task started: %s (%s).", task_id, label)
        self._refresh_task_supervisor_status()

    def _mark_background_task_finished(
        self,
        task_id: str,
        error: Exception | None = None,
    ) -> None:
        label = self.background_tasks.pop(task_id, task_id.replace("_", " ").title())
        if error is not None:
            LOGGER.error("Background task %s failed: %s", task_id, error)
            self.background_task_issue = f"{label} failed: {error}"
            self._schedule_local_diagnostic(label, error)
        else:
            LOGGER.info("Background task finished: %s.", task_id)
        self._refresh_task_supervisor_status()

    def _schedule_local_diagnostic(self, task: str, error: Exception) -> None:
        reviewer = getattr(
            getattr(self, "coordinator", None),
            "local_llm_reviewer",
            None,
        )
        if (
            reviewer is None
            or not reviewer.enabled
            or getattr(self, "diagnostic_busy", False)
        ):
            return
        self.diagnostic_busy = True
        self._mark_background_task_started("local_diagnostic", "Local LLM issue review")

        def work() -> None:
            try:
                context = json.dumps(
                    {
                        "task": task[:120],
                        "error_type": type(error).__name__[:120],
                        "error": str(error)[:800],
                    },
                    ensure_ascii=True,
                )
                advisory = reviewer.review(
                    {"operational_issue": context},
                    purpose="operations",
                )
                result = (
                    advisory.summary
                    if advisory.available
                    else advisory.status
                )
                if advisory.cautions:
                    result += " Cautions: " + " · ".join(advisory.cautions)
            except Exception as diagnostic_error:
                LOGGER.exception("Local LLM issue review failed for %s.", task)
                result = f"Local LLM issue review failed: {diagnostic_error}"
            self.events.put(("task_diagnostic", (task, result)))

        try:
            threading.Thread(
                target=work,
                name="desk-local-llm-diagnostic",
                daemon=True,
            ).start()
        except RuntimeError as thread_error:
            self.diagnostic_busy = False
            self._mark_background_task_finished("local_diagnostic", thread_error)

    def _start_worker(self, automatic: bool) -> None:
        if self.busy or self.cycle_busy:
            return
        risk, reward, daily, overall = self._settings()
        live_authorized = self.live_session_approved if automatic else False
        expected_account_login = self.session_account_login if automatic else None
        expected_trade_mode = self.session_trade_mode if automatic else None
        self.busy = True
        self.cycle_busy = True

        def work() -> None:
            try:
                cycle = self.coordinator.run_cycle(
                    auto_demo_enabled=automatic and not self.stop_event.is_set(),
                    allow_live_orders=live_authorized,
                    expected_account_login=expected_account_login,
                    expected_trade_mode=expected_trade_mode,
                    risk_percent=risk,
                    reward_risk=reward,
                    max_daily_loss_percent=daily,
                    max_overall_loss_percent=overall,
                    continue_check=lambda: not self.stop_event.is_set(),
                )
                # Active exit management runs after the entry cycle so
                # breakeven / trailing / partial / time exits are applied
                # even when new entries are disabled by a risk gate.
                if automatic and getattr(
                    self.coordinator, "exit_management_enabled", False
                ):
                    try:
                        exit_actions = self.coordinator.manage_open_positions(
                            allow_live_orders=live_authorized,
                        )
                        self.last_exit_actions = exit_actions
                        for message in exit_actions:
                            LOGGER.info("Exit management: %s", message)
                    except Exception as exit_error:
                        LOGGER.exception("Exit management failed: %s", exit_error)
                self.events.put(("cycle", cycle))
                # A successful poll is the liveness signal. A stale heartbeat
                # lets the launcher detect a wedged or crashed desk process.
                heartbeat = getattr(self, "heartbeat", None)
                if heartbeat is not None:
                    try:
                        heartbeat.beat(
                            status="ok",
                            detail=(
                                "automatic" if automatic else "manual"
                            ) + f"; {len(getattr(cycle, 'reports', ()))} pair reports",
                        )
                    except Exception:
                        LOGGER.exception("Could not record heartbeat")
            except Exception as error:
                reporter = getattr(self, "crash_reporter", None)
                if reporter is not None:
                    try:
                        reporter.report(
                            title="Desk cycle failure",
                            error=error,
                            context={
                                "automatic": automatic,
                                "live_authorized": live_authorized,
                            },
                        )
                    except Exception:
                        pass  # reporting must never mask the original failure
                self.events.put(("cycle_error", (automatic, error)))

        try:
            self.worker = threading.Thread(
                target=work,
                name="desk-refresh",
                daemon=True,
            )
            self.worker.start()
        except Exception:
            self.busy = False
            self.cycle_busy = False
            self.worker = None
            raise

    def refresh(self) -> None:
        try:
            self._start_worker(automatic=False)
        except ValueError as error:
            messagebox.showerror("Invalid risk settings", str(error), parent=self.root)

    def open_demo_order_test(self) -> None:
        if not self.stop_event.is_set():
            messagebox.showinfo(
                "Stop automation first",
                "The one-shot demo order test is only available while the EA is stopped.",
                parent=self.root,
            )
            return
        if self.busy or self.cycle_busy or self.demo_order_test_busy:
            messagebox.showinfo(
                "MT5 operation in progress",
                "Wait for the current MT5 operation to finish before starting a demo test.",
                parent=self.root,
            )
            return
        if self.demo_order_test_requires_close:
            messagebox.showwarning(
                "Verify the demo test position",
                "The previous test order was not confirmed closed. Refresh MT5 and close "
                "the test position before starting another test or automation.",
                parent=self.root,
            )
            return
        account = self.last_cycle.account if self.last_cycle is not None else None
        if account is None or not account.is_demo or account.login is None:
            messagebox.showerror(
                "Verified demo account required",
                "Refresh MT5 and confirm the app is connected to a demo account before testing. "
                "No order was sent.",
                parent=self.root,
            )
            return
        if not callable(
            getattr(self.coordinator.gateway, "place_demo_test_order", None)
        ):
            messagebox.showerror(
                "Demo test unavailable",
                "The configured MT5 gateway does not support a one-shot demo order test.",
                parent=self.root,
            )
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("One-shot demo order test")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")
        ttk.Label(
            frame,
            text=f"Verified demo account: {account.login}",
            font=("Segoe UI", 9, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(frame, text="Symbol").grid(row=1, column=0, sticky="w", padx=(0, 12))
        symbol = tk.StringVar(
            value=self.selected_symbol if self.selected_symbol in SYMBOLS else SYMBOLS[0]
        )
        ttk.Combobox(
            frame,
            textvariable=symbol,
            values=SYMBOLS,
            state="readonly",
            width=14,
        ).grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="Test side").grid(row=2, column=0, sticky="w", padx=(0, 12))
        side = tk.StringVar(value="BUY")
        ttk.Combobox(
            frame,
            textvariable=side,
            values=("BUY", "SELL"),
            state="readonly",
            width=14,
        ).grid(row=2, column=1, sticky="ew", pady=4)
        ttk.Label(
            frame,
            text=(
                "Demo only. Uses a 0.1% risk cap and ATR-based stops, then attempts "
                "to close the test position immediately. The selected side is not a "
                "strategy signal and does not change your strategy."
            ),
            wraplength=360,
            justify="left",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 12))
        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(
            side="right", padx=(6, 0)
        )
        ttk.Button(
            buttons,
            text="Send test order",
            command=lambda: self._submit_demo_order_test(
                symbol.get(),
                side.get(),
                dialog,
            ),
            style="Primary.TButton",
        ).pack(side="right")

    def _submit_demo_order_test(
        self,
        symbol: str,
        side: str,
        dialog: tk.Toplevel | None = None,
    ) -> None:
        if (
            not self.stop_event.is_set()
            or self.busy
            or self.cycle_busy
            or self.demo_order_test_busy
            or self.demo_order_test_requires_close
        ):
            messagebox.showinfo(
                "MT5 is busy",
                "Stop automation and wait for the current MT5 operation to finish. "
                "No test order was sent.",
                parent=self.root,
            )
            return
        if symbol not in SYMBOLS or side not in {"BUY", "SELL"}:
            messagebox.showerror(
                "Invalid demo test",
                "Choose a supported symbol and either BUY or SELL. No order was sent.",
                parent=self.root,
            )
            return
        account = self.last_cycle.account if self.last_cycle is not None else None
        if account is None or not account.is_demo or account.login is None:
            messagebox.showerror(
                "Verified demo account required",
                "Refresh MT5 and verify the demo account before testing. No order was sent.",
                parent=self.root,
            )
            return
        place_test_order = getattr(
            self.coordinator.gateway, "place_demo_test_order", None
        )
        if not callable(place_test_order):
            messagebox.showerror(
                "Demo test unavailable",
                "The configured MT5 gateway does not support a one-shot demo order test.",
                parent=self.root,
            )
            return
        accepted = messagebox.askyesno(
            "Confirm demo order test",
            (
                f"Send one {side} test order for {symbol} on verified DEMO account "
                f"{account.login}? The order uses a 0.1% risk cap, an ATR-based stop "
                "and 1:1 target, and will be closed immediately if MT5 confirms the "
                "position. Demo spread or commission may still be recorded. "
                "No strategy settings will change."
            ),
            parent=self.root,
        )
        if not accepted:
            return

        if dialog is not None:
            dialog.destroy()
        self.demo_order_test_busy = True
        self.demo_order_test_symbol = symbol
        self.demo_order_test_login = account.login
        self.demo_order_test_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.bot_status.set(f"Sending one {side} demo test order for {symbol}…")

        def work() -> None:
            try:
                result = place_test_order(
                    symbol,
                    side,
                    expected_account_login=account.login,
                )
                self.events.put(("demo_order_test", result))
            except Exception as error:
                self.events.put(("demo_order_test_error", error))

        try:
            self.demo_order_test_worker = threading.Thread(
                target=work,
                name="desk-demo-order-test",
                daemon=True,
            )
            self.demo_order_test_worker.start()
        except RuntimeError as error:
            self.demo_order_test_busy = False
            self.demo_order_test_symbol = None
            self.demo_order_test_login = None
            self.demo_order_test_button.configure(state="normal")
            self.start_button.configure(state="normal")
            LOGGER.exception("Could not start the one-shot demo order test.")
            messagebox.showerror(
                "Demo test could not start",
                f"No demo order was sent: {error}",
                parent=self.root,
            )

    def start_auto(self, *, demo_forward_test: bool = False) -> None:
        if self.demo_order_test_requires_close:
            messagebox.showwarning(
                "Verify the demo test position",
                "The previous test order was not confirmed closed. Refresh MT5 and close "
                "the test position before starting automation.",
                parent=self.root,
            )
            return
        if self.demo_order_test_busy:
            messagebox.showinfo(
                "Demo test in progress",
                "Wait for the one-shot demo order test to finish before starting automation.",
                parent=self.root,
            )
            return
        if not self.stop_event.is_set():
            messagebox.showinfo(
                "Automation already running",
                "Stop the current automated session before starting another test.",
                parent=self.root,
            )
            return
        if self.busy:
            messagebox.showinfo(
                "Wait for the current check",
                "Wait for the current MT5 check to finish before starting automation.",
                parent=self.root,
            )
            return
        if self.last_cycle is None:
            messagebox.showinfo(
                "Refresh account first",
                "Refresh the MT5 account before starting the EA so the connected account can be verified.",
                parent=self.root,
            )
            self.refresh()
            return
        try:
            self._settings()
        except ValueError as error:
            messagebox.showerror("Invalid risk settings", str(error), parent=self.root)
            return
        account = self.last_cycle.account
        if demo_forward_test and not account.is_demo:
            messagebox.showerror(
                "Demo account required",
                "Forward testing is disabled unless MT5 confirms a demo account. "
                "No live orders were started.",
                parent=self.root,
            )
            return
        if not (account.is_demo or account.is_real):
            messagebox.showerror(
                "Account not supported",
                "This MT5 account is not enabled for automated orders.",
                parent=self.root,
            )
            return
        if account.login is None:
            messagebox.showerror(
                "Account login unavailable",
                "Automation is blocked because the connected account login could not be verified.",
                parent=self.root,
            )
            return
        is_live = account.is_real
        if is_live and not self.allow_live_var.get():
            messagebox.showwarning(
                "Order authorization required",
                "Open Settings and enable order authorization before starting.",
                parent=self.root,
            )
            self._show_page("Settings")
            return
        confirmation = (
            (
                "This forward test will use the verified MT5 DEMO account only. "
                "The existing strategy can submit demo BUY/SELL orders, with ATR stops, "
                "configured risk limits, and the three-position cap. "
                "It will not run on a live account. Start the demo forward test?"
            )
            if demo_forward_test
            else (
                "This enables automated order submission on the connected MT5 account. "
                "Orders can involve real funds and can lose money. "
                "The strategy requires aligned 10/30 SMA trends on closed H4, H1, M30, and M15 candles, "
                "plus a closed M5 crossover. It can open BUY and SELL trades with ATR stops "
                "and the configured risk/reward settings. It allows at most 3 open desk positions, "
                "stops new entries at the configured daily/overall equity-loss limits, and "
                "closes desk losers first before rechecking the limits. Continue?"
            )
        )
        accepted = messagebox.askyesno(
            "Start automated trading?",
            confirmation,
            parent=self.root,
        )
        if not accepted:
            return
        self.live_session_approved = is_live and self.allow_live_var.get()
        self.forward_test_active = demo_forward_test
        if demo_forward_test:
            self.forward_test_started_at = int(datetime.now(timezone.utc).timestamp())
            self.forward_test_status.set(
                f"Starting on verified DEMO account {account.login}…"
            )
        self.session_account_login = account.login
        self.session_trade_mode = account.trade_mode
        self.stop_event.clear()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.header_status.set("●  EA STATUS: STARTING")
        self.status_indicator.configure(fg=COLORS["yellow"])
        self.bot_status.set("Starting automated checks…")
        self._auto_loop()

    def _auto_loop(self) -> None:
        self.auto_after_id = None
        if self.stop_event.is_set():
            return
        try:
            self._start_worker(automatic=True)
        except Exception as error:
            self._report_automation_error(error)
        finally:
            if not self.stop_event.is_set() and self.auto_after_id is None:
                self.auto_after_id = self.root.after(
                    POLL_SECONDS * 1000,
                    self._auto_loop,
                )

    def _report_automation_error(self, error: Exception) -> None:
        LOGGER.error(
            "Automated refresh failed; the next scheduled cycle will retry.",
            exc_info=(type(error), error, error.__traceback__),
        )
        self.background_task_issue = f"EA refresh failed: {error}"
        self._refresh_task_supervisor_status()
        self._schedule_local_diagnostic("EA refresh", error)
        if self.stop_event.is_set():
            self.bot_status.set(f"Refresh failed: {error}")
            self.header_status.set("●  EA STATUS: ERROR")
            self.status_indicator.configure(fg=COLORS["red"])
            return
        self.bot_status.set(
            f"Automated cycle failed: {error}. Retrying in approximately "
            f"{POLL_SECONDS} seconds after a fresh MT5, account, and risk check."
        )
        self.header_status.set("●  EA STATUS: RETRYING")
        self.status_indicator.configure(fg=COLORS["yellow"])

    def stop_auto(self) -> None:
        self.stop_event.set()
        was_forward_testing = self.forward_test_active
        self.forward_test_active = False
        self.live_session_approved = False
        self.session_account_login = None
        self.session_trade_mode = None
        if self.auto_after_id is not None:
            self.root.after_cancel(self.auto_after_id)
            self.auto_after_id = None
        self._stop_live_ticker()
        self.start_button.configure(state="disabled" if self.busy else "normal")
        self.stop_button.configure(state="disabled")
        self._set_baseline_buttons("normal")
        self.header_status.set("●  EA STATUS: STOPPED")
        self.status_indicator.configure(fg=COLORS["muted"])
        self.bot_status.set(
            "Stopping after the current check; no further orders will be started."
            if self.busy
            else "Stopped. No orders will be sent."
        )
        if was_forward_testing:
            stopped_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            self.forward_test_status.set(
                f"Demo forward test stopped at {stopped_at}; results remain in the journal."
            )
            if self.current_page == "Strategy Lab":
                self._render_strategy_lab()

    def toggle_live_ticker(self) -> None:
        if self.live_ticker_enabled:
            self._stop_live_ticker()
        else:
            self._start_live_ticker()

    def _start_live_ticker(self) -> None:
        if self.live_ticker_enabled or self.live_ticker_busy:
            return
        self.live_ticker_enabled = True
        self.live_ticker_var.set("Live price feed: running.")
        self.live_status_label.configure(fg=COLORS["green"])
        self.live_toggle_button.configure(text="Live Feed · ON")
        self._tick_live_quotes()

    def _stop_live_ticker(self) -> None:
        self.live_ticker_enabled = False
        if self.live_ticker_after_id is not None:
            try:
                self.root.after_cancel(self.live_ticker_after_id)
            except tk.TclError:
                pass
            self.live_ticker_after_id = None
        self.live_ticker_var.set("Live price feed is off.")
        self.live_status_label.configure(fg=COLORS["muted"])
        self.live_toggle_button.configure(text="Live Feed")

    def _tick_live_quotes(self) -> None:
        if not self.live_ticker_enabled or self.live_ticker_busy:
            return
        self.live_ticker_busy = True
        self.events.put(("live_tick_start", None))

        def work() -> None:
            try:
                quote = self.coordinator.gateway.read_live_quotes(SYMBOLS)
                self.events.put(("live_tick_done", quote))
            except Exception as error:
                self.events.put(("live_tick_error", error))

        try:
            threading.Thread(target=work, name="desk-live-ticker", daemon=True).start()
        except RuntimeError as error:
            self.live_ticker_busy = False
            self.events.put(("live_tick_error", error))

    def _process_live_quote(self, quote: DeskLiveQuote) -> None:
        self.live_ticker_busy = False
        if quote.error:
            self.live_ticker_var.set(f"Live feed error: {quote.error}")
            self.live_status_label.configure(fg=COLORS["red"])
            if self.live_ticker_enabled:
                self.live_ticker_after_id = self.root.after(
                    5000, self._tick_live_quotes
                )
            return
        self.live_account = quote.account
        self.live_quotes = {q.symbol: q for q in quote.quotes}
        if quote.account is not None:
            self.live_ticker_var.set(
                f"Live feed · equity {quote.account.equity:,.2f} "
                f"balance {quote.account.balance:,.2f}"
            )
        self.live_status_label.configure(fg=COLORS["green"])
        self._apply_live_quote_to_ui()
        if self.live_ticker_enabled:
            self.live_ticker_after_id = self.root.after(
                3000, self._tick_live_quotes
            )

    def _apply_live_quote_to_ui(self) -> None:
        if self.live_account is not None:
            acct = self.live_account
            balance = acct.balance
            equity = acct.equity
            free_margin = acct.free_margin if acct.free_margin is not None else 0.0
            margin_level = acct.margin_level if acct.margin_level is not None else 0.0
            self._set_metric("balance", f"{balance:,.2f} USD", is_live=True)
            self._set_metric("equity", f"{equity:,.2f} USD", is_live=True)
            self._set_metric(
                "free_margin",
                f"{free_margin:,.2f} USD",
                is_live=True,
            )
            self._set_metric(
                "margin_level",
                f"{margin_level:.1f}%",
                is_live=True,
            )
        selected = self.selected_symbol
        quote = self.live_quotes.get(selected)
        if quote is not None and quote.bid is not None:
            self._update_chart_live_price(quote.bid)
        self._update_positions_live_pl()

    def _set_metric(
        self, key: str, value: str, *, is_live: bool = False, positive: bool = True
    ) -> None:
        label = self.metric_labels.get(key)
        if label is None:
            return
        label.configure(text=value)
        if is_live:
            label.configure(fg=COLORS["green"] if positive else COLORS["red"])
        else:
            label.configure(fg=COLORS["text"])

    def _update_chart_live_price(self, bid: float) -> None:
        self.chart_live_bid = bid
        if self.current_page == "Dashboard":
            self._draw_chart()

    def _update_positions_live_pl(self) -> None:
        if self.current_page != "Dashboard":
            return
        quote = self.live_quotes.get(self.selected_symbol)
        if quote is None:
            return
        position_map = {p.ticket: p for p in quote.positions}
        for child in self.positions_table.get_children():
            values = self.positions_table.item(child, "values")
            if not values:
                continue
            try:
                ticket = int(values[0])
            except (ValueError, TypeError):
                continue
            position = position_map.get(ticket)
            if position is None:
                continue
            pnl = position.profit
            self.positions_table.set(child, "PL", f"{pnl:+.2f}")
            self.positions_table.item(
                child, tags=("pnl_positive" if pnl >= 0 else "pnl_negative",)
            )

    def _get_selected_position_ticket(self) -> int | None:
        selection = self.positions_table.selection()
        if not selection:
            return None
        values = self.positions_table.item(selection[0], "values")
        if not values or len(values) < 1:
            return None
        try:
            return int(values[0])
        except (ValueError, TypeError):
            return None

    def _get_position_by_ticket(self, ticket: int):
        for symbol, quote in self.live_quotes.items():
            for position in quote.positions:
                if position.ticket == ticket:
                    return position
        if self.last_cycle is not None:
            for report in self.last_cycle.reports:
                for position in report.snapshot.positions:
                    if position.ticket == ticket:
                        return position
        return None

    def _on_positions_table_double_click(self, event) -> None:
        region = self.positions_table.identify_region(event.x, event.y)
        if region != "cell":
            return
        column = self.positions_table.identify_column(event.x)
        if column != "#9":
            return
        ticket = self._get_selected_position_ticket()
        if ticket is None:
            return
        self._close_position_by_ticket(ticket)

    def _close_position_by_ticket(self, ticket: int) -> None:
        position = self._get_position_by_ticket(ticket)
        if position is None:
            self.local_llm_trader_status.set(
                f"Position {ticket} not found."
            )
            return
        broker = self.coordinator.gateway.read_snapshot((position.symbol,))
        if broker.account is None:
            self.local_llm_trader_status.set(
                f"Cannot close position {ticket}: no account data."
            )
            return
        allow_live = broker.account.is_demo or (
            broker.account.is_real and self.allow_live_var.get()
        )
        action = self.coordinator._close_position(
            ticket, position.symbol, broker.account, allow_live_orders=allow_live
        )
        self.local_llm_trader_status.set(action)

    def _close_selected_position(self) -> None:
        ticket = self._get_selected_position_ticket()
        if ticket is None:
            self.local_llm_trader_status.set("No position selected.")
            return
        self._close_position_by_ticket(ticket)

    def _partial_close_selected_position(self) -> None:
        ticket = self._get_selected_position_ticket()
        if ticket is None:
            self.local_llm_trader_status.set("No position selected.")
            return
        position = self._get_position_by_ticket(ticket)
        if position is None:
            self.local_llm_trader_status.set(
                f"Position {ticket} not found."
            )
            return
        broker = self.coordinator.gateway.read_snapshot((position.symbol,))
        if broker.account is None:
            self.local_llm_trader_status.set(
                f"Cannot partial close position {ticket}: no account data."
            )
            return
        half = round(float(position.volume) / 2.0, 2)
        if half <= 0:
            self.local_llm_trader_status.set(
                f"Cannot partial close position {ticket}: computed volume is zero."
            )
            return
        allow_live = broker.account.is_demo or (
            broker.account.is_real and self.allow_live_var.get()
        )
        try:
            if broker.account.is_demo:
                action = self.coordinator.gateway.close_demo_position(
                    ticket, position.symbol, volume=half
                )
            elif allow_live and broker.account.login is not None:
                action = self.coordinator.gateway.close_live_position(
                    ticket,
                    position.symbol,
                    volume=half,
                    live_authorized=True,
                    expected_account_login=broker.account.login,
                )
            else:
                self.local_llm_trader_status.set(
                    f"BLOCKED: live partial close for ticket {ticket} requires "
                    "the armed live-orders checkbox and a verified account login."
                )
                return
        except Exception as error:
            action = f"Partial close failed for ticket {ticket}: {error}"
        self.local_llm_trader_status.set(action)

    def _close_all_desk_positions(self) -> None:
        closed = 0
        errors = []
        if self.last_cycle is not None:
            for report in self.last_cycle.reports:
                for position in report.snapshot.positions:
                    if position.magic != DESK_MAGIC:
                        continue
                    broker = self.coordinator.gateway.read_snapshot(
                        (position.symbol,)
                    )
                    if broker.account is None:
                        errors.append(
                            f"ticket {position.ticket}: no account data"
                        )
                        continue
                    allow_live = broker.account.is_demo or (
                        broker.account.is_real and self.allow_live_var.get()
                    )
                    action = self.coordinator._close_position(
                        position.ticket,
                        position.symbol,
                        broker.account,
                        allow_live_orders=allow_live,
                    )
                    if "filled" in action.lower() or "closed" in action.lower():
                        closed += 1
                    else:
                        errors.append(
                            f"ticket {position.ticket}: {action}"
                        )
        if errors:
            self.local_llm_trader_status.set(
                f"Closed {closed} positions. Errors: {'; '.join(errors[:3])}"
            )
        else:
            self.local_llm_trader_status.set(
                f"Closed {closed} DESK positions."
            )

    def _drain_events(self) -> None:
        try:
            self._process_events()
        except Exception as error:
            LOGGER.exception("Could not process a desktop event.")
            if hasattr(self, "background_task_status"):
                self.background_task_issue = f"Desktop UI update failed: {error}"
                self._refresh_task_supervisor_status()
                self._schedule_local_diagnostic("Desktop UI update", error)
            try:
                self.bot_status.set(
                    f"Desktop update failed: {error}. "
                    "Automation state is unchanged; see the runtime log."
                )
            except (AttributeError, tk.TclError):
                LOGGER.exception("Could not display the desktop event failure.")
        finally:
            if not self.exit_pending:
                try:
                    self.root.after(150, self._drain_events)
                except tk.TclError:
                    LOGGER.info("Desktop event polling stopped because the window closed.")

    def _process_events(self) -> None:
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind in {"cycle", "cycle_error"}:
                    self.busy = False
                    self.cycle_busy = False
                elif kind in {"reset", "reset_error"}:
                    self.busy = False
                if kind in {"demo_order_test", "demo_order_test_error"}:
                    self.demo_order_test_busy = False
                if (
                    self.stop_event.is_set()
                    and not self.demo_order_test_busy
                    and not self.demo_order_test_requires_close
                ):
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                if kind == "tray_restore":
                    self._restore_from_tray()
                elif kind == "tray_minimize":
                    self._minimize_to_tray()
                elif kind == "tray_exit":
                    self._request_exit()
                elif kind == "cycle" and isinstance(value, DeskCycle):
                    self._render(value)
                    self._queue_telegram_trade_alerts(value)
                    self._render_strategy_selection()
                    self._maybe_schedule_daily_strategy_sweep(value)
                elif kind == "cycle_error" and isinstance(value, tuple):
                    automatic, error = value
                    if isinstance(error, Exception):
                        if automatic and not self.stop_event.is_set():
                            self._report_automation_error(error)
                        else:
                            LOGGER.error("MT5 refresh failed: %s", error)
                            self.bot_status.set(f"Refresh failed: {error}")
                            self.background_task_issue = f"MT5 refresh failed: {error}"
                            self._refresh_task_supervisor_status()
                            self._schedule_local_diagnostic("MT5 refresh", error)
                elif kind == "demo_order_test" and isinstance(value, str):
                    self.demo_order_test_requires_close = value.startswith(
                        ("TEST ORDER OPEN:", "TEST ORDER STATUS UNKNOWN:")
                    )
                    self.demo_order_test_button.configure(
                        state="disabled" if self.demo_order_test_requires_close else "normal"
                    )
                    self.start_button.configure(
                        state="disabled" if self.demo_order_test_requires_close else "normal"
                    )
                    if not self.demo_order_test_requires_close:
                        self.demo_order_test_symbol = None
                        self.demo_order_test_login = None
                    self.bot_status.set(value)
                    if value.startswith("TEST COMPLETE:"):
                        messagebox.showinfo(
                            "Demo order test complete",
                            value,
                            parent=self.root,
                        )
                    else:
                        if self.demo_order_test_requires_close:
                            value += (
                                "\nRefresh MT5 after closing it to verify the position "
                                "is gone before resuming automation."
                            )
                            self.bot_status.set(value)
                        messagebox.showwarning(
                            "Demo order test needs attention",
                            value,
                            parent=self.root,
                        )
                elif kind == "demo_order_test_error" and isinstance(value, Exception):
                    self.demo_order_test_requires_close = True
                    self.demo_order_test_button.configure(state="disabled")
                    self.start_button.configure(state="disabled")
                    LOGGER.exception(
                        "One-shot demo order test failed.",
                        exc_info=(type(value), value, value.__traceback__),
                    )
                    self.bot_status.set(
                        f"Demo order test failed; verify MT5 before resuming automation: {value}"
                    )
                    messagebox.showerror(
                        "Demo order test failed",
                        (
                            "Refresh MT5 and verify whether a position was opened. "
                            f"Close any test position before resuming automation. {value}"
                        ),
                        parent=self.root,
                    )
                elif kind == "strategy_sweep" and isinstance(value, tuple):
                    self.strategy_sweep_busy = False
                    self._mark_background_task_finished("strategy_sweep")
                    if all(isinstance(item, StrategySweepResult) for item in value):
                        results = value
                        selected = next(
                            (
                                item
                                for item in results
                                if item.symbol == self.strategy_symbol.get()
                            ),
                            results[0] if results else None,
                        )
                        if selected is not None:
                            self.strategy_sweep_result = selected
                            self.strategy_sweep_status.set(selected.report_text)
                            if selected.recommendation.strategy_id is not None:
                                label = next(
                                    (
                                        text
                                        for text, candidate_id
                                        in self.strategy_candidate_ids_by_label.items()
                                        if candidate_id
                                        == selected.recommendation.strategy_id
                                    ),
                                    None,
                                )
                                if label is not None:
                                    self.strategy_approval_choice.set(label)
                        self._render_strategy_selection()
                elif kind == "strategy_sweep_error" and isinstance(value, Exception):
                    self.strategy_sweep_busy = False
                    self.strategy_sweep_status.set(
                        f"Candidate evaluation failed: {value}"
                    )
                    self._mark_background_task_finished("strategy_sweep", value)
                elif kind == "llm_learning_review" and isinstance(value, str):
                    self.learning_review_busy = False
                    self._mark_background_task_finished("learning_review")
                    self.learning_llm_review_status.set(value)
                elif kind == "llm_learning_review_error" and isinstance(value, Exception):
                    self.learning_review_busy = False
                    self._mark_background_task_finished("learning_review", value)
                    self.learning_llm_review_status.set(f"Trade review failed: {value}")
                elif kind == "trader_decision":
                    self.cycle_busy = False
                    self._mark_background_task_finished("trader_decision")
                    if isinstance(value, LLMTradeDecision):
                        self.local_llm_trader_decision.set(
                            f"{value.action} {value.symbol} · confidence {value.confidence}% · "
                            f"{value.reasoning}"
                        )
                        self.local_llm_trader_status.set(value.status)
                    elif isinstance(value, str):
                        self.local_llm_trader_decision.set(value)
                elif kind == "task_diagnostic" and isinstance(value, tuple):
                    task, result = value
                    self.diagnostic_busy = False
                    self.background_task_issue = f"Local LLM diagnostic for {task}: {result}"
                    self._mark_background_task_finished("local_diagnostic")
                    self._refresh_task_supervisor_status()
                elif kind in {"telegram_test", "telegram_alert"} and isinstance(
                    value, tuple
                ):
                    success, status = value
                    self.telegram_status.set(status)
                    if hasattr(self, "telegram_status_label"):
                        self.telegram_status_label.configure(
                            fg=COLORS["green"] if success else COLORS["red"]
                        )
                elif kind == "strategy_lab" and isinstance(value, StrategyLabResult):
                    self.strategy_lab_busy = False
                    self._mark_background_task_finished("strategy_lab")
                    self.strategy_result = value
                    self.strategy_status.set(
                        f"Validation complete · {value.symbol} · "
                        f"{len(value.report.holdout_trades)} holdout trades."
                    )
                    if self.current_page == "Strategy Lab":
                        self._render_strategy_lab()
                elif kind == "strategy_lab_error" and isinstance(value, Exception):
                    self.strategy_lab_busy = False
                    self._mark_background_task_finished("strategy_lab", value)
                    self.strategy_status.set(f"Validation failed: {value}")
                    if self.current_page == "Strategy Lab" and self.stop_event.is_set():
                        messagebox.showerror(
                            "Strategy Lab failed", str(value), parent=self.root
                        )
                elif kind == "market_tracker" and isinstance(
                    value, MarketTrackerSnapshot
                ):
                    self.market_tracker_busy = False
                    self._mark_background_task_finished("market_data")
                    self.market_tracker_snapshot = value
                    if self.current_page == "Market Data":
                        self._render_market_tracker_data()
                elif kind == "market_tracker_error" and isinstance(value, Exception):
                    self.market_tracker_busy = False
                    self._mark_background_task_finished("market_data", value)
                    self.market_tracker_status.set(f"Market data unavailable: {value}")
                elif kind == "validation" and isinstance(value, str):
                    self.backtest_busy = False
                    self._mark_background_task_finished("backtest")
                    self._show_validation_report(value)
                elif kind == "validation_error" and isinstance(value, Exception):
                    self.backtest_busy = False
                    self._mark_background_task_finished("backtest", value)
                    self.background_task_issue = (
                        f"Historical validation failed: {value}"
                    )
                    self._refresh_task_supervisor_status()
                    messagebox.showerror(
                        "Historical validation failed",
                        str(value),
                        parent=self.root,
                    )
                elif kind == "reset" and isinstance(value, str):
                    self.bot_status.set(value)
                    self._set_baseline_buttons("normal")
                elif kind == "reset_error" and isinstance(value, Exception):
                    self.bot_status.set(f"Protected account operation failed: {value}")
                    self.background_task_issue = (
                        f"Protected account operation failed: {value}"
                    )
                    self._refresh_task_supervisor_status()
                    self._set_baseline_buttons("normal")
                    self._schedule_local_diagnostic("Account risk reset", value)
                elif kind == "finnhub_test" and isinstance(value, tuple):
                    success, news_status, calendar_status = value
                    self.finnhub_test_status.set(
                        f"News: {news_status}\nCalendar: {calendar_status}"
                    )
                    if hasattr(self, "finnhub_test_label"):
                        self.finnhub_test_label.configure(
                            fg=COLORS["green"] if success else COLORS["red"]
                        )
                elif kind == "error" and isinstance(value, Exception):
                    LOGGER.error("Unclassified worker task failed: %s", value)
                    self.background_task_issue = (
                        f"Worker task failed: {value}"
                    )
                    self._refresh_task_supervisor_status()
                    self._schedule_local_diagnostic("Unclassified worker task", value)
                elif kind == "live_tick_start":
                    self.live_ticker_busy = True
                elif kind == "live_tick_done" and isinstance(value, DeskLiveQuote):
                    self._process_live_quote(value)
                elif kind == "live_tick_error" and isinstance(value, Exception):
                    self.live_ticker_busy = False
                    LOGGER.error("Live ticker failed: %s", value)
                    self.live_ticker_var.set(f"Live feed error: {value}")
                    self.live_status_label.configure(fg=COLORS["red"])
                    if self.live_ticker_enabled:
                        self.live_ticker_after_id = self.root.after(
                            5000, self._tick_live_quotes
                        )
                else:
                    error = RuntimeError(f"Unexpected worker result {kind!r}.")
                    LOGGER.error("%s", error)
                    self.background_task_issue = str(error)
                    self._refresh_task_supervisor_status()
        except queue.Empty:
            pass

    def _maybe_schedule_daily_strategy_sweep(self, cycle: DeskCycle) -> None:
        if (
            self.busy
            or self.strategy_sweep_busy
            or not hasattr(self.coordinator.gateway, "read_backtest_pair")
            or not hasattr(self.coordinator, "strategy_selection")
        ):
            return
        now = int(datetime.now(timezone.utc).timestamp())
        due_symbols = []
        try:
            for report in cycle.reports:
                m5 = report.snapshot.candles_by_timeframe.get("M5", ())
                latest_bar = latest_completed_bar_timestamp(m5, now=now)
                if latest_bar is not None and self.coordinator.strategy_selection.should_evaluate(
                    report.snapshot.requested_symbol,
                    latest_bar,
                    account_login=cycle.account.login,
                    now=datetime.now(timezone.utc),
                ):
                    due_symbols.append(report.snapshot.requested_symbol)
        except (RuntimeError, ValueError) as error:
            self.strategy_sweep_status.set(
                f"Daily candidate evaluation could not read saved schedule state: {error}"
            )
            return
        if not due_symbols:
            return
        try:
            settings = self._strategy_sweep_settings()
        except (TypeError, ValueError) as error:
            self.strategy_sweep_status.set(
                f"Daily candidate evaluation skipped because its settings are invalid: {error}"
            )
            return
        self._launch_strategy_sweep(
            tuple(due_symbols),
            settings,
            account_login=cycle.account.login,
            auto_select_demo=cycle.account.is_demo,
            allow_llm_review=False,
        )

    def reset_overall_baseline(self) -> None:
        if not self.stop_event.is_set() or self.auto_after_id is not None:
            messagebox.showinfo(
                "Stop automation first",
                "Stop automation before resetting the overall risk baseline.",
                parent=self.root,
            )
            return
        if self.busy:
            return
        account = self.last_cycle.account if self.last_cycle else None
        if account is None or account.login is None or not (
            account.is_demo
            or (
                account.is_real
                and account.login is not None
                and self.allow_live_var.get()
            )
        ):
            messagebox.showerror(
                "Account authorization required",
                "Refresh the account and authorize live orders in Settings before resetting this baseline.",
                parent=self.root,
            )
            return
        if not messagebox.askyesno(
            "Reset overall loss stop?",
            (
                "This records the connected MT5 account's current equity as the new "
                "10% overall-loss baseline and clears the overall stop. It does not reset "
                "a daily stop before the next UTC trading day. You must manually start "
                "automation again. Continue?"
            ),
            parent=self.root,
        ):
            return
        self.busy = True
        self._set_baseline_buttons("disabled")
        allow_live_orders = self.allow_live_var.get()
        expected_account_login = account.login

        def work() -> None:
            try:
                message = self.coordinator.reset_overall_baseline(
                    allow_live_orders=allow_live_orders,
                    expected_account_login=expected_account_login,
                )
                self.events.put(("reset", message))
            except Exception as error:
                self.events.put(("reset_error", error))

        self.worker = threading.Thread(target=work, name="desk-risk-reset", daemon=True)
        self.worker.start()

    def reset_portfolio_kill_switch(self) -> None:
        if not self.stop_event.is_set() or self.auto_after_id is not None:
            messagebox.showinfo(
                "Stop automation first",
                "Stop automation before resetting the portfolio kill-switch.",
                parent=self.root,
            )
            return
        if self.busy:
            return
        account = self.last_cycle.account if self.last_cycle else None
        if account is None or account.login is None or not (
            account.is_demo
            or (
                account.is_real
                and self.allow_live_var.get()
            )
        ):
            messagebox.showerror(
                "Account authorization required",
                "Refresh the account and authorize live orders in Settings before resetting the portfolio kill-switch.",
                parent=self.root,
            )
            return
        if not messagebox.askyesno(
            "Reset portfolio kill-switch?",
            (
                "This clears the connected account's persistent consecutive-loss pause "
                "and current event-spread pauses. If an event-related spread spike is "
                "still present, automation may pause entries again after the fresh "
                "spread baseline is collected. Existing positions are not changed. "
                "You must manually start automation again. Continue?"
            ),
            parent=self.root,
        ):
            return
        self.busy = True
        self._set_baseline_buttons("disabled")
        allow_live_orders = self.allow_live_var.get()
        expected_account_login = account.login

        def work() -> None:
            try:
                message = self.coordinator.reset_portfolio_kill_switch(
                    allow_live_orders=allow_live_orders,
                    expected_account_login=expected_account_login,
                )
                self.events.put(("reset", message))
            except Exception as error:
                self.events.put(("reset_error", error))

        self.worker = threading.Thread(target=work, name="desk-kill-switch-reset", daemon=True)
        self.worker.start()

    def _set_baseline_buttons(self, state: str) -> None:
        for button in getattr(self, "baseline_buttons", ()):
            button.configure(state=state)

    def _render(self, cycle: DeskCycle) -> None:
        account = cycle.account
        use_live = (
            self.live_ticker_enabled
            and self.live_account is not None
            and self.live_account.login == account.login
        )
        display_account = self.live_account if use_live else account
        self.account_status.set(
            "MT5 CONNECTED"
            + (
                f" · Account {display_account.login}"
                if display_account.login is not None
                else ""
            )
            + (" · LIVE" if use_live else "")
        )
        currency = display_account.currency or ""
        self.metric_labels["balance"].configure(
            text=f"{display_account.balance:,.2f} {currency}".strip()
        )
        self.metric_labels["equity"].configure(
            text=f"{display_account.equity:,.2f} {currency}".strip()
        )
        self.metric_labels["free_margin"].configure(
            text=(
                f"{display_account.free_margin:,.2f} {currency}".strip()
                if display_account.free_margin is not None
                else "Unavailable"
            )
        )
        self.metric_labels["margin_level"].configure(
            text=f"{display_account.margin_level:,.1f}%"
            if display_account.margin_level is not None
            else "Unavailable"
        )
        floating_pnl = display_account.equity - display_account.balance
        self.metric_detail_labels["balance"].configure(
            text="Realized result from the local trade journal"
        )
        self.metric_detail_labels["equity"].configure(
            text=(
                f"Floating P/L {floating_pnl:+,.2f} {currency} "
                f"({floating_pnl / display_account.balance:+.2%})"
                if display_account.balance
                else f"Floating P/L {floating_pnl:+,.2f} {currency}"
            ),
            fg=COLORS["green"] if floating_pnl >= 0 else COLORS["red"],
        )
        self.metric_detail_labels["free_margin"].configure(
            text=(
                f"{display_account.free_margin / display_account.equity:.1%} of equity"
                if (
                    display_account.free_margin is not None
                    and display_account.equity
                )
                else "Free margin unavailable"
            )
        )
        self.metric_detail_labels["margin_level"].configure(
            text=(
                f"Used margin {display_account.margin:,.2f} {currency}"
                if display_account.margin is not None
                else "Margin use unavailable"
            )
        )

        self.last_cycle = cycle
        self.news_status.set(cycle.news_status)
        self.calendar_status.set(cycle.calendar_status)
        self.journal_status.set(cycle.journal_status)
        self.news_summary.configure(text=cycle.news_status)
        self.calendar_summary.configure(text=cycle.calendar_status)
        self.bot_status.set(cycle.bot_status)
        if cycle.bot_status.startswith("Automation active"):
            self.header_status.set("●  EA STATUS: RUNNING")
            self.status_indicator.configure(fg=COLORS["green"])
        elif "BLOCKED" in cycle.bot_status.upper():
            self.header_status.set("●  EA STATUS: BLOCKED")
            self.status_indicator.configure(fg=COLORS["red"])
        else:
            self.header_status.set("●  EA STATUS: STOPPED")
            self.status_indicator.configure(fg=COLORS["muted"])
        if self.stop_event.is_set() and cycle.bot_status.startswith("Automation active"):
            self.header_status.set("●  EA STATUS: STOPPED")
            self.status_indicator.configure(fg=COLORS["muted"])
            self.bot_status.set("Stopped. The current refresh will not place new entries.")
        if (
            not (account.is_demo or account.is_real)
            or (
                not self.stop_event.is_set()
                and (
                    account.login != self.session_account_login
                    or account.trade_mode != self.session_trade_mode
                )
            )
            or (account.is_real and not self.live_session_approved)
        ) and not self.stop_event.is_set():
            self.stop_auto()
            self.bot_status.set("BLOCKED: connected account is not authorized; automation stopped.")
            self.header_status.set("●  EA STATUS: BLOCKED")
            self.status_indicator.configure(fg=COLORS["red"])

        self.footer_status.configure(text=self.bot_status.get())
        self.connection_status.configure(
            text="●  MT5 CONNECTED",
            fg=COLORS["red"]
            if not (account.is_demo or account.is_real)
            else COLORS["green"],
        )
        self._draw_chart()
        self._update_market_context()

        for item in self.positions_table.get_children():
            self.positions_table.delete(item)
        agent_lines = []
        activity_lines = []
        day = datetime.now(timezone.utc).date()
        day_start = int(
            datetime.combine(day, datetime.min.time(), timezone.utc).timestamp()
        )
        try:
            journal_entries = self.coordinator.journal.recent(300)
            journal_summary = self.coordinator.journal.summary(day_start)
            performance_history = self.coordinator.journal.daily_net_history(7)
        except (OSError, RuntimeError, sqlite3.Error) as error:
            journal_entries = ()
            journal_summary = None
            performance_history = ()
            self.journal_status.set(f"Journal read failed: {error}")
            self.journal_status_label.configure(fg=COLORS["red"])
        else:
            self.journal_status_label.configure(fg=COLORS["muted"])

        live_position_map: dict[int, PositionSnapshot] = {}
        if self.live_ticker_enabled:
            for symbol, quote in self.live_quotes.items():
                for position in quote.positions:
                    live_position_map[position.ticket] = position
        for report in cycle.reports:
            pair = report.snapshot
            analysis = report.analysis
            agent = self.agent_labels.get(analysis.symbol)
            if agent:
                status = analysis.signal
                verdict = (
                    "CLEARED"
                    if report.challenge.approved
                    else "WAIT"
                    if status == "WAIT"
                    else "BLOCKED"
                )
                color = (
                    COLORS["green"]
                    if status == "BUY"
                    else COLORS["red"]
                    if status == "SELL"
                    else COLORS["muted"]
                )
                agent.configure(
                    text=f"{status} · {verdict}",
                    fg=(
                        color
                        if report.challenge.approved or status == "WAIT"
                        else COLORS["yellow"]
                    ),
                )
            agent_lines.append(
                f"{analysis.symbol}: {analysis.signal} · {report.challenge.verdict}"
            )
            if not self.live_ticker_enabled:
                for position in pair.positions:
                    owner = "DESK" if position.magic == DESK_MAGIC else "OTHER"
                    self.positions_table.insert(
                        "",
                        "end",
                        values=(
                            position.ticket,
                            position.symbol,
                            position.side,
                            f"{position.volume:g}",
                            f"{position.stop_loss:g}",
                            f"{position.take_profit:g}",
                            f"{position.profit:+.2f}",
                            owner,
                            "Close",
                        ),
                        tags=(pnl_tag(position.profit),),
                    )
            if self.live_ticker_enabled and live_position_map:
                for position in live_position_map.values():
                    owner = "DESK" if position.magic == DESK_MAGIC else "OTHER"
                    self.positions_table.insert(
                        "",
                        "end",
                        values=(
                            position.ticket,
                            position.symbol,
                            position.side,
                            f"{position.volume:g}",
                            f"{position.stop_loss:g}",
                            f"{position.take_profit:g}",
                            f"{position.profit:+.2f}",
                            owner,
                            "Close",
                        ),
                        tags=(pnl_tag(position.profit),),
                    )
            if analysis.signal in {"BUY", "SELL"}:
                activity_lines.append(
                    f"{analysis.symbol} · {analysis.signal} · "
                    f"{report.challenge.verdict}\n{report.action}"
                )

        if not agent_lines:
            agent_lines.append("No pair-agent data available.")
        self.agent_status.configure(text="\n".join(agent_lines))
        if not self.positions_table.get_children():
            self.positions_table.insert(
                "",
                "end",
                values=("-", "—", "—", "—", "—", "—", "—", "No open positions"),
            )

        for entry in journal_entries:
            stamp = datetime.fromtimestamp(entry.timestamp, timezone.utc).strftime("%H:%M:%S")
            if entry.kind == "deal":
                activity_lines.append(
                    f"{stamp}  DEAL  {entry.symbol} {entry.side} · "
                    f"net {(entry.pnl or 0):+.2f}"
                )
            elif entry.kind == "decision":
                activity_lines.append(
                    f"{stamp}  INFO  {entry.symbol} {entry.signal} · {entry.action}"
                )
        self.metric_labels["today_pnl"].configure(
            text=(
                f"{journal_summary.today_net:+,.2f} {currency}".strip()
                if journal_summary is not None
                else "Unavailable"
            ),
            fg=(
                COLORS["green"]
                if journal_summary is None or journal_summary.today_net >= 0
                else COLORS["red"]
            ),
        )
        self.metric_detail_labels["today_pnl"].configure(
            text=(
                f"{journal_summary.closed_deals} closed journal deals"
                if journal_summary is not None
                else "Journal unavailable"
            )
        )
        self.performance_history = performance_history
        self._draw_performance_chart(performance_history)
        if journal_summary is None:
            self.performance_labels["net"].configure(
                text="Unavailable",
                fg=COLORS["muted"],
            )
            self.performance_labels["win_rate"].configure(
                text="—",
                fg=COLORS["muted"],
            )
            self.performance_labels["closed"].configure(
                text="—",
                fg=COLORS["muted"],
            )
        else:
            net_7d = sum(net for _, net in performance_history)
            win_rate = (
                journal_summary.positive_positions / journal_summary.closed_positions * 100
                if journal_summary.closed_positions
                else 0
            )
            self.performance_labels["net"].configure(
                text=f"{net_7d:+,.0f}",
                fg=COLORS["green"] if net_7d >= 0 else COLORS["red"],
            )
            self.performance_labels["win_rate"].configure(
                text=f"{win_rate:.0f}%",
                fg=COLORS["text"],
            )
            self.performance_labels["closed"].configure(
                text=str(journal_summary.closed_positions),
                fg=COLORS["text"],
            )
        if journal_summary and journal_summary.closed_positions:
            win_rate = (
                journal_summary.positive_positions / journal_summary.closed_positions * 100
                if journal_summary.closed_positions
                else 0
            )
            activity_lines.insert(
                0,
                (
                    f"Completed positions: {journal_summary.closed_positions} · "
                    f"Position win rate: {win_rate:.0f}% · Net: "
                    f"{journal_summary.total_net:+.2f} {currency} · "
                    f"Avg: {journal_summary.average_net:+.2f}"
                ),
            )
        else:
            activity_lines.insert(0, "No completed desk positions in the local journal.")
        self._replace_text(self.activity_text, "\n".join(activity_lines[:18]))
        headlines = cycle.headlines[:3]
        events = cycle.calendar_events[:4]
        news_lines = [
            f"{item.source}: {item.headline}"
            for item in headlines
        ]
        if events:
            news_lines.append("Upcoming scheduled events:")
            for event in events:
                stamp = datetime.fromtimestamp(event.timestamp, timezone.utc).strftime(
                "%d %b UTC · time unknown"
                if event.all_day
                else "%d %b %H:%M UTC"
                )
                news_lines.append(
                f"{stamp} · {event.country} · {event.impact.upper()} · {event.event}"
                )
        elif cycle.calendar_status.startswith("FinanceCalendar:"):
            news_lines.append("No scheduled events in the loaded calendar.")
        else:
            news_lines.append("Calendar unavailable: new entries are blocked.")
        self._replace_text(self.news_text, "\n".join(news_lines))
        self._verify_demo_test_position(cycle)

    def _verify_demo_test_position(self, cycle: DeskCycle) -> None:
        if not self.demo_order_test_requires_close:
            return
        symbol = self.demo_order_test_symbol
        login = self.demo_order_test_login
        if symbol is None or login is None:
            return
        if not cycle.account.is_demo or cycle.account.login != login:
            self.start_button.configure(state="disabled")
            self.demo_order_test_button.configure(state="disabled")
            self.bot_status.set(
                f"Reconnect to verified demo account {login} and refresh MT5 to verify "
                "the one-shot test position before resuming automation."
            )
            return
        report = next(
            (
                item
                for item in cycle.reports
                if item.snapshot.requested_symbol == symbol
            ),
            None,
        )
        if report is None or not report.snapshot.positions_available:
            self.start_button.configure(state="disabled")
            self.demo_order_test_button.configure(state="disabled")
            self.bot_status.set(
                f"MT5 could not verify positions for {symbol}; refresh again before "
                "resuming automation."
            )
            return
        if any(position.magic == DESK_MAGIC for position in report.snapshot.positions):
            self.start_button.configure(state="disabled")
            self.demo_order_test_button.configure(state="disabled")
            self.bot_status.set(
                f"A Forex Desk position is still open for {symbol}. Close it in MT5, "
                "then refresh before resuming automation."
            )
            return
        self.demo_order_test_requires_close = False
        self.demo_order_test_symbol = None
        self.demo_order_test_login = None
        self.demo_order_test_button.configure(state="normal")
        self.start_button.configure(
            state="normal" if self.stop_event.is_set() else "disabled"
        )
        self.bot_status.set(
            f"MT5 confirms no open Forex Desk position for {symbol}; normal strategy "
            "settings are unchanged."
        )

    def _open_backtest_dialog(self) -> None:
        if self.backtest_busy:
            messagebox.showinfo(
                "Validation already running",
                "Wait for the current historical validation to finish before starting another.",
                parent=self.root,
            )
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Historical strategy validation")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=14)
        frame.pack(fill="both", expand=True)
        fields = (
            ("Symbol / scope", self.backtest_symbol),
            ("M5 bars (1,000–100,000)", self.backtest_bars),
            ("Portfolio starting equity", self.backtest_starting_equity),
            ("Commission / lot, round turn", self.backtest_commission),
            ("Slippage, points per side", self.backtest_slippage),
            ("Long swap / lot / night", self.backtest_swap_long),
            ("Short swap / lot / night", self.backtest_swap_short),
        )
        for row, (label, variable) in enumerate(fields):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=4)
            if label == "Symbol / scope":
                ttk.Combobox(
                    frame,
                    textvariable=variable,
                    values=(
                        "Portfolio (all 4)",
                        "EURUSD",
                        "GBPUSD",
                        "USDJPY",
                        "XAUUSD",
                    ),
                    state="readonly",
                    width=18,
                ).grid(row=row, column=1, sticky="ew", pady=4)
            else:
                ttk.Entry(frame, textvariable=variable, width=21).grid(
                    row=row, column=1, sticky="ew", pady=4
                )
        ttk.Label(
            frame,
            text=(
                "Portfolio mode uses all four pairs, a shared chronological 70/30 period, "
                "the configured risk and daily/overall stops, and the live three-position cap. "
                "Starting equity is in your account currency. Per-pair modes keep the single-symbol test. "
                "Enter broker costs; zero commission or swaps are flagged. No orders are sent."
            ),
            wraplength=450,
            style="Muted.TLabel",
        ).grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=(8, 10))
        ttk.Button(
            frame,
            text="Run read-only validation",
            command=lambda: self._start_backtest(dialog),
        ).grid(row=len(fields) + 1, column=1, sticky="e")
        dialog.grab_set()

    def _start_backtest(self, dialog: tk.Toplevel) -> None:
        try:
            bars = int(self.backtest_bars.get())
            if not 1_000 <= bars <= 100_000:
                raise ValueError("Historical M5 bar count must be between 1,000 and 100,000.")
            reward_risk = float(self.reward_risk.get())
            starting_equity = float(self.backtest_starting_equity.get())
            risk_percent = float(self.risk_percent.get())
            daily_loss_percent = float(self.daily_loss_limit.get())
            overall_loss_percent = float(self.overall_loss_limit.get())
            costs = BacktestCosts(
                commission_per_lot_round_turn=float(self.backtest_commission.get()),
                slippage_points_per_side=float(self.backtest_slippage.get()),
                swap_long_per_lot_night=float(self.backtest_swap_long.get()),
                swap_short_per_lot_night=float(self.backtest_swap_short.get()),
            )
            costs.validate()
            if not 1 <= reward_risk <= 5:
                raise ValueError("Target reward/risk ratio must be from 1:1 through 1:5.")
            selected_symbol = self.backtest_symbol.get()
            symbol = (
                "PORTFOLIO"
                if selected_symbol == "Portfolio (all 4)"
                else selected_symbol
            )
            if symbol not in {"PORTFOLIO", "EURUSD", "GBPUSD", "USDJPY", "XAUUSD"}:
                raise ValueError("Select one of the supported symbols.")
            if not math.isfinite(starting_equity) or starting_equity <= 0:
                raise ValueError("Portfolio starting equity must be a positive number.")
            if not 0 < risk_percent <= 5:
                raise ValueError("Risk per trade must be above 0% and no higher than 5%.")
            if not 0 < daily_loss_percent <= 5:
                raise ValueError("Daily equity stop must be above 0% and no higher than 5%.")
            if not 0 < overall_loss_percent <= 10:
                raise ValueError("Overall equity stop must be above 0% and no higher than 10%.")
        except ValueError as error:
            messagebox.showerror("Invalid validation settings", str(error), parent=dialog)
            return
        dialog.destroy()
        self.backtest_busy = True
        self._mark_background_task_started("backtest", f"Backtest ({symbol})")
        self.background_task_issue = ""
        self._refresh_task_supervisor_status()

        def work() -> None:
            try:
                report = self.coordinator.run_backtest(
                    symbol,
                    reward_risk=reward_risk,
                    costs=costs,
                    bars=bars,
                    starting_equity=starting_equity,
                    risk_percent=risk_percent,
                    daily_loss_percent=daily_loss_percent,
                    overall_loss_percent=overall_loss_percent,
                )
                self.events.put(("validation", report))
            except Exception as error:
                self.events.put(("validation_error", error))

        try:
            threading.Thread(target=work, name="desk-backtest", daemon=True).start()
        except RuntimeError as error:
            self.backtest_busy = False
            self._mark_background_task_finished("backtest", error)

    def _open_journal(self) -> None:
        try:
            entries = self.coordinator.journal.recent(300)
        except Exception as error:
            messagebox.showerror("Journal unavailable", str(error), parent=self.root)
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Persistent trade journal")
        dialog.geometry("900x550")
        text = self._text_area(dialog)
        text.tag_configure("pnl_positive", foreground=COLORS["green"])
        text.tag_configure("pnl_negative", foreground=COLORS["red"])
        text.tag_configure("pnl_even", foreground=COLORS["text"])
        text.configure(state="normal")
        for entry in entries:
            stamp = datetime.fromtimestamp(entry.timestamp, timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S UTC"
            )
            if entry.kind == "deal":
                volume = f"{entry.volume:g}" if entry.volume is not None else "N/A"
                price = f"{entry.price:g}" if entry.price is not None else "N/A"
                pnl = f"{entry.pnl:+.2f}" if entry.pnl is not None else "N/A"
                text.insert(
                    "end",
                    f"{stamp} · MT5 DEAL · {entry.symbol} · {entry.side} · "
                    f"{volume} lot · {price} · net ",
                )
                if entry.pnl is None:
                    text.insert("end", pnl)
                else:
                    text.insert("end", pnl, pnl_tag(entry.pnl))
                text.insert("end", f" · {entry.action}\n{entry.details}\n\n")
            else:
                text.insert(
                    "end",
                    f"{stamp} · DECISION · {entry.symbol} · {entry.signal} · "
                    f"{entry.challenge} · {entry.action}\n{entry.details}\n\n",
                )
        if not entries:
            text.insert("end", "No trades or signal decisions have been recorded yet.")
        text.configure(state="disabled")

    def _show_validation_report(self, report: str) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Historical strategy validation — no orders sent")
        dialog.geometry("900x600")
        text = self._text_area(dialog)
        self._replace_text(text, report)
        text.configure(state="disabled")

    @staticmethod
    def _replace_text(widget: tk.Text, value: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.configure(state="disabled")

def main() -> None:
    _configure_runtime_logging()
    heartbeat, crash_reporter = build_supervision()
    last = heartbeat.last()
    if last is not None and last.status == "ok" and heartbeat.is_stale():
        # The previous process never wrote a clean "stopped" heartbeat.
        crash_reporter.report(
            title="Previous desk session ended unexpectedly",
            error=(
                f"Last heartbeat cycle {last.cycle} was status='{last.status}' "
                "and became stale without a clean shutdown record."
            ),
            context={"last_cycle": last.cycle, "last_status": last.status},
        )
    root = tk.Tk()
    NativeDesk(root, heartbeat=heartbeat, crash_reporter=crash_reporter)
    root.mainloop()


if __name__ == "__main__":
    main()
