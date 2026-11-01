from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence


MAX_TICK_GAP_SECONDS = 5 * 60
R_THRESHOLD_TOLERANCE = 1e-12


@dataclass(frozen=True)
class TradeTick:
    timestamp_msc: int
    bid: float
    ask: float


@dataclass(frozen=True)
class AlternativeExit:
    name: str
    gross_r: float | None
    exit_reason: str


@dataclass(frozen=True)
class TradePathMetrics:
    status: str
    message: str
    tick_count: int
    mfe_r: float | None
    mae_r: float | None
    mfe_time_seconds: int | None
    mae_time_seconds: int | None
    alternatives: tuple[AlternativeExit, ...]


def analyze_trade_path(
    *,
    side: str,
    entry_price: float,
    stop_distance: float,
    opened_at_msc: int,
    closed_at_msc: int,
    ticks: Sequence[TradeTick],
) -> TradePathMetrics:
    if side not in {"BUY", "SELL"}:
        raise ValueError("Trade path side must be BUY or SELL.")
    if (
        not math.isfinite(entry_price)
        or entry_price <= 0
        or not math.isfinite(stop_distance)
        or stop_distance <= 0
        or opened_at_msc <= 0
        or closed_at_msc < opened_at_msc
    ):
        raise ValueError("Trade path entry, stop distance, or time range is invalid.")

    start_msc = opened_at_msc
    end_msc = closed_at_msc
    samples = sorted(
        (
            tick
            for tick in ticks
            if start_msc <= tick.timestamp_msc <= end_msc
            and math.isfinite(tick.bid)
            and math.isfinite(tick.ask)
            and tick.bid > 0
            and tick.ask >= tick.bid
        ),
        key=lambda tick: tick.timestamp_msc,
    )
    if not samples:
        return TradePathMetrics(
            "UNAVAILABLE",
            "No valid bid/ask ticks were available during the completed position.",
            0,
            None,
            None,
            None,
            None,
            (),
        )

    favorable: list[tuple[float, int, float]] = []
    adverse: list[tuple[float, int, float]] = []
    for tick in samples:
        close_price = tick.bid if side == "BUY" else tick.ask
        signed_move = (
            close_price - entry_price
            if side == "BUY"
            else entry_price - close_price
        )
        move_r = signed_move / stop_distance
        favorable.append((max(0.0, move_r), tick.timestamp_msc, close_price))
        adverse.append((max(0.0, -move_r), tick.timestamp_msc, close_price))

    max_favorable = max(favorable, key=lambda value: value[0])
    max_adverse = max(adverse, key=lambda value: value[0])
    first_tick = samples[0].timestamp_msc
    last_tick = samples[-1].timestamp_msc
    largest_internal_gap = max(
        (
            later.timestamp_msc - earlier.timestamp_msc
            for earlier, later in zip(samples, samples[1:])
        ),
        default=0,
    )
    has_full_coverage = (
        first_tick - start_msc <= MAX_TICK_GAP_SECONDS * 1000
        and end_msc - last_tick <= MAX_TICK_GAP_SECONDS * 1000
        and largest_internal_gap <= MAX_TICK_GAP_SECONDS * 1000
    )
    if not has_full_coverage:
        return TradePathMetrics(
            "PARTIAL",
            "Tick history has an entry, exit, or internal gap over five minutes; extrema are partial and alternative exits were not estimated.",
            len(samples),
            max_favorable[0],
            max_adverse[0],
            max(0, (max_favorable[1] - start_msc) // 1000),
            max(0, (max_adverse[1] - start_msc) // 1000),
            (),
        )

    first_one_r = next(
        (
            tick
            for tick, (move_r, _, _) in zip(samples, favorable)
            if move_r >= 1.0 - R_THRESHOLD_TOLERANCE
        ),
        None,
    )
    one_r_exit = AlternativeExit(
        "Exit at first +1R",
        1.0 if first_one_r is not None else None,
        "Reached +1R" if first_one_r is not None else "Never reached +1R",
    )

    break_even_outcome: float | None = None
    break_even_reason = "No valid tick path"
    activated = False
    for tick, (_, _, close_price) in zip(samples, favorable):
        signed_r = (
            (close_price - entry_price) / stop_distance
            if side == "BUY"
            else (entry_price - close_price) / stop_distance
        )
        if not activated and signed_r <= -1.0:
            break_even_outcome = -1.0
            break_even_reason = "Initial stop reached before +1R activation"
            break
        if signed_r >= 1.0 - R_THRESHOLD_TOLERANCE:
            activated = True
        if activated and signed_r <= 0:
            break_even_outcome = 0.0
            break_even_reason = "Break-even stop reached after +1R activation"
            break
    if break_even_outcome is None:
        final_price = samples[-1].bid if side == "BUY" else samples[-1].ask
        break_even_outcome = (
            (final_price - entry_price) / stop_distance
            if side == "BUY"
            else (entry_price - final_price) / stop_distance
        )
        break_even_reason = (
            "Closed at final observed quote after +1R activation"
            if activated
            else "Closed at final observed quote; +1R was never reached"
        )

    return TradePathMetrics(
        "COMPLETE",
        "Tick history covers the entry-to-exit interval. Alternative exits are counterfactual gross-R estimates and exclude costs.",
        len(samples),
        max_favorable[0],
        max_adverse[0],
        max(0, (max_favorable[1] - start_msc) // 1000),
        max(0, (max_adverse[1] - start_msc) // 1000),
        (
            one_r_exit,
            AlternativeExit(
                "Move stop to breakeven after +1R",
                break_even_outcome,
                break_even_reason,
            ),
        ),
    )
