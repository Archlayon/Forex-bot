from __future__ import annotations

from typing import Protocol, Sequence

FAST_PERIOD = 8
SLOW_PERIOD = 25
ATR_PERIOD = 14
STOP_ATR_MULTIPLIER = 1.0

BASELINE_STRATEGY = "mtf_sma_baseline"
STRATEGY_LIBRARY_VERSION = "v1"
TREND_PULLBACK_STRATEGY = "trend_pullback"
BREAKOUT_STRATEGY = "trend_breakout"
MEAN_REVERSION_STRATEGY = "range_mean_reversion"
HYBRID_STRATEGY = "regime_hybrid"
STRATEGY_CANDIDATES = (
    BASELINE_STRATEGY,
    TREND_PULLBACK_STRATEGY,
    BREAKOUT_STRATEGY,
    MEAN_REVERSION_STRATEGY,
    HYBRID_STRATEGY,
)
STRATEGY_LABELS = {
    BASELINE_STRATEGY: "Multi-timeframe SMA baseline",
    TREND_PULLBACK_STRATEGY: "Trend pullback recovery",
    BREAKOUT_STRATEGY: "Trend range breakout",
    MEAN_REVERSION_STRATEGY: "Range RSI mean reversion",
    HYBRID_STRATEGY: "Regime-switching hybrid",
}

BAR_SECONDS = {
    "D1": 86_400,
    "H4": 14_400,
    "H1": 3_600,
    "M30": 1_800,
    "M15": 900,
    "M5": 300,
}


class CandleLike(Protocol):
    @property
    def high(self) -> float: ...

    @property
    def low(self) -> float: ...

    @property
    def close(self) -> float: ...


def _rsi_at(values: Sequence[float], end: int, period: int = 14) -> float | None:
    if period <= 0 or end < period or end >= len(values):
        return None
    changes = [
        values[index] - values[index - 1]
        for index in range(end - period + 1, end + 1)
    ]
    gains = sum(max(change, 0.0) for change in changes) / period
    losses = sum(max(-change, 0.0) for change in changes) / period
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    return 100 - 100 / (1 + gains / losses)


def _fast_sma_recovery(values: Sequence[float], end: int) -> str | None:
    if end <= 0:
        return None
    previous_average = sma_at(values, end - 1, FAST_PERIOD)
    current_average = sma_at(values, end, FAST_PERIOD)
    if previous_average is None or current_average is None:
        return None
    if values[end - 1] <= previous_average and values[end] > current_average:
        return "BUY"
    if values[end - 1] >= previous_average and values[end] < current_average:
        return "SELL"
    return None


def strategy_signal(
    strategy_id: str,
    daily_bias: str,
    h4_bias: str,
    h1_bias: str,
    m30_bias: str,
    m15_bias: str,
    m5_candles: Sequence[CandleLike],
    m5_index: int,
    *,
    m5_closes: Sequence[float] | None = None,
) -> str | None:
    if strategy_id not in STRATEGY_CANDIDATES:
        raise ValueError(f"Unknown strategy id: {strategy_id}")
    if m5_index < 0 or m5_index >= len(m5_candles):
        raise ValueError("M5 strategy index is outside the candle history.")

    closes = m5_closes if m5_closes is not None else [bar.close for bar in m5_candles]
    cross = crossover_direction(closes, m5_index)
    baseline = multi_timeframe_signal(
        daily_bias, h4_bias, h1_bias, m30_bias, m15_bias, cross or "NONE"
    )

    trend_biases = (daily_bias, h4_bias, h1_bias, m15_bias)
    if (
        strategy_id == BASELINE_STRATEGY
        or (
            strategy_id == HYBRID_STRATEGY
            and daily_bias == h4_bias
            and daily_bias in {"UP", "DOWN"}
        )
    ):
        if strategy_id == BASELINE_STRATEGY:
            return baseline
        breakout = strategy_signal(
            BREAKOUT_STRATEGY,
            daily_bias,
            h4_bias,
            h1_bias,
            m30_bias,
            m15_bias,
            m5_candles,
            m5_index,
            m5_closes=closes,
        )
        return breakout or strategy_signal(
            TREND_PULLBACK_STRATEGY,
            daily_bias,
            h4_bias,
            h1_bias,
            m30_bias,
            m15_bias,
            m5_candles,
            m5_index,
            m5_closes=closes,
        )

    if strategy_id == TREND_PULLBACK_STRATEGY:
        if (
            daily_bias == h4_bias == h1_bias == m15_bias
            and daily_bias in {"UP", "DOWN"}
            and m30_bias in {daily_bias, "FLAT"}
        ):
            recovery = _fast_sma_recovery(closes, m5_index)
            if recovery == "BUY" and daily_bias == "UP":
                return "BUY"
            if recovery == "SELL" and daily_bias == "DOWN":
                return "SELL"
        return None

    if strategy_id == BREAKOUT_STRATEGY:
        if (
            len(set(trend_biases)) != 1
            or daily_bias not in {"UP", "DOWN"}
            or m30_bias not in {daily_bias, "FLAT"}
            or m5_index < 20
        ):
            return None
        prior = m5_candles[m5_index - 20 : m5_index]
        if not prior:
            return None
        current = m5_candles[m5_index]
        if daily_bias == "UP" and current.close > max(bar.high for bar in prior):
            return "BUY"
        if daily_bias == "DOWN" and current.close < min(bar.low for bar in prior):
            return "SELL"
        return None

    if strategy_id == MEAN_REVERSION_STRATEGY or (
        strategy_id == HYBRID_STRATEGY
        and daily_bias == h4_bias == "FLAT"
    ):
        if daily_bias != "FLAT" or h4_bias != "FLAT" or m5_index < 15:
            return None
        current_rsi = _rsi_at(closes, m5_index)
        previous_rsi = _rsi_at(closes, m5_index - 1)
        if current_rsi is None or previous_rsi is None:
            return None
        if previous_rsi <= 30 and current_rsi > 30:
            return "BUY"
        if previous_rsi >= 70 and current_rsi < 70:
            return "SELL"
        return None

    return None


def sma_at(values: Sequence[float], end: int, period: int) -> float | None:
    if period <= 0 or end < 0 or end + 1 < period:
        return None
    return sum(values[end - period + 1 : end + 1]) / period


def sma(values: Sequence[float], period: int) -> float | None:
    return sma_at(values, len(values) - 1, period)


def atr_at(
    candles: Sequence[CandleLike],
    end: int,
    period: int = ATR_PERIOD,
) -> float | None:
    if period <= 0 or end < period or end >= len(candles):
        return None
    ranges = []
    for index in range(end - period + 1, end + 1):
        current = candles[index]
        previous = candles[index - 1]
        ranges.append(
            max(
                current.high - current.low,
                abs(current.high - previous.close),
                abs(current.low - previous.close),
            )
        )
    return sum(ranges) / len(ranges)


def atr(candles: Sequence[CandleLike], period: int = ATR_PERIOD) -> float | None:
    return atr_at(candles, len(candles) - 1, period)


def trend_direction(values: Sequence[float], end: int) -> str:
    fast = sma_at(values, end, FAST_PERIOD)
    slow = sma_at(values, end, SLOW_PERIOD)
    if fast is None or slow is None or fast == slow:
        return "FLAT"
    return "UP" if fast > slow else "DOWN"


def crossover_direction(values: Sequence[float], end: int) -> str:
    fast_now = sma_at(values, end, FAST_PERIOD)
    slow_now = sma_at(values, end, SLOW_PERIOD)
    fast_previous = sma_at(values, end - 1, FAST_PERIOD)
    slow_previous = sma_at(values, end - 1, SLOW_PERIOD)
    if (
        fast_now is None
        or slow_now is None
        or fast_previous is None
        or slow_previous is None
    ):
        return "NONE"
    if fast_previous <= slow_previous and fast_now > slow_now:
        return "UP"
    if fast_previous >= slow_previous and fast_now < slow_now:
        return "DOWN"
    return "NONE"


def multi_timeframe_signal(
    daily: str,
    h4: str,
    h1: str,
    m30: str,
    m15: str,
    m5_crossover: str,
) -> str | None:
    return confluence_signal(daily, h4, h1, m30, m15, m5_crossover)


def weighted_confluence_score(
    daily: str,
    h4: str,
    h1: str,
    m30: str,
    m15: str,
    m5_crossover: str,
) -> float:
    weights = {
        "daily": 0.35,
        "h4": 0.25,
        "h1": 0.05,
        "m30": 0.05,
        "m15": 0.15,
        "m5": 0.15,
    }
    score = 0.0
    for label, value in (
        ("daily", daily),
        ("h4", h4),
        ("h1", h1),
        ("m30", m30),
        ("m15", m15),
    ):
        if value == "UP":
            score += weights[label]
        elif value == "DOWN":
            score -= weights[label]
    if m5_crossover == "UP":
        score += weights["m5"]
    elif m5_crossover == "DOWN":
        score -= weights["m5"]
    return score


def confluence_signal(
    daily: str,
    h4: str,
    h1: str,
    m30: str,
    m15: str,
    m5_crossover: str,
    threshold: float = 0.50,
) -> str | None:
    # Daily and H4 must agree on direction; mixed higher timeframes never fire.
    if daily == "FLAT" or h4 == "FLAT" or daily != h4:
        return None
    # M5 crossover is required and must align with the daily/H4 direction.
    if m5_crossover != daily:
        return None
    # H1 and M30 must not oppose the daily/H4 direction.
    if h1 not in ("FLAT", daily):
        return None
    if m30 not in ("FLAT", daily):
        return None
    score = weighted_confluence_score(
        daily, h4, h1, m30, m15, m5_crossover
    )
    if score >= threshold:
        return "BUY"
    if score <= -threshold:
        return "SELL"
    return None


def completed_bar_problem(
    name: str,
    candles: Sequence,
    server_now: int,
    *,
    max_age_bars: int = 3,
) -> str | None:
    """Check whether the last candle on a timeframe has closed.

    Uses broker server time (server_now) rather than local wall-clock time,
    because MT5 bar timestamps are broker server time. A bar is complete when
    its timestamp plus its period is at or before server_now.

    Returns a problem description string, or None when the bar is closed
    and fresh enough.
    """
    period = BAR_SECONDS.get(name)
    if period is None:
        return f"{name}: unknown timeframe."
    if not candles:
        return f"{name}: no bars."
    stamps = [c.timestamp for c in candles]
    if any(b <= a for a, b in zip(stamps, stamps[1:])):
        return f"{name}: duplicate or out-of-order timestamps."
    close = stamps[-1] + period
    if close > server_now:
        return f"{name}: last bar has not closed."
    if server_now - close > max_age_bars * period:
        return f"{name}: last completed bar is stale."
    return None
