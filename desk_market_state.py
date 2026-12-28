"""Heuristic desk-reasoning helpers: regime, thesis, exposure, session and a
regime->strategy map. These are heuristics over plain numbers/tuples, NOT
predictive models. Pure functions (no project imports) for later wiring.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "Candle", "RegimeSnapshot", "classify_regime", "Thesis", "build_thesis",
    "CorrelationExposure", "currency_exposure", "SessionInfo", "session_state",
    "regime_strategy_map",
]

@dataclass(frozen=True)
class Candle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float

@dataclass(frozen=True)
class RegimeSnapshot:
    regime: str
    trend_strength: float
    volatility_percentile: float | None
    atr: float | None
    average_atr: float | None
    bias: str
    confidence: float
    reason: str

def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0

def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))

def _unknown(reason: str) -> RegimeSnapshot:
    return RegimeSnapshot("UNKNOWN", 0.0, None, None, None, "FLAT", 0.0, reason)

def classify_regime(
    closes: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    *,
    fast_period: int = 8,
    slow_period: int = 25,
    atr_period: int = 14,
    volatility_lookback: int = 100,
) -> RegimeSnapshot:
    # Validate periods so slicing/division below is always safe.
    if (fast_period < 1 or slow_period < 1 or atr_period < 1
            or volatility_lookback < 1):
        return _unknown("invalid period: all periods must be >= 1")

    # Keep only fully-finite OHLC bars, preserving order and alignment.
    n = min(len(closes), len(highs), len(lows))
    c: list[float] = []
    h: list[float] = []
    lo: list[float] = []
    for i in range(n):
        ci, hi, li = closes[i], highs[i], lows[i]
        if math.isfinite(ci) and math.isfinite(hi) and math.isfinite(li):
            c.append(ci)
            h.append(hi)
            lo.append(li)

    required = slow_period + atr_period + 2
    finite_bars = len(c)
    if finite_bars < required:
        return _unknown(
            f"need >= {required} finite bars (slow_period+atr_period+2), "
            f"got {finite_bars}"
        )
    if finite_bars < max(fast_period, slow_period):
        return _unknown("not enough finite bars to cover the SMA windows")

    fast_sma = _mean(c[-fast_period:])
    slow_sma = _mean(c[-slow_period:])

    # True ranges (bar i uses previous close); rolling simple-mean ATR series.
    tr: list[float] = []
    for i in range(1, finite_bars):
        tr.append(max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])))
    atr_series: list[float] = [
        _mean(tr[i:i + atr_period])
        for i in range(0, len(tr) - atr_period + 1)
    ]
    current_atr = atr_series[-1]
    window = atr_series[-volatility_lookback:]
    average_atr = _mean(window)

    # Percent rank of current ATR in the window. A tiny relative tolerance
    # stops floating-point noise in a flat series from ranking as extreme.
    if len(window) > 1 and current_atr > 0.0:
        tol = 1e-9 * max(1.0, abs(current_atr))
        below = sum(1 for v in window if v < current_atr - tol)
        volatility_percentile = 100.0 * below / (len(window) - 1)
    else:
        volatility_percentile = 0.0
    volatility_percentile = _clamp(volatility_percentile, 0.0, 100.0)

    # Normalised SMA separation (clamped 0..1) is the trend strength.
    trend_strength = (
        _clamp(abs(fast_sma - slow_sma) / current_atr, 0.0, 1.0)
        if current_atr > 0.0 else 0.0
    )

    # HIGH_VOLATILITY wins over any directional read.
    if volatility_percentile >= 85.0:
        regime = "HIGH_VOLATILITY"
    elif trend_strength >= 0.35 and fast_sma > slow_sma:
        regime = "TREND_UP"
    elif trend_strength >= 0.35 and fast_sma < slow_sma:
        regime = "TREND_DOWN"
    else:
        regime = "RANGE"

    if fast_sma > slow_sma and trend_strength >= 0.35:
        bias = "UP"
    elif fast_sma < slow_sma and trend_strength >= 0.35:
        bias = "DOWN"
    else:
        bias = "FLAT"

    # Confidence: amount of history + how decided the read is.
    sample_factor = _clamp(finite_bars / (volatility_lookback + atr_period + 2))
    if regime in ("TREND_UP", "TREND_DOWN"):
        separation = trend_strength
    elif regime == "RANGE":
        separation = 1.0 - trend_strength
    elif regime == "HIGH_VOLATILITY":
        separation = volatility_percentile / 100.0
    else:
        separation = 0.0
    confidence = _clamp(0.5 * sample_factor + 0.5 * separation)

    reason = (
        f"{regime}: fast_sma={fast_sma:.5f} vs slow_sma={slow_sma:.5f}, "
        f"trend_strength={trend_strength:.2f}, vol_pct={volatility_percentile:.1f} "
        f"(atr={current_atr:.5f}, avg_atr={average_atr:.5f}), bias={bias}"
    )
    return RegimeSnapshot(
        regime=regime,
        trend_strength=round(trend_strength, 4),
        volatility_percentile=round(volatility_percentile, 2),
        atr=round(current_atr, 6),
        average_atr=round(average_atr, 6),
        bias=bias,
        confidence=round(confidence, 4),
        reason=reason,
    )

@dataclass(frozen=True)
class Thesis:
    symbol: str
    direction: str
    regime: str
    thesis: str
    invalidation: tuple[str, ...]
    stop_distance: float | None
    reward_risk: float
    created_at: int

def build_thesis(
    *,
    symbol: str,
    direction: str,
    regime: RegimeSnapshot,
    stop_distance: float | None,
    reward_risk: float,
    confluence: float | None,
    spread: float | None,
    matched_news: Sequence[str] = (),
    high_impact_event: bool = False,
    now: int | None = None,
) -> Thesis:
    dir_up = direction.upper()
    conf_txt = (f"confluence {confluence:.2f}" if confluence is not None
                else "no confluence score supplied")
    thesis_text = (
        f"{dir_up} {symbol}: {regime.regime} regime with {regime.bias} bias "
        f"(trend_strength {regime.trend_strength:.2f}, {conf_txt}) targeting "
        f"a reward:risk of {reward_risk:.2f}. "
        f"Rationale: {regime.reason}."
    )

    invalidation: list[str] = [
        f"Regime flips from {regime.regime} to RANGE or HIGH_VOLATILITY.",
        f"Price closes beyond the opposing SMA, negating the {dir_up} bias.",
        "A correlated-currency exposure cap is hit for the dominant currency bucket.",
    ]
    if spread is not None:
        invalidation.append(
            f"Spread exceeds {2.0 * spread:.5f} (2x the entry spread {spread:.5f})."
        )
    else:
        invalidation.append("Spread doubles versus the entry spread.")
    if stop_distance is not None:
        invalidation.append(
            f"Price moves more than the stop distance {stop_distance:.5f} against the entry."
        )
    if high_impact_event:
        invalidation.append(
            "A high-impact event is imminent; stand down until it clears."
        )
    for item in matched_news:
        invalidation.append(
            f"Market reaction to '{item}' contradicts the {dir_up} thesis."
        )

    return Thesis(
        symbol=symbol,
        direction=dir_up,
        regime=regime.regime,
        thesis=thesis_text,
        invalidation=tuple(invalidation),
        stop_distance=stop_distance,
        reward_risk=reward_risk,
        created_at=int(time.time()) if now is None else int(now),
    )

@dataclass(frozen=True)
class CorrelationExposure:
    net_currency_exposure: dict[str, float]
    largest_bucket: str | None
    largest_bucket_value: float
    correlated_pairs: tuple[str, ...]
    within_limit: bool
    reason: str

def currency_exposure(
    positions: Sequence[tuple[str, str, float]],
    *,
    max_bucket_lots: float = 2.0,
) -> CorrelationExposure:
    net: dict[str, float] = {}
    skipped: list[str] = []
    all_symbols: list[str] = []
    for symbol, side, lots in positions:
        all_symbols.append(symbol)
        if len(symbol) != 6:
            skipped.append(symbol)
            continue
        base, quote = symbol[:3].upper(), symbol[3:].upper()
        sign = 1.0 if side.upper() == "BUY" else -1.0
        net[base] = net.get(base, 0.0) + sign * lots
        net[quote] = net.get(quote, 0.0) - sign * lots

    if net:
        largest_bucket = max(net, key=lambda cur: abs(net[cur]))
        largest_bucket_value = net[largest_bucket]
    else:
        largest_bucket = None
        largest_bucket_value = 0.0

    if largest_bucket is not None:
        correlated_pairs = tuple(
            sym for sym in all_symbols if largest_bucket in sym.upper()
        )
    else:
        correlated_pairs = ()
    within_limit = abs(largest_bucket_value) <= max_bucket_lots

    reason = (
        "Simplifying heuristic: each lot is +1 base / -1 quote (BUY) with no "
        "pip-value, lot-size or cross-rate weighting."
    )
    if skipped:
        reason += f" Skipped {len(skipped)} non-6-char symbol(s): {', '.join(skipped)}."
    if largest_bucket is not None:
        reason += (
            f" Largest bucket {largest_bucket}={largest_bucket_value:.2f} lots vs "
            f"limit {max_bucket_lots:.2f} -> "
            f"{'within' if within_limit else 'breached'}."
        )
    else:
        reason += " No valid positions; no exposure."

    return CorrelationExposure(
        net_currency_exposure=net,
        largest_bucket=largest_bucket,
        largest_bucket_value=round(largest_bucket_value, 6),
        correlated_pairs=correlated_pairs,
        within_limit=within_limit,
        reason=reason,
    )

@dataclass(frozen=True)
class SessionInfo:
    session: str
    is_liquid: bool
    allows_new_entries: bool
    reason: str

def session_state(
    utc_hour: int,
    *,
    utc_weekday: int = 0,
    allow_off_hours: bool = False,
    avoid_friday_after_utc_hour: int = 20,
) -> SessionInfo:
    if 0 <= utc_hour <= 6:
        session = "ASIA"
    elif 7 <= utc_hour <= 11:
        session = "LONDON"
    elif 13 <= utc_hour <= 16:
        session = "OVERLAP"  # prefer OVERLAP over NEW_YORK
    elif 12 <= utc_hour <= 16:
        session = "NEW_YORK"
    elif 17 <= utc_hour <= 23:
        session = "OFF_HOURS"
    else:
        session = "OFF_HOURS"  # out-of-range hour, treat as off-hours

    is_liquid = session in ("LONDON", "NEW_YORK", "OVERLAP")
    weekend = utc_weekday in (5, 6)
    friday_late = utc_weekday == 4 and utc_hour >= avoid_friday_after_utc_hour
    is_off = session == "OFF_HOURS"
    if weekend:
        allows_new_entries = False
    elif friday_late:
        allows_new_entries = False
    elif is_off:
        allows_new_entries = allow_off_hours
    else:
        allows_new_entries = True

    parts = [
        f"UTC {utc_hour:02d}:00 (weekday {utc_weekday}) -> {session} "
        f"[liquid={is_liquid}]."
    ]
    if weekend:
        parts.append("Weekend (Sat/Sun): no new entries.")
    elif friday_late:
        parts.append(
            f"Friday at/after UTC hour {avoid_friday_after_utc_hour}: "
            f"weekend gap risk, no new entries."
        )
    elif is_off:
        parts.append(
            "Off-hours: new entries allowed (allow_off_hours=True)."
            if allow_off_hours else "Off-hours: no new entries."
        )
    elif session == "ASIA":
        parts.append("Low-liquidity Asia session; entries allowed but thin.")
    else:
        parts.append("New entries allowed.")

    return SessionInfo(
        session=session,
        is_liquid=is_liquid,
        allows_new_entries=allows_new_entries,
        reason=" ".join(parts),
    )

def regime_strategy_map(regime: str) -> tuple[str, ...]:
    mapping: dict[str, tuple[str, ...]] = {
        "TREND_UP": ("trend_pullback", "trend_breakout", "mtf_sma_baseline"),
        "TREND_DOWN": ("trend_pullback", "trend_breakout", "mtf_sma_baseline"),
        "RANGE": ("range_mean_reversion", "regime_hybrid", "mtf_sma_baseline"),
        "HIGH_VOLATILITY": ("regime_hybrid", "mtf_sma_baseline"),
        "UNKNOWN": ("mtf_sma_baseline",),
    }
    return mapping.get(regime.upper(), ("mtf_sma_baseline",))
