from __future__ import annotations

import bisect
import math
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Sequence

from desk_agents import ATR_PERIOD, SLOW_PERIOD, STOP_ATR_MULTIPLIER, Candle
from desk_backtest_journal import BacktestSetup, format_setup_journal_report
from desk_strategy import (
    BASELINE_STRATEGY,
    STRATEGY_CANDIDATES,
    STRATEGY_LABELS,
    atr_at,
    strategy_signal,
    trend_direction,
)


@dataclass(frozen=True)
class BacktestCosts:
    commission_per_lot_round_turn: float = 0.0
    slippage_points_per_side: float = 1.0
    swap_long_per_lot_night: float = 0.0
    swap_short_per_lot_night: float = 0.0

    def validate(self) -> None:
        values = (
            self.commission_per_lot_round_turn,
            self.slippage_points_per_side,
            self.swap_long_per_lot_night,
            self.swap_short_per_lot_night,
        )
        if not all(math.isfinite(value) for value in values):
            raise ValueError("Backtest cost inputs must be finite numbers.")
        if self.commission_per_lot_round_turn < 0 or self.slippage_points_per_side < 0:
            raise ValueError("Commission and slippage assumptions cannot be negative.")


@dataclass(frozen=True)
class BacktestTrade:
    side: str
    entry_time: int
    exit_time: int
    net_r: float
    exit_reason: str
    entry_price: float | None = None
    exit_price: float | None = None
    stop_distance: float | None = None
    setup_id: str | None = None


@dataclass(frozen=True)
class BacktestMetrics:
    trades: int
    wins: int
    losses: int
    win_rate_percent: float
    net_r: float
    expectancy_r: float
    profit_factor: float
    max_drawdown_r: float
    unresolved_at_end: int
    start_time: int | None
    end_time: int | None
    ending_equity: float | None = None
    return_percent: float | None = None
    max_drawdown_percent: float | None = None
    skipped_entries: int = 0


@dataclass(frozen=True)
class BacktestDiagnostics:
    """Stage counters: evaluated bars partition into first-stage outcomes;
    usable signals partition into ATR, spread, or opened-position outcomes.
    """

    evaluated_bars: int = 0
    incomplete_timeframes: int = 0
    no_strategy_signal: int = 0
    open_position: int = 0
    position_exit: int = 0
    usable_signals: int = 0
    invalid_atr: int = 0
    rejected_spread: int = 0
    opened_positions: int = 0


@dataclass(frozen=True)
class BacktestReport:
    symbol: str
    bars: int
    train: BacktestMetrics
    holdout: BacktestMetrics
    walk_forward_folds: tuple[BacktestMetrics, ...]
    cost_summary: str
    warning: str
    holdout_trades: tuple[BacktestTrade, ...] = ()
    holdout_start_index: int = 0
    strategy_id: str = BASELINE_STRATEGY
    diagnostics: BacktestDiagnostics = BacktestDiagnostics()
    train_diagnostics: BacktestDiagnostics = BacktestDiagnostics()
    holdout_diagnostics: BacktestDiagnostics = BacktestDiagnostics()
    setup_journal: tuple[BacktestSetup, ...] = ()


@dataclass(frozen=True)
class PortfolioInstrument:
    symbol: str
    daily: Sequence[Candle]
    h4: Sequence[Candle]
    h1: Sequence[Candle]
    m30: Sequence[Candle]
    m15: Sequence[Candle]
    m5: Sequence[Candle]
    point: float
    tick_size: float
    tick_value: float


@dataclass(frozen=True)
class _PortfolioTrade:
    symbol: str
    trade: BacktestTrade


@dataclass(frozen=True)
class PortfolioBacktestReport:
    symbols: tuple[str, ...]
    bars_by_symbol: tuple[tuple[str, int], ...]
    train: BacktestMetrics
    holdout: BacktestMetrics
    walk_forward_folds: tuple[BacktestMetrics, ...]
    starting_equity: float
    risk_percent: float
    max_open_positions: int
    daily_loss_percent: float
    overall_loss_percent: float
    cost_summary: str
    warning: str


@dataclass(frozen=True)
class _OpenTrade:
    side: str
    entry: float
    stop: float
    target: float
    stop_distance: float
    entry_time: int
    setup_id: str | None = None


def _atr(candles: Sequence[Candle], end: int, period: int = ATR_PERIOD) -> float | None:
    return atr_at(candles, end, period)


def _metrics(trades: Sequence[BacktestTrade], unresolved: int) -> BacktestMetrics:
    results = [trade.net_r for trade in trades]
    wins = sum(value > 0 for value in results)
    losses = sum(value < 0 for value in results)
    positive = sum(value for value in results if value > 0)
    negative = -sum(value for value in results if value < 0)
    equity = peak = max_drawdown = 0.0
    for value in results:
        equity += value
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    count = len(results)
    return BacktestMetrics(
        trades=count,
        wins=wins,
        losses=losses,
        win_rate_percent=100 * wins / count if count else 0.0,
        net_r=sum(results),
        expectancy_r=sum(results) / count if count else 0.0,
        profit_factor=positive / negative if negative else (math.inf if positive else 0.0),
        max_drawdown_r=max_drawdown,
        unresolved_at_end=unresolved,
        start_time=trades[0].entry_time if trades else None,
        end_time=trades[-1].exit_time if trades else None,
    )


def _journal_market_type(
    biases: tuple[str | None, ...],
    side: str,
    h1: Sequence[Candle],
    h1_index: int,
    current_atr: float | None,
    m5: Sequence[Candle],
    m5_index: int,
    point: float,
) -> tuple[str, float | None, float | None]:
    prior_atrs = [
        value
        for index in range(max(0, h1_index - 20), h1_index)
        if (value := _atr(h1, index)) is not None and math.isfinite(value) and value > 0
    ]
    volatility_ratio = None
    if (
        current_atr is not None
        and math.isfinite(current_atr)
        and current_atr > 0
        and len(prior_atrs) >= 5
    ):
        baseline = median(prior_atrs)
        if baseline > 0:
            volatility_ratio = current_atr / baseline
    direction = "UP" if side == "BUY" else "DOWN"
    known_biases = sum(bias in {"UP", "DOWN"} for bias in biases)
    aligned_biases = sum(bias == direction for bias in biases)
    if volatility_ratio is not None and volatility_ratio >= 1.5:
        market_type = "volatile"
    elif known_biases < 3:
        market_type = "unknown"
    elif aligned_biases >= 3:
        market_type = "trend"
    else:
        market_type = "range"

    recent = m5[max(0, m5_index - 19) : m5_index + 1]
    range_size_points = None
    if recent and point > 0:
        range_size_points = (max(bar.high for bar in recent) - min(bar.low for bar in recent)) / point
    return market_type, volatility_ratio, range_size_points


def _net_r_after_costs(
    side: str,
    entry: float,
    exit_price: float,
    stop_distance: float,
    entry_time: int,
    exit_time: int,
    tick_size: float,
    tick_value: float,
    costs: BacktestCosts,
) -> float:
    price_r = (
        (exit_price - entry) / stop_distance
        if side == "BUY"
        else (entry - exit_price) / stop_distance
    )
    risk_per_lot = stop_distance / tick_size * tick_value
    commission_r = costs.commission_per_lot_round_turn / risk_per_lot
    held_nights = max(0, exit_time // 86400 - entry_time // 86400)
    swap_rate = costs.swap_long_per_lot_night if side == "BUY" else costs.swap_short_per_lot_night
    return price_r - commission_r + (swap_rate * held_nights) / risk_per_lot


def _counterfactual_exit(
    m5: Sequence[Candle],
    signals_by_index: dict[int, str | None],
    *,
    entry_index: int,
    last: int,
    side: str,
    entry: float,
    entry_time: int,
    stop_distance: float,
    reward_risk: float,
    point: float,
    tick_size: float,
    tick_value: float,
    costs: BacktestCosts,
) -> tuple[int | None, str | None, float | None]:
    slippage = costs.slippage_points_per_side * point
    stop = entry - stop_distance if side == "BUY" else entry + stop_distance
    target = entry + stop_distance * reward_risk if side == "BUY" else entry - stop_distance * reward_risk
    for index in range(entry_index, last):
        candle = m5[index]
        next_bar = m5[index + 1]
        next_spread = max(0.0, next_bar.spread_points) * point
        signal = signals_by_index.get(index)
        exit_price = None
        exit_reason = None
        if side == "BUY":
            if candle.low <= stop:
                exit_price = min(stop, candle.open) - slippage
                exit_reason = "stop (worst-case if both hit)"
            elif candle.high >= target:
                exit_price = target - slippage
                exit_reason = "target"
            elif signal == "SELL":
                exit_price = next_bar.open - slippage
                exit_reason = "opposite signal"
        else:
            spread = max(0.0, candle.spread_points) * point
            ask_high = candle.high + spread
            ask_low = candle.low + spread
            if ask_high >= stop:
                exit_price = max(stop, candle.open + spread) + slippage
                exit_reason = "stop (worst-case if both hit)"
            elif ask_low <= target:
                exit_price = target + slippage
                exit_reason = "target"
            elif signal == "BUY":
                exit_price = next_bar.open + next_spread + slippage
                exit_reason = "opposite signal"
        if exit_price is not None:
            net_r = _net_r_after_costs(
                side,
                entry,
                exit_price,
                stop_distance,
                entry_time,
                next_bar.timestamp,
                tick_size,
                tick_value,
                costs,
            )
            return next_bar.timestamp, exit_reason, net_r
    return None, None, None


def _journal_price_units(
    net_r: float,
    stop_distance: float,
    point: float,
    symbol: str,
) -> tuple[float | None, float | None]:
    net_price = net_r * stop_distance
    net_points = net_price / point if point > 0 else None
    upper_symbol = symbol.upper()
    if upper_symbol.startswith("USDJPY"):
        pip_size = 0.01
    elif upper_symbol.startswith(("EURUSD", "GBPUSD")):
        pip_size = 0.0001
    else:
        pip_size = None
    net_pips = net_price / pip_size if pip_size else None
    return net_points, net_pips


def _simulate_window_trades(
    daily: Sequence[Candle],
    h4: Sequence[Candle],
    h1: Sequence[Candle],
    m30: Sequence[Candle],
    m15: Sequence[Candle],
    m5: Sequence[Candle],
    *,
    start_index: int,
    end_index: int,
    point: float,
    tick_size: float,
    tick_value: float,
    reward_risk: float,
    costs: BacktestCosts,
    strategy_id: str = BASELINE_STRATEGY,
    diagnostics: Counter[str] | None = None,
    setup_journal: list[BacktestSetup] | None = None,
    symbol: str = "",
    split_name: str = "",
) -> tuple[tuple[BacktestTrade, ...], int]:
    daily_closes = [bar.close for bar in daily]
    h4_closes = [bar.close for bar in h4]
    h1_closes = [bar.close for bar in h1]
    m30_closes = [bar.close for bar in m30]
    m15_closes = [bar.close for bar in m15]
    m5_closes = [bar.close for bar in m5]
    daily_close_times = [bar.timestamp + 24 * 3600 for bar in daily]
    h4_close_times = [bar.timestamp + 4 * 3600 for bar in h4]
    h1_close_times = [bar.timestamp + 3600 for bar in h1]
    m30_close_times = [bar.timestamp + 1800 for bar in m30]
    m15_close_times = [bar.timestamp + 900 for bar in m15]
    m5_close_times = [bar.timestamp + 300 for bar in m5]
    first = max(start_index, SLOW_PERIOD, 1)
    last = min(end_index - 1, len(m5) - 1)
    position: _OpenTrade | None = None
    trades: list[BacktestTrade] = []
    unresolved = 0
    slippage = costs.slippage_points_per_side * point
    signals_by_index: dict[int, str | None] = {}
    journal_indices: dict[str, int] = {}
    counterfactuals: dict[str, tuple[int, str, float, float, int]] = {}

    def update_setup(setup_id: str | None, **changes: object) -> None:
        if setup_journal is None or setup_id is None or setup_id not in journal_indices:
            return
        row_index = journal_indices[setup_id]
        setup_journal[row_index] = replace(setup_journal[row_index], **changes)

    def record_setup(
        index: int,
        side: str,
        status: str,
        skip_reason: str | None,
        biases: tuple[str | None, ...],
        h1_index: int,
        completed_at: int,
        candle: Candle,
        next_bar: Candle,
        current_atr: float | None,
        entry: float,
        stop_distance: float | None,
    ) -> str | None:
        if setup_journal is None:
            return None
        market_type, volatility_ratio, range_size_points = _journal_market_type(
            biases, side, h1, h1_index, current_atr, m5, index, point
        )
        setup_id = f"{symbol}:{strategy_id}:{split_name}:{completed_at}:{index}:{side}"
        valid_atr = (
            current_atr
            if current_atr is not None and math.isfinite(current_atr) and current_atr > 0
            else None
        )
        outcome_kind = (
            "pending"
            if status == "taken"
            else "pending_hypothetical"
            if stop_distance is not None and entry > 0
            else "unavailable"
        )
        setup_journal.append(
            BacktestSetup(
                setup_id=setup_id,
                symbol=symbol,
                strategy_id=strategy_id,
                split=split_name,
                signal_time=completed_at,
                entry_time=next_bar.timestamp,
                side=side,
                status=status,
                skip_reason=skip_reason,
                market_type=market_type,
                range_size_points=range_size_points,
                signal_spread_points=float(candle.spread_points),
                entry_spread_points=float(next_bar.spread_points),
                h1_atr=valid_atr,
                volatility_ratio=volatility_ratio,
                entry_price=entry,
                stop_distance=stop_distance,
                outcome_kind=outcome_kind,
            )
        )
        journal_indices[setup_id] = len(setup_journal) - 1
        if status == "skipped" and stop_distance is not None and entry > 0:
            counterfactuals[setup_id] = (
                index + 1,
                side,
                entry,
                stop_distance,
                next_bar.timestamp,
            )
        return setup_id

    for index in range(first, last):
        if diagnostics is not None:
            diagnostics["evaluated_bars"] += 1
        candle = m5[index]
        completed_at = m5_close_times[index]
        daily_index = bisect.bisect_right(daily_close_times, completed_at) - 1
        h4_index = bisect.bisect_right(h4_close_times, completed_at) - 1
        h1_index = bisect.bisect_right(h1_close_times, completed_at) - 1
        m30_index = bisect.bisect_right(m30_close_times, completed_at) - 1
        m15_index = bisect.bisect_right(m15_close_times, completed_at) - 1
        if min(daily_index, h4_index, h1_index, m30_index, m15_index) < SLOW_PERIOD - 1:
            if diagnostics is not None:
                diagnostics["incomplete_timeframes"] += 1
            continue
        daily_bias = trend_direction(daily_closes, daily_index)
        h4_bias = trend_direction(h4_closes, h4_index)
        h1_bias = trend_direction(h1_closes, h1_index)
        m30_bias = trend_direction(m30_closes, m30_index)
        m15_bias = trend_direction(m15_closes, m15_index)
        signal = strategy_signal(
            strategy_id,
            daily_bias,
            h4_bias,
            h1_bias,
            m30_bias,
            m15_bias,
            m5,
            index,
            m5_closes=m5_closes,
        )
        if setup_journal is not None:
            signals_by_index[index] = signal
        next_bar = m5[index + 1]
        next_spread = max(0.0, next_bar.spread_points) * point
        biases = (daily_bias, h4_bias, h1_bias, m30_bias, m15_bias)
        current_atr = (
            _atr(h1, h1_index)
            if signal is not None and (position is None or setup_journal is not None)
            else None
        )
        setup_stop_distance = (
            current_atr * STOP_ATR_MULTIPLIER
            if current_atr is not None and math.isfinite(current_atr) and current_atr > 0
            else None
        )
        candidate_entry = (
            next_bar.open + next_spread + slippage
            if signal == "BUY"
            else next_bar.open - slippage
            if signal == "SELL"
            else None
        )

        if position is not None:
            exit_price: float | None = None
            exit_reason = ""
            if position.side == "BUY":
                hit_stop = candle.low <= position.stop
                hit_target = candle.high >= position.target
                if hit_stop:
                    exit_price = min(position.stop, candle.open) - slippage
                    exit_reason = "stop (worst-case if both hit)"
                elif hit_target:
                    exit_price = position.target - slippage
                    exit_reason = "target"
                elif signal == "SELL":
                    exit_price = next_bar.open - slippage
                    exit_reason = "opposite signal"
            else:
                ask_high = candle.high + max(0.0, candle.spread_points) * point
                ask_low = candle.low + max(0.0, candle.spread_points) * point
                hit_stop = ask_high >= position.stop
                hit_target = ask_low <= position.target
                if hit_stop:
                    exit_price = max(
                        position.stop,
                        candle.open + max(0.0, candle.spread_points) * point,
                    ) + slippage
                    exit_reason = "stop (worst-case if both hit)"
                elif hit_target:
                    exit_price = position.target + slippage
                    exit_reason = "target"
                elif signal == "BUY":
                    exit_price = next_bar.open + next_spread + slippage
                    exit_reason = "opposite signal"

            if exit_price is not None:
                price_r = (
                    (exit_price - position.entry) / position.stop_distance
                    if position.side == "BUY"
                    else (position.entry - exit_price) / position.stop_distance
                )
                risk_per_lot = position.stop_distance / tick_size * tick_value
                commission_r = costs.commission_per_lot_round_turn / risk_per_lot
                held_nights = max(
                    0,
                    next_bar.timestamp // 86400 - position.entry_time // 86400,
                )
                swap_rate = (
                    costs.swap_long_per_lot_night
                    if position.side == "BUY"
                    else costs.swap_short_per_lot_night
                )
                net_r = price_r - commission_r + (swap_rate * held_nights) / risk_per_lot
                trades.append(
                    BacktestTrade(
                        position.side,
                        position.entry_time,
                        next_bar.timestamp,
                        net_r,
                        exit_reason,
                        position.entry,
                        exit_price,
                        position.stop_distance,
                        position.setup_id,
                    )
                )
                net_points, net_pips = _journal_price_units(
                    net_r, position.stop_distance, point, symbol
                )
                update_setup(
                    position.setup_id,
                    outcome_kind="actual",
                    exit_time=next_bar.timestamp,
                    exit_reason=exit_reason,
                    net_r=net_r,
                    net_points=net_points,
                    net_pips=net_pips,
                )
                if signal is not None and candidate_entry is not None:
                    record_setup(
                        index,
                        signal,
                        "skipped",
                        "position_exit_priority",
                        biases,
                        h1_index,
                        completed_at,
                        candle,
                        next_bar,
                        current_atr,
                        candidate_entry,
                        setup_stop_distance,
                    )
                position = None
                if diagnostics is not None:
                    diagnostics["position_exit"] += 1
                continue

        if position is not None:
            if signal is not None and candidate_entry is not None:
                record_setup(
                    index,
                    signal,
                    "skipped",
                    "position_already_open",
                    biases,
                    h1_index,
                    completed_at,
                    candle,
                    next_bar,
                    current_atr,
                    candidate_entry,
                    setup_stop_distance,
                )
            if diagnostics is not None:
                diagnostics["open_position"] += 1
            continue
        if signal is None:
            if diagnostics is not None:
                diagnostics["no_strategy_signal"] += 1
            continue
        if diagnostics is not None:
            diagnostics["usable_signals"] += 1
        atr = current_atr
        if atr is None or not math.isfinite(atr) or atr <= 0:
            if diagnostics is not None:
                diagnostics["invalid_atr"] += 1
            record_setup(
                index,
                signal,
                "skipped",
                "invalid_atr",
                biases,
                h1_index,
                completed_at,
                candle,
                next_bar,
                current_atr,
                candidate_entry or next_bar.open,
                None,
            )
            continue
        if (
            candle.spread_points <= 0
            or candle.spread_points * point > atr * 0.15
        ):
            if diagnostics is not None:
                diagnostics["rejected_spread"] += 1
            record_setup(
                index,
                signal,
                "skipped",
                "spread_missing_or_over_limit",
                biases,
                h1_index,
                completed_at,
                candle,
                next_bar,
                current_atr,
                candidate_entry or next_bar.open,
                setup_stop_distance,
            )
            continue
        stop_distance = atr * STOP_ATR_MULTIPLIER
        entry = candidate_entry if candidate_entry is not None else next_bar.open
        stop = entry - stop_distance if signal == "BUY" else entry + stop_distance
        target = (
            entry + stop_distance * reward_risk
            if signal == "BUY"
            else entry - stop_distance * reward_risk
        )
        setup_id = record_setup(
            index,
            signal,
            "taken",
            None,
            biases,
            h1_index,
            completed_at,
            candle,
            next_bar,
            current_atr,
            entry,
            stop_distance,
        )
        position = _OpenTrade(
            signal,
            entry,
            stop,
            target,
            stop_distance,
            next_bar.timestamp,
            setup_id,
        )
        if diagnostics is not None:
            diagnostics["opened_positions"] += 1

    if position is not None:
        unresolved = 1
        update_setup(position.setup_id, outcome_kind="unresolved")
    if setup_journal is not None:
        for setup_id, (entry_index, side, entry, stop_distance, entry_time) in counterfactuals.items():
            exit_time, exit_reason, net_r = _counterfactual_exit(
                m5,
                signals_by_index,
                entry_index=entry_index,
                last=last,
                side=side,
                entry=entry,
                entry_time=entry_time,
                stop_distance=stop_distance,
                reward_risk=reward_risk,
                point=point,
                tick_size=tick_size,
                tick_value=tick_value,
                costs=costs,
            )
            if exit_time is None or exit_reason is None or net_r is None:
                update_setup(setup_id, outcome_kind="hypothetical_unresolved")
                continue
            net_points, net_pips = _journal_price_units(
                net_r, stop_distance, point, symbol
            )
            update_setup(
                setup_id,
                outcome_kind="hypothetical",
                exit_time=exit_time,
                exit_reason=exit_reason,
                net_r=net_r,
                net_points=net_points,
                net_pips=net_pips,
            )
    return tuple(trades), unresolved


def _simulate_window(
    daily: Sequence[Candle],
    h4: Sequence[Candle],
    h1: Sequence[Candle],
    m30: Sequence[Candle],
    m15: Sequence[Candle],
    m5: Sequence[Candle],
    *,
    start_index: int,
    end_index: int,
    point: float,
    tick_size: float,
    tick_value: float,
    reward_risk: float,
    costs: BacktestCosts,
    strategy_id: str = BASELINE_STRATEGY,
) -> BacktestMetrics:
    trades, unresolved = _simulate_window_trades(
        daily,
        h4,
        h1,
        m30,
        m15,
        m5,
        start_index=start_index,
        end_index=end_index,
        point=point,
        tick_size=tick_size,
        tick_value=tick_value,
        reward_risk=reward_risk,
        costs=costs,
        strategy_id=strategy_id,
    )
    return _metrics(trades, unresolved)


def _validate_candles(name: str, candles: Sequence[Candle]) -> None:
    if len(candles) < SLOW_PERIOD + ATR_PERIOD + 3:
        raise ValueError(f"{name} requires more completed bars for validation.")
    previous_timestamp = -1
    for candle in candles:
        values = (candle.open, candle.high, candle.low, candle.close, candle.spread_points)
        if not all(math.isfinite(value) for value in values) or candle.spread_points < 0:
            raise ValueError(f"{name} contains invalid OHLC or spread data.")
        if candle.timestamp <= previous_timestamp:
            raise ValueError(f"{name} bars must be ordered by increasing timestamp.")
        if candle.high < max(candle.open, candle.close) or candle.low > min(
            candle.open, candle.close
        ):
            raise ValueError(f"{name} contains inconsistent OHLC values.")
        previous_timestamp = candle.timestamp


def run_strategy_validation(
    symbol: str,
    daily: Sequence[Candle],
    h4: Sequence[Candle],
    h1: Sequence[Candle],
    m30: Sequence[Candle],
    m15: Sequence[Candle],
    m5: Sequence[Candle],
    *,
    point: float,
    tick_size: float,
    tick_value: float,
    reward_risk: float,
    costs: BacktestCosts,
    strategy_id: str = BASELINE_STRATEGY,
) -> BacktestReport:
    costs.validate()
    if strategy_id not in STRATEGY_CANDIDATES:
        raise ValueError(f"Unknown strategy id: {strategy_id}")
    _validate_candles("D1", daily)
    _validate_candles("H4", h4)
    _validate_candles("H1", h1)
    _validate_candles("M30", m30)
    _validate_candles("M15", m15)
    _validate_candles("M5", m5)
    if (
        not all(math.isfinite(value) and value > 0 for value in (point, tick_size, tick_value))
        or not 1 <= reward_risk <= 5
    ):
        raise ValueError("Backtest broker specifications or reward/risk setting are invalid.")

    total = len(m5)
    warmup = max(SLOW_PERIOD * 5, 1)
    usable = total - warmup
    if usable < 20:
        raise ValueError("Not enough post-warmup M5 bars for out-of-sample validation.")
    split = warmup + int(usable * 0.8)
    train_diagnostics: Counter[str] = Counter()
    train_setup_journal: list[BacktestSetup] = []
    train_trades, train_unresolved = _simulate_window_trades(
        daily, h4, h1, m30, m15, m5,
        start_index=warmup,
        end_index=split,
        point=point,
        tick_size=tick_size,
        tick_value=tick_value,
        reward_risk=reward_risk,
        costs=costs,
        strategy_id=strategy_id,
        diagnostics=train_diagnostics,
        setup_journal=train_setup_journal,
        symbol=symbol,
        split_name="train",
    )
    train = _metrics(train_trades, train_unresolved)
    holdout_diagnostics: Counter[str] = Counter()
    holdout_setup_journal: list[BacktestSetup] = []
    holdout_trades, holdout_unresolved = _simulate_window_trades(
        daily, h4, h1, m30, m15, m5,
        start_index=split,
        end_index=total - 1,
        point=point,
        tick_size=tick_size,
        tick_value=tick_value,
        reward_risk=reward_risk,
        costs=costs,
        strategy_id=strategy_id,
        diagnostics=holdout_diagnostics,
        setup_journal=holdout_setup_journal,
        symbol=symbol,
        split_name="holdout",
    )
    holdout = _metrics(holdout_trades, holdout_unresolved)
    walk_start = warmup + usable // 2
    walk_end = split
    fold_size = max(1, (walk_end - walk_start) // 5)
    folds = []
    for fold in range(5):
        fold_start = walk_start + fold * fold_size
        fold_end = (
            walk_end
            if fold == 4
            else min(walk_end, fold_start + fold_size)
        )
        if fold_start >= fold_end:
            continue
        folds.append(
            _simulate_window(
                daily,
                h4,
                h1,
                m30,
                m15,
                m5,
                start_index=fold_start,
                end_index=fold_end,
                point=point,
                tick_size=tick_size,
                tick_value=tick_value,
                reward_risk=reward_risk,
                costs=costs,
                strategy_id=strategy_id,
            )
        )
    spread_bars = sum(bar.spread_points > 0 for bar in m5)
    warnings = []
    if spread_bars < len(m5):
        warnings.append(
            f"Historical spread was zero/missing on {len(m5) - spread_bars} M5 bars."
        )
    if costs.commission_per_lot_round_turn == 0:
        warnings.append("Commission is zero; enter broker round-turn commission for realistic costs.")
    if (
        costs.swap_long_per_lot_night == 0
        and costs.swap_short_per_lot_night == 0
    ):
        warnings.append("Swap is zero; enter broker overnight swap assumptions for realistic costs.")
    warnings.extend(
        (
            "Current broker tick value and supplied cost assumptions approximate historical account-currency costs.",
            "Historical news and economic-calendar data are not reconstructed, so live news/event blocks are not applied.",
            "This is a single-symbol, one-position strategy test; it does not simulate portfolio concurrency or account-level daily/overall equity stops.",
            "Gapped stop exits use the adverse M5 open plus slippage; intrabar price paths and triple-swap schedules are not reconstructed.",
            "Fixed rules are tested chronologically; no parameters were optimized. Out-of-sample results do not predict future returns.",
        )
    )
    cost_summary = (
        f"Historical MT5 M5 spread; commission {costs.commission_per_lot_round_turn:g} "
        f"per lot round turn; slippage {costs.slippage_points_per_side:g} point(s)/side; "
        f"swap long {costs.swap_long_per_lot_night:g}, "
        f"short {costs.swap_short_per_lot_night:g} per lot/night."
    )
    return BacktestReport(
        symbol=symbol,
        bars=total,
        train=train,
        holdout=holdout,
        walk_forward_folds=tuple(folds),
        cost_summary=cost_summary,
        warning=" ".join(warnings),
        holdout_trades=holdout_trades,
        holdout_start_index=split,
        strategy_id=strategy_id,
        diagnostics=BacktestDiagnostics(**(train_diagnostics + holdout_diagnostics)),
        train_diagnostics=BacktestDiagnostics(**train_diagnostics),
        holdout_diagnostics=BacktestDiagnostics(**holdout_diagnostics),
        setup_journal=tuple(train_setup_journal + holdout_setup_journal),
    )


def _trading_date(timestamp: int) -> str:
    day = datetime.fromtimestamp(timestamp, timezone.utc).date()
    if day.weekday() == 5:
        day -= timedelta(days=1)
    elif day.weekday() == 6:
        day -= timedelta(days=2)
    return day.isoformat()


def _portfolio_metrics(
    candidates: Sequence[_PortfolioTrade],
    *,
    starting_equity: float,
    risk_percent: float,
    max_open_positions: int,
    daily_loss_percent: float,
    overall_loss_percent: float,
    unresolved: int,
) -> BacktestMetrics:
    ordered = sorted(
        candidates,
        key=lambda item: (
            item.trade.entry_time,
            item.trade.exit_time,
            item.symbol,
        ),
    )
    active: list[tuple[str, BacktestTrade, float]] = []
    completed: list[tuple[BacktestTrade, float]] = []
    equity = starting_equity
    peak_equity = equity
    max_drawdown_percent = 0.0
    daily_date: str | None = None
    daily_start_equity = equity
    daily_stopped = False
    overall_stopped = False
    skipped_entries = 0

    def realize_until(timestamp: int) -> None:
        nonlocal equity, peak_equity, max_drawdown_percent
        nonlocal daily_date, daily_start_equity, daily_stopped, overall_stopped
        due = sorted(
            (item for item in active if item[1].exit_time <= timestamp),
            key=lambda item: (item[1].exit_time, item[0]),
        )
        for item in due:
            active.remove(item)
            _, trade, risk_cash = item
            close_date = _trading_date(trade.exit_time)
            if close_date != daily_date:
                daily_date = close_date
                daily_start_equity = equity
                daily_stopped = False
            realized_pnl = trade.net_r * risk_cash
            equity += realized_pnl
            completed.append((trade, realized_pnl))
            peak_equity = max(peak_equity, equity)
            if peak_equity > 0:
                max_drawdown_percent = max(
                    max_drawdown_percent,
                    (peak_equity - equity) / peak_equity * 100,
                )
            if equity <= daily_start_equity * (1 - daily_loss_percent / 100):
                daily_stopped = True
            if equity <= starting_equity * (1 - overall_loss_percent / 100):
                overall_stopped = True

    for candidate in ordered:
        trade = candidate.trade
        realize_until(trade.entry_time)
        current_date = _trading_date(trade.entry_time)
        if current_date != daily_date:
            daily_date = current_date
            daily_start_equity = equity
            daily_stopped = False
        if (
            daily_stopped
            or overall_stopped
            or equity <= 0
            or len(active) >= max_open_positions
            or any(symbol == candidate.symbol for symbol, _, _ in active)
        ):
            skipped_entries += 1
            continue
        risk_cash = equity * risk_percent / 100
        active.append((candidate.symbol, trade, risk_cash))

    realize_until(2**63 - 1)
    results = [trade.net_r for trade, _ in completed]
    wins = sum(value > 0 for value in results)
    losses = sum(value < 0 for value in results)
    positive = sum(value for value in results if value > 0)
    negative = -sum(value for value in results if value < 0)
    count = len(results)
    max_drawdown_r = 0.0
    running_r = 0.0
    peak_r = 0.0
    for trade, _ in completed:
        running_r += trade.net_r
        peak_r = max(peak_r, running_r)
        max_drawdown_r = max(max_drawdown_r, peak_r - running_r)
    return BacktestMetrics(
        trades=count,
        wins=wins,
        losses=losses,
        win_rate_percent=100 * wins / count if count else 0.0,
        net_r=sum(results),
        expectancy_r=sum(results) / count if count else 0.0,
        profit_factor=positive / negative if negative else (math.inf if positive else 0.0),
        max_drawdown_r=max_drawdown_r,
        unresolved_at_end=unresolved,
        start_time=min(
            (trade.entry_time for trade, _ in completed),
            default=None,
        ),
        end_time=max(
            (trade.exit_time for trade, _ in completed),
            default=None,
        ),
        ending_equity=equity,
        return_percent=(equity / starting_equity - 1) * 100,
        max_drawdown_percent=max_drawdown_percent,
        skipped_entries=skipped_entries,
    )


def run_portfolio_validation(
    instruments: Sequence[PortfolioInstrument],
    *,
    reward_risk: float,
    costs: BacktestCosts,
    starting_equity: float,
    risk_percent: float,
    max_open_positions: int = 3,
    daily_loss_percent: float = 5,
    overall_loss_percent: float = 10,
) -> PortfolioBacktestReport:
    costs.validate()
    if not instruments:
        raise ValueError("Portfolio validation needs at least one instrument.")
    symbols = [instrument.symbol for instrument in instruments]
    if len(set(symbols)) != len(symbols):
        raise ValueError("Portfolio validation cannot contain duplicate symbols.")
    if (
        not math.isfinite(starting_equity)
        or starting_equity <= 0
        or not math.isfinite(risk_percent)
        or not 0 < risk_percent <= 5
        or not 1 <= max_open_positions <= 20
        or not math.isfinite(daily_loss_percent)
        or not 0 < daily_loss_percent <= 5
        or not math.isfinite(overall_loss_percent)
        or not 0 < overall_loss_percent <= 10
        or not 1 <= reward_risk <= 5
    ):
        raise ValueError("Portfolio equity, risk, concurrency, or stop settings are invalid.")

    usable_starts = []
    usable_ends = []
    bars_by_symbol = []
    warmups = {}
    for instrument in instruments:
        _validate_candles("H4", instrument.h4)
        _validate_candles("D1", instrument.daily)
        _validate_candles("H1", instrument.h1)
        _validate_candles("M30", instrument.m30)
        _validate_candles("M15", instrument.m15)
        _validate_candles("M5", instrument.m5)
        if (
            not all(
                math.isfinite(value) and value > 0
                for value in (instrument.point, instrument.tick_size, instrument.tick_value)
            )
        ):
            raise ValueError(f"{instrument.symbol} broker specifications are invalid.")
        warmup = max(SLOW_PERIOD * 5, 1)
        if len(instrument.m5) - warmup < 20:
            raise ValueError(
                f"{instrument.symbol} has insufficient post-warmup M5 bars."
            )
        warmups[instrument.symbol] = warmup
        usable_starts.append(instrument.m5[warmup].timestamp)
        usable_ends.append(instrument.m5[-2].timestamp)
        bars_by_symbol.append((instrument.symbol, len(instrument.m5)))

    common_start = max(usable_starts)
    common_end = min(usable_ends)
    if common_end <= common_start:
        raise ValueError("Selected instruments do not have a shared historical period.")
    split_time = common_start + int((common_end - common_start) * 0.7)
    walk_start_time = common_start + (common_end - common_start) // 2
    if split_time <= common_start or walk_start_time >= common_end:
        raise ValueError("Shared historical period is too short for chronological validation.")

    def simulate_period(start_time: int, end_time: int) -> BacktestMetrics:
        candidates: list[_PortfolioTrade] = []
        unresolved = 0
        for instrument in instruments:
            m5_times = [bar.timestamp for bar in instrument.m5]
            start_index = max(
                warmups[instrument.symbol],
                bisect.bisect_left(m5_times, start_time),
            )
            end_index = min(
                len(instrument.m5) - 1,
                bisect.bisect_right(m5_times, end_time),
            )
            if start_index >= end_index - 1:
                continue
            trades, unresolved_count = _simulate_window_trades(
                instrument.daily,
                instrument.h4,
                instrument.h1,
                instrument.m30,
                instrument.m15,
                instrument.m5,
                start_index=start_index,
                end_index=end_index,
                point=instrument.point,
                tick_size=instrument.tick_size,
                tick_value=instrument.tick_value,
                reward_risk=reward_risk,
                costs=costs,
            )
            candidates.extend(
                _PortfolioTrade(instrument.symbol, trade) for trade in trades
            )
            unresolved += unresolved_count
        return _portfolio_metrics(
            candidates,
            starting_equity=starting_equity,
            risk_percent=risk_percent,
            max_open_positions=max_open_positions,
            daily_loss_percent=daily_loss_percent,
            overall_loss_percent=overall_loss_percent,
            unresolved=unresolved,
        )

    train = simulate_period(common_start, split_time)
    holdout = simulate_period(split_time, common_end)
    folds = []
    fold_size = (common_end - walk_start_time) // 5
    if fold_size > 0:
        for fold in range(5):
            fold_start = walk_start_time + fold * fold_size
            fold_end = (
                common_end
                if fold == 4
                else min(common_end, fold_start + fold_size)
            )
            if fold_start < fold_end:
                folds.append(simulate_period(fold_start, fold_end))

    warnings = []
    missing_spreads = sum(
        sum(bar.spread_points <= 0 for bar in instrument.m5)
        for instrument in instruments
    )
    total_spread_bars = sum(len(instrument.m5) for instrument in instruments)
    if missing_spreads:
        warnings.append(
            f"Historical spread was zero/missing on {missing_spreads} of "
            f"{total_spread_bars} M5 bars; entries at those bars are skipped."
        )
    if costs.commission_per_lot_round_turn == 0:
        warnings.append("Commission is zero; enter broker round-turn commission for realistic costs.")
    if costs.swap_long_per_lot_night == 0 and costs.swap_short_per_lot_night == 0:
        warnings.append("Swap is zero; enter broker overnight swap assumptions for realistic costs.")
    warnings.extend(
        (
            "The portfolio starts from the supplied equity; each accepted entry risks the configured percentage of then-current realized equity, with a maximum of one open position per symbol and the configured portfolio-wide position cap.",
            "Daily and overall loss stops block new simulated entries when realized equity breaches their floors. Open-position floating equity, forced risk-stop liquidations, margin, and manual/external positions are not simulated.",
            "Each symbol's trade path is generated independently before portfolio slots are applied; when an entry is skipped for lack of capacity, later same-symbol signals may differ from a fully event-driven portfolio replay.",
            "Historical news/calendar blocks, broker-specific execution rules, historical tick values, exact intrabar paths, and triple-swap schedules are not reconstructed. Current broker tick values and supplied costs approximate historical account-currency values.",
            "Historical spread is symbol-specific; supplied commission, slippage, and swaps are applied to each simulated position. Fixed rules are tested chronologically; no parameters were optimized. Out-of-sample results do not predict future returns.",
        )
    )
    return PortfolioBacktestReport(
        symbols=tuple(symbols),
        bars_by_symbol=tuple(bars_by_symbol),
        train=train,
        holdout=holdout,
        walk_forward_folds=tuple(folds),
        starting_equity=starting_equity,
        risk_percent=risk_percent,
        max_open_positions=max_open_positions,
        daily_loss_percent=daily_loss_percent,
        overall_loss_percent=overall_loss_percent,
        cost_summary=(
            f"Per-symbol historical MT5 M5 spread; commission "
            f"{costs.commission_per_lot_round_turn:g}/lot round turn; slippage "
            f"{costs.slippage_points_per_side:g} point(s)/side; long swap "
            f"{costs.swap_long_per_lot_night:g}, short swap "
            f"{costs.swap_short_per_lot_night:g} per lot/night."
        ),
        warning=" ".join(warnings),
    )


def format_validation_report(report: BacktestReport) -> str:
    def line(label: str, metrics: BacktestMetrics) -> str:
        profit_factor = (
            "∞" if math.isinf(metrics.profit_factor) else f"{metrics.profit_factor:.2f}"
        )
        return (
            f"{label}: {metrics.trades} closed, {metrics.win_rate_percent:.1f}% wins, "
            f"net {metrics.net_r:+.2f}R, expectancy {metrics.expectancy_r:+.3f}R, "
            f"PF {profit_factor}, max DD {metrics.max_drawdown_r:.2f}R, "
            f"{metrics.unresolved_at_end} unresolved."
        )

    folds = "; ".join(
        f"WF{i + 1} {metrics.trades} trades / {metrics.net_r:+.2f}R"
        for i, metrics in enumerate(report.walk_forward_folds)
    )
    return "\n".join(
        (
            f"{report.symbol} · {STRATEGY_LABELS[report.strategy_id]} · {report.bars} M5 bars (~"
            f"{report.bars * 5 / 1440:.0f} calendar days)",
            line("In-sample (first 70%)", report.train),
            line("Out-of-sample (last 30%)", report.holdout),
            f"Chronological walk-forward (5 fixed-rule folds): {folds or 'insufficient data'}.",
            report.cost_summary,
            f"LIMITATIONS: {report.warning}",
            format_setup_journal_report(report.setup_journal),
        )
    )


def format_portfolio_validation_report(
    report: PortfolioBacktestReport,
) -> str:
    def line(label: str, metrics: BacktestMetrics) -> str:
        profit_factor = (
            "∞" if math.isinf(metrics.profit_factor) else f"{metrics.profit_factor:.2f}"
        )
        return (
            f"{label}: {metrics.trades} closed / {metrics.skipped_entries} entries skipped, "
            f"{metrics.win_rate_percent:.1f}% wins, {metrics.net_r:+.2f}R total "
            f"({metrics.expectancy_r:+.3f}R/trade), PF {profit_factor}, "
            f"ending equity {metrics.ending_equity:,.2f} "
            f"({metrics.return_percent:+.2f}%), max realized DD "
            f"{metrics.max_drawdown_percent:.2f}% / {metrics.max_drawdown_r:.2f}R, "
            f"{metrics.unresolved_at_end} unresolved."
        )

    folds = "; ".join(
        f"WF{i + 1} {metrics.trades} trades / {metrics.return_percent:+.2f}%"
        for i, metrics in enumerate(report.walk_forward_folds)
    )
    bars = ", ".join(f"{symbol} {count:,}" for symbol, count in report.bars_by_symbol)
    return "\n".join(
        (
            f"PORTFOLIO · {', '.join(report.symbols)} · M5 bars: {bars}",
            (
                f"Shared period; starting equity {report.starting_equity:,.2f}; "
                f"risk {report.risk_percent:g}% per entry; max "
                f"{report.max_open_positions} open positions; daily stop "
                f"{report.daily_loss_percent:g}%; overall stop "
                f"{report.overall_loss_percent:g}%."
            ),
            line("In-sample (first 70%)", report.train),
            line("Out-of-sample (last 30%)", report.holdout),
            f"Chronological walk-forward (5 fixed-rule folds): {folds or 'insufficient data'}.",
            report.cost_summary,
            f"LIMITATIONS: {report.warning}",
        )
    )
