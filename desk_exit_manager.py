"""Pure exit decision engine for the forex desk.

This is a DECISION ENGINE ONLY: it evaluates a position snapshot and returns the
single exit action that should be taken, without ever placing, modifying, or
cancelling any order. The caller executes the returned action and MUST enforce
broker-side risk checks (minimum stop distance, freeze levels, volume min/max/
step, margin, symbol tradeability, market hours, etc.) before sending anything
to the broker.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "PositionView",
    "ExitAction",
    "ExitPolicy",
    "ExitContext",
    "decide_exit",
    "prioritize",
]


@dataclass(frozen=True)
class PositionView:
    ticket: int
    symbol: str
    side: str                 # "BUY" | "SELL"
    volume: float
    entry_price: float
    current_price: float      # bid for BUY, ask for SELL
    stop_loss: float | None
    take_profit: float | None
    opened_at: int            # unix seconds
    profit: float             # account currency
    magic: int = 0


@dataclass(frozen=True)
class ExitAction:
    ticket: int
    symbol: str
    kind: str                 # "NONE" | "CLOSE_FULL" | "CLOSE_PARTIAL" | "MOVE_STOP" | "MOVE_TARGET"
    volume: float | None      # for CLOSE_PARTIAL
    new_stop: float | None    # for MOVE_STOP
    new_target: float | None  # for MOVE_TARGET
    reason: str
    priority: int             # higher = more urgent


@dataclass(frozen=True)
class ExitPolicy:
    breakeven_at_r: float = 1.0
    trail_after_r: float = 1.5
    trail_atr_multiplier: float = 1.0
    partial_at_r: float = 1.0
    partial_fraction: float = 0.5
    max_hold_seconds: int = 3 * 24 * 3600
    thesis_invalidation_enabled: bool = True


@dataclass(frozen=True)
class ExitContext:
    now: int
    initial_stop_distance: float       # price distance, > 0
    atr: float | None
    regime: str = "UNKNOWN"           # "TREND_UP"|"TREND_DOWN"|"RANGE"|"HIGH_VOLATILITY"|"UNKNOWN"
    spread: float | None = None
    entry_spread: float | None = None
    high_impact_event: bool = False
    thesis_invalidated: bool = False
    semis_invalidation_reason: str = ""
    already_partial_closed: bool = False
    current_stop_is_breakeven: bool = False


def _is_number(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _finite(x: float | int | None) -> bool:
    return _is_number(x) and math.isfinite(x)  # type: ignore[arg-type]


def _none(p: PositionView, reason: str) -> ExitAction:
    return ExitAction(
        ticket=p.ticket,
        symbol=p.symbol,
        kind="NONE",
        volume=None,
        new_stop=None,
        new_target=None,
        reason=reason,
        priority=0,
    )


def _close_full(p: PositionView, reason: str, priority: int) -> ExitAction:
    return ExitAction(
        ticket=p.ticket,
        symbol=p.symbol,
        kind="CLOSE_FULL",
        volume=None,
        new_stop=None,
        new_target=None,
        reason=reason,
        priority=priority,
    )


def _existing_stop(p: PositionView, ctx: ExitContext) -> float:
    """Best known current stop: a floor for BUY, a ceiling for SELL."""
    if p.side == "BUY":
        base: float = float("-inf")
        if _finite(p.stop_loss):
            base = float(p.stop_loss)  # type: ignore[arg-type]
        if ctx.current_stop_is_breakeven:
            base = max(base, p.entry_price)
        return base
    base = float("inf")
    if _finite(p.stop_loss):
        base = float(p.stop_loss)  # type: ignore[arg-type]
    if ctx.current_stop_is_breakeven:
        base = min(base, p.entry_price)
    return base


def _move_stop(p: PositionView, ctx: ExitContext, new_stop: float,
               reason: str, priority: int) -> ExitAction:
    """Validate and emit a MOVE_STOP, or NONE if it is unsafe / not an improvement."""
    if not math.isfinite(new_stop):
        return _none(p, f"{reason}: computed stop is not finite")
    new_stop = round(new_stop, 8)
    if p.side == "BUY" and new_stop >= p.current_price:
        return _none(p, f"{reason}: stop would be at/above current price")
    if p.side == "SELL" and new_stop <= p.current_price:
        return _none(p, f"{reason}: stop would be at/below current price")
    existing = _existing_stop(p, ctx)
    if p.side == "BUY" and new_stop <= existing:
        return _none(p, f"{reason}: new stop is not better than existing")
    if p.side == "SELL" and new_stop >= existing:
        return _none(p, f"{reason}: new stop is not better than existing")
    return ExitAction(
        ticket=p.ticket,
        symbol=p.symbol,
        kind="MOVE_STOP",
        volume=None,
        new_stop=new_stop,
        new_target=None,
        reason=reason,
        priority=priority,
    )


def decide_exit(position: PositionView, context: ExitContext,
                policy: ExitPolicy = ExitPolicy()) -> ExitAction:
    """Return exactly one ExitAction, following strict descending priority."""
    p, ctx = position, context

    # 1. Thesis invalidation.
    if ctx.thesis_invalidated and policy.thesis_invalidation_enabled:
        reason = "thesis invalidated"
        if ctx.semis_invalidation_reason:
            reason = f"{reason}: {ctx.semis_invalidation_reason}"
        return _close_full(p, reason, 100)

    # 2. High-impact event imminent.
    if ctx.high_impact_event:
        return _close_full(p, "high-impact event imminent", 90)

    # 3. Spread doubled since entry.
    if (ctx.spread is not None and ctx.entry_spread is not None
            and ctx.spread >= 2 * ctx.entry_spread):
        return _close_full(p, "spread doubled since entry", 85)

    # 4. Max hold time.
    if ctx.now - p.opened_at >= policy.max_hold_seconds:
        return _close_full(p, "max hold time exceeded", 80)

    # 5. R multiple, with guards on non-finite / non-positive inputs.
    if p.side not in ("BUY", "SELL"):
        return _none(p, f"invalid side {p.side!r}: cannot compute R multiple")
    if not (_finite(p.entry_price) and _finite(p.current_price)
            and _finite(ctx.initial_stop_distance)):
        return _none(p, "non-finite price or stop distance: cannot compute R multiple")
    if ctx.initial_stop_distance <= 0:
        return _none(p, "initial_stop_distance must be > 0: cannot compute R multiple")
    if p.side == "BUY":
        r_multiple = (p.current_price - p.entry_price) / ctx.initial_stop_distance
    else:
        r_multiple = (p.entry_price - p.current_price) / ctx.initial_stop_distance
    if not math.isfinite(r_multiple):
        return _none(p, "non-finite R multiple: cannot decide an exit")

    # 6. Partial profit taking.
    if (r_multiple >= policy.partial_at_r
            and not ctx.already_partial_closed
            and policy.partial_fraction > 0):
        vol = round(p.volume * policy.partial_fraction, 2)
        if not math.isfinite(vol):
            return _none(p, "non-finite partial volume: cannot close partial")
        vol = max(0.01, vol)
        return ExitAction(
            ticket=p.ticket,
            symbol=p.symbol,
            kind="CLOSE_PARTIAL",
            volume=vol,
            new_stop=None,
            new_target=None,
            reason=f"take partial profit at R={r_multiple:.4f}",
            priority=60,
        )

    # 7. ATR trailing stop.
    atr_val = ctx.atr if _is_number(ctx.atr) else None
    atr_ok = atr_val is not None and math.isfinite(atr_val) and atr_val > 0
    if r_multiple >= policy.trail_after_r and atr_ok:
        offset = float(atr_val) * policy.trail_atr_multiplier
        existing = _existing_stop(p, ctx)
        if p.side == "BUY":
            new_stop = max(existing, p.current_price - offset)
        else:
            new_stop = min(existing, p.current_price + offset)
        return _move_stop(
            p, ctx, new_stop,
            f"trail stop at R={r_multiple:.4f}", 50,
        )

    # 8. Move stop to breakeven.
    if r_multiple >= policy.breakeven_at_r and not ctx.current_stop_is_breakeven:
        return _move_stop(
            p, ctx, p.entry_price,
            f"move stop to breakeven at R={r_multiple:.4f}", 40,
        )

    # 9. Nothing to do.
    return _none(p, f"no exit condition met (R={r_multiple:.4f})")


def prioritize(actions: Sequence[ExitAction]) -> tuple[ExitAction, ...]:
    """Sort by descending priority then ticket, dropping all NONE actions."""
    kept = [a for a in actions if a.kind != "NONE"]
    kept.sort(key=lambda a: (-a.priority, a.ticket))
    return tuple(kept)
