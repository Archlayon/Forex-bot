from __future__ import annotations

import csv
import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from io import StringIO
from typing import Sequence


@dataclass(frozen=True)
class BacktestSetup:
    """One point-in-time strategy setup and its later actual/counterfactual result."""

    setup_id: str
    symbol: str
    strategy_id: str
    split: str
    signal_time: int
    entry_time: int
    side: str
    status: str
    skip_reason: str | None
    market_type: str
    range_size_points: float | None
    signal_spread_points: float
    entry_spread_points: float
    h1_atr: float | None
    volatility_ratio: float | None
    news_due_minutes: float | None = None
    news_due_status: str = "unknown_historical_data_unavailable"
    entry_price: float | None = None
    stop_distance: float | None = None
    outcome_kind: str = "pending"
    exit_time: int | None = None
    exit_reason: str | None = None
    net_r: float | None = None
    net_points: float | None = None
    net_pips: float | None = None


@dataclass(frozen=True)
class BacktestJournalPerformance:
    symbol: str
    strategy_id: str
    split: str
    market_type: str
    setup_count: int
    taken_count: int
    skipped_count: int
    actual_closed_count: int
    actual_wins: int
    win_rate_percent: float
    average_win_r: float
    average_loss_r: float
    expectancy_r: float
    profit_factor: float
    max_drawdown_r: float
    skipped_hypothetical_count: int
    skipped_hypothetical_net_r: float
    skipped_hypothetical_expectancy_r: float


def _closed_values(rows: Sequence[BacktestSetup], *, status: str, kind: str) -> list[float]:
    return [
        row.net_r
        for row in rows
        if row.status == status
        and row.outcome_kind == kind
        and row.net_r is not None
        and math.isfinite(row.net_r)
    ]


def summarize_setup_journal(
    rows: Sequence[BacktestSetup],
) -> tuple[BacktestJournalPerformance, ...]:
    groups: dict[tuple[str, str, str, str], list[BacktestSetup]] = defaultdict(list)
    for row in rows:
        groups[(row.symbol, row.strategy_id, row.split, row.market_type)].append(row)

    split_order = {"train": 0, "holdout": 1}
    market_order = {"volatile": 0, "trend": 1, "range": 2, "unknown": 3}
    summaries: list[BacktestJournalPerformance] = []
    for (symbol, strategy_id, split, market_type), group in sorted(
        groups.items(),
        key=lambda item: (
            item[0][0],
            item[0][1],
            split_order.get(item[0][2], 2),
            market_order.get(item[0][3], 4),
            item[0][2],
            item[0][3],
        ),
    ):
        actual = _closed_values(group, status="taken", kind="actual")
        skipped = _closed_values(group, status="skipped", kind="hypothetical")
        wins = [value for value in actual if value > 0]
        losses = [value for value in actual if value < 0]
        gross_profit = sum(wins)
        gross_loss = -sum(losses)
        equity = peak = drawdown = 0.0
        for value in actual:
            equity += value
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        summaries.append(
            BacktestJournalPerformance(
                symbol=symbol,
                strategy_id=strategy_id,
                split=split,
                market_type=market_type,
                setup_count=len(group),
                taken_count=sum(row.status == "taken" for row in group),
                skipped_count=sum(row.status == "skipped" for row in group),
                actual_closed_count=len(actual),
                actual_wins=len(wins),
                win_rate_percent=100.0 * len(wins) / len(actual) if actual else 0.0,
                average_win_r=sum(wins) / len(wins) if wins else 0.0,
                average_loss_r=sum(losses) / len(losses) if losses else 0.0,
                expectancy_r=sum(actual) / len(actual) if actual else 0.0,
                profit_factor=(
                    gross_profit / gross_loss
                    if gross_loss
                    else (math.inf if gross_profit else 0.0)
                ),
                max_drawdown_r=drawdown,
                skipped_hypothetical_count=len(skipped),
                skipped_hypothetical_net_r=sum(skipped),
                skipped_hypothetical_expectancy_r=(
                    sum(skipped) / len(skipped) if skipped else 0.0
                ),
            )
        )
    return tuple(summaries)


def format_setup_journal_report(rows: Sequence[BacktestSetup]) -> str:
    if not rows:
        return "SETUP JOURNAL / PERFORMANCE BY MARKET TYPE: no strategy setups were recorded."

    lines = ["SETUP JOURNAL / PERFORMANCE BY PAIR, STRATEGY, AND MARKET TYPE:"]
    for summary in summarize_setup_journal(rows):
        profit_factor = (
            "∞" if math.isinf(summary.profit_factor) else f"{summary.profit_factor:.2f}"
        )
        lines.append(
            f"{summary.symbol} · {summary.strategy_id} · {summary.split} · "
            f"{summary.market_type}: {summary.setup_count} setups, "
            f"{summary.taken_count} taken, {summary.skipped_count} skipped; "
            f"taken closed {summary.actual_closed_count}, "
            f"win rate {summary.win_rate_percent:.1f}%, "
            f"avg win {summary.average_win_r:+.2f}R, "
            f"avg loss {summary.average_loss_r:+.2f}R, "
            f"expectancy {summary.expectancy_r:+.3f}R, PF {profit_factor}, "
            f"max DD {summary.max_drawdown_r:.2f}R; "
            f"skipped hypothetical {summary.skipped_hypothetical_count} resolved, "
            f"net {summary.skipped_hypothetical_net_r:+.2f}R, "
            f"expectancy {summary.skipped_hypothetical_expectancy_r:+.3f}R."
        )
    lines.extend(
        (
            "Market type is an entry-time heuristic: volatile means current H1 ATR is at least 1.5× the median of up to 20 prior completed H1 ATRs (minimum 5 observations); otherwise trend means at least 3 of 5 completed timeframe biases align with the setup direction, range means at least 3 biases are known but fewer than 3 align, and unknown means fewer than 3 biases are available.",
            "Skipped hypothetical results replay the same stop, target, opposite-signal exit, spread, slippage, commission, and swap rules independently; they do not change actual strategy results and may overlap other positions.",
            "Historical economic-calendar data is unavailable here: news_due_minutes is unknown, not zero. Actual performance uses closed taken trades only; unresolved trades are excluded from these closed-trade statistics.",
        )
    )
    return "\n".join(lines)


_CSV_FIELDS = (
    "schema_version",
    "setup_id",
    "symbol",
    "strategy_id",
    "split",
    "signal_time",
    "signal_time_utc",
    "entry_time",
    "entry_time_utc",
    "side",
    "status",
    "skip_reason",
    "market_type",
    "range_size_points",
    "signal_spread_points",
    "entry_spread_points",
    "h1_atr",
    "volatility_ratio",
    "news_due_minutes",
    "news_due_status",
    "entry_price",
    "stop_distance",
    "outcome_kind",
    "exit_time",
    "exit_time_utc",
    "exit_reason",
    "net_r",
    "net_points",
    "net_pips",
)


def _utc_timestamp(value: int | None) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat(timespec="seconds")


def serialize_setup_journal_csv(rows: Sequence[BacktestSetup]) -> str:
    """Return a stable UTF-8-ready CSV payload; no files or network are touched."""
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=_CSV_FIELDS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        record = asdict(row)
        record.update(
            schema_version=1,
            signal_time_utc=_utc_timestamp(row.signal_time),
            entry_time_utc=_utc_timestamp(row.entry_time),
            exit_time_utc=_utc_timestamp(row.exit_time),
        )
        writer.writerow(record)
    return output.getvalue()
