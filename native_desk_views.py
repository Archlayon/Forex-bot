from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from tkinter import ttk
import tkinter as tk
from typing import Protocol

from desk_journal import TradeLearningReport
from desk_runtime import DeskCycle
from mt5_demo import DESK_MAGIC
from native_desk_theme import COLORS


class LearningJournal(Protocol):
    def learning_report(self) -> TradeLearningReport: ...


class LearningCoordinator(Protocol):
    journal: LearningJournal


class LearningPageHost(Protocol):
    coordinator: LearningCoordinator
    last_cycle: DeskCycle | None
    risk_percent: tk.StringVar
    reward_risk: tk.StringVar
    daily_loss_limit: tk.StringVar
    overall_loss_limit: tk.StringVar
    baseline_buttons: list[ttk.Button]

    def refresh(self) -> None: ...

    def reset_overall_baseline(self) -> None: ...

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
    try:
        report = desk.coordinator.journal.learning_report()
    except (OSError, sqlite3.Error, ValueError) as error:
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
    tk.Label(
        parent,
        text=(
            "Learning is currently review-only: it groups realized position outcomes and captured entry context. "
            "Tick-path reviews report MFE/MAE and time-to-extremes when MT5 provides complete history. "
            "Alternative exits are hypothetical gross-R estimates that exclude costs and slippage; "
            "partial or unavailable history is labeled and is not treated as complete evidence. "
            "Small samples are descriptive, not proof of an edge. It does not change live rules. "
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
