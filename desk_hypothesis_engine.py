"""Executable, research-only detectors for the per-symbol strategy playbook.

This module turns the declarative catalog in :mod:`desk_strategy_playbook` into
actual signal code. It exists so that every hypothesis the desk carries can be
inspected, replayed against historical bars and eventually validated with the
tick-data backtest + walk-forward work the catalog demands.

Hard boundaries (deliberate, not accidental):

* Nothing here is registered in ``desk_strategy.STRATEGY_CANDIDATES``. A signal
  from this module can never be selected by ``selected_strategy()`` and can
  never reach ``_place_order()``.
* Every returned :class:`HypothesisSignal` has ``advisory_only=True`` and
  ``validation_stage=RESEARCH_ONLY_UNVALIDATED``.
* The module is pure: no MT5 connection, no network, no file I/O, no clock
  reads, no order placement and no state mutation. All prices come from the
  caller-supplied bars. No market data is invented.
* Detectors FAIL CLOSED. A missing feed, an unavailable calendar, a bar series
  that is too short, a coarse timeframe, or an unknown spread/ATR returns WAIT
  with ``inputs_ready=False`` rather than guessing a direction.
* Bar timestamps are interpreted as UTC epoch seconds (matching
  ``desk_agents.session_for_timestamp``). If an MT5 feed supplies broker server
  time, the caller MUST set ``broker_offset_hours`` so a UTC session window is
  shifted back correctly, including any DST rule.

Kampala is UTC+3. All catalog windows are UTC. This engine never converts to
local time; conversion is a display concern handled by the CLI.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Protocol, Sequence

from desk_strategy_playbook import (
    KIND_RISK_FILTER,
    STATUS_RESEARCH_ONLY,
    StrategyHypothesis,
    UTCWindow,
    all_playbooks,
)

SIGNAL_BUY = "BUY"
SIGNAL_SELL = "SELL"
SIGNAL_WAIT = "WAIT"

# A spread above 30% of ATR is the existing "extreme spread" regime used by
# ChallengeAgent.review(). Research signals must respect the same floor.
EXTREME_SPREAD_ATR_FRACTION = 0.30
MIN_BARS = 30


class OHLCBar(Protocol):
    """Structural type; ``desk_agents.Candle`` satisfies it without an import."""

    timestamp: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class HypothesisEvent:
    """A high-impact calendar event used by event-driven detectors."""

    timestamp: int
    name: str = ""
    impact: str = "HIGH"


@dataclass(frozen=True)
class HypothesisContext:
    """Everything a detector may read. The caller owns all of it."""

    symbol: str
    bars: tuple[Any, ...]
    utc_now: datetime
    spread: float | None = None
    atr: float | None = None
    atr_percentile: float | None = None
    external_feeds: Mapping[str, tuple[float, ...]] = field(default_factory=dict)
    events: tuple[HypothesisEvent, ...] = ()
    multi_year_high: float | None = None
    headline_risk: bool = False
    point: float = 0.01
    timeframe_minutes: int = 5
    broker_offset_hours: float = 0.0
    price: float | None = None

    def __post_init__(self) -> None:
        if self.utc_now.tzinfo is None:
            raise ValueError("utc_now must be timezone-aware.")
        if not math.isfinite(float(self.broker_offset_hours)):
            raise ValueError("broker_offset_hours must be finite.")
        if int(self.timeframe_minutes) < 1:
            raise ValueError("timeframe_minutes must be >= 1.")


@dataclass(frozen=True)
class HypothesisSignal:
    """An advisory research signal. Never an order instruction."""

    hypothesis_id: str
    symbol: str
    signal: str
    reason: str
    kind: str
    missing_inputs: tuple[str, ...] = ()
    inputs_ready: bool = True
    risk_multiplier: float = 1.0
    advisory_only: bool = True
    validation_stage: str = STATUS_RESEARCH_ONLY
    detector_kind: str = "unmapped"

    def __post_init__(self) -> None:
        # Forced, exactly like StrategyHypothesis: a caller cannot accidentally
        # construct a "live-ready" research signal.
        object.__setattr__(self, "advisory_only", True)
        object.__setattr__(self, "validation_stage", STATUS_RESEARCH_ONLY)
        if self.signal not in {SIGNAL_BUY, SIGNAL_SELL, SIGNAL_WAIT}:
            raise ValueError("signal must be BUY, SELL or WAIT.")

    @property
    def is_actionable_research_signal(self) -> bool:
        """True only for a BUY/SELL that is still strictly advisory."""
        return self.signal in {SIGNAL_BUY, SIGNAL_SELL}

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "symbol": self.symbol,
            "signal": self.signal,
            "reason": self.reason,
            "kind": self.kind,
            "missing_inputs": list(self.missing_inputs),
            "inputs_ready": self.inputs_ready,
            "risk_multiplier": self.risk_multiplier,
            "advisory_only": self.advisory_only,
            "validation_stage": self.validation_stage,
            "detector_kind": self.detector_kind,
        }


@dataclass(frozen=True)
class DetectorSpec:
    """Parameterised, reproducible wiring for one catalog hypothesis."""

    hypothesis_id: str
    kind: str
    params: Mapping[str, Any] = field(default_factory=dict)
    required_feeds: tuple[str, ...] = ()
    range_window_index: int | None = None
    requires_tick: bool = False
    max_timeframe_minutes: int = 60
    min_bars: int = MIN_BARS
    note: str = ""

    def param(self, name: str, default: Any) -> Any:
        return self.params.get(name, default)


# --- Small, deterministic technical primitives ---------------------------

def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _bar_time(ctx: HypothesisContext, bar: Any) -> datetime:
    raw = datetime.fromtimestamp(int(bar.timestamp), timezone.utc)
    return raw - timedelta(hours=float(ctx.broker_offset_hours))


def _bars_on_day(
    ctx: HypothesisContext,
    day: Any,
    start_minute: int,
    end_minute: int,
) -> tuple[Any, ...]:
    selected = []
    for bar in ctx.bars:
        try:
            when = _bar_time(ctx, bar)
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        if when.date() != day:
            continue
        minute = when.hour * 60 + when.minute
        if start_minute <= minute < end_minute:
            selected.append(bar)
    return tuple(selected)


def _window_minutes(window: UTCWindow) -> tuple[int, int]:
    def parse(value: str) -> int:
        hours, minutes = str(value).split(":", 1)
        return int(hours) * 60 + int(minutes)

    start, end = parse(window.start_utc), parse(window.end_utc)
    return start, end if end > start else end + 24 * 60


def _range(bars: Sequence[Any]) -> tuple[float, float] | None:
    """Return (low, high) over fully-finite bars, or None."""
    lows, highs = [], []
    for bar in bars:
        if _finite(bar.low) and _finite(bar.high):
            lows.append(float(bar.low))
            highs.append(float(bar.high))
    if not lows:
        return None
    return min(lows), max(highs)


def _sma(values: Sequence[float], period: int) -> float | None:
    if period < 1 or len(values) < period:
        return None
    window = values[-period:]
    return sum(window) / len(window) if all(_finite(v) for v in window) else None


def _ema(values: Sequence[float], period: int) -> float | None:
    if period < 1 or len(values) < period:
        return None
    if not all(_finite(v) for v in values):
        return None
    alpha = 2.0 / (period + 1)
    value = sum(values[:period]) / period
    for item in values[period:]:
        value = alpha * item + (1.0 - alpha) * value
    return value


def _rsi(values: Sequence[float], period: int = 14) -> float | None:
    if len(values) < period + 1 or not all(_finite(v) for v in values):
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))][-period:]
    gains = sum(max(c, 0.0) for c in changes)
    losses = sum(max(-c, 0.0) for c in changes)
    if losses == 0.0:
        return 100.0 if gains > 0.0 else 50.0
    return 100.0 - 100.0 / (1.0 + gains / losses)


def _stdev(values: Sequence[float]) -> float | None:
    if len(values) < 2 or not all(_finite(v) for v in values):
        return None
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def _bollinger(
    values: Sequence[float], period: int = 20, multiplier: float = 2.0
) -> tuple[float, float, float] | None:
    middle = _sma(values, period)
    deviation = _stdev(values[-period:]) if len(values) >= period else None
    if middle is None or deviation is None:
        return None
    return middle - multiplier * deviation, middle, middle + multiplier * deviation


def _closes(bars: Sequence[Any]) -> tuple[float, ...]:
    return tuple(float(bar.close) for bar in bars if _finite(bar.close))


def atr_from_bars(bars: Sequence[Any], period: int = 14) -> float | None:
    if len(bars) < period + 1:
        return None
    true_ranges = []
    for i in range(1, len(bars)):
        high, low, previous = bars[i].high, bars[i].low, bars[i - 1].close
        if not all(_finite(v) for v in (high, low, previous)):
            return None
        true_ranges.append(
            max(float(high) - float(low), abs(float(high) - float(previous)),
                abs(float(low) - float(previous)))
        )
    return _sma(true_ranges, period)


def _mss(bars: Sequence[Any], lookback: int) -> int:
    """Market-structure shift: 1 bullish, -1 bearish, 0 none."""
    if len(bars) < lookback + 1:
        return 0
    recent = list(bars)[-lookback:]
    prior = recent[:-1]
    last = recent[-1]
    if not all(_finite(b.high) and _finite(b.low) and _finite(b.close) for b in recent):
        return 0
    swing_high = max(float(b.high) for b in prior)
    swing_low = min(float(b.low) for b in prior)
    if float(last.close) > swing_high:
        return 1
    if float(last.close) < swing_low:
        return -1
    return 0


def _sweep(bars: Sequence[Any], level_low: float, level_high: float, lookback: int) -> int:
    """1 = swept the low and reclaimed (bullish), -1 = swept the high and rejected."""
    for bar in list(bars)[-lookback:]:
        if not all(_finite(v) for v in (bar.high, bar.low, bar.close)):
            continue
        if float(bar.low) < level_low and float(bar.close) > level_low:
            return 1
        if float(bar.high) > level_high and float(bar.close) < level_high:
            return -1
    return 0


def _rejection(bar: Any) -> int:
    """1 bullish rejection wick, -1 bearish rejection wick, 0 none."""
    if not all(_finite(v) for v in (bar.open, bar.high, bar.low, bar.close)):
        return 0
    high, low = float(bar.high), float(bar.low)
    open_, close = float(bar.open), float(bar.close)
    total = high - low
    if total <= 0.0:
        return 0
    lower_wick = min(open_, close) - low
    upper_wick = high - max(open_, close)
    if lower_wick > 0.45 * total and close > open_:
        return 1
    if upper_wick > 0.45 * total and close < open_:
        return -1
    return 0


def _last_price(ctx: HypothesisContext) -> float | None:
    if ctx.price is not None and _finite(ctx.price):
        return float(ctx.price)
    for bar in reversed(ctx.bars):
        if _finite(bar.close):
            return float(bar.close)
    return None


def _trend(bars: Sequence[Any], period: int) -> int:
    closes = _closes(bars)
    if len(closes) < period + 1:
        return 0
    delta = closes[-1] - closes[-period - 1]
    if delta > 0.0:
        return 1
    if delta < 0.0:
        return -1
    return 0


def _result(
    hypothesis: StrategyHypothesis,
    ctx: HypothesisContext,
    spec: DetectorSpec,
    signal: str,
    reason: str,
    *,
    missing: tuple[str, ...] = (),
    ready: bool = True,
    risk_multiplier: float = 1.0,
) -> HypothesisSignal:
    return HypothesisSignal(
        hypothesis_id=hypothesis.hypothesis_id,
        symbol=ctx.symbol,
        signal=signal,
        reason=reason,
        kind=hypothesis.kind,
        missing_inputs=missing,
        inputs_ready=ready and not missing,
        risk_multiplier=risk_multiplier,
        detector_kind=spec.kind,
    )


def _wait(
    hypothesis: StrategyHypothesis,
    ctx: HypothesisContext,
    spec: DetectorSpec,
    reason: str,
    *,
    missing: tuple[str, ...] = (),
    risk_multiplier: float = 1.0,
) -> HypothesisSignal:
    # A normal "no setup" WAIT still has complete inputs. Only a WAIT caused
    # by genuinely missing/unusable data is flagged as inputs_ready=False.
    return _result(
        hypothesis, ctx, spec, SIGNAL_WAIT, reason,
        missing=missing, ready=not missing, risk_multiplier=risk_multiplier,
    )


# --- Detectors ------------------------------------------------------------

DetectorHandler = Callable[
    [HypothesisContext, StrategyHypothesis, DetectorSpec], HypothesisSignal
]


def _asian_sweep_mss(ctx, hypothesis, spec) -> HypothesisSignal:
    lookback = int(spec.param("swing_lookback", 10))
    asian = _bars_on_day(ctx, ctx.utc_now.date(), 0, 6 * 60)
    levels = _range(asian)
    if levels is None:
        return _wait(hypothesis, ctx, spec, "Asian session range unavailable",
                     missing=("Asian range",))
    low, high = levels
    sweep = _sweep(ctx.bars, low, high, int(spec.param("sweep_lookback", 8)))
    mss = _mss(ctx.bars, lookback)
    if not sweep or sweep != mss:
        return _wait(hypothesis, ctx, spec,
                     "No aligned liquidity sweep and market-structure shift")
    direction = SIGNAL_BUY if sweep > 0 else SIGNAL_SELL
    return _result(hypothesis, ctx, spec, direction,
                   f"Asian range {low:.5f}-{high:.5f} swept with confirmed MSS")


def _orb_breakout(ctx, hypothesis, spec) -> HypothesisSignal:
    if spec.range_window_index is None or spec.range_window_index >= len(hypothesis.windows):
        return _wait(hypothesis, ctx, spec, "Opening-range window is not configured",
                     missing=("opening range",))
    window = hypothesis.windows[spec.range_window_index]
    if window.crosses_midnight:
        return _wait(hypothesis, ctx, spec,
                     "Cross-midnight opening ranges are not supported by this detector",
                     missing=("opening range",))
    start, end = _window_minutes(window)
    # The range belongs to the current UTC trading day. Range windows all end
    # before the entry window, so no previous-day shift is needed.
    range_bars = _bars_on_day(ctx, ctx.utc_now.date(), start, end)
    levels = _range(range_bars)
    if levels is None:
        return _wait(hypothesis, ctx, spec, "Opening range has no finite bars",
                     missing=("opening range",))
    low, high = levels
    price = _last_price(ctx)
    if price is None:
        return _wait(hypothesis, ctx, spec, "No usable last price")
    reference_atr = ctx.atr if ctx.atr is not None else atr_from_bars(ctx.bars)
    if reference_atr is None or reference_atr <= 0.0:
        return _wait(hypothesis, ctx, spec, "ATR unavailable for range filter",
                     missing=("ATR",))
    width = high - low
    if width < float(spec.param("min_range_atr", 0.25)) * reference_atr:
        return _wait(hypothesis, ctx, spec, "Opening range too narrow (dead market)")
    if width > float(spec.param("max_range_atr", 6.0)) * reference_atr:
        return _wait(hypothesis, ctx, spec, "Opening range too wide (news spike)")
    if price > high:
        return _result(hypothesis, ctx, spec, SIGNAL_BUY,
                       f"Break above {high:.5f}; stop at opposite side {low:.5f}")
    if price < low:
        return _result(hypothesis, ctx, spec, SIGNAL_SELL,
                       f"Break below {low:.5f}; stop at opposite side {high:.5f}")
    return _wait(hypothesis, ctx, spec, f"Price {price:.5f} still inside opening range")


def _session_continuation(ctx, hypothesis, spec) -> HypothesisSignal:
    trend_bars = _bars_on_day(ctx, ctx.utc_now.date(),
                              int(spec.param("trend_start_minute", 7 * 60)),
                              int(spec.param("trend_end_minute", 12 * 60)))
    if len(trend_bars) < 3:
        return _wait(hypothesis, ctx, spec, "Morning trend window has too few bars",
                     missing=("morning trend direction",))
    morning = _trend(trend_bars, min(10, len(trend_bars) - 1))
    if morning == 0:
        return _wait(hypothesis, ctx, spec, "No discernible morning trend")
    recent = _trend(ctx.bars[-12:], min(6, max(1, len(ctx.bars[-12:]) - 1)))
    if recent != morning:
        return _wait(hypothesis, ctx, spec, "Overlap move is not continuing the morning trend")
    last = ctx.bars[-1]
    mss = _mss(ctx.bars, int(spec.param("swing_lookback", 8)))
    if mss != morning:
        return _wait(hypothesis, ctx, spec, "No M5 breakout confirming continuation")
    if not _finite(last.close):
        return _wait(hypothesis, ctx, spec, "No usable last price")
    return _result(hypothesis, ctx, spec, SIGNAL_BUY if morning > 0 else SIGNAL_SELL,
                   "Morning trend confirmed by an M5 continuation breakout")


def _mean_reversion(ctx, hypothesis, spec) -> HypothesisSignal:
    closes = _closes(ctx.bars)
    bands = _bollinger(closes, int(spec.param("period", 20)),
                       float(spec.param("multiplier", 2.0)))
    rsi = _rsi(closes, int(spec.param("rsi_period", 14)))
    if bands is None or rsi is None:
        return _wait(hypothesis, ctx, spec, "Bollinger/RSI inputs unavailable",
                     missing=("Bollinger bands", "RSI"))
    lower, _, upper = bands
    price = closes[-1]
    oversold = float(spec.param("rsi_oversold", 30.0))
    overbought = float(spec.param("rsi_overbought", 70.0))
    if price <= lower and rsi <= oversold:
        return _result(hypothesis, ctx, spec, SIGNAL_BUY,
                       f"Lower-band fade (RSI {rsi:.1f})")
    if price >= upper and rsi >= overbought:
        return _result(hypothesis, ctx, spec, SIGNAL_SELL,
                       f"Upper-band fade (RSI {rsi:.1f})")
    return _wait(hypothesis, ctx, spec,
                 f"No band extreme (RSI {rsi:.1f}, price {price:.5f})")


def _prior_day_sweep(ctx, hypothesis, spec) -> HypothesisSignal:
    prior = _bars_on_day(ctx, ctx.utc_now.date() - timedelta(days=1), 0, 24 * 60)
    levels = _range(prior)
    if levels is None:
        return _wait(hypothesis, ctx, spec, "Prior-day high/low unavailable",
                     missing=("prior-day high/low",))
    low, high = levels
    sweep = _sweep(ctx.bars, low, high, int(spec.param("sweep_lookback", 10)))
    if not sweep:
        return _wait(hypothesis, ctx, spec, "No sweep of the prior-day extreme")
    rejection = _rejection(ctx.bars[-1]) if ctx.bars else 0
    if rejection != sweep:
        return _wait(hypothesis, ctx, spec, "Sweep lacks an M5 rejection candle")
    return _result(hypothesis, ctx, spec, SIGNAL_BUY if sweep > 0 else SIGNAL_SELL,
                   f"Prior-day level swept and rejected ({low:.5f}-{high:.5f})")


def _ema_pullback(ctx, hypothesis, spec) -> HypothesisSignal:
    closes = _closes(ctx.bars)
    trend_period = int(spec.param("trend_period", 200))
    slow_period = int(spec.param("slow_period", 50))
    fast_period = int(spec.param("fast_period", 20))
    trend_ema = _ema(closes, trend_period)
    slow_ema = _ema(closes, slow_period)
    fast_ema = _ema(closes, fast_period)
    if None in (trend_ema, slow_ema, fast_ema):
        return _wait(hypothesis, ctx, spec, "EMA inputs unavailable",
                     missing=("H1/H4 EMA", "trend filter"))
    price = closes[-1]
    bias = 1 if price > trend_ema and fast_ema > slow_ema else (
        -1 if price < trend_ema and fast_ema < slow_ema else 0
    )
    if bias == 0:
        return _wait(hypothesis, ctx, spec, "Higher-timeframe trend filter not aligned")
    if ctx.atr is None or ctx.atr <= 0.0:
        return _wait(hypothesis, ctx, spec, "ATR unavailable for pullback tolerance",
                     missing=("ATR",))
    tolerance = float(spec.param("pullback_atr", 0.35)) * ctx.atr
    touched = abs(price - slow_ema) <= tolerance
    if not touched:
        return _wait(hypothesis, ctx, spec, "Price has not pulled back to the slow EMA")
    if _rejection(ctx.bars[-1]) != bias:
        return _wait(hypothesis, ctx, spec, "No resumption candle after the pullback")
    return _result(hypothesis, ctx, spec, SIGNAL_BUY if bias > 0 else SIGNAL_SELL,
                   f"Trend-aligned {fast_period}/{slow_period} EMA pullback with ATR stop")


def _judas_swing(ctx, hypothesis, spec) -> HypothesisSignal:
    asian = _bars_on_day(ctx, ctx.utc_now.date(), 0, 7 * 60)
    levels = _range(asian)
    if levels is None:
        return _wait(hypothesis, ctx, spec, "Asian range unavailable",
                     missing=("Asian range",))
    low, high = levels
    recent = list(ctx.bars)[-int(spec.param("lookback", 12)):]
    fake = 0
    for bar in recent:
        if float(bar.high) > high:
            fake = 1
            break
        if float(bar.low) < low:
            fake = -1
            break
    if not fake:
        return _wait(hypothesis, ctx, spec, "No initial fake break of the Asian range")
    price = _last_price(ctx)
    if price is None:
        return _wait(hypothesis, ctx, spec, "No usable last price")
    back_inside = low < price < high
    if not back_inside:
        return _wait(hypothesis, ctx, spec, "Fake move has not reversed back inside the range")
    if _rejection(recent[-1]) != -fake:
        return _wait(hypothesis, ctx, spec, "No M5 rejection confirming the Judas reversal")
    return _result(hypothesis, ctx, spec, SIGNAL_SELL if fake > 0 else SIGNAL_BUY,
                   "London Judas swing faded after rejection back inside the Asian range")


def _late_session_fade(ctx, hypothesis, spec) -> HypothesisSignal:
    london = _bars_on_day(ctx, ctx.utc_now.date(), 7 * 60, 15 * 60)
    if len(london) < 5:
        return _wait(hypothesis, ctx, spec, "London session bars unavailable",
                     missing=("fix-flow context",))
    direction = _trend(london, min(20, len(london) - 1))
    if direction == 0:
        return _wait(hypothesis, ctx, spec, "No directional move into the fix window")
    if _rejection(ctx.bars[-1]) != -direction:
        return _wait(hypothesis, ctx, spec, "No M5 exhaustion candle into the fix")
    return _result(hypothesis, ctx, spec, SIGNAL_SELL if direction > 0 else SIGNAL_BUY,
                   "Late-London exhaustion into fix flows")


def _gotobi_bias(ctx, hypothesis, spec) -> HypothesisSignal:
    # The calendar is the day-of-month rule from the catalog, not an external
    # feed. Tick fidelity is still required because the edge is intraday drift
    # into the Tokyo fix and bar-level data would fabricate the entry timing.
    fix_minute = int(spec.param("fix_minute", 55))
    minute = ctx.utc_now.hour * 60 + ctx.utc_now.minute
    if minute >= fix_minute:
        return _wait(hypothesis, ctx, spec, "Tokyo fix has passed; exit window only")
    return _result(hypothesis, ctx, spec, SIGNAL_BUY,
                   "Gotobi day: long drift bias into the Tokyo fix (exit at fix)")


def _yield_alignment(ctx, hypothesis, spec) -> HypothesisSignal:
    series = ctx.external_feeds.get("US10Y", ())
    if len(series) < 10:
        return _wait(hypothesis, ctx, spec, "US10Y trend feed unavailable",
                     missing=("US10Y trend feed",))
    yield_trend = 1 if series[-1] > _sma(series, min(10, len(series))) else -1
    price_trend = _trend(ctx.bars, int(spec.param("lookback", 10)))
    if yield_trend > 0 and price_trend > 0:
        return _result(hypothesis, ctx, spec, SIGNAL_BUY,
                       "USDJPY rising in alignment with a rising US10Y")
    if yield_trend < 0 and price_trend < 0:
        return _result(hypothesis, ctx, spec, SIGNAL_SELL,
                       "USDJPY falling in alignment with a falling US10Y")
    return _wait(hypothesis, ctx, spec, "USDJPY and US10Y trends are not aligned")


def _round_number(ctx, hypothesis, spec) -> HypothesisSignal:
    price = _last_price(ctx)
    if price is None or ctx.atr is None or ctx.atr <= 0.0:
        return _wait(hypothesis, ctx, spec, "Price or ATR unavailable",
                     missing=("round-number levels", "ATR"))
    step = float(spec.param("step", 0.5))
    nearest = round(price / step) * step
    tolerance = float(spec.param("tolerance_atr", 0.15)) * ctx.atr
    if abs(price - nearest) > tolerance:
        return _wait(hypothesis, ctx, spec,
                     f"Price {price:.5f} is not near a {step:.2f} level")
    rejection = _rejection(ctx.bars[-1])
    if not rejection:
        return _wait(hypothesis, ctx, spec, "No M5 rejection at the round-number level")
    return _result(hypothesis, ctx, spec, SIGNAL_BUY if rejection > 0 else SIGNAL_SELL,
                   f"M5 rejection at the {nearest:.2f} round-number level")


def _opening_range_momentum(ctx, hypothesis, spec) -> HypothesisSignal:
    minutes = int(spec.param("opening_minutes", 15))
    start = 13 * 60 + 30
    opening = _bars_on_day(ctx, ctx.utc_now.date(), start, start + minutes)
    levels = _range(opening)
    if levels is None:
        return _wait(hypothesis, ctx, spec, "Post-data opening range unavailable",
                     missing=("first 15-30m range",))
    low, high = levels
    price = _last_price(ctx)
    if price is None:
        return _wait(hypothesis, ctx, spec, "No usable last price")
    if price > high:
        return _result(hypothesis, ctx, spec, SIGNAL_BUY,
                       f"NY opening range {low:.5f}-{high:.5f} broken higher")
    if price < low:
        return _result(hypothesis, ctx, spec, SIGNAL_SELL,
                       f"NY opening range {low:.5f}-{high:.5f} broken lower")
    return _wait(hypothesis, ctx, spec, "Price still inside the post-data opening range")


def _post_news_retest(ctx, hypothesis, spec) -> HypothesisSignal:
    now_epoch = int(ctx.utc_now.timestamp())
    lower = int(spec.param("retest_min_minutes", 5)) * 60
    upper = int(spec.param("retest_max_minutes", 15)) * 60
    candidates = [
        event for event in ctx.events
        if lower <= now_epoch - int(event.timestamp) <= upper
    ]
    if not candidates:
        return _wait(hypothesis, ctx, spec, "No high-impact event in the 5-15m retest window",
                     missing=("event timestamp",))
    if len(ctx.bars) < 6:
        return _wait(hypothesis, ctx, spec, "Insufficient spike bars for a retest",
                     missing=("tick data",))
    spike = list(ctx.bars)[-6:]
    levels = _range(spike)
    if levels is None:
        return _wait(hypothesis, ctx, spec, "Spike range unavailable",
                     missing=("tick data",))
    low, high = levels
    price = _last_price(ctx)
    rejection = _rejection(ctx.bars[-1])
    if rejection > 0 and price is not None and price >= low:
        return _result(hypothesis, ctx, spec, SIGNAL_BUY,
                       "Post-news low retest held after the initial spike")
    if rejection < 0 and price is not None and price <= high:
        return _result(hypothesis, ctx, spec, SIGNAL_SELL,
                       "Post-news high retest held after the initial spike")
    return _wait(hypothesis, ctx, spec, "Retest not yet confirmed")


def _intervention_risk(ctx, hypothesis, spec) -> HypothesisSignal:
    """A RISK FILTER, never an entry signal: only adjusts the size multiplier."""
    price = _last_price(ctx)
    high = ctx.multi_year_high
    if ctx.headline_risk:
        return _result(hypothesis, ctx, spec, SIGNAL_WAIT,
                       "Intervention headline risk: stand aside (size multiplier 0.0)",
                       risk_multiplier=0.0)
    if price is None or high is None or ctx.atr is None or ctx.atr <= 0.0:
        return _wait(hypothesis, ctx, spec,
                     "Multi-year-high proximity unknown; research sizing stays unchanged",
                     missing=("multi-year high proximity", "position size"))
    distance = high - price
    if distance <= 0.0:
        return _result(hypothesis, ctx, spec, SIGNAL_WAIT,
                       "At/above multi-year high: stand aside (size multiplier 0.0)",
                       risk_multiplier=0.0)
    if distance <= float(spec.param("proximity_atr", 3.0)) * ctx.atr:
        return _result(hypothesis, ctx, spec, SIGNAL_WAIT,
                       "Near multi-year high: reduce size (size multiplier 0.5)",
                       risk_multiplier=0.5)
    return _result(hypothesis, ctx, spec, SIGNAL_WAIT,
                   "No intervention-risk proximity; research sizing unchanged")


_HANDLERS: dict[str, DetectorHandler] = {
    "asian_sweep_mss": _asian_sweep_mss,
    "orb_breakout": _orb_breakout,
    "session_continuation": _session_continuation,
    "mean_reversion": _mean_reversion,
    "prior_day_sweep": _prior_day_sweep,
    "ema_pullback": _ema_pullback,
    "judas_swing": _judas_swing,
    "late_session_fade": _late_session_fade,
    "gotobi_bias": _gotobi_bias,
    "yield_alignment": _yield_alignment,
    "round_number": _round_number,
    "opening_range_momentum": _opening_range_momentum,
    "post_news_retest": _post_news_retest,
    "intervention_risk": _intervention_risk,
}


# --- Registry: one executable detector per catalog hypothesis -------------

def _build_detectors() -> dict[str, DetectorSpec]:
    specs: list[DetectorSpec] = [
        # EURUSD
        DetectorSpec("eur_asian_sweep_mss_london", "asian_sweep_mss",
                     {"sweep_lookback": 8, "swing_lookback": 10},
                     note="Asian sweep + MSS into London open."),
        DetectorSpec("eur_london_ny_overlap_breakout", "session_continuation",
                     {"trend_start_minute": 420, "trend_end_minute": 720,
                      "swing_lookback": 8},
                     note="Morning-trend continuation in the 12:00-16:00 overlap."),
        DetectorSpec("eur_asian_range_fade", "mean_reversion",
                     {"period": 20, "multiplier": 2.0, "rsi_period": 14,
                      "rsi_oversold": 30.0, "rsi_overbought": 70.0},
                     note="Bollinger/RSI fade in quiet Asia."),
        DetectorSpec("eur_prior_day_sweep_reversal", "prior_day_sweep",
                     {"sweep_lookback": 10},
                     note="Prior-day high/low sweep reversal, London or NY."),
        DetectorSpec("eur_h4_ema50_pullback", "ema_pullback",
                     {"trend_period": 200, "fast_period": 20, "slow_period": 50,
                      "pullback_atr": 0.35},
                     max_timeframe_minutes=240,
                     note="H4 EMA50 pullback with a higher-timeframe filter."),
        # GBPUSD
        DetectorSpec("gbp_london_orb_wide_atr", "orb_breakout",
                     {"min_range_atr": 0.25, "max_range_atr": 8.0},
                     range_window_index=0,
                     note="07:00-08:00 ORB; wider ATR stop tolerance for Cable."),
        DetectorSpec("gbp_judas_swing", "judas_swing", {"lookback": 12},
                     note="Fade the first fake London move, then trade the reversal."),
        DetectorSpec("gbp_asian_sweep_mss_tight_spread", "asian_sweep_mss",
                     {"sweep_lookback": 6, "swing_lookback": 8,
                      "max_spread_atr": 0.10},
                     note="Asian sweep + MSS with a tighter spread ceiling."),
        DetectorSpec("gbp_ny_overlap_momentum", "session_continuation",
                     {"trend_start_minute": 420, "trend_end_minute": 720,
                      "swing_lookback": 8},
                     note="NY overlap momentum in the London trend direction."),
        DetectorSpec("gbp_late_london_fade", "late_session_fade", {},
                     note="15:00-16:00 exhaustion around fix flows."),
        # USDJPY
        DetectorSpec("usdjpy_gotobi_fix_bias", "gotobi_bias", {"fix_minute": 55},
                     requires_tick=True, max_timeframe_minutes=1,
                     note="Gotobi-day long drift into the ~00:55 Tokyo fix."),
        DetectorSpec("usdjpy_tokyo_range_london_breakout", "orb_breakout",
                     {"min_range_atr": 0.25, "max_range_atr": 6.0},
                     range_window_index=0,
                     note="Tokyo range built 00:00-06:00, broken at London open."),
        DetectorSpec("usdjpy_us10y_alignment", "yield_alignment", {"lookback": 10},
                     required_feeds=("US10Y",),
                     note="NY-session alignment with an external US10Y trend feed."),
        DetectorSpec("usdjpy_h1_h4_ema_pullback", "ema_pullback",
                     {"trend_period": 200, "fast_period": 20, "slow_period": 50,
                      "pullback_atr": 0.35},
                     max_timeframe_minutes=240,
                     note="H1/H4 EMA pullback for a cleanly trending pair."),
        DetectorSpec("usdjpy_round_number_reaction", "round_number",
                     {"step": 0.5, "tolerance_atr": 0.15},
                     note="M5 rejection at xx.00 / xx.50."),
        DetectorSpec("usdjpy_intervention_risk_filter", "intervention_risk",
                     {"proximity_atr": 3.0},
                     note="RISK FILTER only: reduce size / stand aside near multi-year highs."),
        # XAUUSD
        DetectorSpec("xau_asian_range_sweep_mss", "asian_sweep_mss",
                     {"sweep_lookback": 8, "swing_lookback": 10},
                     max_timeframe_minutes=5,
                     note="M1/M5 path sweep of the Asian range with MSS at London open."),
        DetectorSpec("xau_london_orb", "orb_breakout",
                     {"min_range_atr": 0.25, "max_range_atr": 6.0},
                     range_window_index=0,
                     note="06:00-07:00 ORB; ATR-filtered, stop at opposite side."),
        DetectorSpec("xau_ny_open_momentum", "opening_range_momentum",
                     {"opening_minutes": 15},
                     requires_tick=True, max_timeframe_minutes=1,
                     note="Break of the first 15-30m NY range after US data."),
        DetectorSpec("xau_h1_ema200_pullback", "ema_pullback",
                     {"trend_period": 200, "fast_period": 20, "slow_period": 50,
                      "pullback_atr": 0.35},
                     max_timeframe_minutes=60,
                     note="H1 above/below EMA200, 20/50 EMA pullback, ATR stop."),
        DetectorSpec("xau_prior_day_sweep_reversal", "prior_day_sweep",
                     {"sweep_lookback": 10},
                     note="Prior-day high/low sweep reversal in London or NY."),
        DetectorSpec("xau_post_news_retest", "post_news_retest",
                     {"retest_min_minutes": 5, "retest_max_minutes": 15},
                     requires_tick=True, max_timeframe_minutes=1,
                     note="Skip CPI/NFP/FOMC spike, trade the 5-15m retest."),
    ]
    return {spec.hypothesis_id: spec for spec in specs}


DETECTORS: dict[str, DetectorSpec] = _build_detectors()

HYPOTHESIS_BY_ID: dict[str, StrategyHypothesis] = {
    item.hypothesis_id: item
    for playbook in all_playbooks().values()
    for item in playbook.hypotheses
}


def registry_completeness() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (catalog items without a detector, detectors without a catalog item)."""
    catalog_ids = set(HYPOTHESIS_BY_ID)
    detector_ids = set(DETECTORS)
    missing = tuple(sorted(catalog_ids - detector_ids))
    orphan = tuple(sorted(detector_ids - catalog_ids))
    return missing, orphan


def detector_for(hypothesis_id: str) -> DetectorSpec:
    if hypothesis_id not in DETECTORS:
        raise KeyError(f"No executable detector for hypothesis {hypothesis_id!r}.")
    return DETECTORS[hypothesis_id]


def evaluate_hypothesis(
    ctx: HypothesisContext, hypothesis_id: str
) -> HypothesisSignal:
    """Evaluate one playbook hypothesis. Pure, fail-closed and advisory-only."""
    spec = detector_for(hypothesis_id)
    hypothesis = HYPOTHESIS_BY_ID.get(hypothesis_id)
    if hypothesis is None:
        raise KeyError(f"Detector {hypothesis_id!r} has no catalog entry.")
    handler = _HANDLERS.get(spec.kind)
    if handler is None:
        raise ValueError(f"Unknown detector kind {spec.kind!r}.")

    # 1. External feeds first: without them a signal would be fabricated.
    missing = tuple(
        feed for feed in spec.required_feeds
        if not ctx.external_feeds.get(feed)
    )
    if missing:
        return _wait(hypothesis, ctx, spec,
                     "Required external feed unavailable", missing=missing)

    # 2. Timeframe fidelity (tick/M1 hypotheses cannot run on H1 bars).
    if ctx.timeframe_minutes > spec.max_timeframe_minutes or (
        spec.requires_tick and ctx.timeframe_minutes > 1
    ):
        return _wait(hypothesis, ctx, spec,
                     f"Bars are too coarse ({ctx.timeframe_minutes}m); "
                     f"need <= {min(spec.max_timeframe_minutes, 1 if spec.requires_tick else 60)}m",
                     missing=("tick data",))

    # 3. Calendar-day restrictions (e.g. Gotobi dates).
    if hypothesis.calendar_days and ctx.utc_now.day not in hypothesis.calendar_days:
        return _wait(hypothesis, ctx, spec,
                     "Outside the hypothesis calendar days")

    # 4. UTC session windows. The opening-range window is an INPUT, not an
    #    allowed entry time, so it is excluded from the entry check.
    entry_windows = tuple(
        window for index, window in enumerate(hypothesis.windows)
        if index != spec.range_window_index
    )
    if entry_windows and not any(window.contains(ctx.utc_now) for window in entry_windows):
        return _wait(hypothesis, ctx, spec, "Outside the UTC session window")

    # 5. Enough finite history.
    if len(ctx.bars) < spec.min_bars:
        return _wait(hypothesis, ctx, spec, "Insufficient bar history",
                     missing=("OHLC bars",))

    # 6. Shared spread/ATR floor for entry strategies. The risk filter is a
    #    sizing control and must still run when quotes are incomplete.
    if hypothesis.kind != KIND_RISK_FILTER:
        if ctx.spread is None or ctx.atr is None:
            return _wait(hypothesis, ctx, spec, "Spread or ATR unavailable",
                         missing=("spread", "ATR"))
        if not _finite(ctx.spread) or not _finite(ctx.atr) or ctx.atr <= 0.0:
            return _wait(hypothesis, ctx, spec, "Non-finite spread/ATR",
                         missing=("spread", "ATR"))
        ceiling = float(spec.param("max_spread_atr", EXTREME_SPREAD_ATR_FRACTION))
        if ctx.spread > ceiling * ctx.atr:
            return _wait(hypothesis, ctx, spec,
                         "Extreme spread regime; research signal withheld")

    try:
        result = handler(ctx, hypothesis, spec)
    except (ArithmeticError, AttributeError, TypeError, ValueError) as error:
        # A 24/7 research evaluator must fail closed, never crash a caller.
        return _wait(hypothesis, ctx, spec,
                     f"Detector evaluation failed ({type(error).__name__}); failing closed",
                     missing=("valid OHLC bars",))

    # 7. A risk filter can NEVER emit an entry direction.
    if hypothesis.kind == KIND_RISK_FILTER and result.signal != SIGNAL_WAIT:
        result = replace(result, signal=SIGNAL_WAIT)
    return result


def evaluate_symbol(ctx: HypothesisContext) -> tuple[HypothesisSignal, ...]:
    """Evaluate every hypothesis that belongs to ``ctx.symbol``."""
    symbol = str(ctx.symbol or "").strip().upper()
    playbook_ids = tuple(
        item.hypothesis_id for item in HYPOTHESIS_BY_ID.values()
        if item.symbol == symbol
    )
    return tuple(evaluate_hypothesis(ctx, item_id) for item_id in playbook_ids)


def detector_to_dict(spec: DetectorSpec) -> dict[str, Any]:
    return {
        "hypothesis_id": spec.hypothesis_id,
        "kind": spec.kind,
        "params": dict(spec.params),
        "required_feeds": list(spec.required_feeds),
        "range_window_index": spec.range_window_index,
        "requires_tick": spec.requires_tick,
        "max_timeframe_minutes": spec.max_timeframe_minutes,
        "min_bars": spec.min_bars,
        "note": spec.note,
    }


def format_detector_registry() -> str:
    missing, orphan = registry_completeness()
    lines = [
        "EXECUTABLE RESEARCH DETECTORS — ADVISORY ONLY, NOT LIVE-READY",
        f"Catalog hypotheses: {len(HYPOTHESIS_BY_ID)}; detectors: {len(DETECTORS)}",
        f"Missing detectors: {len(missing)}; orphan detectors: {len(orphan)}",
        "No detector is registered in STRATEGY_CANDIDATES and none can reach _place_order().",
        "",
    ]
    for hypothesis_id, spec in DETECTORS.items():
        item = HYPOTHESIS_BY_ID.get(hypothesis_id)
        extra = []
        if spec.required_feeds:
            extra.append("feeds=" + ",".join(spec.required_feeds))
        if spec.requires_tick:
            extra.append("requires tick/M1")
        if spec.range_window_index is not None:
            extra.append(f"range window #{spec.range_window_index}")
        if item is not None and item.kind == KIND_RISK_FILTER:
            extra.append("RISK FILTER (never an entry signal)")
        lines.append(f"  {hypothesis_id:42} [{spec.kind}] {'; '.join(extra)}")
        if spec.note:
            lines.append(f"      {spec.note}")
    return "\n".join(lines)
