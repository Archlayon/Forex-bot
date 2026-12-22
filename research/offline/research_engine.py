"""Deterministic, offline FX research backtester. No order/broker integration."""

from __future__ import annotations

import csv
import math
import warnings
from dataclasses import dataclass
from datetime import datetime
from numbers import Real
from pathlib import Path
from typing import Iterable, Optional, Sequence


class DataValidationError(ValueError):
    """Raised when OHLC input is malformed or unsafe to simulate."""


@dataclass(frozen=True)
class Bar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    spread: Optional[float] = (
        None  # absolute price units, full bid/ask width; None means unspecified
    )


@dataclass(frozen=True)
class StrategyConfig:
    fast_period: int = 5
    slow_period: int = 20
    allow_short: bool = False

    def __post_init__(self):
        if (
            isinstance(self.fast_period, bool)
            or isinstance(self.slow_period, bool)
            or not isinstance(self.fast_period, int)
            or not isinstance(self.slow_period, int)
        ):
            raise ValueError("SMA periods must be integers")
        if (
            self.fast_period < 1
            or self.slow_period < 2
            or self.fast_period >= self.slow_period
        ):
            raise ValueError("Require 1 <= fast_period < slow_period")
        if not isinstance(self.allow_short, bool):
            raise ValueError("allow_short must be boolean")


@dataclass(frozen=True)
class BacktestConfig:
    initial_equity: float = 10_000.0
    quantity: float = 1.0  # fixed units per position; no leverage/margin model
    fixed_spread: Optional[float] = None  # required if bars do not carry spread
    slippage: float = 0.0  # adverse price movement per fill, in price units
    commission_per_unit: float = 0.0  # charged per unit, per side
    stop_loss: Optional[float] = None  # price distance from entry fill
    take_profit: Optional[float] = None  # price distance from entry fill

    def __post_init__(self):
        for name in ("initial_equity", "quantity"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, Real)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be finite and positive")
        for name in ("slippage", "commission_per_unit"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, Real)
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{name} must be finite and non-negative")
        for name in ("fixed_spread", "stop_loss", "take_profit"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, Real)
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{name} must be finite and non-negative")
        if self.stop_loss == 0 or self.take_profit == 0:
            raise ValueError(
                "stop_loss and take_profit must be positive when specified"
            )


@dataclass(frozen=True)
class Trade:
    side: str
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    quantity: float
    gross_pnl: float
    entry_commission: float
    exit_commission: float
    net_pnl: float
    exit_reason: str


@dataclass(frozen=True)
class EquityPoint:
    timestamp: datetime
    equity: float


@dataclass(frozen=True)
class BacktestResult:
    trades: tuple[Trade, ...]
    equity_curve: tuple[EquityPoint, ...]
    final_equity: float
    max_drawdown: float  # absolute currency amount
    max_drawdown_fraction: float
    bars_tested: int


@dataclass
class _Position:
    side: int
    entry_time: datetime
    entry_price: float
    entry_commission: float
    stop: Optional[float]
    target: Optional[float]


def validate_bars(bars: Iterable[Bar]) -> tuple[Bar, ...]:
    """Validate OHLC geometry, aware timestamps, strict chronology and prices."""
    result = tuple(bars)
    if not result:
        raise DataValidationError("At least one OHLC bar is required")
    previous = None
    for i, bar in enumerate(result):
        if not isinstance(bar, Bar):
            raise DataValidationError(f"bar {i}: expected Bar")
        if (
            not isinstance(bar.timestamp, datetime)
            or bar.timestamp.tzinfo is None
            or bar.timestamp.utcoffset() is None
        ):
            raise DataValidationError(f"bar {i}: timestamp must be timezone-aware")
        if previous is not None and bar.timestamp <= previous:
            raise DataValidationError(
                f"bar {i}: timestamps must be strictly increasing with no duplicates"
            )
        previous = bar.timestamp
        values = (bar.open, bar.high, bar.low, bar.close)
        if not all(
            isinstance(x, Real) and not isinstance(x, bool) and math.isfinite(x)
            for x in values
        ):
            raise DataValidationError(
                f"bar {i}: all OHLC values must be finite numbers"
            )
        if bar.spread is not None and (
            not isinstance(bar.spread, Real)
            or isinstance(bar.spread, bool)
            or not math.isfinite(bar.spread)
        ):
            raise DataValidationError(f"bar {i}: spread must be finite")
        if min(bar.open, bar.high, bar.low, bar.close) <= 0:
            raise DataValidationError(f"bar {i}: prices must be positive")
        if bar.spread is not None:
            if bar.spread < 0:
                raise DataValidationError(f"bar {i}: spread must be non-negative")
            if bar.spread / 2 >= bar.low:
                raise DataValidationError(f"bar {i}: spread implies a non-positive bid")
        if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(
            bar.open, bar.close, bar.high
        ):
            raise DataValidationError(f"bar {i}: inconsistent OHLC high/low")
    return result


def load_csv(
    path: str | Path, *, fixed_spread: Optional[float] = None
) -> tuple[Bar, ...]:
    """Read strict CSV columns timestamp,open,high,low,close[,spread].

    OHLC prices are assumed to be midpoint prices; timestamp labels are assumed
    to identify each bar's open. Spread, when supplied, is the full bid/ask
    width in absolute price units, but its within-bar timing is unknown. If the
    column is absent, callers must explicitly pass fixed_spread (same units).
    Timezone-naive timestamps, inferred units, missing values, and extra
    columns are rejected.
    """
    if fixed_spread is not None and (
        isinstance(fixed_spread, bool)
        or not isinstance(fixed_spread, Real)
        or not math.isfinite(fixed_spread)
        or fixed_spread < 0
    ):
        raise DataValidationError("fixed_spread must be a finite non-negative number")
    rows: list[Bar] = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        names = reader.fieldnames
        required = ["timestamp", "open", "high", "low", "close"]
        if (
            names is None
            or names[:5] != required
            or len(names) not in (5, 6)
            or (len(names) == 6 and names[5] != "spread")
        ):
            raise DataValidationError(
                "CSV header must be timestamp,open,high,low,close[,spread]"
            )
        has_spread = len(names) == 6
        if not has_spread and fixed_spread is None:
            raise DataValidationError(
                "CSV has no spread column; pass an explicit fixed_spread assumption"
            )
        for line_no, row in enumerate(reader, start=2):
            try:
                if None in row or any(
                    row[k] is None or row[k].strip() == "" for k in names
                ):
                    raise ValueError("missing or extra fields")
                timestamp = datetime.fromisoformat(
                    row["timestamp"].strip().replace("Z", "+00:00")
                )
                spread = float(row["spread"]) if has_spread else float(fixed_spread)
                rows.append(
                    Bar(
                        timestamp,
                        float(row["open"]),
                        float(row["high"]),
                        float(row["low"]),
                        float(row["close"]),
                        spread,
                    )
                )
            except (ValueError, TypeError) as exc:
                raise DataValidationError(
                    f"CSV line {line_no}: invalid value ({exc})"
                ) from exc
    return validate_bars(rows)


def _signals(bars: Sequence[Bar], strategy: StrategyConfig) -> list[int]:
    """Close-time SMA signal: +1 long, -1 short, 0 neutral/warmup."""
    closes = [b.close for b in bars]
    out = [0] * len(bars)
    fast_sum = slow_sum = 0.0
    for i, close in enumerate(closes):
        fast_sum += close
        slow_sum += close
        if i >= strategy.fast_period:
            fast_sum -= closes[i - strategy.fast_period]
        if i >= strategy.slow_period:
            slow_sum -= closes[i - strategy.slow_period]
        if i + 1 < strategy.slow_period:
            continue
        fast = fast_sum / strategy.fast_period
        slow = slow_sum / strategy.slow_period
        if fast > slow:
            out[i] = 1
        elif fast < slow and strategy.allow_short:
            out[i] = -1
    return out


def _fill_price(
    mid: float, spread: float, side: int, *, is_entry: bool, slippage: float
) -> float:
    # side is position direction; buys pay ask and sells receive bid.
    buy = (side == 1 and is_entry) or (side == -1 and not is_entry)
    price = mid + spread / 2 + slippage if buy else mid - spread / 2 - slippage
    if not math.isfinite(price) or price <= 0:
        raise DataValidationError(
            "execution assumptions produce a non-positive or non-finite fill"
        )
    return price


def run_backtest(
    bars: Sequence[Bar],
    strategy: StrategyConfig = StrategyConfig(),
    config: BacktestConfig = BacktestConfig(),
    *,
    prior_bars: Sequence[Bar] = (),
) -> BacktestResult:
    """Run a deterministic close-signal/next-open-fill simulation.

    ``prior_bars`` is optional, strictly earlier indicator-only history. It is
    validated and used to warm the strategy indicators, but is never simulated:
    the scored segment starts flat, and only ``bars`` can produce trades or
    equity points. The last prior-bar signal may act at the first scored bar's
    open. Prior and scored timestamps must be strictly separated. This protocol
    assumes no carried open position; callers must not treat indicator warmup
    as account-state continuity.

    Bars are midpoint OHLC with a full spread. The bar's spread is applied
    uniformly to its open/high/low/close; actual spread timing is unknown, so
    this is an explicit approximation, not tick-accurate execution. Signals use
    completed closes only and become actionable at the following open. Bar
    timestamps are assumed to label bar opens; the input frequency itself is
    not inferred or checked. Long liquidations trigger on bid, short
    liquidations on ask. Stops gap-fill at
    the opening executable quote if already crossed, otherwise at the stop
    level, with adverse slippage. Targets fill at their executable limit price
    (or better on an opening gap), with no slippage; a touch is assumed filled,
    which is not guaranteed by OHLC/liquidity. If both barriers touch, the stop
    wins because intrabar order is unknowable, except a barrier crossed at the
    open exits immediately before any later prices in that bar. Commissions are
    charged per side. The equity curve remains close-sampled (and final
    positions are liquidated at the final close), but max drawdown additionally
    samples executable intrabar liquidation marks. For this risk statistic,
    unknown intrabar ordering is resolved conservatively: the favorable extreme
    may set a peak before the adverse extreme; an intrabar stop's modeled fill
    caps the loss (with gap-at-open execution), while an intrabar target can
    only set a favorable mark at its fill and the adverse extreme is assumed
    to precede it. Open-gap exits are not exposed to subsequent OHLC extremes.
    Marks include entry/exit spread, configured slippage, and both commissions.
    Open positions are marked to market and liquidated at the final close. This
    offline model has no network, broker, leverage, live execution, or guarantee
    of profitability.
    """
    data = validate_bars(bars)
    raw_prior = tuple(prior_bars)
    warmup = validate_bars(raw_prior) if raw_prior else ()
    if warmup and warmup[-1].timestamp >= data[0].timestamp:
        raise DataValidationError(
            "prior_bars must end before the scored segment begins"
        )
    combined = warmup + data
    if any(b.spread is None for b in combined):
        if config.fixed_spread is None:
            raise DataValidationError(
                "spread is unspecified; provide per-bar spread or config.fixed_spread"
            )
        combined = validate_bars(
            tuple(
                Bar(
                    b.timestamp,
                    b.open,
                    b.high,
                    b.low,
                    b.close,
                    config.fixed_spread if b.spread is None else b.spread,
                )
                for b in combined
            )
        )
    warmup_count = len(warmup)
    data = combined[warmup_count:]
    all_signals = _signals(combined, strategy)
    initial_signal = all_signals[warmup_count - 1] if warmup_count else 0
    signals = all_signals[warmup_count:]
    cash = config.initial_equity
    position: Optional[_Position] = None
    trades: list[Trade] = []
    curve: list[EquityPoint] = []
    last_signal = 0
    peak = config.initial_equity
    max_dd = 0.0
    max_dd_fraction = 0.0

    def observe_equity(equity: float) -> None:
        """Accumulate drawdown from close and conservative executable marks."""
        nonlocal peak, max_dd, max_dd_fraction
        if not math.isfinite(equity):
            raise DataValidationError(
                "execution assumptions produce non-finite marked equity"
            )
        peak = max(peak, equity)
        drawdown = peak - equity
        max_dd = max(max_dd, drawdown)
        if peak > 0:
            max_dd_fraction = max(max_dd_fraction, drawdown / peak)

    def liquidation_from_quote(quote: float, side: int) -> float:
        """Apply adverse slippage to an already executable bid/ask quote."""
        price = quote - side * config.slippage
        if not math.isfinite(price) or price <= 0:
            raise DataValidationError(
                "execution assumptions produce a non-positive or non-finite fill"
            )
        return price

    def marked_equity(pos: _Position, liquidation_price: float) -> float:
        """Liquidation equity, reserving exit fee and including entry fee."""
        if not math.isfinite(liquidation_price) or liquidation_price <= 0:
            raise DataValidationError(
                "execution assumptions produce a non-positive or non-finite fill"
            )
        unrealized = (liquidation_price - pos.entry_price) * pos.side * config.quantity
        equity = (
            cash
            + unrealized
            - pos.entry_commission
            - config.commission_per_unit * config.quantity
        )
        if not math.isfinite(unrealized) or not math.isfinite(equity):
            raise DataValidationError(
                "execution assumptions produce non-finite marked equity"
            )
        return equity

    def close_position(
        pos: _Position,
        price: float,
        bar: Bar,
        reason: str,
        *,
        executable_quote: bool = False,
    ) -> None:
        nonlocal cash
        if executable_quote:
            # A target is a limit fill and cannot execute worse than its limit;
            # stop exits are market-like and incur adverse slippage.
            exit_price = (
                price if reason == "take_profit" else price - pos.side * config.slippage
            )
        else:
            exit_price = _fill_price(
                price, bar.spread, pos.side, is_entry=False, slippage=config.slippage
            )
        if not math.isfinite(exit_price) or exit_price <= 0:
            raise DataValidationError(
                "execution assumptions produce a non-positive or non-finite fill"
            )
        gross = (exit_price - pos.entry_price) * pos.side * config.quantity
        exit_fee = config.commission_per_unit * config.quantity
        net = gross - pos.entry_commission - exit_fee
        next_cash = cash + net
        if not all(math.isfinite(value) for value in (gross, exit_fee, net, next_cash)):
            raise DataValidationError(
                "execution assumptions produce non-finite accounting values"
            )
        cash = next_cash
        trades.append(
            Trade(
                "long" if pos.side == 1 else "short",
                pos.entry_time,
                bar.timestamp,
                pos.entry_price,
                exit_price,
                config.quantity,
                gross,
                pos.entry_commission,
                exit_fee,
                net,
                reason,
            )
        )

    for i, bar in enumerate(data):
        desired = signals[i - 1] if i > 0 else initial_signal
        # Signals persist as position intent; a stopped-out position is not
        # re-entered until the signal changes away and later returns.
        if desired != last_signal:
            if position is not None and desired != position.side:
                close_position(position, bar.open, bar, "signal")
                position = None
            if position is None and desired != 0:
                entry = _fill_price(
                    bar.open,
                    bar.spread,
                    desired,
                    is_entry=True,
                    slippage=config.slippage,
                )
                distance = config.stop_loss
                target = config.take_profit
                stop_price = (
                    (entry - desired * distance) if distance is not None else None
                )
                target_price = (
                    (entry + desired * target) if target is not None else None
                )
                if any(
                    level is not None and (not math.isfinite(level) or level <= 0)
                    for level in (stop_price, target_price)
                ):
                    raise DataValidationError(
                        "stop/target assumptions produce an invalid price level"
                    )
                position = _Position(
                    desired,
                    bar.timestamp,
                    entry,
                    config.commission_per_unit * config.quantity,
                    stop_price,
                    target_price,
                )
        last_signal = desired

        if position is not None:
            p = position
            stop_hit = target_hit = False
            stop_at_open = target_at_open = False
            stop_fill = target_fill = None
            half_spread = bar.spread / 2
            # The same full-bar spread is assumed at each OHLC point.
            if p.side == 1:
                open_quote, high_quote, low_quote = (
                    bar.open - half_spread,
                    bar.high - half_spread,
                    bar.low - half_spread,
                )
                stop_at_open = p.stop is not None and open_quote <= p.stop
                target_at_open = p.target is not None and open_quote >= p.target
                if p.stop is not None and low_quote <= p.stop:
                    stop_hit = True
                    stop_fill = open_quote if open_quote <= p.stop else p.stop
                if p.target is not None and high_quote >= p.target:
                    target_hit = True
                    target_fill = open_quote if open_quote >= p.target else p.target
            else:
                open_quote, high_quote, low_quote = (
                    bar.open + half_spread,
                    bar.high + half_spread,
                    bar.low + half_spread,
                )
                stop_at_open = p.stop is not None and open_quote >= p.stop
                target_at_open = p.target is not None and open_quote <= p.target
                if p.stop is not None and high_quote >= p.stop:
                    stop_hit = True
                    stop_fill = open_quote if open_quote >= p.stop else p.stop
                if p.target is not None and low_quote <= p.target:
                    target_hit = True
                    target_fill = open_quote if open_quote <= p.target else p.target
            if stop_hit or target_hit:
                # An opening-gap fill precedes the rest of that bar. Otherwise
                # both touched barriers resolve to the stop (conservative OHLC
                # ordering, already used by this simulator).
                if stop_at_open:
                    exit_reason, exit_fill = "stop", stop_fill
                elif target_at_open:
                    exit_reason, exit_fill = "take_profit", target_fill
                elif stop_hit:
                    exit_reason, exit_fill = "stop", stop_fill
                else:
                    exit_reason, exit_fill = "take_profit", target_fill

                if stop_at_open or target_at_open:
                    # Do not apply intrabar prices observed after an opening
                    # exit to a position that no longer exists.
                    exit_mark = (
                        exit_fill - p.side * config.slippage
                        if exit_reason == "stop"
                        else exit_fill
                    )
                    observe_equity(marked_equity(p, exit_mark))
                else:
                    favorable_quote = high_quote if p.side == 1 else low_quote
                    adverse_quote = low_quote if p.side == 1 else high_quote
                    # A target caps the realized favorable mark; stop exits use
                    # their actual executable fill rather than post-stop lows.
                    favorable_mark = (
                        exit_fill
                        if exit_reason == "take_profit"
                        else liquidation_from_quote(favorable_quote, p.side)
                    )
                    adverse_mark = (
                        exit_fill - p.side * config.slippage
                        if exit_reason == "stop"
                        else liquidation_from_quote(adverse_quote, p.side)
                    )
                    observe_equity(marked_equity(p, favorable_mark))
                    observe_equity(marked_equity(p, adverse_mark))
                close_position(p, exit_fill, bar, exit_reason, executable_quote=True)
                position = None
            else:
                # Position was open from the bar's open, including any entry
                # just made above. Assume favorable extreme precedes adverse.
                favorable_quote = high_quote if p.side == 1 else low_quote
                adverse_quote = low_quote if p.side == 1 else high_quote
                observe_equity(
                    marked_equity(p, liquidation_from_quote(favorable_quote, p.side))
                )
                observe_equity(
                    marked_equity(p, liquidation_from_quote(adverse_quote, p.side))
                )

        if position is None:
            equity = cash
        else:
            liquidation = _fill_price(
                bar.close,
                bar.spread,
                position.side,
                is_entry=False,
                slippage=config.slippage,
            )
            unrealized = (
                (liquidation - position.entry_price) * position.side * config.quantity
            )
            equity = (
                cash
                + unrealized
                - position.entry_commission
                - config.commission_per_unit * config.quantity
            )
            if not math.isfinite(unrealized) or not math.isfinite(equity):
                raise DataValidationError(
                    "execution assumptions produce non-finite marked equity"
                )
        curve.append(EquityPoint(bar.timestamp, equity))
        observe_equity(equity)

    if position is not None:
        final_bar = data[-1]
        close_position(position, final_bar.close, final_bar, "end_of_data")
        curve[-1] = EquityPoint(final_bar.timestamp, cash)

    return BacktestResult(
        tuple(trades), tuple(curve), cash, max_dd, max_dd_fraction, len(data)
    )


@dataclass(frozen=True)
class ChronologicalSplit:
    train: tuple[Bar, ...]
    validation: tuple[Bar, ...]
    holdout: tuple[Bar, ...]


def chronological_split(
    bars: Sequence[Bar],
    *,
    train_fraction: float = 0.6,
    validation_fraction: float = 0.2,
) -> ChronologicalSplit:
    """Partition ordered bars into non-overlapping train/validation/holdout."""
    data = validate_bars(bars)
    if not (
        0 < train_fraction < 1
        and 0 < validation_fraction < 1
        and train_fraction + validation_fraction < 1
    ):
        raise ValueError("fractions must be positive and train + validation < 1")
    n = len(data)
    a = int(n * train_fraction)
    b = int(n * (train_fraction + validation_fraction))
    if a < 1 or b <= a or b >= n:
        raise ValueError("dataset too small for non-empty chronological splits")
    return ChronologicalSplit(data[:a], data[a:b], data[b:])


class ResearchSession:
    """Compatibility wrapper for simple offline research runs.

    ``run_development`` is retained with its historical pooled behavior and is
    deprecated: train and validation are concatenated into one continuous
    backtest, so indicators start cold at the start of training and both the
    simulated account and any open position carry across the train/validation
    boundary. It does *not* independently score the two splits. Use
    ``run_development_segments`` for independently scored results, where
    validation indicators are warmed only by preceding training bars and the
    validation account starts flat.

    ``evaluate_holdout_once`` is also a compatibility cold-start run. Its
    in-memory guard applies only to this Python object: it is neither durable
    across process restarts nor shared with other ResearchSession instances.
    This class is not ResearchController and makes no global holdout-use claim.
    """

    def __init__(
        self,
        bars: Sequence[Bar],
        *,
        train_fraction: float = 0.6,
        validation_fraction: float = 0.2,
    ):
        self.splits = chronological_split(
            bars, train_fraction=train_fraction, validation_fraction=validation_fraction
        )
        self._holdout_used = False

    def run_development(
        self, strategy: StrategyConfig, config: BacktestConfig = BacktestConfig()
    ) -> BacktestResult:
        """Deprecated legacy API: pool train+validation into one backtest.

        Preserves the historical ``BacktestResult`` return contract. For
        separate train and validation scores, use ``run_development_segments``.
        """
        warnings.warn(
            "run_development pools train+validation; use run_development_segments "
            "for independently scored segments",
            DeprecationWarning,
            stacklevel=2,
        )
        return run_backtest(
            self.splits.train + self.splits.validation, strategy, config
        )

    def run_development_segments(
        self,
        strategy: StrategyConfig,
        config: BacktestConfig = BacktestConfig(),
    ) -> tuple[BacktestResult, BacktestResult]:
        """Return separate ``(training, validation)`` scores.

        Each score starts with a flat account and is scored only on its own
        segment. Validation indicator warmup uses the strictly earlier training
        bars (never validation/future bars); those warmup bars are not traded,
        scored, or carried as an open position. This intentionally differs from
        legacy ``run_development``'s continuous pooled account.
        """
        training = run_backtest(self.splits.train, strategy, config)
        validation = run_backtest(
            self.splits.validation, strategy, config, prior_bars=self.splits.train
        )
        return training, validation

    def evaluate_holdout_once(
        self, strategy: StrategyConfig, config: BacktestConfig = BacktestConfig()
    ) -> BacktestResult:
        """Deprecated compatibility API: score the holdout cold-start.

        The one-use flag is shared with ``evaluate_holdout_once_warmed`` and
        applies only to this object. Use the warmed method for causal indicators.
        """
        warnings.warn(
            "evaluate_holdout_once cold-starts indicators; use "
            "evaluate_holdout_once_warmed for causal prior-bar warmup",
            DeprecationWarning,
            stacklevel=2,
        )
        if self._holdout_used:
            raise RuntimeError(
                "holdout already evaluated; repeated holdout tuning is blocked"
            )
        self._holdout_used = True
        return run_backtest(self.splits.holdout, strategy, config)

    def evaluate_holdout_once_warmed(
        self,
        strategy: StrategyConfig,
        config: BacktestConfig = BacktestConfig(),
    ) -> BacktestResult:
        """Score only holdout, using strictly earlier development bars to warm indicators.

        The holdout account starts flat; training+validation bars are indicator
        history only. As with the compatibility method, the one-use guard is
        local to this instance, not durable or global.
        """
        if self._holdout_used:
            raise RuntimeError(
                "holdout already evaluated; repeated holdout tuning is blocked"
            )
        self._holdout_used = True
        return run_backtest(
            self.splits.holdout,
            strategy,
            config,
            prior_bars=self.splits.train + self.splits.validation,
        )
