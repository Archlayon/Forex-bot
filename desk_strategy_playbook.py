"""Per-symbol strategy research playbook and shared EA filter policy.

SAFETY BOUNDARY
---------------
This module is a DECLARATIVE RESEARCH CATALOG, not a live strategy library.
Every item below is an unvalidated, testable hypothesis. No hypothesis id is
registered in ``desk_strategy.STRATEGY_CANDIDATES`` and no item can be selected
by the order path. Promotion would require, in order:

1. tick-data backtest with realistic spread, slippage and session behaviour;
2. out-of-sample walk-forward validation;
3. explicit human approval and a separately implemented, versioned runtime
   strategy id;
4. the existing per-account demo-forward / live-approval gates.

All windows are UTC. Kampala is UTC+3. MT5 bar timestamps use the broker's
server time, so convert every UTC window to the broker offset before enabling
any hypothesis in research; do not assume the broker terminal uses UTC.

There is no guarantee that any hypothesis has edge. Historical or simulated
performance does not predict future results.
"""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from desk_strategy import STRATEGY_CANDIDATES

__all__ = [
    "BROKER_TIME_NOTE",
    "DEFAULT_SHARED_FILTER_POLICY",
    "KAMPALA_UTC_OFFSET_HOURS",
    "KIND_RISK_FILTER",
    "KIND_STRATEGY",
    "PLAYBOOK_SYMBOLS",
    "STATUS_NO_PLAYBOOK",
    "STATUS_RESEARCH_ONLY",
    "TIMEZONE_NOTE",
    "VALIDATION_NOTE",
    "FilterBinding",
    "SharedFilterDecision",
    "SharedFilterPolicy",
    "StrategyHypothesis",
    "SymbolPlaybook",
    "UTCWindow",
    "all_playbooks",
    "atr_percentile_rank",
    "empty_playbook",
    "evaluate_shared_filters",
    "format_shared_filter_policy",
    "format_symbol_playbook",
    "playbook_fields",
    "playbook_to_dict",
    "shared_filters_to_dict",
    "shifted_window_label",
    "symbol_playbook",
    "utc_trade_date",
]

PLAYBOOK_SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")
KAMPALA_UTC_OFFSET_HOURS = 3.0
TIMEZONE_NOTE = (
    "All windows are UTC. Kampala is UTC+3. Convert to your broker's MT5 "
    "server time before enabling any research hypothesis."
)
BROKER_TIME_NOTE = (
    "MT5 candle timestamps use broker server time; a UTC session window must "
    "be shifted by the broker UTC offset (including any DST rule)."
)
VALIDATION_NOTE = (
    "No strategy is guaranteed. Treat every item as a testable hypothesis: "
    "tick-data backtest, then walk-forward validation, then human approval."
)
STATUS_RESEARCH_ONLY = "RESEARCH_ONLY_UNVALIDATED"
STATUS_NO_PLAYBOOK = "NO_PLAYBOOK"
KIND_STRATEGY = "STRATEGY"
KIND_RISK_FILTER = "RISK_FILTER"

WEEKDAYS = tuple(range(5))  # Monday=0 ... Friday=4


def _minutes(value: str) -> int:
    """Parse an ``HH:MM`` UTC marker, allowing ``24:00`` as end-of-day."""
    token = str(value or "").strip()
    try:
        hour_text, minute_text = token.split(":", 1)
        hour, minute = int(hour_text), int(minute_text)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid UTC time {value!r}; expected HH:MM.") from error
    if hour == 24 and minute == 0:
        return 24 * 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid UTC time {value!r}; expected HH:MM.")
    return hour * 60 + minute


def _format_minutes(value: int) -> str:
    value %= 24 * 60
    return f"{value // 60:02d}:{value % 60:02d}"


@dataclass(frozen=True)
class UTCWindow:
    label: str
    start_utc: str
    end_utc: str
    weekdays: tuple[int, ...] = WEEKDAYS
    note: str = ""

    def __post_init__(self) -> None:
        start = _minutes(self.start_utc)
        end = _minutes(self.end_utc)
        if end <= start and end != 24 * 60:
            if end >= start:
                raise ValueError("A UTC window must have a positive duration.")
        if any(day not in range(7) for day in self.weekdays):
            raise ValueError("UTC weekdays must use Monday=0 ... Sunday=6.")

    @property
    def crosses_midnight(self) -> bool:
        return _minutes(self.end_utc) < _minutes(self.start_utc)

    def contains(self, when: datetime) -> bool:
        if when.tzinfo is None:
            raise ValueError("A timezone-aware datetime is required.")
        current = when.astimezone(timezone.utc)
        minute = current.hour * 60 + current.minute
        start = _minutes(self.start_utc)
        end = _minutes(self.end_utc)
        in_window = (
            start <= minute < end
            if end >= start
            else minute >= start or minute < end
        )
        return current.weekday() in self.weekdays and in_window


def shifted_window_label(window: UTCWindow, offset_hours: float) -> str:
    """Return a human-readable window shifted from UTC by ``offset_hours``."""
    if not math.isfinite(float(offset_hours)):
        raise ValueError("The UTC offset must be a finite number of hours.")
    shift = int(round(float(offset_hours) * 60))
    start = _minutes(window.start_utc) + shift
    end = _minutes(window.end_utc) + shift
    crosses = (end % (24 * 60)) < (start % (24 * 60))
    suffix = " (+1d)" if crosses or window.crosses_midnight else ""
    return f"{_format_minutes(start)}-{_format_minutes(end)}{suffix}"


@dataclass(frozen=True)
class StrategyHypothesis:
    hypothesis_id: str
    symbol: str
    name: str
    family: str
    kind: str
    description: str
    windows: tuple[UTCWindow, ...] = ()
    required_inputs: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    calendar_days: tuple[int, ...] = ()
    research_family: str = "unmapped"
    validation_stage: str = STATUS_RESEARCH_ONLY
    requires_tick_backtest: bool = True
    requires_walk_forward: bool = True

    def __post_init__(self) -> None:
        # A catalog entry is never a promotion mechanism. These values are
        # deliberately forced so a caller cannot mark a hypothesis live-ready
        # by constructing the dataclass with different arguments.
        object.__setattr__(self, "validation_stage", STATUS_RESEARCH_ONLY)
        object.__setattr__(self, "requires_tick_backtest", True)
        object.__setattr__(self, "requires_walk_forward", True)
        if self.kind not in {KIND_STRATEGY, KIND_RISK_FILTER}:
            raise ValueError("kind must be STRATEGY or RISK_FILTER.")
        if not self.hypothesis_id or not self.symbol or not self.name:
            raise ValueError("A hypothesis needs an id, symbol and name.")
        if self.research_family not in {"unmapped", *STRATEGY_CANDIDATES}:
            raise ValueError("research_family must be an approved library id or 'unmapped'.")
        if any(day < 1 or day > 31 for day in self.calendar_days):
            raise ValueError("calendar_days must contain day-of-month values 1..31.")

    @property
    def live_ready(self) -> bool:
        return False

    @property
    def is_strategy(self) -> bool:
        return self.kind == KIND_STRATEGY

    @property
    def is_risk_filter(self) -> bool:
        return self.kind == KIND_RISK_FILTER


@dataclass(frozen=True)
class FilterBinding:
    name: str
    runtime_owner: str
    enforced: bool
    note: str


@dataclass(frozen=True)
class SharedFilterPolicy:
    max_spread_atr_ratio_elevated: float = 0.15
    max_spread_atr_ratio_extreme: float = 0.30
    min_atr_percentile: float = 20.0
    max_atr_percentile: float = 95.0
    high_impact_blackout_before_minutes: int = 30
    high_impact_blackout_after_minutes: int = 20
    max_trades_per_day_per_setup: int = 2
    daily_loss_percent_cap: float = 2.0
    max_overall_drawdown_percent: float = 10.0
    friday_no_new_entries_after_utc_hour: int = 20
    breakeven_at_r: float = 1.0
    partial_at_r: float = 1.0
    partial_fraction: float = 0.5
    require_tick_backtest: bool = True
    require_walk_forward: bool = True
    runtime_bindings: tuple[FilterBinding, ...] = (
        FilterBinding(
            "Spread / ATR filters",
            "ChallengeAgent.review + RiskGuard.validate_entry",
            True,
            "Blocks invalid quotes, extreme spread (>30% H1 ATR) and dead/news-spike ATR regimes; elevated spread (>15%) is a size-reduction warning in the pure policy.",
        ),
        FilterBinding(
            "High-impact news blackout",
            "relevant_high_impact_events + ChallengeAgent.review",
            True,
            "30 minutes before and 20 minutes after high-impact events; an unavailable calendar fails closed.",
        ),
        FilterBinding(
            "Per-setup daily trade cap",
            "DailySetupTradeCap + FOREX_SHARED_FILTERS",
            False,
            "Opt-in durable counter: at most 2 order attempts per UTC day per account/symbol/governed strategy. Not a backtest hypothesis id.",
        ),
        FilterBinding(
            "Daily loss + max drawdown",
            "DailyLossGuard + RiskGuard + DemoForwardGate",
            True,
            "2% daily cap, 10% overall equity stop and the 3% demo-forward drawdown gate remain deterministic hard floors.",
        ),
        FilterBinding(
            "Friday early close",
            "session_state + FOREX_SESSION_GATE / FOREX_SHARED_FILTERS",
            True,
            "No new entries at/after 20:00 UTC Friday; existing positions continue to be managed.",
        ),
        FilterBinding(
            "Break-even + partial take-profit",
            "ExitPolicy + desk_runtime.manage_open_positions",
            True,
            "Move stop to break-even at +1R and take 50% partial at +1R when FOREX_EXIT_MANAGEMENT=1.",
        ),
    )

    def __post_init__(self) -> None:
        if self.max_trades_per_day_per_setup not in (1, 2):
            raise ValueError("max_trades_per_day_per_setup must be 1 or 2.")
        values = (
            self.max_spread_atr_ratio_elevated,
            self.max_spread_atr_ratio_extreme,
            self.min_atr_percentile,
            self.max_atr_percentile,
            self.daily_loss_percent_cap,
            self.max_overall_drawdown_percent,
            self.breakeven_at_r,
            self.partial_at_r,
            self.partial_fraction,
        )
        if any(not math.isfinite(value) or value < 0 for value in values):
            raise ValueError("Shared filter thresholds must be finite and non-negative.")
        if self.max_spread_atr_ratio_extreme < self.max_spread_atr_ratio_elevated:
            raise ValueError("Extreme spread/ATR ratio must exceed the elevated ratio.")
        if self.min_atr_percentile >= self.max_atr_percentile:
            raise ValueError("ATR percentile bounds are inverted.")
        if not 0 <= self.friday_no_new_entries_after_utc_hour <= 23:
            raise ValueError("Friday early-close hour must be 0..23 UTC.")


DEFAULT_SHARED_FILTER_POLICY = SharedFilterPolicy()


@dataclass(frozen=True)
class SharedFilterDecision:
    allowed: bool
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    risk_multiplier: float = 1.0

    @property
    def blocked(self) -> bool:
        return not self.allowed


@dataclass(frozen=True)
class SymbolPlaybook:
    symbol: str
    hypotheses: tuple[StrategyHypothesis, ...] = ()
    notes: tuple[str, ...] = ()
    timezone_note: str = TIMEZONE_NOTE
    broker_time_note: str = BROKER_TIME_NOTE
    validation_note: str = VALIDATION_NOTE
    status: str = STATUS_RESEARCH_ONLY

    @property
    def strategy_hypotheses(self) -> tuple[StrategyHypothesis, ...]:
        return tuple(item for item in self.hypotheses if item.is_strategy)

    @property
    def risk_filters(self) -> tuple[StrategyHypothesis, ...]:
        return tuple(item for item in self.hypotheses if item.is_risk_filter)

    @property
    def strategy_ids(self) -> tuple[str, ...]:
        return tuple(item.hypothesis_id for item in self.strategy_hypotheses)

    @property
    def risk_filter_ids(self) -> tuple[str, ...]:
        return tuple(item.hypothesis_id for item in self.risk_filters)


def _window(label: str, start: str, end: str, note: str = "") -> UTCWindow:
    return UTCWindow(label=label, start_utc=start, end_utc=end, note=note)


_XAUUSD = SymbolPlaybook(
    symbol="XAUUSD",
    hypotheses=(
        StrategyHypothesis(
            hypothesis_id="xau_asian_range_sweep_mss",
            symbol="XAUUSD",
            name="Asian range sweep + market-structure shift at London open",
            family="liquidity_sweep_reversal",
            kind=KIND_STRATEGY,
            description=(
                "Watch for the Asian range high/low to be swept around the London "
                "open, then require a market-structure shift before a reversal entry."
            ),
            windows=(_window("London open", "07:00", "10:00"),),
            required_inputs=("M1/M5 tick path", "Asian range high/low", "MSS confirmation", "ATR"),
            notes=(
                "The prior GoldSweep reference does not correspond to a named class in this workspace; this catalog records the hypothesis only.",
            ),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="xau_london_orb",
            symbol="XAUUSD",
            name="London opening-range breakout",
            family="opening_range_breakout",
            kind=KIND_STRATEGY,
            description="Trade a break of the 06:00-07:00 UTC range with an ATR filter and a stop beyond the opposite side.",
            windows=(_window("Pre-London range", "06:00", "07:00"), _window("London open", "07:00", "10:00")),
            required_inputs=("06:00-07:00 range", "ATR", "spread", "high-impact calendar"),
            research_family="trend_breakout",
        ),
        StrategyHypothesis(
            hypothesis_id="xau_ny_open_momentum",
            symbol="XAUUSD",
            name="New York open momentum",
            family="news_open_momentum",
            kind=KIND_STRATEGY,
            description="After US data, trade the break of the first 15-30 minute NY range; skip the initial spike.",
            windows=(_window("NY open", "13:30", "15:00"),),
            required_inputs=("first 15-30m range", "US high-impact calendar", "tick data", "spread"),
            research_family="trend_breakout",
        ),
        StrategyHypothesis(
            hypothesis_id="xau_h1_ema200_pullback",
            symbol="XAUUSD",
            name="H1 EMA200 trend pullback",
            family="trend_pullback",
            kind=KIND_STRATEGY,
            description="With H1 above/below EMA200, enter on a 20/50 EMA pullback and use an ATR stop.",
            required_inputs=("H1 EMA200", "20/50 EMA", "ATR"),
            research_family="trend_pullback",
        ),
        StrategyHypothesis(
            hypothesis_id="xau_prior_day_sweep_reversal",
            symbol="XAUUSD",
            name="Prior-day high/low sweep reversal",
            family="liquidity_sweep_reversal",
            kind=KIND_STRATEGY,
            description="Fade a sweep of the prior-day high or low during London or New York after rejection confirms.",
            windows=(_window("London", "07:00", "12:00"), _window("New York", "13:00", "17:00")),
            required_inputs=("prior-day high/low", "M5 rejection", "ATR"),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="xau_post_news_retest",
            symbol="XAUUSD",
            name="Post-news retest",
            family="event_retest",
            kind=KIND_STRATEGY,
            description="Skip the CPI/NFP/FOMC spike and trade a retest 5-15 minutes after the release.",
            required_inputs=("event timestamp", "5-15m retest", "tick data", "spread"),
            notes=("Event-driven; no fixed UTC window. The high-impact news blackout still applies.",),
            research_family="regime_hybrid",
        ),
    ),
    notes=("Gold often gaps or spikes around US data; spread and slippage must be modelled from tick data.",),
)

_EURUSD = SymbolPlaybook(
    symbol="EURUSD",
    hypotheses=(
        StrategyHypothesis(
            hypothesis_id="eur_asian_sweep_mss_london",
            symbol="EURUSD",
            name="Asian sweep + MSS at London",
            family="liquidity_sweep_reversal",
            kind=KIND_STRATEGY,
            description="Look for an Asian-range liquidity sweep and a market-structure shift into the London session.",
            windows=(_window("London open", "07:00", "10:00"),),
            required_inputs=("Asian range", "MSS confirmation", "spread", "ATR"),
            notes=("The prior EurSweep reference does not correspond to a named class in this workspace.",),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="eur_london_ny_overlap_breakout",
            symbol="EURUSD",
            name="London / New York overlap breakout",
            family="session_momentum",
            kind=KIND_STRATEGY,
            description="Trade continuation of the morning trend during the 12:00-16:00 UTC overlap.",
            windows=(_window("London/NY overlap", "12:00", "16:00"),),
            required_inputs=("morning trend direction", "M5 breakout", "spread", "ATR"),
            research_family="trend_breakout",
        ),
        StrategyHypothesis(
            hypothesis_id="eur_asian_range_fade",
            symbol="EURUSD",
            name="Asian range fade",
            family="mean_reversion",
            kind=KIND_STRATEGY,
            description="Mean-revert Bollinger/RSI extremes in the quiet 00:00-06:00 UTC Asian window.",
            windows=(_window("Quiet Asia", "00:00", "06:00"),),
            required_inputs=("Bollinger bands", "RSI", "Asian range", "spread"),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="eur_prior_day_sweep_reversal",
            symbol="EURUSD",
            name="Prior-day high/low sweep reversal",
            family="liquidity_sweep_reversal",
            kind=KIND_STRATEGY,
            description="Fade a sweep of the prior-day high or low after a rejection and structure shift.",
            windows=(_window("London", "07:00", "12:00"), _window("New York", "13:00", "17:00")),
            required_inputs=("prior-day high/low", "M5 rejection", "ATR"),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="eur_h4_ema50_pullback",
            symbol="EURUSD",
            name="H4 EMA50 trend pullback",
            family="trend_pullback",
            kind=KIND_STRATEGY,
            description="Use a higher-timeframe filter and enter on an H4 pullback to EMA50.",
            required_inputs=("H4 EMA50", "D1/H4 trend filter", "ATR"),
            research_family="trend_pullback",
        ),
    ),
    notes=("EURUSD is usually the tightest-spread pair here; use a pair-specific spread ceiling in research.",),
)

_GBPUSD = SymbolPlaybook(
    symbol="GBPUSD",
    hypotheses=(
        StrategyHypothesis(
            hypothesis_id="gbp_london_orb_wide_atr",
            symbol="GBPUSD",
            name="London ORB with wider ATR stops",
            family="opening_range_breakout",
            kind=KIND_STRATEGY,
            description="Break of the 07:00-08:00 UTC London range; Cable volatility requires wider ATR stops.",
            windows=(_window("London ORB", "07:00", "08:00"), _window("London morning", "08:00", "12:00")),
            required_inputs=("07:00-08:00 range", "ATR", "spread", "high-impact calendar"),
            research_family="trend_breakout",
        ),
        StrategyHypothesis(
            hypothesis_id="gbp_judas_swing",
            symbol="GBPUSD",
            name="Judas swing",
            family="liquidity_sweep_reversal",
            kind=KIND_STRATEGY,
            description="Fade the first fake move after London open, then trade the confirmed reversal.",
            windows=(_window("London open", "07:00", "10:00"),),
            required_inputs=("Asian range", "M5 rejection", "spread", "ATR"),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="gbp_asian_sweep_mss_tight_spread",
            symbol="GBPUSD",
            name="Asian sweep + MSS with tighter spread filter",
            family="liquidity_sweep_reversal",
            kind=KIND_STRATEGY,
            description="Same sweep/MSS logic as EURUSD but with a stricter spread-to-ATR ceiling.",
            windows=(_window("London open", "07:00", "10:00"),),
            required_inputs=("Asian range", "MSS confirmation", "spread", "ATR"),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="gbp_ny_overlap_momentum",
            symbol="GBPUSD",
            name="NY overlap momentum",
            family="session_momentum",
            kind=KIND_STRATEGY,
            description="Trade the New York overlap only in the direction of the established London trend.",
            windows=(_window("London/NY overlap", "12:00", "16:00"),),
            required_inputs=("London trend", "M5 continuation", "spread", "ATR"),
            research_family="trend_breakout",
        ),
        StrategyHypothesis(
            hypothesis_id="gbp_late_london_fade",
            symbol="GBPUSD",
            name="Late-London fade around 4pm fix flows",
            family="fix_flow_mean_reversion",
            kind=KIND_STRATEGY,
            description="Fade an extended late-London move around 15:00-16:00 UTC fix flows.",
            windows=(_window("Late London / fix", "15:00", "16:00"),),
            required_inputs=("fix-flow context", "M5 exhaustion", "spread", "ATR"),
            notes=("4pm fix is London local time; UTC offset changes with British Summer Time.",),
            research_family="range_mean_reversion",
        ),
    ),
    notes=("Cable is more volatile than EURUSD; do not reuse its stop or spread thresholds.",),
)

_USDJPY = SymbolPlaybook(
    symbol="USDJPY",
    hypotheses=(
        StrategyHypothesis(
            hypothesis_id="usdjpy_gotobi_fix_bias",
            symbol="USDJPY",
            name="Gotobi fix bias",
            family="calendar_seasonality",
            kind=KIND_STRATEGY,
            description=(
                "On Gotobi dates (5, 10, 15, 20, 25, 30), test a drift higher into "
                "the Tokyo fix around 00:55 UTC; buy in early Asia and exit near the fix."
            ),
            windows=(_window("Early Asia into Tokyo fix", "00:00", "01:00"),),
            required_inputs=("Gotobi calendar", "Tokyo fix time", "tick data", "spread"),
            calendar_days=(5, 10, 15, 20, 25, 30),
            notes=("Seasonality is a hypothesis, not a proven edge; validate across regimes and intervention periods.",),
            research_family="regime_hybrid",
        ),
        StrategyHypothesis(
            hypothesis_id="usdjpy_tokyo_range_london_breakout",
            symbol="USDJPY",
            name="Tokyo range to London breakout",
            family="opening_range_breakout",
            kind=KIND_STRATEGY,
            description="Build the Tokyo range, then trade its break when London liquidity arrives.",
            windows=(_window("Tokyo range", "00:00", "06:00"), _window("London open", "07:00", "10:00")),
            required_inputs=("Tokyo high/low", "M5 breakout", "spread", "ATR"),
            research_family="trend_breakout",
        ),
        StrategyHypothesis(
            hypothesis_id="usdjpy_us10y_alignment",
            symbol="USDJPY",
            name="US yield alignment",
            family="macro_alignment",
            kind=KIND_STRATEGY,
            description="Trade New York moves only when aligned with the US10Y yield trend.",
            windows=(_window("New York", "13:00", "17:00"),),
            required_inputs=("US10Y trend feed", "NY session", "spread", "ATR"),
            notes=("Requires an external yield feed; this workspace has no live US10Y connector.",),
            research_family="trend_pullback",
        ),
        StrategyHypothesis(
            hypothesis_id="usdjpy_h1_h4_ema_pullback",
            symbol="USDJPY",
            name="H1/H4 trend pullback",
            family="trend_pullback",
            kind=KIND_STRATEGY,
            description="USDJPY trends comparatively cleanly; test EMA pullbacks on H1/H4.",
            required_inputs=("H1/H4 EMA", "trend filter", "ATR"),
            research_family="trend_pullback",
        ),
        StrategyHypothesis(
            hypothesis_id="usdjpy_round_number_reaction",
            symbol="USDJPY",
            name="Round-number reactions",
            family="level_mean_reversion",
            kind=KIND_STRATEGY,
            description="Test rejection reactions at xx.00 and xx.50 with a spread/ATR filter.",
            required_inputs=("round-number levels", "M5 rejection", "spread", "ATR"),
            research_family="range_mean_reversion",
        ),
        StrategyHypothesis(
            hypothesis_id="usdjpy_intervention_risk_filter",
            symbol="USDJPY",
            name="MoF intervention risk filter",
            family="risk_filter",
            kind=KIND_RISK_FILTER,
            description=(
                "Reduce size or stand aside near multi-year highs, where Japan MoF "
                "intervention risk rises. This is a filter, not an entry strategy."
            ),
            required_inputs=("multi-year high proximity", "headline risk", "position size"),
            notes=("Explicitly excluded from strategy ids and from live strategy selection.",),
            research_family="unmapped",
        ),
    ),
    notes=("The quoted pair is USDJPY, not JPYUSD. Broker symbols may include suffixes.",),
)

_PLAYBOOKS: dict[str, SymbolPlaybook] = {
    "EURUSD": _EURUSD,
    "GBPUSD": _GBPUSD,
    "USDJPY": _USDJPY,
    "XAUUSD": _XAUUSD,
}


def all_playbooks() -> dict[str, SymbolPlaybook]:
    return dict(_PLAYBOOKS)


def empty_playbook(symbol: str) -> SymbolPlaybook:
    normalized = str(symbol or "").strip().upper()
    notes = ()
    if normalized in {"JPYUSD", "JPY/USD"}:
        notes = ("The quoted pair is USDJPY; use the USDJPY playbook.",)
    return SymbolPlaybook(symbol=normalized, notes=notes, status=STATUS_NO_PLAYBOOK)


def symbol_playbook(symbol: str) -> SymbolPlaybook:
    normalized = str(symbol or "").strip().upper()
    return _PLAYBOOKS.get(normalized, empty_playbook(normalized))


def playbook_fields(playbook: SymbolPlaybook) -> dict[str, Any]:
    """Fields appended to ``PairAnalysis`` / ``PairAgentReport``."""
    return {
        "playbook_hypotheses": playbook.strategy_ids,
        "playbook_risk_filters": playbook.risk_filter_ids,
        "playbook_status": playbook.status,
    }


def utc_trade_date(timestamp: int | None = None) -> str:
    epoch = int(time.time()) if timestamp is None else int(timestamp)
    return datetime.fromtimestamp(epoch, timezone.utc).date().isoformat()


def atr_percentile_rank(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    *,
    period: int = 14,
    lookback: int = 30,
    min_samples: int = 20,
) -> float | None:
    """Rank the latest rolling ATR against recent ATRs (0..100).

    Mirrors ``desk_strategy.atr_at``: a simple mean of true ranges. Ties use a
    mid-rank so a perfectly flat candle history lands near 50 rather than 100
    (which would otherwise be misread as a news-spike regime). ``None`` means
    the history is too short or contains non-finite values; the shared-filter
    policy deliberately fails closed on that input.
    """
    if period <= 0 or lookback <= 0 or min_samples <= 0:
        return None
    count = min(len(highs), len(lows), len(closes))
    if count < period + 1:
        return None
    true_ranges: list[float] = []
    for index in range(1, count):
        high, low = float(highs[index]), float(lows[index])
        previous_close = float(closes[index - 1])
        if not all(math.isfinite(value) for value in (high, low, previous_close)):
            return None
        true_ranges.append(
            max(high - low, abs(high - previous_close), abs(low - previous_close))
        )
    if len(true_ranges) < period + min_samples:
        return None
    rolling = [
        sum(true_ranges[end - period + 1 : end + 1]) / period
        for end in range(period - 1, len(true_ranges))
    ]
    sample = rolling[-min(lookback, len(rolling)) :]
    latest = sample[-1]
    below = sum(value < latest for value in sample)
    equal = sum(value == latest for value in sample)
    return 100.0 * (below + 0.5 * equal) / len(sample)


def evaluate_shared_filters(
    policy: SharedFilterPolicy,
    *,
    utc_weekday: int,
    utc_hour: int,
    spread: float | None,
    atr: float | None,
    atr_percentile: float | None,
    high_impact_event: bool,
    setup_trades_today: int | None,
    risk_guard_allows_new_entries: bool = True,
) -> SharedFilterDecision:
    """Pure fail-closed evaluation of the shared EA filters.

    This helper is used by the opt-in runtime gate and by offline research.
    It never places or approves an order. Existing deterministic guards remain
    authoritative; this function only consolidates the policy checks.
    """
    reasons: list[str] = []
    warnings: list[str] = []
    multiplier = 1.0

    if utc_weekday not in range(7) or utc_hour not in range(24):
        reasons.append("UTC weekday/hour are unavailable; shared filters fail closed.")
    elif utc_weekday >= 5:
        reasons.append("Weekend: no new entries.")
    elif utc_weekday == 4 and utc_hour >= policy.friday_no_new_entries_after_utc_hour:
        reasons.append(
            f"Friday at/after {policy.friday_no_new_entries_after_utc_hour:02d}:00 UTC: "
            "early close, no new entries."
        )

    if high_impact_event:
        reasons.append(
            "High-impact news blackout "
            f"(-{policy.high_impact_blackout_before_minutes}/"
            f"+{policy.high_impact_blackout_after_minutes} min): no new entries."
        )
    if not risk_guard_allows_new_entries:
        reasons.append("Daily loss / max drawdown guard has halted new entries.")

    if (
        spread is None
        or atr is None
        or not math.isfinite(float(spread))
        or not math.isfinite(float(atr))
        or float(spread) <= 0
        or float(atr) <= 0
    ):
        reasons.append("A valid spread and ATR are required; shared filters fail closed.")
    else:
        ratio = float(spread) / float(atr)
        if ratio >= policy.max_spread_atr_ratio_extreme:
            reasons.append(
                f"Spread/ATR {ratio:.2f} exceeds the extreme {policy.max_spread_atr_ratio_extreme:.2f} cap."
            )
        elif ratio >= policy.max_spread_atr_ratio_elevated:
            multiplier = 0.5
            warnings.append(
                f"Spread/ATR {ratio:.2f} is elevated; reduce size in research."
            )

    if atr_percentile is None or not math.isfinite(float(atr_percentile)):
        reasons.append("ATR percentile is unavailable; shared filters fail closed.")
    elif float(atr_percentile) < policy.min_atr_percentile:
        reasons.append(
            f"ATR percentile {float(atr_percentile):.1f} is below the dead-market floor "
            f"{policy.min_atr_percentile:.1f}."
        )
    elif float(atr_percentile) > policy.max_atr_percentile:
        reasons.append(
            f"ATR percentile {float(atr_percentile):.1f} indicates a news-spike regime "
            f"above {policy.max_atr_percentile:.1f}."
        )

    if setup_trades_today is None or int(setup_trades_today) < 0:
        reasons.append("Daily per-setup trade count is unavailable; fail closed.")
    elif int(setup_trades_today) >= policy.max_trades_per_day_per_setup:
        reasons.append(
            f"Per-setup daily cap reached ({int(setup_trades_today)}/"
            f"{policy.max_trades_per_day_per_setup} attempts); no new entries."
        )

    allowed = not reasons
    return SharedFilterDecision(
        allowed=allowed,
        reasons=tuple(reasons),
        warnings=tuple(warnings),
        risk_multiplier=0.0 if not allowed else multiplier,
    )


def _hypothesis_to_dict(
    hypothesis: StrategyHypothesis,
    *,
    local_offset_hours: float,
    broker_offset_hours: float | None,
) -> dict[str, Any]:
    data = asdict(hypothesis)
    data["live_ready"] = hypothesis.live_ready
    windows = []
    for window in hypothesis.windows:
        entry = asdict(window)
        entry["utc"] = f"{window.start_utc}-{window.end_utc}"
        entry["local"] = shifted_window_label(window, local_offset_hours)
        if broker_offset_hours is not None:
            entry["broker"] = shifted_window_label(window, broker_offset_hours)
        windows.append(entry)
    data["windows"] = windows
    return data


def playbook_to_dict(
    playbook: SymbolPlaybook,
    *,
    local_offset_hours: float = KAMPALA_UTC_OFFSET_HOURS,
    broker_offset_hours: float | None = None,
) -> dict[str, Any]:
    data = asdict(playbook)
    data["strategy_ids"] = playbook.strategy_ids
    data["risk_filter_ids"] = playbook.risk_filter_ids
    data["local_offset_hours"] = local_offset_hours
    data["broker_offset_hours"] = broker_offset_hours
    data["hypotheses"] = tuple(
        _hypothesis_to_dict(
            item,
            local_offset_hours=local_offset_hours,
            broker_offset_hours=broker_offset_hours,
        )
        for item in playbook.hypotheses
    )
    return data


def shared_filters_to_dict(
    policy: SharedFilterPolicy = DEFAULT_SHARED_FILTER_POLICY,
) -> dict[str, Any]:
    return asdict(policy)


def _window_text(
    windows: tuple[UTCWindow, ...],
    *,
    local_offset_hours: float,
    broker_offset_hours: float | None,
) -> str:
    if not windows:
        return "Event-driven / no fixed UTC window"
    lines = []
    for window in windows:
        suffix = f" [{window.label}]" if window.label else ""
        line = (
            f"UTC {window.start_utc}-{window.end_utc}{suffix} | "
            f"Kampala {shifted_window_label(window, local_offset_hours)}"
        )
        if broker_offset_hours is not None:
            line += f" | Broker {shifted_window_label(window, broker_offset_hours)}"
        if window.note:
            line += f" | {window.note}"
        lines.append(line)
    return "; ".join(lines)


def format_symbol_playbook(
    playbook: SymbolPlaybook,
    *,
    local_offset_hours: float = KAMPALA_UTC_OFFSET_HOURS,
    broker_offset_hours: float | None = None,
) -> str:
    lines = [
        f"{playbook.symbol} — {playbook.status}",
        f"  {playbook.validation_note}",
        f"  {playbook.timezone_note} {playbook.broker_time_note}",
    ]
    for note in playbook.notes:
        lines.append(f"  Note: {note}")
    offset_note = f"Kampala UTC+{local_offset_hours:g}"
    if broker_offset_hours is not None:
        offset_note += f"; broker UTC{broker_offset_hours:+g}"
    lines.append(f"  Display offsets: {offset_note}")
    for item in playbook.hypotheses:
        lines.append(
            f"  - [{item.kind}/{item.validation_stage}] {item.hypothesis_id}: {item.name}"
        )
        lines.append(f"      {item.description}")
        lines.append(
            "      Windows: "
            + _window_text(
                item.windows,
                local_offset_hours=local_offset_hours,
                broker_offset_hours=broker_offset_hours,
            )
        )
        if item.calendar_days:
            lines.append(f"      Calendar days: {', '.join(str(day) for day in item.calendar_days)}")
        lines.append(f"      Inputs: {', '.join(item.required_inputs) or 'n/a'}")
        lines.append(f"      Research family: {item.research_family}; live-ready: {item.live_ready}")
        for note in item.notes:
            lines.append(f"      Caveat: {note}")
    return "\n".join(lines)


def format_shared_filter_policy(
    policy: SharedFilterPolicy = DEFAULT_SHARED_FILTER_POLICY,
) -> str:
    lines = [
        "Shared EA filters (attached to every pair agent)",
        f"  {VALIDATION_NOTE}",
        f"  Spread/ATR: elevated {policy.max_spread_atr_ratio_elevated:.2f}, extreme {policy.max_spread_atr_ratio_extreme:.2f}",
        f"  ATR percentile: dead below {policy.min_atr_percentile:.1f}, spike above {policy.max_atr_percentile:.1f}",
        (
            "  High-impact news blackout: "
            f"-{policy.high_impact_blackout_before_minutes}/+{policy.high_impact_blackout_after_minutes} min"
        ),
        f"  Max trades per day per setup: {policy.max_trades_per_day_per_setup}",
        (
            "  Daily loss / max drawdown caps: "
            f"{policy.daily_loss_percent_cap:.1f}% / {policy.max_overall_drawdown_percent:.1f}%"
        ),
        f"  Friday early close: no new entries at/after {policy.friday_no_new_entries_after_utc_hour:02d}:00 UTC",
        (
            "  Break-even / partial: "
            f"+{policy.breakeven_at_r:g}R / +{policy.partial_at_r:g}R, {policy.partial_fraction:.0%}"
        ),
        "  Runtime bindings:",
    ]
    for binding in policy.runtime_bindings:
        state = "enforced" if binding.enforced else "opt-in"
        lines.append(f"    - {binding.name} [{state}] -> {binding.runtime_owner}: {binding.note}")
    return "\n".join(lines)
