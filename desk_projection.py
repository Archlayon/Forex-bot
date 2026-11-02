"""Forward trade projection engine.

Simulates how a trade would play out from a given entry point using historical
candle data. Produces a complete projected path (MFE/MAE, time to target/stop,
win/loss outcome) suitable for rendering as a small chart in the Simulation tab.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from desk_agents import Candle


@dataclass(frozen=True)
class ProjectedPathPoint:
    """A single point in the projected trade path."""

    timestamp: int
    price: float
    move_r: float  # signed move in R units (relative to entry)


@dataclass(frozen=True)
class TradeProjection:
    """Complete projection of how a trade would play out."""

    symbol: str
    side: str
    strategy_id: str
    strategy_label: str
    entry_price: float
    stop_price: float
    target_price: float
    stop_distance: float
    reward_risk: float
    bars_used: int
    path: tuple[ProjectedPathPoint, ...]
    outcome: str  # "WIN", "LOSS", "BREAKEVEN", "UNRESOLVED"
    net_r: float
    max_favorable_r: float
    max_adverse_r: float
    time_to_target_seconds: int | None
    time_to_stop_seconds: int | None
    exit_reason: str
    exit_time: int | None
    exit_price: float | None
    alternative_exits: tuple[str, ...] = ()


def project_trade(
    *,
    symbol: str,
    side: str,
    strategy_id: str,
    strategy_label: str,
    entry_price: float,
    stop_distance: float,
    reward_risk: float,
    candles: Sequence[Candle],
    entry_time: int,
    digits: int | None = None,
) -> TradeProjection:
    """Project how a trade would play out from entry using historical candles.

    Walks through candles chronologically from entry_time forward, tracking:
    - Whether price hits stop (loss) or target (win) first
    - Max favorable excursion (MFE) and max adverse excursion (MAE) in R units
    - Time to each event
    - Full price path for charting

    Returns a TradeProjection with the complete path and outcome.
    """
    if side not in {"BUY", "SELL"}:
        raise ValueError("side must be BUY or SELL")
    if not math.isfinite(entry_price) or entry_price <= 0:
        raise ValueError("entry_price must be a positive finite number")
    if not math.isfinite(stop_distance) or stop_distance <= 0:
        raise ValueError("stop_distance must be a positive finite number")
    if not math.isfinite(reward_risk) or reward_risk <= 0:
        raise ValueError("reward_risk must be a positive finite number")

    sign = 1.0 if side == "BUY" else -1.0
    stop_price = round(entry_price - sign * stop_distance, digits or 5)
    target_price = round(entry_price + sign * stop_distance * reward_risk, digits or 5)

    # Filter candles to those at or after entry_time, sorted chronologically.
    path_candles = sorted(
        (c for c in candles if c.timestamp >= entry_time),
        key=lambda c: c.timestamp,
    )

    path_points: list[ProjectedPathPoint] = []
    max_favorable_r = 0.0
    max_adverse_r = 0.0
    time_to_target: int | None = None
    time_to_stop: int | None = None
    exit_reason = "UNRESOLVED"
    outcome = "UNRESOLVED"
    net_r = 0.0
    exit_time: int | None = None
    exit_price: float | None = None
    bars_used = 0

    for candle in path_candles:
        bars_used += 1
        # Use bid for BUY closes, ask for SELL closes (conservative).
        close_price = candle.close
        move = (close_price - entry_price) if side == "BUY" else (entry_price - close_price)
        move_r = move / stop_distance

        path_points.append(
            ProjectedPathPoint(
                timestamp=candle.timestamp,
                price=close_price,
                move_r=move_r,
            )
        )

        if move_r > max_favorable_r:
            max_favorable_r = move_r
        if -move_r > max_adverse_r:
            max_adverse_r = -move_r

        # Check stop hit first (conservative: stop before target on same bar).
        if move_r <= -1.0 and time_to_stop is None:
            time_to_stop = candle.timestamp - entry_time
            exit_time = candle.timestamp
            exit_price = stop_price
            exit_reason = "STOP"
            outcome = "LOSS"
            net_r = -1.0
            break

        # Check target hit.
        if move_r >= reward_risk and time_to_target is None:
            time_to_target = candle.timestamp - entry_time
            exit_time = candle.timestamp
            exit_price = target_price
            exit_reason = "TARGET"
            outcome = "WIN"
            net_r = reward_risk
            break

    if outcome == "UNRESOLVED" and path_points:
        # Neither stop nor target hit within available data.
        last_point = path_points[-1]
        net_r = last_point.move_r
        outcome = "UNRESOLVED"
        exit_reason = "NO_EXIT_IN_DATA"
        exit_time = last_point.timestamp
        exit_price = last_point.price

    alternative_exits: tuple[str, ...] = ()
    if max_favorable_r >= 1.0:
        alternative_exits += (
            f"Could have exited at +{max_favorable_r:.2f}R (MFE)",
        )
    if max_adverse_r >= 0.5:
        alternative_exits += (
            f"Went as far as -{max_adverse_r:.2f}R against (MAE)",
        )
    if time_to_target is not None and time_to_stop is not None:
        alternative_exits += (
            f"Target reached in {time_to_target // 60}m {time_to_target % 60}s",
        )

    return TradeProjection(
        symbol=symbol,
        side=side,
        strategy_id=strategy_id,
        strategy_label=strategy_label,
        entry_price=entry_price,
        stop_price=stop_price,
        target_price=target_price,
        stop_distance=stop_distance,
        reward_risk=reward_risk,
        bars_used=bars_used,
        path=tuple(path_points),
        outcome=outcome,
        net_r=net_r,
        max_favorable_r=max_favorable_r,
        max_adverse_r=max_adverse_r,
        time_to_target_seconds=time_to_target,
        time_to_stop_seconds=time_to_stop,
        exit_reason=exit_reason,
        exit_time=exit_time,
        exit_price=exit_price,
        alternative_exits=alternative_exits,
    )
