from __future__ import annotations

import os
import json
import math
import queue
import sqlite3
import threading
import tkinter as tk
import winreg
from datetime import datetime, timezone
from tkinter import messagebox, ttk
from typing import Any

import pystray
from PIL import Image, ImageDraw

from desk_agents import (
    FinanceCalendarAgent,
    NewsResearchAgent,
    relevant_high_impact_events,
)
from desk_backtest import BacktestCosts
from desk_runtime import DeskAgentCoordinator, DeskCycle
from native_desk_views import (
    build_learning_page,
    build_positions_page,
    build_risk_page,
    configure_pnl_tags,
    pnl_tag,
)
from native_desk_theme import COLORS
from mt5_demo import DESK_MAGIC


POLL_SECONDS = 60


class NativeDesk:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Trade Smart · Grow Steady")
        self.root.geometry("1220x780")
        self.root.minsize(900, 600)
        self.root.configure(bg=COLORS["background"])
        self.coordinator = DeskAgentCoordinator()
        self.events: queue.Queue[
            tuple[str, DeskCycle | Exception | str | tuple[bool, str, str]]
        ] = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.stop_event.set()
        self.busy = False
        self.auto_after_id: str | None = None
        self.tray_icon: Any = None
        self.exit_pending = False
        self.selected_symbol = "EURUSD"
        self.chart_timeframe = "M15"
        self.last_cycle: DeskCycle | None = None
        self.current_page = "Dashboard"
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
            ("◎", "Learning", self._nav_learning),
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

        main = tk.Frame(content, bg=COLORS["background"])
        main.grid(row=3, column=0, sticky="nsew", padx=12, pady=(0, 8))
        main.grid_columnconfigure(0, weight=3, uniform="main")
        main.grid_columnconfigure(1, weight=1, minsize=250)
        main.grid_rowconfigure(0, weight=3)
        main.grid_rowconfigure(1, weight=2)

        chart_card = self._card(main, "MARKET CHART")
        chart_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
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
        self.chart = tk.Canvas(
            chart_card,
            bg="#080f16",
            highlightthickness=0,
            height=270,
        )
        self.chart.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.chart.bind("<Configure>", lambda event: self._on_chart_resize(event))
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
        side.grid(row=0, column=1, rowspan=2, sticky="nsew")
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
        self.baseline_buttons = [self.reset_baseline_button]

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

        bottom = tk.Frame(content, bg=COLORS["background"])
        bottom.grid(row=4, column=0, sticky="nsew", padx=12, pady=(0, 8))
        bottom.grid_columnconfigure(0, weight=3, uniform="bottom")
        bottom.grid_columnconfigure(1, weight=2, uniform="bottom")
        bottom.grid_columnconfigure(2, weight=2, uniform="bottom")
        bottom.grid_rowconfigure(0, weight=1)

        positions_card = self._card(bottom, "OPEN POSITIONS")
        positions_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.positions_table = ttk.Treeview(
            positions_card,
            columns=("ticket", "symbol", "side", "volume", "sl", "tp", "pnl", "owner"),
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
        ):
            self.positions_table.heading(key, text=title)
            self.positions_table.column(key, width=width, minwidth=38, anchor="center")
        configure_pnl_tags(self.positions_table)
        self.positions_table.pack(fill="both", expand=True, padx=7, pady=(0, 7))

        performance_card = self._card(bottom, "PERFORMANCE OVERVIEW · 7D")
        performance_card.grid(row=0, column=1, sticky="nsew", padx=(0, 8))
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
        activity_card.grid(row=0, column=2, sticky="nsew")
        activity_header = tk.Frame(activity_card, bg=COLORS["panel"])
        activity_header.pack(fill="x", padx=8, pady=(4, 0))
        ttk.Button(
            activity_header,
            text="Open journal",
            command=self._open_journal,
        ).pack(side="right")
        self.activity_text = self._text_area(activity_card, height=5)

        self.dashboard_widgets = (main, bottom)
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

    def _nav_learning(self) -> None:
        self._show_page("Learning")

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
        if title == "EA Manager":
            self._build_agents_page(page)
        elif title == "Simulation":
            self._build_simulation_page(page)
        elif title == "Learning":
            build_learning_page(self, page)
        elif title == "Trade Monitor":
            build_positions_page(self, page)
        elif title == "Risk Manager":
            build_risk_page(self, page)
        elif title == "Account Info":
            self._build_account_page(page)
        elif title == "Settings":
            self._build_settings_page(page)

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
            "Pair-specific research, H4/H1/M30/M15 trend filters, M5 entry timing, and action status.",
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
                detail = (
                    f"Current route: {analysis.signal} · {report.challenge.verdict}\n"
                    f"Decision rationale: {analysis.reason}\n"
                    f"Timeframes: {' · '.join(analysis.timeframe_status) or 'Unavailable'}\n"
                    f"Decision checks: {'; '.join(report.challenge.reasons) or 'No blockers reported.'}\n"
                    f"Entry check/action: {report.action}\n"
                    f"Indicative order levels: {planned_levels}\n"
                    f"Historical H1 scenario: {history.trades} trades · {history.wins} wins · "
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
        self._page_title(parent, "Settings", "Local news access and order authorization.")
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

    def _on_live_authorization_change(self) -> None:
        if self.allow_live_var.get():
            return
        self.live_session_approved = False
        if not self.stop_event.is_set():
            self.stop_auto()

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
        candles = candles[-65:]
        if len(candles) < 2:
            self.chart.create_text(
                width / 2,
                height / 2,
                text="Refresh research to load completed MT5 candles",
                fill=COLORS["muted"],
                font=("Segoe UI", 10),
            )
            self.chart_summary.configure(text="Awaiting MT5 market data")
            return
        low = min(bar.low for bar in candles)
        high = max(bar.high for bar in candles)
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
        signal = report.analysis.signal if report else "WAIT"
        self.chart_summary.configure(
            text=f"{self.selected_symbol} · {self.chart_timeframe} · {signal} · {latest:g}"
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

    def _start_worker(self, automatic: bool) -> None:
        if self.busy:
            return
        risk, reward, daily, overall = self._settings()
        live_authorized = self.live_session_approved if automatic else False
        expected_account_login = self.session_account_login if automatic else None
        expected_trade_mode = self.session_trade_mode if automatic else None
        self.busy = True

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
                self.events.put(("cycle", cycle))
            except Exception as error:
                self.events.put(("error", error))

        self.worker = threading.Thread(target=work, name="desk-refresh", daemon=True)
        self.worker.start()

    def refresh(self) -> None:
        try:
            self._start_worker(automatic=False)
        except ValueError as error:
            messagebox.showerror("Invalid risk settings", str(error), parent=self.root)

    def start_auto(self) -> None:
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
            "This enables automated order submission on the connected MT5 account. "
            "Orders can involve real funds and can lose money. "
            "The strategy requires aligned 10/30 SMA trends on closed H4, H1, M30, and M15 candles, "
            "plus a closed M5 crossover. It can open BUY and SELL trades with ATR stops "
            "and the configured risk/reward settings. It allows at most 3 open desk positions, "
            "stops new entries at the configured daily/overall equity-loss limits, and "
            "closes desk losers first before rechecking the limits. Continue?"
        )
        accepted = messagebox.askyesno(
            "Start automated trading?",
            confirmation,
            parent=self.root,
        )
        if not accepted:
            return
        self.live_session_approved = is_live and self.allow_live_var.get()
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
        except ValueError as error:
            self.stop_event.set()
            self.start_button.configure(state="normal")
            self.stop_button.configure(state="disabled")
            messagebox.showerror("Invalid risk settings", str(error), parent=self.root)
            return
        self.auto_after_id = self.root.after(POLL_SECONDS * 1000, self._auto_loop)

    def stop_auto(self) -> None:
        self.stop_event.set()
        self.live_session_approved = False
        self.session_account_login = None
        self.session_trade_mode = None
        if self.auto_after_id is not None:
            self.root.after_cancel(self.auto_after_id)
            self.auto_after_id = None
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

    def _drain_events(self) -> None:
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind in {"cycle", "validation", "reset", "error"}:
                    self.busy = False
                if self.stop_event.is_set():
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
                elif kind == "validation" and isinstance(value, str):
                    self.header_status.set("●  EA STATUS: STOPPED")
                    self.status_indicator.configure(fg=COLORS["muted"])
                    self.bot_status.set("Historical validation finished; this is not a forecast.")
                    self._show_validation_report(value)
                elif kind == "reset" and isinstance(value, str):
                    self.bot_status.set(value)
                    self._set_baseline_buttons("normal")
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
                    self.stop_auto()
                    self.bot_status.set(f"ERROR: {value}")
                    self.header_status.set("●  EA STATUS: ERROR")
                    self.status_indicator.configure(fg=COLORS["red"])
                else:
                    self.stop_auto()
                    self.bot_status.set(f"ERROR: unexpected worker result {kind!r}.")
        except queue.Empty:
            pass
        self.root.after(150, self._drain_events)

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
                self.events.put(("error", error))

        self.worker = threading.Thread(target=work, name="desk-risk-reset", daemon=True)
        self.worker.start()

    def _set_baseline_buttons(self, state: str) -> None:
        for button in getattr(self, "baseline_buttons", ()):
            button.configure(state=state)

    def _render(self, cycle: DeskCycle) -> None:
        account = cycle.account
        self.account_status.set(
            "MT5 CONNECTED"
            + (f" · Account {account.login}" if account.login is not None else "")
        )
        currency = account.currency or ""
        self.metric_labels["balance"].configure(
            text=f"{account.balance:,.2f} {currency}".strip()
        )
        self.metric_labels["equity"].configure(
            text=f"{account.equity:,.2f} {currency}".strip()
        )
        self.metric_labels["free_margin"].configure(
            text=(
                f"{account.free_margin:,.2f} {currency}".strip()
                if account.free_margin is not None
                else "Unavailable"
            )
        )
        self.metric_labels["margin_level"].configure(
            text=f"{account.margin_level:,.1f}%"
            if account.margin_level is not None
            else "Unavailable"
        )
        floating_pnl = account.equity - account.balance
        self.metric_detail_labels["balance"].configure(
            text="Realized result from the local trade journal"
        )
        self.metric_detail_labels["equity"].configure(
            text=(
                f"Floating P/L {floating_pnl:+,.2f} {currency} "
                f"({floating_pnl / account.balance:+.2%})"
                if account.balance
                else f"Floating P/L {floating_pnl:+,.2f} {currency}"
            ),
            fg=COLORS["green"] if floating_pnl >= 0 else COLORS["red"],
        )
        self.metric_detail_labels["free_margin"].configure(
            text=(
                f"{account.free_margin / account.equity:.1%} of equity"
                if account.free_margin is not None and account.equity
                else "Free margin unavailable"
            )
        )
        self.metric_detail_labels["margin_level"].configure(
            text=(
                f"Used margin {account.margin:,.2f} {currency}"
                if account.margin is not None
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
                text=str(journal_summary.closed_deals),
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
        if self.current_page != "Dashboard":
            self._show_page(self.current_page)

    def _open_backtest_dialog(self) -> None:
        if self.busy or not self.stop_event.is_set() or self.auto_after_id is not None:
            messagebox.showinfo(
                "Stop automation first",
                "Stop automation and wait for the current MT5 check to finish before "
                "running historical validation.",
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
        self.busy = True
        self.start_button.configure(state="disabled")
        self.bot_status.set("Loading MT5 history and validating the fixed strategy…")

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
                self.events.put(("error", error))

        self.worker = threading.Thread(target=work, name="desk-backtest", daemon=True)
        self.worker.start()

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
    root = tk.Tk()
    NativeDesk(root)
    root.mainloop()


if __name__ == "__main__":
    main()
