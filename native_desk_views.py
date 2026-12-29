from __future__ import annotations

import json
import sqlite3
import tkinter as tk
from calendar import month_name, monthrange
from datetime import date, datetime, timezone
from tkinter import ttk
from typing import Protocol

from desk_journal import TradeLearningReport
from desk_runtime import DeskCycle
from mt5_demo import DESK_MAGIC
from native_desk_theme import COLORS


class LearningJournal(Protocol):
    def learning_report(
        self,
        limit: int = 25,
        *,
        account_login: int,
        account_server: str,
    ) -> TradeLearningReport: ...


class DailyJournal(Protocol):
    def daily_note(self, journal_date: str) -> str: ...

    def save_daily_note(self, journal_date: str, note: str) -> None: ...

    def daily_pnl_for_month(
        self,
        year: int,
        month: int,
        *,
        account_login: int,
        account_server: str,
    ) -> dict[int, float]: ...


class LearningCoordinator(Protocol):
    journal: LearningJournal


class DailyJournalCoordinator(Protocol):
    journal: DailyJournal


class LearningPageHost(Protocol):
    coordinator: LearningCoordinator
    last_cycle: DeskCycle | None
    learning_llm_review_status: tk.StringVar
    risk_percent: tk.StringVar
    reward_risk: tk.StringVar
    daily_loss_limit: tk.StringVar
    overall_loss_limit: tk.StringVar
    baseline_buttons: list[ttk.Button]

    def refresh(self) -> None: ...

    def review_learning_memory(self) -> None: ...

    def reset_overall_baseline(self) -> None: ...

    def _open_journal(self) -> None: ...

    def _page_title(self, parent: tk.Misc, title: str, subtitle: str) -> None: ...

    @staticmethod
    def _card(parent: tk.Misc, title: str | None = None) -> tk.Frame: ...


class DailyJournalPageHost(Protocol):
    coordinator: DailyJournalCoordinator
    last_cycle: DeskCycle | None

    def refresh(self) -> None: ...

    def _open_journal(self) -> None: ...

    def _page_title(self, parent: tk.Misc, title: str, subtitle: str) -> None: ...

    @staticmethod
    def _card(parent: tk.Misc, title: str | None = None) -> tk.Frame: ...


def pnl_tag(pnl: float) -> str:
    if pnl < 0:
        return "pnl_negative"
    if pnl > 0:
        return "pnl_positive"
    return "pnl_even"


def configure_pnl_tags(table: ttk.Treeview) -> None:
    table.tag_configure("pnl_positive", foreground=COLORS["green"])
    table.tag_configure("pnl_negative", foreground=COLORS["red"])
    table.tag_configure("pnl_even", foreground=COLORS["text"])


def _cached_account_scope(desk: object) -> tuple[int, str] | None:
    """Return a valid pair from the cached last cycle; this is not a live check."""
    cycle = getattr(desk, "last_cycle", None)
    account = getattr(cycle, "account", None)
    login = getattr(account, "login", None)
    server = getattr(account, "server", None)
    if (
        isinstance(login, bool)
        or not isinstance(login, int)
        or login <= 0
        or not isinstance(server, str)
        or not server.strip()
    ):
        return None
    return login, server.strip()


def build_daily_journal_page(desk: DailyJournalPageHost, parent: tk.Misc) -> None:
    desk._page_title(
        parent,
        "Daily Journal",
        "Write a private daily review beside your synced realized P&L. Journal dates and the P&L calendar use UTC.",
    )
    toolbar = tk.Frame(parent, bg=COLORS["background"])
    toolbar.pack(fill="x", pady=(0, 8))
    ttk.Button(toolbar, text="Refresh account data", command=desk.refresh).pack(side="left")
    ttk.Button(toolbar, text="Synced trade history", command=desk._open_journal).pack(
        side="left", padx=6
    )

    card = desk._card(parent, "MONTHLY REALIZED P&L · UTC")
    card.pack(fill="x", pady=(0, 8))
    calendar_header = tk.Frame(card, bg=COLORS["panel"])
    calendar_header.pack(fill="x", padx=10, pady=(7, 4))
    month_state = [date.today().year, date.today().month]
    month_label = tk.Label(
        calendar_header,
        bg=COLORS["panel"],
        fg=COLORS["text"],
        font=("Segoe UI", 10, "bold"),
    )
    month_label.pack(side="left", expand=True)
    pnl_label = tk.Label(
        calendar_header,
        bg=COLORS["panel"],
        fg=COLORS["muted"],
        font=("Segoe UI", 9, "bold"),
    )
    pnl_label.pack(side="right", padx=(0, 8))
    calendar_grid = tk.Frame(card, bg=COLORS["panel"])
    calendar_grid.pack(fill="x", padx=8, pady=(0, 8))
    for column, weekday in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
        calendar_grid.grid_columnconfigure(column, weight=1)
        tk.Label(
            calendar_grid,
            text=weekday,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8, "bold"),
        ).grid(row=0, column=column, sticky="ew", padx=2, pady=2)
    selected_date = [date.today()]
    day_buttons: dict[int, tk.Button] = {}
    note_status = tk.StringVar(value="")
    note_text = tk.Text(
        parent,
        height=8,
        wrap="word",
        bg=COLORS["panel"],
        fg=COLORS["text"],
        insertbackground=COLORS["text"],
        relief="flat",
        padx=10,
        pady=8,
        font=("Segoe UI", 9),
    )
    note_text.pack(fill="both", expand=True, pady=(0, 6))

    def update_selection_style() -> None:
        for day_number, button in day_buttons.items():
            if day_number == selected_date[0].day:
                button.configure(bg=COLORS["green_dim"], fg=COLORS["green"])
            else:
                pnl = pnl_values.get(day_number, 0.0)
                color = (
                    COLORS["green"]
                    if pnl > 0
                    else COLORS["red"]
                    if pnl < 0
                    else COLORS["text"]
                )
                button.configure(bg=COLORS["panel_alt"], fg=color)

    pnl_values: dict[int, float] = {}

    def select_day(day_number: int) -> None:
        selected_date[0] = date(month_state[0], month_state[1], day_number)
        note_text.delete("1.0", "end")
        try:
            note_text.insert("1.0", desk.coordinator.journal.daily_note(
                selected_date[0].isoformat()
            ))
        except (OSError, sqlite3.Error, ValueError) as error:
            note_status.set(f"Could not load this day's note: {error}")
        else:
            note_status.set(f"Notes for {selected_date[0].isoformat()}")
        update_selection_style()

    def render_calendar() -> None:
        for widget in calendar_grid.grid_slaves():
            if int(widget.grid_info()["row"]) > 0:
                widget.destroy()
        day_buttons.clear()
        year, month = month_state
        month_label.configure(text=f"{month_name[month]} {year}")
        pnl_values.clear()
        scope = _cached_account_scope(desk)
        if scope is None:
            pnl_label.configure(
                text="P&L unavailable: a complete login/server pair is required in the cached last cycle",
                fg=COLORS["muted"],
            )
        else:
            account_login, account_server = scope
            try:
                pnl_values.update(
                    desk.coordinator.journal.daily_pnl_for_month(
                        year,
                        month,
                        account_login=account_login,
                        account_server=account_server,
                    )
                )
            except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
                pnl_label.configure(text=f"P&L unavailable: {error}", fg=COLORS["red"])
            else:
                month_total = sum(pnl_values.values())
                pnl_label.configure(
                    text=f"Login {account_login} @ {account_server} · Month: {month_total:+.2f}",
                    fg=COLORS["green"] if month_total >= 0 else COLORS["red"],
                )

        first_weekday, day_count = monthrange(year, month)
        for day_number in range(1, day_count + 1):
            row, column = divmod(first_weekday + day_number - 1, 7)
            daily_pnl = pnl_values.get(day_number, 0.0)
            pnl_text = f"{daily_pnl:+.2f}" if daily_pnl else "—"
            button = tk.Button(
                calendar_grid,
                text=f"{day_number}\n{pnl_text}",
                command=lambda selected=day_number: select_day(selected),
                bg=COLORS["panel_alt"],
                fg=COLORS["text"],
                activebackground=COLORS["green_dim"],
                activeforeground=COLORS["green"],
                relief="flat",
                bd=0,
                font=("Segoe UI", 8),
                height=2,
            )
            button.grid(row=row + 1, column=column, sticky="nsew", padx=2, pady=2)
            day_buttons[day_number] = button
        if selected_date[0].year != year or selected_date[0].month != month:
            selected_date[0] = date(year, month, 1)
        select_day(selected_date[0].day)

    def move_month(offset: int) -> None:
        year, month = month_state
        month_index = year * 12 + month - 1 + offset
        month_state[:] = [month_index // 12, month_index % 12 + 1]
        render_calendar()

    ttk.Button(calendar_header, text="‹", width=3, command=lambda: move_month(-1)).pack(
        side="left"
    )
    ttk.Button(calendar_header, text="›", width=3, command=lambda: move_month(1)).pack(
        side="right"
    )
    render_calendar()

    note_toolbar = tk.Frame(parent, bg=COLORS["background"])
    note_toolbar.pack(fill="x")
    ttk.Button(
        note_toolbar,
        text="Save daily note",
        command=lambda: save_note(),
    ).pack(side="left")
    tk.Label(
        note_toolbar,
        textvariable=note_status,
        bg=COLORS["background"],
        fg=COLORS["muted"],
        anchor="w",
    ).pack(side="left", padx=10)

    def save_note() -> None:
        try:
            desk.coordinator.journal.save_daily_note(
                selected_date[0].isoformat(),
                note_text.get("1.0", "end-1c"),
            )
        except (OSError, sqlite3.Error, ValueError) as error:
            note_status.set(f"Could not save this day's note: {error}")
            return
        note_status.set(f"Saved notes for {selected_date[0].isoformat()}.")


def build_learning_page(desk: LearningPageHost, parent: tk.Misc) -> None:
    desk._page_title(
        parent,
        "Trade Learning",
        "Review completed desk positions, including gains, losses, costs, and the captured entry rationale.",
    )
    ttk.Button(
        parent,
        text="Refresh trade history",
        command=desk.refresh,
    ).pack(anchor="w", pady=(0, 8))
    llm_review_row = ttk.Frame(parent)
    llm_review_row.pack(fill="x", pady=(0, 8))
    ttk.Button(
        llm_review_row,
        text="Review recent trades with local model",
        command=desk.review_learning_memory,
    ).pack(side="left")
    tk.Label(
        llm_review_row,
        textvariable=desk.learning_llm_review_status,
        bg=COLORS["panel"],
        fg=COLORS["muted"],
        anchor="w",
        justify="left",
        wraplength=760,
        padx=10,
    ).pack(side="left", fill="x", expand=True)
    scope = _cached_account_scope(desk)
    if scope is None:
        tk.Label(
            parent,
            text=(
                "Trade-learning data unavailable: no complete login/server identity is present in the cached last cycle. "
                "No unscoped journal report was loaded."
            ),
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            justify="left",
            wraplength=950,
            padx=12,
            pady=10,
        ).pack(fill="x")
        return
    account_login, account_server = scope
    try:
        report = desk.coordinator.journal.learning_report(
            limit=25,
            account_login=account_login,
            account_server=account_server,
        )
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
        tk.Label(
            parent,
            text=f"Trade-learning data could not be loaded: {error}",
            bg=COLORS["panel"],
            fg=COLORS["red"],
            justify="left",
            wraplength=950,
            padx=12,
            pady=10,
        ).pack(fill="x")
        return

    net_color = COLORS["green"] if report.net_pnl >= 0 else COLORS["red"]
    tk.Label(
        parent,
        text=(
            f"Cached last-cycle account {account_login} @ {account_server}   ·   "
            f"Completed positions: {report.completed_trades}   ·   "
            f"Wins: {report.wins}   ·   Losses: {report.losses}   ·   "
            f"Breakeven: {report.breakeven}   ·   Net recorded P/L: "
            f"{report.net_pnl:+.2f}"
        ),
        bg=COLORS["panel"],
        fg=net_color,
        anchor="w",
        font=("Segoe UI", 10, "bold"),
        padx=12,
        pady=10,
    ).pack(fill="x", pady=(0, 8))

    pattern_card = desk._card(parent, "OUTCOME PATTERNS · MINIMUM 5 COMPLETED POSITIONS")
    pattern_card.pack(fill="x", pady=(0, 8))
    supported_patterns = [pattern for pattern in report.patterns if pattern.trades >= 5]
    pattern_lines = []
    for pattern in supported_patterns:
        observation = (
            "review this losing sample against entry context"
            if pattern.average_pnl < 0
            else "keep testing this positive sample; do not assume it will persist"
        )
        pattern_lines.append(
            f"{pattern.symbol} {pattern.side}: {pattern.trades} trades, "
            f"{pattern.wins} wins / {pattern.losses} losses, "
            f"average {pattern.average_pnl:+.2f} per position, "
            f"net {pattern.net_pnl:+.2f}; {observation}."
        )
    pattern_text = "\n".join(pattern_lines) or (
        "Not enough completed trades in a pair/direction group to report a stable pattern."
    )
    tk.Label(
        pattern_card,
        text=pattern_text,
        bg=COLORS["panel"],
        fg=COLORS["text"],
        anchor="w",
        justify="left",
        wraplength=950,
        padx=12,
        pady=8,
    ).pack(fill="x")
    memory_card = desk._card(parent, "LOCAL EPISODIC MEMORY · AUTOMATED TRADE REFLECTIONS")
    memory_card.pack(fill="x", pady=(0, 8))
    try:
        reflections = desk.coordinator.journal.recent_trade_reflections(
            limit=20, account_login=account_login, account_server=account_server
        )
        memory_text = "\n".join(
            f"{row.symbol} {row.side} · {row.strategy_id} · {row.session}/{row.market_regime} · "
            f"event={'yes' if row.high_impact_event else 'no'} · "
            f"net R {row.actual_net_r:+.2f}: {row.reflection}"
            if row.actual_net_r is not None
            else f"{row.symbol} {row.side} · {row.strategy_id} · {row.session}/{row.market_regime} · reflection unavailable: {row.reflection}"
            for row in reflections
        ) or "No completed-trade reflections are stored for this scoped account yet."
        memory_color = COLORS["text"]
    except Exception as error:
        memory_text = f"Server-scoped reflections could not be read; no unscoped fallback was used ({type(error).__name__})."
        memory_color = COLORS["red"]
    tk.Label(
        memory_card,
        text=memory_text,
        bg=COLORS["panel"],
        fg=memory_color,
        anchor="w",
        justify="left",
        wraplength=950,
        padx=12,
        pady=8,
    ).pack(fill="x")
    tk.Label(
        parent,
        text=(
            "Optional local-model review uses only the scoped cached last-cycle account's recent numeric "
            "trade outcomes and market tags. It is separate from deterministic memory "
            "and cannot change rankings, strategy rules, approvals, or orders."
        ),
        bg=COLORS["panel_alt"],
        fg=COLORS["muted"],
        anchor="w",
        justify="left",
        wraplength=950,
        padx=12,
        pady=8,
    ).pack(fill="x", pady=(0, 8))
    tk.Label(
        parent,
        text=(
            "Completed positions receive deterministic, local post-trade reflections from recorded outcomes, exit reasons, "
            "entry context, and tick-path metrics when available. Similarity recall uses account/pair/strategy/side/regime "
            "and session/event tags in SQLite; it is structured memory, not a vector database or an LLM. "
            "Five or more scored same-regime matches with at least 80% losses and negative total R trigger a memory-critic "
            "veto for new entries. This conservative veto cannot open trades or alter strategy rules. "
            "Tick-path review remains disabled until the gateway binds both login and server before and during broker-history reads. "
            "Alternative exits are hypothetical gross-R estimates that exclude costs and slippage; "
            "partial or unavailable history is labeled and is not treated as scored evidence. "
            "Small samples are descriptive, not proof of an edge. "
            "A proposed change must first pass the full-strategy chronological holdout and walk-forward validation, "
            "then be explicitly approved."
        ),
        bg=COLORS["panel_alt"],
        fg=COLORS["yellow"],
        anchor="w",
        justify="left",
        wraplength=950,
        padx=12,
        pady=8,
    ).pack(fill="x", pady=(0, 8))

    card = desk._card(parent, "RECENT COMPLETED POSITIONS")
    card.pack(fill="both", expand=True)
    table = ttk.Treeview(
        card,
        columns=("account", "closed", "symbol", "side", "net", "exit", "path", "context"),
        show="headings",
        height=9,
    )
    for key, label, width in (
        ("account", "Account", 80),
        ("closed", "Closed (UTC)", 135),
        ("symbol", "Pair", 80),
        ("side", "Side", 65),
        ("net", "Net P/L", 90),
        ("exit", "Firm exit reason", 120),
        ("path", "Tick-path review · MFE / MAE / alternatives", 300),
        ("context", "Captured entry context", 350),
    ):
        table.heading(key, text=label)
        table.column(key, width=width, anchor="w")
    configure_pnl_tags(table)
    table.pack(fill="both", expand=True, padx=10, pady=(0, 10))
    for trade in report.recent_trades:
        closed = (
            datetime.fromtimestamp(trade.closed_at, timezone.utc).strftime(
                "%Y-%m-%d %H:%M"
            )
            if trade.closed_at
            else "Unknown"
        )
        try:
            context_data = (
                json.loads(trade.decision_context) if trade.decision_context else {}
            )
        except json.JSONDecodeError:
            context_data = {}
        if context_data:
            context_text = (
                f"{context_data.get('rationale', '')} · "
                f"{' / '.join(context_data.get('timeframes', ()))} · "
                f"risk {context_data.get('risk_percent', '?')}% · "
                f"target {context_data.get('reward_risk', '?')}R · "
                f"{len(context_data.get('matched_news', ()))} matched headline(s) · "
                f"{len(context_data.get('relevant_high_impact_events', ()))} relevant event(s)"
            )
        else:
            context_text = "Entry context unavailable for this historical trade."
        path_text = (
            f"{trade.path_status} ({trade.tick_count} ticks): "
            f"MFE {trade.mfe_r:+.2f}R / MAE -{trade.mae_r:.2f}R"
            if trade.mfe_r is not None and trade.mae_r is not None
            else f"{trade.path_status} ({trade.tick_count} ticks): {trade.path_message}"
        )
        if trade.path_status == "PARTIAL":
            path_text += f" · {trade.path_message}"
        if trade.actual_net_r is not None:
            path_text += f" · actual net {trade.actual_net_r:+.2f}R"
        try:
            alternatives = json.loads(trade.alternatives_json)
        except json.JSONDecodeError:
            alternatives = []
        if alternatives:
            path_text += " · " + "; ".join(
                f"{item['name']}: "
                f"{item['gross_r']:+.2f}R"
                if item.get("gross_r") is not None
                else f"{item['name']}: unavailable"
                for item in alternatives
            )
        table.insert(
            "",
            "end",
            values=(
                trade.account_login or "Legacy",
                closed,
                trade.symbol,
                trade.side,
                f"{trade.net_pnl:+.2f}",
                trade.exit_reasons,
                path_text,
                context_text,
            ),
            tags=(pnl_tag(trade.net_pnl),),
        )


def build_positions_page(desk: LearningPageHost, parent: tk.Misc) -> None:
    desk._page_title(
        parent,
        "Trade Monitor",
        "All open positions and profit/loss. Automated management is limited to this desk’s positions.",
    )
    toolbar = tk.Frame(parent, bg=COLORS["background"])
    toolbar.pack(fill="x", pady=(0, 8))
    ttk.Button(toolbar, text="Refresh positions", command=desk.refresh).pack(side="left")
    ttk.Button(toolbar, text="Open journal", command=desk._open_journal).pack(
        side="left", padx=6
    )
    card = desk._card(parent, "OPEN POSITIONS")
    card.pack(fill="both", expand=True)
    table = ttk.Treeview(
        card,
        columns=("ticket", "symbol", "side", "volume", "sl", "tp", "pnl", "owner"),
        show="headings",
        height=12,
    )
    for key, label, width in (
        ("ticket", "Ticket", 100),
        ("symbol", "Symbol", 110),
        ("side", "Side", 80),
        ("volume", "Lots", 80),
        ("sl", "Stop loss", 110),
        ("tp", "Take profit", 110),
        ("pnl", "P/L", 110),
        ("owner", "Managed by", 110),
    ):
        table.heading(key, text=label)
        table.column(key, width=width, anchor="w")
    configure_pnl_tags(table)
    table.pack(fill="both", expand=True, padx=10, pady=(0, 10))
    rows = []
    if desk.last_cycle:
        rows = [
            (position, report.snapshot.symbol)
            for report in desk.last_cycle.reports
            for position in report.snapshot.positions
        ]
    currency = desk.last_cycle.account.currency if desk.last_cycle else ""
    for position, symbol in rows:
        table.insert(
            "",
            "end",
            values=(
                position.ticket,
                symbol,
                position.side,
                f"{position.volume:g}",
                f"{position.stop_loss:g}",
                f"{position.take_profit:g}",
                f"{position.profit:+.2f} {currency}",
                "This desk" if position.magic == DESK_MAGIC else "External",
            ),
            tags=(pnl_tag(position.profit),),
        )
    if not rows:
        tk.Label(
            card,
            text="No open positions in the latest account snapshot.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=12, pady=(0, 10))


def build_risk_page(desk: LearningPageHost, parent: tk.Misc) -> None:
    desk._page_title(
        parent,
        "Risk Manager",
        "Review the position sizing and account equity guards before starting automation.",
    )
    card = desk._card(parent, "RISK CONTROLS")
    card.pack(fill="x", pady=(0, 10))
    for label, variable in (
        ("Risk per trade (%)", desk.risk_percent),
        ("Target reward/risk", desk.reward_risk),
        ("Daily equity stop (%)", desk.daily_loss_limit),
        ("Overall equity stop (%)", desk.overall_loss_limit),
    ):
        row = tk.Frame(card, bg=COLORS["panel"])
        row.pack(fill="x", padx=14, pady=6)
        tk.Label(
            row,
            text=label,
            bg=COLORS["panel"],
            fg=COLORS["text"],
            font=("Segoe UI", 9),
        ).pack(side="left")
        ttk.Entry(row, textvariable=variable, width=12).pack(side="right")
    reset_button = ttk.Button(
        card,
        text="Reset overall baseline",
        command=desk.reset_overall_baseline,
    )
    reset_button.pack(fill="x", padx=14, pady=(6, 12))
    desk.baseline_buttons.append(reset_button)
    tk.Label(
        parent,
        text="Current limits cap risk per trade at 2%, daily equity loss at 5%, and overall drawdown at 10%. "
        "Stops and execution delays cannot guarantee a maximum realized loss.",
        bg=COLORS["background"],
        fg=COLORS["muted"],
        justify="left",
        wraplength=850,
        font=("Segoe UI", 9),
    ).pack(anchor="w", pady=6)
