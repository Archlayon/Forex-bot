from __future__ import annotations

from typing import Protocol, Sequence


FAST_PERIOD = 10
SLOW_PERIOD = 30
ATR_PERIOD = 14
STOP_ATR_MULTIPLIER = 1.5


class CandleLike(Protocol):
    high: float
    low: float
    close: float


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
    if any(value is None for value in (fast_now, slow_now, fast_previous, slow_previous)):
        return "NONE"
    if fast_previous <= slow_previous and fast_now > slow_now:
        return "UP"
    if fast_previous >= slow_previous and fast_now < slow_now:
        return "DOWN"
    return "NONE"


def multi_timeframe_signal(
    h4: str,
    h1: str,
    m30: str,
    m15: str,
    m5_crossover: str,
) -> str | None:
    higher_timeframes = (h4, h1, m30, m15)
    if all(value == "UP" for value in higher_timeframes) and m5_crossover == "UP":
        return "BUY"
    if all(value == "DOWN" for value in higher_timeframes) and m5_crossover == "DOWN":
        return "SELL"
    return None
