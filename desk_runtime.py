from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from agent_debate import DebateVerdict, compute_dynamic_confluence, debate_signal
from desk_agents import (
    PAIR_CURRENCIES,
    CalendarEvent,
    Challenge,
    ChallengeAgent,
    FinanceCalendarAgent,
    NewsItem,
    NewsResearchAgent,
    PairAnalysis,
    PairResearchAgent,
    ScenarioAgent,
    SimulationResult,
    news_mentions_currency,
    relevant_high_impact_events,
)
from desk_backtest import (
    BacktestCosts,
    PortfolioInstrument,
    format_portfolio_validation_report,
    format_validation_report,
    run_portfolio_validation,
    run_strategy_validation,
)
from desk_blocked_trades import BlockedTradeStore
from desk_edge_decay import (
    DEFAULT_STATE_FILENAME,
    STATUS_DECAYED,
    EdgeAssessment,
    EdgeDecayMonitor,
    assess_edge,
    edge_outcomes,
    normalize_mode,
)
from desk_evidence import DemoForwardGate, analyze_evidence, format_evidence_report
from desk_exit_manager import (
    ExitAction,
    ExitContext,
    ExitPolicy,
    PositionView,
    decide_exit,
    prioritize,
)
from desk_hypothesis_engine import (
    SIGNAL_WAIT,
    HypothesisContext,
    atr_from_bars,
)
from desk_journal import DemoTradeJournal, TradeMemoryReview
from desk_kill_switch import PortfolioKillSwitch
from desk_kronos import KronosAdapter
from desk_learned_setups import LearnedSetupsStore, record_trade_as_learned_setup
from desk_learning import TradePathMetrics, TradeTick, analyze_trade_path
from desk_llm_debate import DebateContext, LLMDebateEngine, LLMDebateResult
from desk_market_state import (
    build_thesis,
    classify_regime,
    currency_exposure,
    regime_strategy_map,
    session_state,
)
from desk_news_sources import NewsAggregator
from desk_order_result import parse_gateway_result
from desk_order_state import DemoOrderStateStore
from desk_paths import (
    STATE_PATH,
    STRATEGY_SELECTION_PATH,
    ensure_user_data_directory,
    migrate_legacy_state,
)
from desk_portfolio import (
    PortfolioRiskMetrics,
    PortfolioSnapshot,
    PositionInfo,
    analyze_portfolio,
    optimize_position_size,
)
from desk_projection import TradeProjection, project_trade
from desk_research_worker import ResearchWorker
from desk_risk import RiskGuard
from desk_setup_limits import DailySetupTradeCap
from desk_strategy import (
    BASELINE_STRATEGY,
    FAST_PERIOD,
    SLOW_PERIOD,
    STOP_ATR_MULTIPLIER,
    STRATEGY_CANDIDATES,
    STRATEGY_LABELS,
    STRATEGY_LIBRARY_VERSION,
)
from desk_strategy_playbook import (
    DEFAULT_SHARED_FILTER_POLICY,
    STATUS_NO_PLAYBOOK,
    atr_percentile_rank,
    evaluate_shared_filters,
    playbook_fields,
    symbol_playbook,
)
from local_llm_advisor import LocalLLMAdvisory, LocalLLMReviewer
from local_llm_trader import LLMTradeDecision, LocalLLMTrader, TraderContext
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    DemoDeal,
    MT5DemoGateway,
    PairSnapshot,
)
from strategy_selection import (
    StrategyCandidateScore,
    StrategyRecommendation,
    StrategySelectionStore,
    rank_strategy_candidates,
)


@dataclass(frozen=True)
class StrategyLabResult:
    symbol: str
    report_text: str
    report: object
    candles: tuple
    tick_size: float = 0.0
    tick_value: float = 0.0
    volume_min: float = 0.0
    volume_max: float = 0.0
    volume_step: float = 0.0
    starting_equity: float = 10_000.0
    risk_percent: float = 0.25
    reward_risk: float = 2.0


@dataclass(frozen=True)
class StrategySweepResult:
    symbol: str
    scores: tuple[StrategyCandidateScore, ...] = ()
    best_strategy_id: str | None = None
    reports: tuple = ()
    recommendation: StrategyRecommendation | None = None
    report_text: str = ""
    latest_completed_bar: int | None = None


_NEWS_GATE_MODES = frozenset({"required", "deterministic", "off"})


def resolve_news_gate_mode(value: str | None = None) -> str:
    """Resolve the news gate mode, failing closed on unknown configuration.

    The library default is ``required`` (fail closed). The desktop app opts
    into ``deterministic`` — which needs no LLM or API key but still blocks
    high-impact event headlines — via ``FOREX_NEWS_GATE_MODE``. ``required``
    remains the governed demo-forward mode (LLM semantic gate + fail-closed
    feeds).
    """
    raw = (
        value
        if value is not None
        else os.environ.get("FOREX_NEWS_GATE_MODE", "")
    ).strip().lower()
    if not raw:
        return "required"
    if raw not in _NEWS_GATE_MODES:
        # An unrecognised setting must never relax a safety gate.
        return "required"
    return raw


def _sma_bias(candles: Sequence, *, fast: int = FAST_PERIOD, slow: int = SLOW_PERIOD) -> str:
    """Directional bias from the actual timeframe's closes, not H1 reused."""
    closes = [float(c.close) for c in candles if math.isfinite(float(c.close))]
    if len(closes) < slow:
        return "UNKNOWN"
    fast_mean = sum(closes[-fast:]) / fast
    slow_mean = sum(closes[-slow:]) / slow
    if fast_mean > slow_mean:
        return "UP"
    if fast_mean < slow_mean:
        return "DOWN"
    return "FLAT"


def latest_completed_bar_timestamp(
    candles: tuple,
    *,
    now: int | None = None,
    bar_seconds: int = 300,
) -> int | None:
    """Return the timestamp of the most recent *completed* M5 bar.

    With ``now=None`` the legacy behaviour (latest bar timestamp) is kept for
    backtest/Strategy Lab callers. When ``now`` is supplied, a bar only counts
    as completed once its full interval has elapsed; this prevents the daily
    strategy evaluation from scheduling off an in-progress candle.
    """
    if not candles:
        return None
    timestamps = [int(c.timestamp) for c in candles]
    if now is None:
        return max(timestamps)
    completed = [t for t in timestamps if t + bar_seconds <= now]
    return max(completed) if completed else None

SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")
MAX_OPEN_DESK_POSITIONS = 3


@dataclass(frozen=True)
class DeskLiveQuote:
    account: Any = None
    quotes: tuple = ()
    error: str | None = None


@dataclass(frozen=True)
class DeskPairQuote:
    symbol: str
    bid: float | None
    ask: float | None
    spread: float | None
    timestamp: int
    positions: tuple = ()


class DeskGateway(Protocol):
    def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot: ...

    def calculate_demo_volume(
        self,
        pair: PairSnapshot,
        equity: float,
        risk_percent: float,
        stop_distance: float,
    ) -> tuple[float | None, str]: ...

    def place_demo_buy(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
    ) -> str: ...

    def place_demo_sell(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
    ) -> str: ...

    def close_demo_position(self, ticket: int, symbol: str) -> str: ...


@runtime_checkable
class LiveOrderGateway(Protocol):
    def place_live_buy(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        live_authorized: bool,
        expected_account_login: int,
    ) -> str: ...

    def place_live_sell(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        live_authorized: bool,
        expected_account_login: int,
    ) -> str: ...

    def close_live_position(
        self,
        ticket: int,
        symbol: str,
        *,
        live_authorized: bool,
        expected_account_login: int,
    ) -> str: ...


@runtime_checkable
class HistoricalDataGateway(Protocol):
    def read_backtest_pair(self, requested: str, count: int = 50_000) -> PairSnapshot: ...


@runtime_checkable
class DemoHistoryGateway(Protocol):
    def read_demo_deals(self, days: int = 30) -> tuple[tuple[DemoDeal, ...], str]: ...


@runtime_checkable
class LiveHistoryGateway(Protocol):
    def read_live_deals(
        self,
        days: int = 30,
        *,
        expected_account_login: int | None,
    ) -> tuple[tuple[DemoDeal, ...], str]: ...


@runtime_checkable
class TradePathGateway(Protocol):
    def read_trade_ticks(
        self,
        symbol: str,
        opened_at_msc: int,
        closed_at_msc: int,
        *,
        expected_account_login: int,
    ) -> tuple[tuple[TradeTick, ...], str]: ...


class NewsProvider(Protocol):
    def fetch(self) -> tuple[list[NewsItem], str]: ...


class CalendarProvider(Protocol):
    def fetch(self) -> tuple[list[CalendarEvent], str]: ...


@dataclass(frozen=True)
class RiskStatus:
    allowed: bool
    message: str
    daily_stopped: bool
    overall_stopped: bool
    daily_floor: float
    overall_floor: float
    account_mismatch: bool = False
    close_required: bool = False


@dataclass(frozen=True)
class PairAgentReport:
    snapshot: PairSnapshot
    analysis: PairAnalysis
    challenge: Challenge
    simulation: SimulationResult
    matched_news: tuple[NewsItem, ...]
    lot_preview: float | None
    lot_note: str
    action: str
    memory_review: TradeMemoryReview | None = None
    trader_decision: LLMTradeDecision | None = None
    trade_projection: TradeProjection | None = None
    llm_advisory: LocalLLMAdvisory | None = None
    agent_verdict: DebateVerdict | None = None
    llm_debate: LLMDebateResult | None = None
    portfolio_sizing: object = None  # PositionSizingResult or None
    edge_decay: EdgeAssessment | None = None
    # Research-only catalog annotations; never runtime strategy ids.
    playbook_hypotheses: tuple[str, ...] = ()
    playbook_risk_filters: tuple[str, ...] = ()
    playbook_status: str = STATUS_NO_PLAYBOOK
    # Advisory research detector output, e.g. "eur_london_orb:BUY". These are
    # NOT order inputs and are never consulted by the entry/action chain.
    playbook_signals: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeskCycle:
    account: AccountSnapshot
    reports: tuple[PairAgentReport, ...]
    headlines: tuple[NewsItem, ...]
    news_status: str
    calendar_events: tuple[CalendarEvent, ...]
    calendar_status: str
    journal_status: str
    bot_status: str


class DailyLossGuard:
    def __init__(self, path: Path | None = None):
        self.path = STATE_PATH if path is None else path
        if path is None:
            ensure_user_data_directory()
            migrate_legacy_state(self.path)

    def _read(self) -> dict[str, object]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError):
            # Fail closed: a corrupt or unreadable state file blocks entries.
            return {
                "date": self._trading_date(),
                "starting_equity": 0.0,
                "overall_starting_equity": 0.0,
                "daily_stopped": True,
                "overall_stopped": True,
            }
        if not isinstance(data, dict):
            raise RuntimeError("Daily risk state file has an invalid shape.")
        return data

    def _write(self, data: dict[str, object]) -> None:
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
            temporary.replace(self.path)
        except OSError as error:
            raise RuntimeError(f"Could not persist daily risk state: {error}") from error

    @staticmethod
    def _trading_date() -> str:
        today = datetime.now(timezone.utc).date()
        if today.weekday() == 5:
            today -= timedelta(days=1)
        elif today.weekday() == 6:
            today -= timedelta(days=2)
        return today.isoformat()

    @staticmethod
    def _validate(
        equity: float,
        max_daily_loss_percent: float,
        max_overall_loss_percent: float,
    ) -> None:
        if (
            not math.isfinite(equity)
            or not math.isfinite(max_daily_loss_percent)
            or not math.isfinite(max_overall_loss_percent)
            or equity <= 0
            or not 0 < max_daily_loss_percent <= 5
            or not 0 < max_overall_loss_percent <= 10
        ):
            raise ValueError(
                "Equity must be positive; daily loss must be at most 5% and "
                "overall loss at most 10%."
            )

    def evaluate(
        self,
        equity: float,
        max_daily_loss_percent: float,
        max_overall_loss_percent: float,
        account_id: int | None,
    ) -> RiskStatus:
        self._validate(equity, max_daily_loss_percent, max_overall_loss_percent)
        today = self._trading_date()
        state = self._read()
        stored_account_id = state.get("account_id")
        if (
            account_id is not None
            and isinstance(stored_account_id, int)
            and stored_account_id != account_id
        ):
            return RiskStatus(
                False,
                "Saved risk baseline belongs to a different MT5 account; reset it manually.",
                bool(state.get("daily_stopped", False)),
                bool(state.get("overall_stopped", False)),
                0.0,
                0.0,
                account_mismatch=True,
            )

        changed = False
        if state.get("date") != today:
            state["date"] = today
            state["starting_equity"] = equity
            state["daily_stopped"] = False
            changed = True
        elif not isinstance(state.get("starting_equity"), (int, float)):
            state["starting_equity"] = equity
            changed = True
        if "overall_starting_equity" not in state:
            state["overall_starting_equity"] = equity
            state["overall_stopped"] = False
            changed = True
        if account_id is not None and stored_account_id != account_id:
            state["account_id"] = account_id
            changed = True

        daily_start = state.get("starting_equity")
        overall_start = state.get("overall_starting_equity")
        if (
            not isinstance(daily_start, (int, float))
            or daily_start <= 0
            or not isinstance(overall_start, (int, float))
            or overall_start <= 0
        ):
            return RiskStatus(
                False,
                "Saved equity baseline is invalid; refusing new orders.",
                daily_stopped=True,
                overall_stopped=True,
                daily_floor=0.0,
                overall_floor=0.0,
            )

        daily_floor = float(daily_start) * (1 - max_daily_loss_percent / 100)
        overall_floor = float(overall_start) * (1 - max_overall_loss_percent / 100)
        daily_stopped = bool(state.get("daily_stopped", False))
        overall_stopped = bool(state.get("overall_stopped", False))
        if equity <= daily_floor and not daily_stopped:
            daily_stopped = True
            state["daily_stopped"] = True
            changed = True
        if equity <= overall_floor and not overall_stopped:
            overall_stopped = True
            state["overall_stopped"] = True
            changed = True
        if changed:
            self._write(state)

        close_required = equity <= daily_floor or equity <= overall_floor
        reasons = []
        if daily_stopped:
            reasons.append(
                f"Daily loss limit reached; entries stopped until the next UTC trading day "
                f"(equity floor {daily_floor:.2f})."
            )
        if overall_stopped:
            reasons.append(
                f"Overall entries stopped until you reset the baseline "
                f"(equity floor {overall_floor:.2f})."
            )
        if not reasons:
            reasons.append(
                f"Equity guards active: daily floor {daily_floor:.2f}, "
                f"overall floor {overall_floor:.2f}."
            )
        return RiskStatus(
            allowed=not daily_stopped and not overall_stopped,
            message=" ".join(reasons),
            daily_stopped=daily_stopped,
            overall_stopped=overall_stopped,
            daily_floor=daily_floor,
            overall_floor=overall_floor,
            close_required=close_required,
        )

    def reset_overall_baseline(self, equity: float, account_id: int | None) -> str:
        if not math.isfinite(equity) or equity <= 0:
            raise ValueError("Current account equity must be positive.")
        state = self._read()
        account_changed = (
            account_id is not None
            and isinstance(state.get("account_id"), int)
            and state["account_id"] != account_id
        )
        state["overall_starting_equity"] = equity
        state["overall_stopped"] = False
        state["account_id"] = account_id
        if account_changed:
            state["date"] = self._trading_date()
            state["starting_equity"] = equity
            state["daily_stopped"] = False
        self._write(state)
        return (
            f"Overall equity baseline reset to {equity:.2f}. "
            "Stop automation, then deliberately start it again to enable entries."
        )

    def allowed(
        self,
        equity: float,
        max_daily_loss_percent: float,
        max_overall_loss_percent: float = 10,
        account_id: int | None = None,
    ) -> tuple[bool, str]:
        status = self.evaluate(
            equity,
            max_daily_loss_percent,
            max_overall_loss_percent,
            account_id,
        )
        return status.allowed, status.message

class DeskAgentCoordinator:
    def __init__(
        self,
        gateway: DeskGateway | None = None,
        news_agent: NewsProvider | None = None,
        calendar_agent: CalendarProvider | None = None,
        journal: DemoTradeJournal | None = None,
        state_path: Path | None = None,
        kill_switch_path: Path | None = None,
        enable_kronos: bool | None = None,
        kronos_adapter: KronosAdapter | None = None,
        strategy_selection_path: Path | None = None,
        local_llm_reviewer: LocalLLMReviewer | None = None,
        local_llm_trader: LocalLLMTrader | None = None,
        news_gate_mode: str | None = None,
        enable_exit_management: bool = False,
        enforce_demo_forward_gate: bool = False,
        demo_forward_config: Mapping[str, object] | None = None,
        enable_llm_debate: bool = False,
        enable_portfolio_sizing: bool = False,
        enable_multi_source_news: bool = False,
        enable_research_worker: bool = False,
        research_proposals_dir: Path | None = None,
        enable_edge_decay: bool = False,
        edge_decay_mode: str = "review",
        edge_decay_state_path: Path | None = None,
        enable_regime_strategy: bool = False,
        enforce_session_gate: bool = False,
        enforce_shared_filters: bool = False,
        enable_playbook_signals: bool = False,
    ):
        self.gateway = gateway or MT5DemoGateway()
        # Kronos is research-only commentary. The model is loaded lazily on
        # the first advisory request, never at coordinator construction.
        if enable_kronos is None:
            enable_kronos = os.environ.get(
                "FOREX_ENABLE_KRONOS", ""
            ).strip().lower() in {"1", "true", "yes", "on"}
        self.kronos_enabled = bool(enable_kronos)
        self.kronos_adapter = kronos_adapter
        self.news_agent = news_agent or NewsResearchAgent()
        self.calendar_agent = calendar_agent or FinanceCalendarAgent()
        self.journal = journal or DemoTradeJournal()
        # Each individual pair agent owns its own research playbook and the
        # shared filter policy. Playbook ids are annotations, not selectable
        # runtime strategy ids.
        self.shared_filter_policy = DEFAULT_SHARED_FILTER_POLICY
        self.shared_filters_enabled = bool(enforce_shared_filters)
        # Opt-in ADVISORY annotation only. Research detector signals are
        # attached to PairAgentReport so they are visible, but they are never
        # consulted by the entry/action chain and never reach _place_order().
        self.playbook_signals_enabled = bool(enable_playbook_signals)
        self.strategy_playbooks = {
            symbol: symbol_playbook(symbol) for symbol in SYMBOLS
        }
        self.pair_agents = {
            symbol: PairResearchAgent(
                symbol,
                playbook=playbook,
                shared_filter_policy=self.shared_filter_policy,
            )
            for symbol, playbook in self.strategy_playbooks.items()
        }
        self.news_gate_mode = resolve_news_gate_mode(news_gate_mode)
        self.challenge_agent = ChallengeAgent(
            local_llm_reviewer=local_llm_reviewer,
            blocked_trades_store=BlockedTradeStore.load(),
            news_gate_mode=self.news_gate_mode,
        )
        self.scenario_agent = ScenarioAgent()
        self.daily_guard = DailyLossGuard(state_path)
        if kill_switch_path is None and state_path is not None:
            kill_switch_path = state_path.with_name("portfolio_kill_switch.json")
        self.portfolio_kill_switch = PortfolioKillSwitch(kill_switch_path)
        self.local_llm_reviewer = local_llm_reviewer or LocalLLMReviewer()
        self.local_llm_trader = local_llm_trader
        self.learned_setups = LearnedSetupsStore.load()
        self.blocked_trades = self.challenge_agent.blocked_trades_store
        self._risk_guard = RiskGuard(
            max_risk_percent=1.0,
            max_daily_loss_percent=2.0,
            max_overall_loss_percent=10.0,
            max_open_positions=MAX_OPEN_DESK_POSITIONS,
            min_free_margin_percent=20.0,
            # The old 5% count-based cap made any two USD pairs impossible
            # (all four desk symbols share USD). Real currency netting lives
            # in desk_market_state.currency_exposure instead.
            max_correlated_exposure_percent=0.0,
        )
        self.order_state = DemoOrderStateStore(self.journal.path)
        self._orders_attempted_bars: set[tuple[str, int]] = set()
        self._signal_log: dict[str, tuple[str, str]] = {}

        # --- Wired capability layer ------------------------------------ #
        # Strategy selection used to exist only as a standalone store; the
        # live coordinator never instantiated it, so the GUI's Strategy Lab
        # calls raised AttributeError and every cycle silently used the
        # baseline strategy.
        if strategy_selection_path is None and state_path is not None:
            strategy_selection_path = state_path.with_name("strategy_selection.json")
        self.strategy_selection = StrategySelectionStore(
            strategy_selection_path or STRATEGY_SELECTION_PATH
        )
        self.exit_management_enabled = bool(enable_exit_management)
        self.exit_policy = ExitPolicy()
        self.demo_forward_enforced = bool(enforce_demo_forward_gate)
        self.demo_forward_config: dict[str, object] = dict(
            demo_forward_config or self._default_demo_forward_config()
        )
        self._demo_forward_starting_equity: float | None = None

        state_root = state_path.parent if state_path is not None else STATE_PATH.parent
        try:
            state_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            state_root = STATE_PATH.parent
        self.order_state = self._safe_construct(
            DemoOrderStateStore, state_root / "desk_order_state.sqlite3"
        )
        # Opt-in durable per-setup daily cap. If construction fails, the
        # shared-filter gate blocks new entries rather than bypassing the cap.
        self.daily_setup_trade_cap = (
            self._safe_construct(
                DailySetupTradeCap,
                state_root / "daily_setup_trade_counts.sqlite3",
            )
            if self.shared_filters_enabled
            else None
        )
        self.demo_forward_gate = self._safe_construct(
            DemoForwardGate, state_root / "demo_forward_gate.json",
            frozen_config=self.demo_forward_config,
        )

        # --- Agentic capability layer (LLM debate, portfolio, news, research) #
        # LLM multi-agent debate: real language-based reasoning with four
        # specialist agents (analyst, risk manager, strategist, coordinator).
        # Advisory-only — deterministic RiskGuard remains the hard floor.
        self.llm_debate_enabled = bool(enable_llm_debate)
        self.llm_debate_engine: LLMDebateEngine | None = None
        if self.llm_debate_enabled:
            try:
                self.llm_debate_engine = LLMDebateEngine(
                    reviewer=self.local_llm_reviewer,
                    enabled=self.local_llm_reviewer.enabled,
                )
            except Exception:
                self.llm_debate_engine = None

        # Portfolio-level risk optimization: VaR, Kelly, correlation-aware sizing.
        # Reduces per-trade risk when portfolio risk is elevated; never increases
        # above the base risk_percent.
        self.portfolio_sizing_enabled = bool(enable_portfolio_sizing)
        self._last_portfolio_metrics: PortfolioRiskMetrics | None = None

        # Multi-source news aggregation: RSS feeds + Finnhub + central bank
        # calendar. Enriches the existing news gate with broader context.
        self.multi_source_news_enabled = bool(enable_multi_source_news)
        self._news_aggregator: NewsAggregator | None = None
        if self.multi_source_news_enabled:
            try:
                self._news_aggregator = NewsAggregator(
                    llm_reviewer=self.local_llm_reviewer,
                )
            except Exception:
                self._news_aggregator = None

        # Bounded self-improvement: the research worker generates parameter
        # proposals from realized trade outcomes, validates them offline, and
        # queues them for human review. It never auto-promotes or edits live
        # config. The coordinator triggers a research cycle after enough new
        # trades have closed.
        self.research_worker_enabled = bool(enable_research_worker)
        self._research_worker: ResearchWorker | None = None
        if self.research_worker_enabled:
            proposals_dir = research_proposals_dir or (state_root / "research_proposals")
            try:
                proposals_dir.mkdir(parents=True, exist_ok=True)
                self._research_worker = ResearchWorker(proposals_dir)
            except Exception:
                self._research_worker = None
        self._research_last_trade_count = 0
        self._research_min_new_trades = 10  # trigger after 10 new closed trades

        # --- Edge decay + regime/session wiring --------------------------- #
        # Realized-edge monitoring is opt-in. It is a NEW-ENTRY gate only:
        # position management, exits and all existing guards keep running.
        # `review` (default) reports without blocking; `enforce` blocks new
        # entries while a sticky, human-resettable demotion is latched.
        self.edge_decay_enabled = bool(enable_edge_decay)
        self.edge_decay_mode = normalize_mode(edge_decay_mode)
        decay_path = (
            edge_decay_state_path or state_root / DEFAULT_STATE_FILENAME
        )
        self.edge_decay_monitor: EdgeDecayMonitor | None = (
            self._safe_construct(
                EdgeDecayMonitor, decay_path, mode=self.edge_decay_mode
            )
            if self.edge_decay_enabled
            else None
        )
        self._edge_decay_assessment: EdgeAssessment | None = None
        self._edge_decay_next_check = 0.0
        self.edge_decay_check_interval = 300.0  # seconds; journal is expensive

        # Both of these are opt-in behaviour changes. Regime selection can
        # only *constrain* the governed demo strategy; live accounts are
        # never overridden. The session gate only stops NEW entries.
        self.regime_strategy_enabled = bool(enable_regime_strategy)
        self.session_gate_enabled = bool(enforce_session_gate)

    @staticmethod
    def _safe_construct(factory, *args, **kwargs):
        """Construct an optional persisted helper without breaking startup."""
        try:
            return factory(*args, **kwargs)
        except Exception:
            return None

    @staticmethod
    def _default_demo_forward_config() -> dict[str, object]:
        """Frozen configuration whose hash anchors demo-forward governance."""
        return {
            "strategy_version": STRATEGY_LIBRARY_VERSION,
            "fast_period": FAST_PERIOD,
            "slow_period": SLOW_PERIOD,
            "atr_period": 14,
            "stop_atr_multiplier": STOP_ATR_MULTIPLIER,
            "max_open_positions": MAX_OPEN_DESK_POSITIONS,
            "reward_risk_bounds": (1.0, 5.0),
            "risk_percent_bounds": (0.0, 1.0),
        }

    def run_backtest(
        self,
        symbol: str,
        *,
        reward_risk: float,
        costs: BacktestCosts,
        bars: int = 50_000,
        starting_equity: float = 10_000,
        risk_percent: float = 0.25,
        daily_loss_percent: float = 5,
        overall_loss_percent: float = 10,
    ) -> str:
        if not isinstance(self.gateway, HistoricalDataGateway):
            raise RuntimeError("The configured MT5 gateway cannot load historical bars.")
        if symbol == "PORTFOLIO":
            instruments = []
            for portfolio_symbol in SYMBOLS:
                pair = self.gateway.read_backtest_pair(portfolio_symbol, bars)
                if pair.error:
                    raise RuntimeError(
                        f"{portfolio_symbol} history unavailable: {pair.error}"
                    )
                instruments.append(
                    PortfolioInstrument(
                        symbol=pair.requested_symbol,
                        daily=pair.candles_by_timeframe.get("D1", ()),
                        h4=pair.candles_by_timeframe.get("H4", ()),
                        h1=pair.candles_by_timeframe.get("H1", ()),
                        m30=pair.candles_by_timeframe.get("M30", ()),
                        m15=pair.candles_by_timeframe.get("M15", ()),
                        m5=pair.candles_by_timeframe.get("M5", ()),
                        point=float(pair.point or 0),
                        tick_size=float(pair.tick_size or 0),
                        tick_value=float(pair.tick_value or 0),
                    )
                )
            report = run_portfolio_validation(
                instruments,
                reward_risk=reward_risk,
                costs=costs,
                starting_equity=starting_equity,
                risk_percent=risk_percent,
                max_open_positions=MAX_OPEN_DESK_POSITIONS,
                daily_loss_percent=daily_loss_percent,
                overall_loss_percent=overall_loss_percent,
            )
            return format_portfolio_validation_report(report)

        pair = self.gateway.read_backtest_pair(symbol, bars)
        if pair.error:
            raise RuntimeError(pair.error)
        report = run_strategy_validation(
            pair.requested_symbol,
            pair.candles_by_timeframe.get("D1", ()),
            pair.candles_by_timeframe.get("H4", ()),
            pair.candles_by_timeframe.get("H1", ()),
            pair.candles_by_timeframe.get("M30", ()),
            pair.candles_by_timeframe.get("M15", ()),
            pair.candles_by_timeframe.get("M5", ()),
            point=float(pair.point or 0),
            tick_size=float(pair.tick_size or 0),
            tick_value=float(pair.tick_value or 0),
            reward_risk=reward_risk,
            costs=costs,
        )
        return format_validation_report(report)

    def reset_overall_baseline(
        self,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
    ) -> str:
        broker = self.gateway.read_snapshot(SYMBOLS)
        if broker.account is None or not (
            broker.account.is_demo
            or (
                broker.account.is_real
                and allow_live_orders
                and broker.account.login is not None
                and expected_account_login is not None
            )
        ):
            raise RuntimeError("Overall baseline requires an authorized connected account.")
        if (
            expected_account_login is not None
            and broker.account.login != expected_account_login
        ):
            raise RuntimeError("MT5 account changed; the overall baseline was not reset.")
        return self.daily_guard.reset_overall_baseline(
            broker.account.equity,
            broker.account.login,
        )

    def _reconcile_unresolved_order_attempts(
        self,
        broker: BrokerSnapshot,
        deals: Sequence[DemoDeal],
    ) -> str:
        """Resolve durable pre-submit records from fresh broker evidence only."""
        unresolved = self.order_state.unresolved_order_attempts()
        if not unresolved:
            return ""
        account_login = broker.account.login if broker.account is not None else None
        reconciled = 0
        for record in unresolved:
            def is_matching_entry(deal: DemoDeal) -> bool:
                # A current position alone is ambiguous: it can pre-date a crash.
                # Require a fresh, account-bound entry deal with matching economics.
                timestamp = deal.timestamp / 1000 if deal.timestamp > 100_000_000_000 else deal.timestamp
                return (
                    account_login is not None
                    and deal.account_login == account_login
                    and deal.symbol == record.symbol
                    and deal.side == record.side
                    and deal.entry.upper() in {"IN", "ENTRY_IN"}
                    and deal.order_ticket > 0
                    and timestamp >= record.order_attempted_at - 5
                    and abs(deal.volume - record.volume) <= 1e-9
                )

            deal = next((item for item in deals if is_matching_entry(item)), None)
            if deal is not None:
                self.order_state.mark_order_filled(
                    symbol=record.symbol,
                    closed_bar_timestamp=record.closed_bar_timestamp,
                    broker_ticket=deal.order_ticket,
                    magic_number=DESK_MAGIC,
                    comment="Reconciled from a fresh, matching broker entry deal.",
                )
                reconciled += 1
            elif record.state == "submitted":
                self.order_state.mark_order_unknown(
                    symbol=record.symbol,
                    closed_bar_timestamp=record.closed_bar_timestamp,
                    reason="Submitted attempt has no matching broker position or entry deal.",
                )
        remaining = len(self.order_state.unresolved_order_attempts())
        if remaining:
            return f"{remaining} durable order attempt(s) remain unresolved."
        return f"{reconciled} durable order attempt(s) reconciled."

    def reset_portfolio_kill_switch(
        self,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
    ) -> str:
        """Reset only after a fresh, identity-checked broker snapshot."""
        broker = self.gateway.read_snapshot(SYMBOLS)
        account = broker.account
        if account is None or account.login is None:
            raise RuntimeError("Kill-switch reset requires a verified connected account.")
        if expected_account_login is None or account.login != expected_account_login:
            raise RuntimeError("MT5 account changed; the kill-switch was not reset.")
        if account.is_real and not allow_live_orders:
            raise RuntimeError("Live-account kill-switch reset requires current live authorization.")
        if not (account.is_demo or account.is_real):
            raise RuntimeError("This MT5 account mode is not eligible for a kill-switch reset.")
        unresolved = self.order_state.unresolved_order_attempts()
        if unresolved:
            raise RuntimeError(
                "Kill-switch reset refused: unresolved order attempts require broker reconciliation first."
            )
        self.portfolio_kill_switch.reset()
        return "Portfolio kill-switch reset for the verified account. Start automation manually when ready."
    # -- Strategy selection ------------------------------------------------ #

    def selected_strategy(
        self,
        symbol: str,
        *,
        account_login: int | None = None,
        is_live: bool = False,
        regime: str | None = None,
    ) -> str:
        """Return the governed strategy for this symbol/account.

        Live accounts fall back to the baseline unless a strategy was
        explicitly approved for that exact account login. Unknown or corrupt
        selection state also falls back to the baseline (fail closed).

        With ``FOREX_REGIME_STRATEGY=1`` a *demo* account's governed strategy
        is constrained to the whitelist from ``regime_strategy_map``. A
        governed non-baseline strategy is kept when the whitelist allows it;
        otherwise the whitelist's first approved strategy is used. The
        baseline is the "no explicit preference" default, so a known regime
        selects its preferred strategy instead of leaving the feature inert.
        This can only replace a selection with another approved library
        strategy; it never invents one and never weakens live-account
        governance. An UNKNOWN regime carries no information, so no override
        is applied. A store error always fails closed to the baseline.
        """
        try:
            if is_live:
                governed = (
                    self.strategy_selection.live_strategy(symbol, account_login)
                    or BASELINE_STRATEGY
                )
            else:
                governed = self.strategy_selection.demo_strategy(
                    symbol, account_login
                )
        except (RuntimeError, ValueError, OSError):
            return BASELINE_STRATEGY

        if (
            not self.regime_strategy_enabled
            or is_live
            or not regime
            or str(regime).upper() == "UNKNOWN"
        ):
            return governed
        allowed = tuple(
            candidate
            for candidate in regime_strategy_map(str(regime))
            if candidate in STRATEGY_CANDIDATES
        )
        if not allowed:
            return BASELINE_STRATEGY
        if governed == BASELINE_STRATEGY:
            return allowed[0]
        return governed if governed in allowed else allowed[0]

    def run_strategy_lab(
        self,
        symbol: str,
        *,
        reward_risk: float,
        costs: BacktestCosts,
        bars: int = 50_000,
        starting_equity: float = 10_000,
        risk_percent: float = 0.25,
        strategy_id: str | None = None,
    ) -> StrategyLabResult:
        """Run one walk-forward validation and return everything the UI needs."""
        if not isinstance(self.gateway, HistoricalDataGateway):
            raise RuntimeError("The configured MT5 gateway cannot load historical bars.")
        pair = self.gateway.read_backtest_pair(symbol, bars)
        if pair.error:
            raise RuntimeError(pair.error)
        tf = pair.candles_by_timeframe
        report = run_strategy_validation(
            pair.requested_symbol,
            tf.get("D1", ()),
            tf.get("H4", ()),
            tf.get("H1", ()),
            tf.get("M30", ()),
            tf.get("M15", ()),
            tf.get("M5", ()),
            point=float(pair.point or 0),
            tick_size=float(pair.tick_size or 0),
            tick_value=float(pair.tick_value or 0),
            reward_risk=reward_risk,
            costs=costs,
            strategy_id=strategy_id or BASELINE_STRATEGY,
        )
        return StrategyLabResult(
            symbol=symbol,
            report_text=format_validation_report(report),
            report=report,
            candles=tuple(tf.get("M5", ())),
            tick_size=float(pair.tick_size or 0),
            tick_value=float(pair.tick_value or 0),
            volume_min=float(pair.volume_min or 0),
            volume_max=float(pair.volume_max or 0),
            volume_step=float(pair.volume_step or 0),
            starting_equity=starting_equity,
            risk_percent=risk_percent,
            reward_risk=reward_risk,
        )

    def _realized_strategy_feedback(
        self, account_login: int
    ) -> dict[tuple[str, str], tuple[float, ...]]:
        """Realized R outcomes scoped to account, symbol and strategy version.

        Stale strategy-library versions are excluded so a code change cannot
        silently carry old evidence into a new ranking.
        """
        try:
            learning = self.journal.learning_report(100, account_login=account_login)
        except (OSError, sqlite3.Error, ValueError, AttributeError):
            return {}
        feedback: dict[tuple[str, str], tuple[float, ...]] = {}
        for trade in getattr(learning, "recent_trades", ()) or ():
            if getattr(trade, "account_login", None) != account_login:
                continue
            raw_context = getattr(trade, "decision_context", None)
            if not isinstance(raw_context, str) or not raw_context:
                continue
            try:
                context = json.loads(raw_context)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(context, dict):
                continue
            # Accept the legacy version string that older journal entries
            # used, but never mix versions within one ranking.
            version = str(context.get("strategy_version", ""))
            if version not in {
                STRATEGY_LIBRARY_VERSION,
                "mtf-h4-h1-m30-m15-m5-v2",
            }:
                continue
            strategy_id = context.get("strategy_id")
            symbol = getattr(trade, "symbol", None)
            net_r = getattr(trade, "actual_net_r", None)
            if (
                strategy_id not in STRATEGY_CANDIDATES
                or not symbol
                or net_r is None
                or not math.isfinite(float(net_r))
            ):
                continue
            key = (str(symbol), str(strategy_id))
            feedback[key] = feedback.get(key, ()) + (float(net_r),)
        return feedback

    def run_strategy_sweep(
        self,
        symbol: str,
        *,
        reward_risk: float,
        costs: BacktestCosts,
        bars: int = 50_000,
        starting_equity: float = 10_000,
        risk_percent: float = 0.25,
        account_login: int | None = None,
        auto_select_demo: bool = False,
        allow_llm_review: bool = True,
    ) -> StrategySweepResult:
        """Compare every fixed candidate, persist the evaluation, and rank them."""
        if not isinstance(self.gateway, HistoricalDataGateway):
            raise RuntimeError("The configured MT5 gateway cannot load historical bars.")
        pair = self.gateway.read_backtest_pair(symbol, bars)
        if pair.error:
            raise RuntimeError(pair.error)
        tf = pair.candles_by_timeframe
        reports = []
        for candidate_id in STRATEGY_CANDIDATES:
            reports.append(
                run_strategy_validation(
                    pair.requested_symbol,
                    tf.get("D1", ()),
                    tf.get("H4", ()),
                    tf.get("H1", ()),
                    tf.get("M30", ()),
                    tf.get("M15", ()),
                    tf.get("M5", ()),
                    point=float(pair.point or 0),
                    tick_size=float(pair.tick_size or 0),
                    tick_value=float(pair.tick_value or 0),
                    reward_risk=reward_risk,
                    costs=costs,
                    strategy_id=candidate_id,
                )
            )
        realized: dict[str, list[float]] = {}
        if account_login is not None:
            for (trade_symbol, strategy_id), outcomes in self._realized_strategy_feedback(
                account_login
            ).items():
                if trade_symbol in {symbol, pair.requested_symbol, pair.symbol}:
                    realized.setdefault(strategy_id, []).extend(outcomes)
        recommendation = rank_strategy_candidates(tuple(reports), realized)
        latest_bar = latest_completed_bar_timestamp(tuple(tf.get("M5", ())))

        lines = [
            f"Candidate evaluation for {symbol} ({len(reports)} fixed strategies).",
            "Holdout results are diagnostic only; walk-forward evidence selects the strategy.",
            f"Starting equity {starting_equity:,.2f}; risk {risk_percent:.2f}%; "
            f"reward/risk {reward_risk:g}.",
            "",
        ]
        for score in recommendation.scores:
            lines.append(
                f"{STRATEGY_LABELS.get(score.strategy_id, score.strategy_id):32s} "
                f"trades={score.trades:4d} net_R={score.net_r:+.2f} "
                f"exp={score.expectancy_r:+.3f}R maxDD={score.max_drawdown_r:.2f}R "
                f"holdout={score.holdout_net_r:+.2f}R "
                f"{'eligible' if score.eligible else 'not eligible'} — {score.reason}"
            )
        lines.append("")
        lines.append(
            f"Recommendation: {recommendation.strategy_id or 'none'} "
            f"— {recommendation.reason}"
        )

        if allow_llm_review and getattr(self.local_llm_reviewer, "enabled", False):
            try:
                candidates = [
                    {
                        "strategy_id": score.strategy_id,
                        "trades": score.trades,
                        "positive_folds": score.positive_folds,
                        "nonempty_folds": score.nonempty_folds,
                        "expectancy_r": score.expectancy_r,
                        "max_drawdown_r": score.max_drawdown_r,
                        "holdout_trades": score.holdout_trades,
                        "holdout_net_r": score.holdout_net_r,
                        "realized_trades": score.realized_trades,
                        "realized_net_r": score.realized_net_r,
                    }
                    for score in recommendation.scores
                ]
                advisory = self.local_llm_reviewer.review_strategy_evaluation(
                    symbol, candidates
                )
                if advisory is not None and advisory.available and advisory.summary:
                    lines.extend(
                        [
                            "",
                            "Local model shadow review (advisory only — it cannot change "
                            "the fixed ranking):",
                            advisory.summary,
                        ]
                    )
                    lines.append("Commentary is separate from the fixed ranking.")
            except Exception as error:
                lines.append(f"Local model shadow review unavailable: {type(error).__name__}.")

        if latest_bar is not None and latest_bar > 0:
            try:
                self.strategy_selection.record_evaluation(
                    symbol,
                    latest_bar,
                    recommendation,
                    account_login=account_login,
                    auto_select_demo=bool(auto_select_demo and account_login is not None),
                )
            except (RuntimeError, ValueError, OSError) as error:
                lines.append(f"Evaluation state was not persisted: {error}")

        return StrategySweepResult(
            symbol=symbol,
            scores=recommendation.scores,
            best_strategy_id=recommendation.strategy_id,
            reports=tuple(reports),
            recommendation=recommendation,
            report_text="\n".join(lines),
            latest_completed_bar=latest_bar,
        )

    # -- Evidence and demo-forward governance ------------------------------ #

    def _recent_performance(
        self, account_login: int | None
    ) -> tuple[float | None, float | None, int]:
        """Realized win rate, cumulative drawdown and closed-trade count."""
        try:
            learning = self.journal.learning_report(100, account_login=account_login)
        except (OSError, sqlite3.Error, ValueError, AttributeError):
            return None, None, 0
        outcomes = []
        for trade in getattr(learning, "recent_trades", ()) or ():
            value = getattr(trade, "actual_net_r", None)
            if value is None or not math.isfinite(float(value)):
                continue
            outcomes.append(float(value))
        if not outcomes:
            return None, None, 0
        wins = sum(1 for value in outcomes if value > 0)
        running = 0.0
        peak = 0.0
        worst = 0.0
        for value in outcomes:
            running += value
            peak = max(peak, running)
            worst = min(worst, running - peak)
        return wins / len(outcomes), worst, len(outcomes)

    def evaluate_evidence(
        self,
        *,
        account_login: int | None = None,
        trials: int = 1,
    ) -> str:
        """Statistical proof-of-edge report from realized journal outcomes."""
        try:
            learning = self.journal.learning_report(100, account_login=account_login)
        except (OSError, sqlite3.Error, ValueError, AttributeError) as error:
            return f"Evidence report unavailable: {error}"
        outcomes = []
        for trade in getattr(learning, "recent_trades", ()) or ():
            value = getattr(trade, "actual_net_r", None)
            if value is not None and math.isfinite(float(value)):
                outcomes.append(float(value))
        report = analyze_evidence(outcomes, trials=max(1, trials))
        return format_evidence_report(report)

    def demo_forward_decision(
        self,
        *,
        equity: float,
        closed_trades: int,
        config: Mapping[str, object] | None = None,
        unexplained_blocks: int = 0,
        kill_switch_trips: int = 0,
        gate_violations: int = 0,
        account_is_demo: bool = True,
    ):
        """Evaluate the enforced demo-forward gate (or an advisory-only one)."""
        if self.demo_forward_gate is None:
            return None
        if self._demo_forward_starting_equity is None:
            self._demo_forward_starting_equity = equity
        return self.demo_forward_gate.evaluate(
            account_is_demo=account_is_demo,
            equity=equity,
            starting_equity=self._demo_forward_starting_equity,
            closed_trades=closed_trades,
            config=dict(config or self.demo_forward_config),
            unexplained_blocks=unexplained_blocks,
            kill_switch_trips=kill_switch_trips,
            gate_violations=gate_violations,
        )

    # -- Active exit management -------------------------------------------- #

    def manage_open_positions(
        self,
        *,
        allow_live_orders: bool = False,
        now: int | None = None,
    ) -> tuple[str, ...]:
        """Apply breakeven / trailing / partial / time / invalidation exits.

        Reads a fresh broker snapshot, builds a thesis-aware exit context per
        position, and executes at most one action per position per cycle.
        Broker calls are only made for gateways that actually support them.
        """
        if not self.exit_management_enabled:
            return ()
        try:
            broker = self.gateway.read_snapshot(SYMBOLS)
        except Exception as error:
            return (f"Exit management skipped: broker snapshot failed ({error}).",)
        if broker.account is None:
            return ("Exit management skipped: no account snapshot.",)
        current = int(time.time()) if now is None else int(now)
        account = broker.account
        actions: list[str] = []
        all_views: list[PositionView] = []
        context_by_ticket: dict[int, ExitContext] = {}
        pair_by_ticket: dict[int, PairSnapshot] = {}
        for pair in broker.pairs:
            m5 = tuple(pair.candles_by_timeframe.get("M5", ())) or tuple(pair.candles)
            closes = tuple(float(c.close) for c in m5[-120:])
            highs = tuple(float(c.high) for c in m5[-120:])
            lows = tuple(float(c.low) for c in m5[-120:])
            regime = classify_regime(closes, highs, lows)
            for position in pair.positions:
                if position.magic != DESK_MAGIC:
                    continue
                entry = position.entry_price
                current_price = pair.bid if position.side == "BUY" else pair.ask
                if entry is None or current_price is None or entry <= 0:
                    continue
                view = PositionView(
                    ticket=int(position.ticket),
                    symbol=pair.symbol,
                    side=position.side,
                    volume=float(position.volume),
                    entry_price=float(entry),
                    current_price=float(current_price),
                    stop_loss=float(position.stop_loss) or None,
                    take_profit=float(position.take_profit) or None,
                    opened_at=int(position.opened_at or 0),
                    profit=float(position.profit),
                    magic=int(position.magic),
                )
                stop_distance = abs(float(entry) - float(position.stop_loss)) if (
                    float(position.stop_loss) > 0
                ) else abs(float(entry)) * 0.005
                stop_distance = max(stop_distance, float(pair.tick_size or 0.00001))
                context_by_ticket[view.ticket] = ExitContext(
                    now=current,
                    initial_stop_distance=stop_distance,
                    atr=regime.atr,
                    regime=regime.regime,
                    spread=pair.spread,
                    high_impact_event=False,
                    current_stop_is_breakeven=(
                        float(position.stop_loss) > 0
                        and abs(float(position.stop_loss) - float(entry)) < 1e-9
                    ),
                )
                all_views.append(view)
                pair_by_ticket[view.ticket] = pair

        exposure = currency_exposure(
            tuple((v.symbol, v.side, v.volume) for v in all_views)
        )
        decisions: list[ExitAction] = []
        for view in all_views:
            try:
                decisions.append(
                    decide_exit(view, context_by_ticket[view.ticket], self.exit_policy)
                )
            except Exception:
                continue
        for decision in prioritize(tuple(decisions)):
            if decision.kind == "NONE":
                continue
            pair = pair_by_ticket.get(decision.ticket)
            if pair is None:
                continue
            try:
                if decision.kind in {"CLOSE_FULL", "CLOSE_PARTIAL"}:
                    volume = decision.volume if decision.kind == "CLOSE_PARTIAL" else None
                    if account.is_real:
                        if not allow_live_orders or account.login is None:
                            actions.append(
                                f"BLOCKED: live exit for {decision.ticket} not authorized."
                            )
                            continue
                        close = getattr(self.gateway, "close_live_position", None)
                        if close is None:
                            actions.append(
                                f"BLOCKED: gateway cannot close live position {decision.ticket}."
                            )
                            continue
                        result = close(
                            decision.ticket,
                            pair.symbol,
                            volume=volume,
                            live_authorized=True,
                            expected_account_login=account.login,
                        )
                    else:
                        close = getattr(self.gateway, "close_demo_position", None)
                        if close is None:
                            continue
                        result = close(decision.ticket, pair.symbol, volume=volume)
                    actions.append(f"{decision.ticket} {decision.reason}: {result}")
                elif decision.kind == "MOVE_STOP":
                    modify = getattr(self.gateway, "modify_position_sl_tp", None)
                    if modify is None:
                        continue
                    kwargs: dict[str, Any] = {"stop_loss": decision.new_stop}
                    if account.is_real:
                        if not allow_live_orders or account.login is None:
                            actions.append(
                                f"BLOCKED: live stop change for {decision.ticket} not authorized."
                            )
                            continue
                        live_modify = getattr(
                            self.gateway, "modify_live_position_sl_tp", None
                        )
                        if live_modify is None:
                            continue
                        result = live_modify(
                            decision.ticket,
                            pair.symbol,
                            live_authorized=True,
                            expected_account_login=account.login,
                            **kwargs,
                        )
                    else:
                        result = modify(decision.ticket, pair.symbol, **kwargs)
                    actions.append(f"{decision.ticket} {decision.reason}: {result}")
                else:
                    actions.append(
                        f"{decision.ticket} {decision.kind} deferred: {decision.reason}"
                    )
            except Exception as error:
                actions.append(
                    f"{decision.ticket} exit action failed ({type(error).__name__}): {error}"
                )
        if exposure.largest_bucket is not None and abs(
            exposure.largest_bucket_value
        ) > 2.0:
            actions.append(
                f"Correlation warning: {exposure.largest_bucket} net exposure "
                f"{exposure.largest_bucket_value:+.2f} lots."
            )
        return tuple(actions)

    @staticmethod
    def _matching_news(symbol: str, headlines: Sequence[NewsItem]) -> tuple[NewsItem, ...]:
        currencies = PAIR_CURRENCIES.get(symbol, ())
        now = int(time.time())
        matches = []
        for item in headlines:
            if not 0 <= now - item.timestamp <= 24 * 60 * 60:
                continue
            searchable = f"{item.headline} {item.summary}"
            if any(news_mentions_currency(searchable, currency) for currency in currencies):
                matches.append(item)
        return tuple(matches[:8])

    # -- LLM multi-agent debate (advisory layer) --------------------------- #

    def _run_llm_debate(
        self,
        *,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        challenge: Challenge,
        regime: object,
        thesis: object,
        session: object,
        exposure: object,
        memory_review: TradeMemoryReview | None,
        matched_news: Sequence[NewsItem],
        risk_check: object | None,
        recent_win_rate: float | None,
        recent_drawdown_r: float | None,
        reward_risk: float,
    ) -> LLMDebateResult | None:
        """Run the LLM multi-agent debate for advisory written reasoning.

        This is purely advisory: the deterministic RiskGuard, challenger, and
        agent debate remain the hard floor for execution. The LLM debate adds
        professional-quality written reasoning that is logged and displayed.
        """
        if self.llm_debate_engine is None:
            return None
        if analysis.signal not in {"BUY", "SELL"}:
            return None
        try:
            context = DebateContext(
                symbol=pair.requested_symbol,
                signal=analysis.signal,
                strategy_id=analysis.strategy_id,
                regime=f"{regime.regime} bias={regime.bias} conf={regime.confidence:.0f}%",
                session=f"{session.session} ({'liquid' if session.is_liquid else 'thin'})",
                confluence=analysis.confluence_score or 0.0,
                risk_ok=bool(challenge.approved and risk_check is not None and not risk_check.blocked),
                risk_reason="; ".join(challenge.reasons) if challenge.reasons else "",
                stop_distance=analysis.stop_distance,
                reward_risk=reward_risk,
                thesis=thesis.thesis,
                invalidation="; ".join(thesis.invalidation),
                h1_bias=_sma_bias(pair.candles_by_timeframe.get("H1", ())),
                m15_bias=_sma_bias(pair.candles_by_timeframe.get("M15", ())),
                m5_crossover=_sma_bias(pair.candles_by_timeframe.get("M5", ())),
                memory_summary=(
                    memory_review.message if memory_review is not None
                    else "No comparable setups stored."
                ),
                news_headlines=tuple(h.headline for h in matched_news[:5]),
                currency_exposure_summary=(
                    f"{exposure.largest_bucket} net {exposure.largest_bucket_value:+.2f}"
                    if exposure.largest_bucket else "No open exposure"
                ),
                recent_win_rate=recent_win_rate,
                recent_drawdown_r=recent_drawdown_r,
            )
            return self.llm_debate_engine.debate(context)
        except Exception:
            return None

    # -- Portfolio-level risk optimization --------------------------------- #

    def _compute_portfolio_snapshot(
        self,
        broker: BrokerSnapshot,
    ) -> PortfolioSnapshot | None:
        """Build a PortfolioSnapshot from the current broker state."""
        if not self.portfolio_sizing_enabled:
            return None
        try:
            positions = []
            for pair in broker.pairs:
                for pos in pair.positions:
                    if getattr(pos, "magic", None) == DESK_MAGIC:
                        positions.append(PositionInfo(
                            symbol=str(getattr(pos, "symbol", pair.symbol)),
                            side=str(getattr(pos, "side", "BUY")),
                            volume=float(getattr(pos, "volume", 0.0) or 0.0),
                            entry_price=float(getattr(pos, "entry_price", 0.0) or 0.0),
                            current_price=float(getattr(pos, "current_price", 0.0) or getattr(pair, "tick_price", 0.0) or 0.0),
                            stop_loss=getattr(pos, "stop_loss", None),
                            take_profit=getattr(pos, "take_profit", None),
                        ))
            # Build recent daily returns from journal if available
            recent_returns: tuple[float, ...] = ()
            try:
                learning = self.journal.learning_report(account_login=broker.account.login if broker.account else None)
                if learning and hasattr(learning, "daily_returns"):
                    recent_returns = tuple(float(r) for r in learning.daily_returns if math.isfinite(float(r)))
            except Exception:
                pass
            # free_margin is optional on AccountSnapshot; a missing value is
            # not a reason to silently disable portfolio sizing.
            return PortfolioSnapshot(
                equity=float((broker.account.equity if broker.account else 0.0) or 0.0),
                free_margin=float(
                    (broker.account.free_margin if broker.account else 0.0) or 0.0
                ),
                open_positions=tuple(positions),
                recent_returns=recent_returns,
            )
        except Exception:
            return None

    def _adjust_risk_for_portfolio(
        self,
        *,
        symbol: str,
        base_risk_percent: float,
        broker: BrokerSnapshot,
        max_risk_percent: float = 1.0,
    ) -> tuple[float, object | None]:
        """Adjust per-trade risk based on portfolio context.

        Returns (adjusted_risk_percent, PositionSizingResult|None).
        Never increases risk above base_risk_percent.
        """
        if not self.portfolio_sizing_enabled:
            return base_risk_percent, None
        snapshot = self._compute_portfolio_snapshot(broker)
        if snapshot is None:
            return base_risk_percent, None
        try:
            # Gather per-symbol stats from journal if available
            win_rate = None
            avg_win_r = None
            avg_loss_r = None
            try:
                memory = self.journal.review_trade_memory(
                    account_login=broker.account.login if broker.account else None,
                    symbol=symbol,
                    side="BUY",  # not used for stats, just to query
                    strategy_id=BASELINE_STRATEGY,
                    strategy_version=STRATEGY_LIBRARY_VERSION,
                )
                if memory and hasattr(memory, "recent_win_rate"):
                    win_rate = memory.recent_win_rate
            except Exception:
                pass
            result = optimize_position_size(
                symbol=symbol,
                base_risk_percent=base_risk_percent,
                portfolio=snapshot,
                recent_symbol_win_rate=win_rate,
                recent_symbol_avg_win_r=avg_win_r,
                recent_symbol_avg_loss_r=avg_loss_r,
                max_risk_percent=max_risk_percent,
            )
            # Defense in depth: the sizing helper is downward-only today, but
            # a future regression must never be able to raise per-trade risk.
            adjusted = min(
                float(result.adjusted_risk_percent),
                base_risk_percent,
                max_risk_percent,
            )
            result = replace(result, adjusted_risk_percent=adjusted)
            # Update cached portfolio metrics
            self._last_portfolio_metrics = analyze_portfolio(snapshot)
            return result.adjusted_risk_percent, result
        except Exception:
            return base_risk_percent, None

    # -- Multi-source news enrichment -------------------------------------- #

    @staticmethod
    def _published_timestamp(value: str) -> int:
        """Convert an ISO-8601 article timestamp to epoch seconds.

        Returns 0 for missing/unparseable dates so undated articles can never
        be mistaken for fresh primary-feed headlines.
        """
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            return 0

    def _enrich_news(
        self,
        headlines: Sequence[NewsItem],
        symbols: Sequence[str],
    ) -> list[NewsItem]:
        """Augment the headline list with multi-source aggregated news.

        Falls back to the original headlines if the aggregator is unavailable.
        Enriched articles keep their real published timestamp and URL; they
        provide extra blocking context but cannot signal news availability.
        """
        if not self.multi_source_news_enabled or self._news_aggregator is None:
            return headlines if isinstance(headlines, list) else list(headlines)
        base = list(headlines)
        try:
            aggregated = self._news_aggregator.fetch_all(symbols)
            extra = [
                NewsItem(
                    timestamp=self._published_timestamp(article.published_at),
                    source=article.source,
                    headline=article.headline,
                    summary=article.summary,
                    url=article.url,
                )
                for article in aggregated.articles
            ]
            # Deduplicate by headline prefix (case-insensitive, first 80 chars)
            seen = {h.headline[:80].lower() for h in base}
            unique = [
                item for item in extra
                if item.headline[:80].lower() not in seen
            ]
            return base + unique[:15]
        except Exception:
            return base

    # -- Edge-decay monitor ------------------------------------------------- #

    def _edge_decay_check(
        self,
        *,
        account_login: int | None,
    ) -> EdgeAssessment | None:
        """Assess realized edge once per interval and return the assessment.

        The journal query is throttled so a 60-second headless cycle does not
        rescan the same closed trades. Any failure to read outcomes, or a
        missing monitor, fails closed in enforce mode: the desk cannot prove
        its edge is intact, so it must not open new positions. Review mode
        reports the same condition without blocking.
        """
        if not self.edge_decay_enabled:
            return None
        now = time.time()
        if (
            self._edge_decay_assessment is not None
            and now < self._edge_decay_next_check
        ):
            return self._edge_decay_assessment
        self._edge_decay_next_check = now + max(0.0, self.edge_decay_check_interval)

        monitor = self.edge_decay_monitor

        def failed(reason: str) -> EdgeAssessment:
            base = assess_edge((), now=int(now))
            return replace(
                base,
                status=STATUS_DECAYED,
                reason=reason + " A human reset or operator review is required.",
                triggers=("outcome data unavailable",),
                demoted=True,
                mode=self.edge_decay_mode,
                blocking=self.edge_decay_mode == "enforce",
                manual_reset_required=True,
            )

        if monitor is None:
            assessment = failed("Edge-decay monitor is unavailable; failing closed.")
        else:
            try:
                login = (
                    account_login
                    if account_login is not None and account_login > 0
                    else None
                )
                report = self.journal.learning_report(limit=100, account_login=login)
                assessment = monitor.assess(edge_outcomes(report.recent_trades))
            except Exception as error:
                # A 24/5 service must not crash because an optional monitor
                # misbehaved. Any unreadable outcome path fails closed.
                assessment = failed(
                    "Edge-decay outcomes could not be read "
                    f"({type(error).__name__}); failing closed."
                )
        if self.edge_decay_mode == "review":
            # Belt and braces: review mode is never allowed to block, even if
            # an underlying component returns a blocking assessment.
            note = " [review-only: no entries blocked]"
            reason = (
                assessment.reason
                if "review-only" in assessment.reason
                else assessment.reason + note
            )
            assessment = replace(assessment, blocking=False, reason=reason)
        self._edge_decay_assessment = assessment
        return assessment

    # -- Advisory research detector annotations ----------------------------- #

    def _advisory_playbook_signals(
        self,
        *,
        pair: PairSnapshot,
        pair_agent: PairResearchAgent,
        analysis: PairAnalysis,
        utc_now: datetime,
    ) -> tuple[str, ...]:
        """Attach this agent's research detector output as a read-only annotation.

        ADVISORY ONLY. The result is never consulted by the entry/action chain,
        never selects a strategy and never reaches ``_place_order()``. A missing
        quote, an unavailable feed or any detector error yields no annotations;
        it can never disturb a live cycle.
        """
        if not self.playbook_signals_enabled:
            return ()
        candles = tuple(pair.candles_by_timeframe.get("M5", ())) or tuple(pair.candles)
        if not candles:
            return ()
        try:
            context = HypothesisContext(
                symbol=pair.requested_symbol,
                bars=candles,
                utc_now=utc_now,
                spread=pair.spread,
                atr=(
                    analysis.atr
                    if analysis.atr is not None
                    else atr_from_bars(candles)
                ),
                timeframe_minutes=5,
            )
            signals = pair_agent.evaluate_playbook(context)
        except Exception:
            # Advisory-only: a research failure must be silent, not a cycle crash.
            return ()
        return tuple(
            f"{signal.hypothesis_id}:{signal.signal}"
            for signal in signals
            if signal.signal != SIGNAL_WAIT
        )

    # -- Shared EA filter policy -------------------------------------------- #

    @staticmethod
    def _shared_filter_key(
        *,
        utc_now: datetime,
        account_login: int | None,
        symbol: str,
        setup_id: str,
    ) -> dict[str, object]:
        return {
            "trade_date": utc_now.astimezone(timezone.utc).date().isoformat(),
            "account_login": int(account_login or 0),
            "symbol": str(symbol or "").strip().upper(),
            "setup_id": str(setup_id or "").strip(),
        }

    @staticmethod
    def _shared_filter_atr_percentile(pair: PairSnapshot) -> float | None:
        """Rolling ATR percentile from completed H1 bars, M5 as a fallback.

        A missing or unreadable rank is returned as ``None``; the policy
        evaluator then fails closed instead of assuming a calm market.
        """
        candles = tuple(getattr(pair, "candles", ()) or ())
        if len(candles) < 34:
            timeframes = getattr(pair, "candles_by_timeframe", {}) or {}
            candles = tuple(timeframes.get("M5", ()) or ())
        try:
            return atr_percentile_rank(
                tuple(float(candle.high) for candle in candles),
                tuple(float(candle.low) for candle in candles),
                tuple(float(candle.close) for candle in candles),
            )
        except (TypeError, ValueError, AttributeError):
            return None

    def _shared_filter_block_reason(
        self,
        *,
        utc_now: datetime,
        account_login: int | None,
        symbol: str,
        setup_id: str,
        spread: float | None,
        atr: float | None,
        atr_percentile: float | None,
        high_impact_event: bool,
        risk_guard_allows_new_entries: bool = True,
    ) -> str:
        """Return a blocking reason from the opt-in shared filter policy.

        The gate applies to NEW ENTRIES only. Opposite-side closes, exit
        management and every existing deterministic guard stay active. An
        unreadable durable counter or an unknown ATR percentile fails closed.
        """
        if not self.shared_filters_enabled:
            return ""
        if self.daily_setup_trade_cap is None:
            return "shared-filter trade store is unavailable; failing closed"
        key = self._shared_filter_key(
            utc_now=utc_now,
            account_login=account_login,
            symbol=symbol,
            setup_id=setup_id,
        )
        try:
            setup_trades_today = self.daily_setup_trade_cap.count(**key)
        except Exception as error:
            return (
                "shared-filter daily cap could not be read "
                f"({type(error).__name__}); failing closed"
            )
        decision = evaluate_shared_filters(
            self.shared_filter_policy,
            utc_weekday=utc_now.weekday(),
            utc_hour=utc_now.hour,
            spread=spread,
            atr=atr,
            atr_percentile=atr_percentile,
            high_impact_event=high_impact_event,
            setup_trades_today=setup_trades_today,
            risk_guard_allows_new_entries=risk_guard_allows_new_entries,
        )
        return "; ".join(decision.reasons) if decision.blocked else ""

    def _record_shared_filter_attempt(
        self,
        *,
        utc_now: datetime,
        account_login: int | None,
        symbol: str,
        setup_id: str,
    ) -> str:
        """Count an order attempt before submission; return a block on error."""
        if not self.shared_filters_enabled:
            return ""
        if self.daily_setup_trade_cap is None:
            return "BLOCKED: shared-filter trade store is unavailable; failing closed."
        key = self._shared_filter_key(
            utc_now=utc_now,
            account_login=account_login,
            symbol=symbol,
            setup_id=setup_id,
        )
        try:
            self.daily_setup_trade_cap.record(**key)
        except Exception as error:
            return (
                "BLOCKED: shared-filter daily cap could not be recorded "
                f"({type(error).__name__}); failing closed."
            )
        return ""

    # -- Research worker integration --------------------------------------- #

    def _maybe_run_research_cycle(self, *, account_login: int | None) -> None:
        """Trigger a research cycle if enough new trades have closed.

        Generates parameter proposals from realized outcomes, validates them
        offline, and queues them for human review. Never auto-promotes.
        """
        if not self.research_worker_enabled or self._research_worker is None:
            return
        try:
            learning = self.journal.learning_report(account_login=account_login)
            if learning is None:
                return
            current_count = getattr(learning, "total_trades", 0) or 0
            new_trades = current_count - self._research_last_trade_count
            if new_trades < self._research_min_new_trades:
                return
            # Enough new data — generate a proposal
            outcomes = []
            for reflection in getattr(learning, "recent_reflections", ()):
                net_r = getattr(reflection, "net_r", None)
                if net_r is not None and math.isfinite(float(net_r)):
                    outcomes.append(float(net_r))
            if len(outcomes) < 10:
                return
            current_config = self._research_worker.current_config()
            candidates = []
            try:
                from desk_research_worker import build_candidate_parameters
                candidates = build_candidate_parameters(current_config)
            except Exception:
                pass
            for candidate in candidates[:3]:  # limit to 3 proposals per cycle
                try:
                    self._research_worker.propose(
                        strategy_id=BASELINE_STRATEGY,
                        parameters=candidate,
                        rationale=(
                            f"Auto-proposed after {new_trades} new closed trades. "
                            f"Recent win rate: {getattr(learning, 'win_rate', 'unknown')}. "
                            f"Outcomes: {len(outcomes)} trades."
                        ),
                    )
                except Exception:
                    pass
            self._research_last_trade_count = current_count
        except Exception:
            pass

    # -- Kronos research advisory ----------------------------------------- #
    # The forecast is annotation only. It never changes the signal, sizing,
    # challenge result, confluence score or order approval. The model is
    # loaded lazily and failures degrade to a note in the research reason.

    def _add_kronos_advisory(self, pair: Any, analysis: PairAnalysis) -> PairAnalysis:
        if not getattr(self, "kronos_enabled", False):
            return analysis
        adapter = getattr(self, "kronos_adapter", None)
        if adapter is None:
            try:
                adapter = KronosAdapter()
                self.kronos_adapter = adapter
            except Exception as error:
                return replace(
                    analysis,
                    reason=(
                        f"{analysis.reason} Kronos research advisory unavailable: "
                        f"{error}"
                    ),
                )
        candles = tuple(getattr(pair, "candles", ()) or ())
        try:
            forecast = adapter.forecast_next_close(
                candles, timeframe_seconds=3600
            )
        except Exception as error:
            return replace(
                analysis,
                reason=(
                    f"{analysis.reason} Kronos research advisory unavailable: "
                    f"{error}"
                ),
            )
        if forecast is None:
            return analysis
        return replace(
            analysis,
            reason=(
                f"{analysis.reason} Kronos research forecast next H1 close "
                f"{float(forecast):g} (advisory only; does not affect order "
                "approval)."
            ),
        )

    def run_cycle(
        self,
        *,
        auto_demo_enabled: bool,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        expected_trade_mode: int | None = None,
        risk_percent: float,
        reward_risk: float,
        max_daily_loss_percent: float,
        max_overall_loss_percent: float = 10,
        continue_check: Callable[[], bool] = lambda: True,
    ) -> DeskCycle:
        if not 1 <= reward_risk <= 5:
            raise ValueError("Target reward/risk ratio must be from 1:1 through 1:5.")
        if not 0 < max_daily_loss_percent <= 5:
            raise ValueError("Daily equity-loss stop must be above 0 and no higher than 5%.")
        if not 0 < max_overall_loss_percent <= 10:
            raise ValueError("Overall equity-loss stop must be above 0 and no higher than 10%.")
        broker: BrokerSnapshot = self.gateway.read_snapshot(SYMBOLS)
        if broker.account is None:
            raise RuntimeError("MT5 account state is unavailable.")
        account_identity_matches = (
            broker.account.is_demo
            and expected_account_login is None
        ) or (
            expected_account_login is not None
            and broker.account.login == expected_account_login
            and (
                expected_trade_mode is None
                or broker.account.trade_mode == expected_trade_mode
            )
        )
        account_allowed = account_identity_matches and (
            broker.account.is_demo
            or (
                broker.account.is_real
                and allow_live_orders
                and broker.account.login is not None
            )
        )
        bot_status = "Review-only refresh; automation is stopped."
        can_open = auto_demo_enabled and account_allowed
        can_manage = auto_demo_enabled and account_allowed
        risk_actions: dict[str, str] = {}
        if can_open and any(not pair.positions_available for pair in broker.pairs):
            can_open = False
            bot_status = "BLOCKED: MT5 could not confirm all open positions; new entries are halted."
        unresolved_attempts = self.order_state.unresolved_order_attempts()
        if can_open and unresolved_attempts:
            can_open = False
            bot_status = (
                "BLOCKED: unresolved durable order attempt(s) require broker reconciliation "
                "before new entries."
            )
        open_position_count = sum(
            1
            for pair in broker.pairs
            for position in pair.positions
            if position.magic == DESK_MAGIC
        )
        if auto_demo_enabled and not account_allowed:
            if broker.account.is_real:
                if expected_account_login is None:
                    bot_status = "BLOCKED: live-account order execution has not been explicitly authorized."
                elif not account_identity_matches:
                    bot_status = "BLOCKED: connected MT5 account changed; automation is stopped."
                elif allow_live_orders:
                    bot_status = "BLOCKED: live-account authorization is enabled, but account login could not be verified."
                else:
                    bot_status = "BLOCKED: live-account order execution has not been explicitly authorized."
            else:
                bot_status = "BLOCKED: this MT5 account is not supported for automated trading."
        elif can_open:
            risk_status_account_id = broker.account.login
            risk_status_trade_mode = broker.account.trade_mode
            risk_status = self.daily_guard.evaluate(
                broker.account.equity,
                max_daily_loss_percent,
                max_overall_loss_percent,
                broker.account.login,
            )
            can_open = risk_status.allowed
            bot_status = (
                f"Automation active. {risk_status.message}"
                if risk_status.allowed
                else f"Automation stopped. {risk_status.message}"
            )
            if risk_status.close_required:
                unconfirmed_pairs = [
                    pair.requested_symbol
                    for pair in broker.pairs
                    if not pair.positions_available
                ]
                for pair in broker.pairs:
                    if not pair.positions_available:
                        risk_actions[pair.requested_symbol] = (
                            "Emergency close blocked: MT5 could not confirm open positions."
                        )
                        continue
                    losing_positions = tuple(
                        position
                        for position in pair.positions
                        if position.magic == DESK_MAGIC and position.profit < 0
                    )
                    for position in losing_positions:
                        action = self._close_position(
                            position.ticket,
                            pair.symbol,
                            broker.account,
                            allow_live_orders=allow_live_orders,
                        )
                        previous = risk_actions.get(pair.requested_symbol)
                        risk_actions[pair.requested_symbol] = " ".join(
                            part for part in (previous, action) if part
                        )

                if unconfirmed_pairs:
                    bot_status += (
                        " Emergency liquidation could not be verified for: "
                        + ", ".join(unconfirmed_pairs)
                        + "."
                    )

                broker = self.gateway.read_snapshot(SYMBOLS)
                if broker.account is None or broker.account.trade_mode != risk_status_trade_mode:
                    raise RuntimeError(
                        "Could not verify the same MT5 account mode after emergency closes."
                    )
                if broker.account.login != risk_status_account_id:
                    raise RuntimeError(
                        "MT5 account changed during emergency liquidation; refusing further orders."
                    )
                refreshed_risk = self.daily_guard.evaluate(
                    broker.account.equity,
                    max_daily_loss_percent,
                    max_overall_loss_percent,
                    broker.account.login,
                )
                if refreshed_risk.account_mismatch:
                    raise RuntimeError(
                        "MT5 account changed during emergency liquidation; refusing further orders."
                    )
                if refreshed_risk.close_required:
                    for pair in broker.pairs:
                        if not pair.positions_available:
                            risk_actions[pair.requested_symbol] = (
                                risk_actions.get(pair.requested_symbol, "")
                                + " Emergency close still blocked: MT5 could not confirm positions."
                            ).strip()
                            continue
                        remaining_positions = tuple(
                            position
                            for position in pair.positions
                            if position.magic == DESK_MAGIC
                        )
                        for position in remaining_positions:
                            action = self._close_position(
                                position.ticket,
                                pair.symbol,
                                broker.account,
                                allow_live_orders=allow_live_orders,
                            )
                            previous = risk_actions.get(pair.requested_symbol)
                            risk_actions[pair.requested_symbol] = " ".join(
                                part for part in (previous, action) if part
                            )
                    broker = self.gateway.read_snapshot(SYMBOLS)
                    if broker.account is None or broker.account.trade_mode != risk_status_trade_mode:
                        raise RuntimeError(
                            "Could not verify the same MT5 account mode after emergency liquidation."
                        )
                    if broker.account.login != risk_status_account_id:
                        raise RuntimeError(
                            "MT5 account changed during emergency liquidation; refusing further orders."
                        )
                if can_open:
                    can_open = False

        if broker.account is None:
            raise RuntimeError("MT5 account state is unavailable after risk management.")
        deals: tuple[DemoDeal, ...] = ()
        if isinstance(self.gateway, DemoHistoryGateway):
            if broker.account.is_real:
                if isinstance(self.gateway, LiveHistoryGateway):
                    if broker.account.login is None:
                        deals, history_status = (), "Live deal-history sync is unavailable without an account login."
                    else:
                        deals, history_status = self.gateway.read_live_deals(
                            expected_account_login=broker.account.login,
                        )
                else:
                    deals, history_status = (), "Live deal-history sync is unavailable."
            else:
                deals, history_status = self.gateway.read_demo_deals()
            if not history_status.startswith("Synced"):
                can_open = False
                bot_status = (
                    f"BLOCKED: deal-history sync failed ({history_status}); "
                    "new entries halted until sync succeeds."
                )
            journaled_deals = self.journal.record_deals(deals)
            journal_status = f"{history_status} {journaled_deals} new deal(s) journaled."
        else:
            journal_status = (
                "Local trade-decision journal is active; this gateway does not support "
                "MT5 deal-history reconciliation."
            )
        reconciliation_status = self._reconcile_unresolved_order_attempts(broker, deals)
        if reconciliation_status:
            journal_status = journal_status + " " + reconciliation_status
        path_gateway = self.gateway
        if (
            broker.account.login is not None
            and isinstance(path_gateway, TradePathGateway)
        ):
            path_status = self._review_trade_paths(
                path_gateway,
                broker.account.login,
            )
            if path_status:
                journal_status = f"{journal_status} {path_status}"
        headlines, news_status = self.news_agent.fetch()
        # Freshness is a SAFETY signal from the PRIMARY feed. Keep a snapshot
        # before enrichment: RSS/central-bank articles add blocking context but
        # must never be able to manufacture "news available" when Finnhub is
        # stale or empty (that would fail open the news gate).
        primary_headlines = tuple(headlines)
        # Multi-source news enrichment: augment Finnhub with RSS + central bank
        # calendar headlines for broader context. Fails gracefully to the
        # original headline list if the aggregator is unavailable.
        headlines = self._enrich_news(headlines, SYMBOLS)
        calendar_events, calendar_status = self.calendar_agent.fetch()
        calendar_available = calendar_status.startswith("FinanceCalendar:")
        now = int(time.time())
        # One UTC instant per cycle: session windows, the shared-filter Friday
        # close and the durable per-setup daily counter must use the same date.
        utc_now = datetime.fromtimestamp(now, timezone.utc)
        news_available = news_status.startswith("Finnhub:") and any(
            0 <= now - item.timestamp <= 24 * 60 * 60
            for item in primary_headlines
        )
        if news_status.startswith("Finnhub:") and not news_available:
            news_status = "Finnhub returned no fresh Forex headlines; new entries are blocked."
        open_position_count = sum(
            1
            for pair in broker.pairs
            for position in pair.positions
            if position.magic == DESK_MAGIC
        )

        # Realized performance drives the dynamic confluence threshold, the
        # memory critic and the demo-forward governance gate. Previously all
        # three were fed None/hardcoded values, so the desk could never adapt.
        login = broker.account.login if broker.account is not None else None
        recent_win_rate, recent_drawdown_r, closed_trades = self._recent_performance(login)
        if self.demo_forward_enforced and can_open:
            try:
                gate = self.demo_forward_decision(
                    equity=broker.account.equity if broker.account else 0.0,
                    closed_trades=closed_trades,
                    account_is_demo=bool(
                        broker.account is not None and broker.account.is_demo
                    ),
                )
                if gate is None:
                    raise RuntimeError("demo-forward gate is unavailable")
                if gate.phase != "demo-auto" or not gate.allowed:
                    can_open = False
                    bot_status += (
                        f" Demo-forward gate ({gate.phase}): {gate.reason}"
                    )
            except Exception as error:
                can_open = False
                bot_status += (
                    " Demo-forward gate could not be evaluated; entries halted "
                    f"({type(error).__name__})."
                )

        # One assessment per cycle, not per pair. In enforce mode a decayed
        # or unprovable edge blocks NEW ENTRIES only; exits, position
        # management and every existing guard continue unchanged.
        edge_assessment = self._edge_decay_check(account_login=login)
        if edge_assessment is not None and edge_assessment.blocking:
            bot_status += (
                " Edge-decay demotion is active: new entries are halted until "
                "a human reset; position management remains active."
            )

        reports = []
        for pair in broker.pairs:
            trade_projection = None
            trader_decision = None
            pair_agent = self.pair_agents.get(pair.requested_symbol)
            if pair_agent is None:
                pair_agent = PairResearchAgent()
            playbook = pair_agent.playbook_for(pair.requested_symbol)
            # Regime is classified BEFORE analysis so the opt-in regime map
            # can constrain the strategy id handed to the pair agent. This is
            # the same M5 snapshot used for the written thesis below.
            m5_for_state = (
                tuple(pair.candles_by_timeframe.get("M5", ())) or tuple(pair.candles)
            )
            recent = tuple(m5_for_state[-120:])
            regime = classify_regime(
                tuple(float(c.close) for c in recent),
                tuple(float(c.high) for c in recent),
                tuple(float(c.low) for c in recent),
            )
            analysis = pair_agent.analyze(
                pair.requested_symbol,
                pair.candles,
                daily_candles=pair.candles_by_timeframe.get("D1", ()),
                h1_candles=pair.candles_by_timeframe.get("H1", ()),
                m15_candles=pair.candles_by_timeframe.get("M15", ()),
                m30_candles=pair.candles_by_timeframe.get("M30", ()),
                m5_candles=pair.candles_by_timeframe.get("M5", ()),
                h4_candles=pair.candles_by_timeframe.get("H4", ()),
                server_now=pair.server_time,
                strategy_id=self.selected_strategy(
                    pair.requested_symbol,
                    account_login=login,
                    is_live=bool(broker.account and broker.account.is_real),
                    regime=regime.regime,
                ),
            )
            # One-bar guard: entries are one-bar events. Once an order is
            # attempted on a closed M5 bar for a symbol, skip re-entry on
            # that bar until the next bar closes. A transient block (news
            # feed recovering, spread widening) does not consume the bar —
            # only an actual order attempt does. The gate only affects new
            # entries; daily-loss guard, emergency closes, and journal sync
            # always run.
            m5_close = None
            m5_candles = pair.candles_by_timeframe.get("M5", ())
            if m5_candles:
                m5_close = m5_candles[-1].timestamp + 300
                durable_attempt = False
                if self.order_state is not None:
                    try:
                        durable_attempt = self.order_state.has_order_attempt(
                            pair.requested_symbol, m5_close
                        )
                    except Exception:
                        durable_attempt = False
                if (pair.requested_symbol, m5_close) in self._orders_attempted_bars or durable_attempt:
                    analysis = PairAnalysis(
                        pair.requested_symbol,
                        "WAIT",
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        analysis.session,
                        "Already attempted an order on this closed M5 bar; "
                        "waiting for next close.",
                        strategy_id=analysis.strategy_id,
                        playbook_hypotheses=analysis.playbook_hypotheses,
                        playbook_risk_filters=analysis.playbook_risk_filters,
                        playbook_status=analysis.playbook_status,
                    )
            matched_news = self._matching_news(pair.requested_symbol, headlines)
            challenge = self.challenge_agent.review(
                analysis,
                pair.spread,
                headlines,
                news_available=news_available,
                calendar_available=calendar_available,
                calendar_events=calendar_events,
                data_available=pair.error is None,
            )
            # Attached AFTER the challenger so the forecast can never alter
            # approval. Skipped during automation: model loading may download
            # weights and must never delay an order cycle (see README).
            if not auto_demo_enabled:
                analysis = self._add_kronos_advisory(pair, analysis)
            simulation = self.scenario_agent.simulate(pair.candles, matched_news)

            # --- Professional market reasoning ---------------------------- #
            # `regime` was classified before analysis (above). The written
            # thesis with invalidation conditions, session liquidity and net
            # currency exposure are computed from real candles here instead
            # of hardcoded "UP"/"UNKNOWN" placeholders.
            high_impact_events = tuple(
                relevant_high_impact_events(
                    pair.requested_symbol, calendar_events, now=now
                )
            )
            thesis = build_thesis(
                symbol=pair.requested_symbol,
                direction=analysis.signal,
                regime=regime,
                stop_distance=analysis.stop_distance,
                reward_risk=reward_risk,
                confluence=analysis.confluence_score,
                spread=pair.spread,
                matched_news=tuple(item.headline for item in matched_news),
                high_impact_event=bool(high_impact_events),
                now=now,
            )
            # Reuse the cycle's single UTC instant. Session windows, the
            # Friday early close and the durable per-setup counter must all
            # agree on the same date even if a slow cycle crosses midnight.
            session = session_state(utc_now.hour, utc_weekday=utc_now.weekday())
            exposure = currency_exposure(
                tuple(
                    (
                        str(getattr(position, "symbol", pair.symbol)),
                        str(getattr(position, "side", "BUY")),
                        float(getattr(position, "volume", 0.0) or 0.0),
                    )
                    for other in broker.pairs
                    for position in other.positions
                    if getattr(position, "magic", None) == DESK_MAGIC
                )
            )

            # --- Memory critic (README promised it; runtime hardcoded None) - #
            # Computed before the advisory setup so the local LLM sees real
            # comparable-setup memory instead of a placeholder.
            memory_review = None
            if (
                analysis.signal in {"BUY", "SELL"}
                and login is not None
                and login > 0
            ):
                try:
                    memory_review = self.journal.review_trade_memory(
                        account_login=login,
                        symbol=pair.symbol,
                        side=analysis.signal,
                        strategy_id=analysis.strategy_id,
                        strategy_version=STRATEGY_LIBRARY_VERSION,
                        session=analysis.session,
                        market_regime=regime.regime,
                        high_impact_event=bool(high_impact_events),
                    )
                except (OSError, sqlite3.Error, ValueError, AttributeError):
                    memory_review = None

            # Local LLM trader decision + advisory
            trader_decision = None
            llm_advisory = None
            if self.local_llm_trader is not None and self.local_llm_trader.enabled and analysis.signal in {"BUY", "SELL"}:
                try:
                    trader_context = TraderContext(
                        symbol=pair.requested_symbol,
                        candles_by_timeframe=pair.candles_by_timeframe,
                        positions=tuple(p for p in pair.positions if p.magic == DESK_MAGIC),
                        account_equity=broker.account.equity,
                        account_balance=broker.account.balance,
                        spread_points=pair.spread,
                        atr_points=analysis.atr,
                        h1_bias=_sma_bias(pair.candles_by_timeframe.get("H1", ())),
                        m15_bias=_sma_bias(pair.candles_by_timeframe.get("M15", ())),
                        m5_crossover=_sma_bias(pair.candles_by_timeframe.get("M5", ())),
                        confluence_score=analysis.confluence_score,
                        news_headlines=tuple(h.headline for h in matched_news),
                        strategy_id=analysis.strategy_id,
                        fast_sma_period=FAST_PERIOD,
                        slow_sma_period=SLOW_PERIOD,
                        stop_atr_multiplier=STOP_ATR_MULTIPLIER,
                        max_open_positions=MAX_OPEN_DESK_POSITIONS,
                        spread_max_atr_percent=15.0,
                        confluence_threshold=0.50,
                        min_confidence=50,
                        risk_percent_per_trade=risk_percent,
                    )
                    trader_decision = self.local_llm_trader.decide(trader_context)
                except Exception:
                    trader_decision = None

            # Local LLM shadow advisory (always runs for context)
            try:
                setup = {
                    "symbol": pair.requested_symbol,
                    "signal": analysis.signal,
                    "strategy": analysis.strategy_id,
                    "session": (
                        f"{analysis.session} / {session.session} "
                        f"({'liquid' if session.is_liquid else 'thin'}; "
                        f"new entries {'allowed' if session.allows_new_entries else 'blocked'})"
                    ),
                    "regime": (
                        f"{regime.regime} bias={regime.bias} "
                        f"confidence={regime.confidence:.0f}% — {regime.reason}"
                    ),
                    "confluence": analysis.confluence_score,
                    "memory": (
                        memory_review.message
                        if memory_review is not None
                        else "No comparable setups stored."
                    ),
                    "deterministic_risk_veto": not challenge.approved,
                    "research_summary": (
                        f"{analysis.reason} Thesis: {thesis.thesis} "
                        f"Invalidation: {'; '.join(thesis.invalidation)}"
                    )[:1200],
                    "timeframe_context": "; ".join(analysis.timeframe_status),
                }
                llm_advisory = self.local_llm_reviewer.review(setup, purpose="setup")
            except Exception:
                # The advisory channel is optional shadow commentary only; a
                # reviewer failure must never affect deterministic execution.
                llm_advisory = None

            lot_preview = None
            lot_note = "Lot sizing unavailable until MT5 symbol specifications are loaded."
            if analysis.stop_distance is not None:
                lot_preview, lot_note = self.gateway.calculate_demo_volume(
                    pair,
                    broker.account.equity,
                    risk_percent,
                    analysis.stop_distance,
                )

            # --- P1 risk guard (was instantiated but never called) --------- #
            risk_check = None
            if analysis.signal in {"BUY", "SELL"}:
                try:
                    risk_check = self._risk_guard.validate_entry(
                        pair=pair,
                        analysis=analysis,
                        equity=broker.account.equity,
                        free_margin=broker.account.free_margin,
                        risk_percent=risk_percent,
                        reward_risk=reward_risk,
                        open_position_count=open_position_count,
                    )
                except (TypeError, ValueError, AttributeError):
                    risk_check = None

            # Agent debate with dynamic confluence threshold
            agent_verdict = None
            if analysis.signal in {"BUY", "SELL"}:
                try:
                    # Dynamic confluence is now driven by realized journal
                    # performance instead of always receiving None (which made
                    # the threshold a constant).
                    dynamic_min_confluence = compute_dynamic_confluence(
                        recent_win_rate=recent_win_rate,
                        recent_drawdown_r=recent_drawdown_r,
                    )
                    agent_verdict = debate_signal(
                        analysis.signal,
                        analysis.confluence_score or 0.0,
                        challenge.approved and lot_preview is not None,
                        strategy_id=analysis.strategy_id,
                        risk_reason="; ".join(challenge.reasons) or None,
                        min_confluence=dynamic_min_confluence,
                    )
                except Exception:
                    agent_verdict = None

            # --- LLM multi-agent debate (advisory written reasoning) ------- #
            # Runs AFTER the deterministic debate. The LLM debate produces
            # professional-quality written reasoning from four specialist
            # agents (analyst, risk manager, strategist, coordinator) but
            # can NEVER approve a trade that the deterministic debate rejected.
            llm_debate_result = None
            if analysis.signal in {"BUY", "SELL"}:
                llm_debate_result = self._run_llm_debate(
                    pair=pair,
                    analysis=analysis,
                    challenge=challenge,
                    regime=regime,
                    thesis=thesis,
                    session=session,
                    exposure=exposure,
                    memory_review=memory_review,
                    matched_news=matched_news,
                    risk_check=risk_check,
                    recent_win_rate=recent_win_rate,
                    recent_drawdown_r=recent_drawdown_r,
                    reward_risk=reward_risk,
                )

            # --- Portfolio-level risk sizing -------------------------------- #
            # Adjust per-trade risk based on portfolio VaR, correlation, and
            # Kelly fraction. Never increases above base risk_percent.
            portfolio_sizing_result = None
            adjusted_risk_percent = risk_percent
            if (
                self.portfolio_sizing_enabled
                and analysis.signal in {"BUY", "SELL"}
                and challenge.approved
            ):
                adjusted_risk_percent, portfolio_sizing_result = (
                    self._adjust_risk_for_portfolio(
                        symbol=pair.requested_symbol,
                        base_risk_percent=risk_percent,
                        broker=broker,
                        max_risk_percent=1.0,
                    )
                )

            # --- Shared EA filters (opt-in, NEW ENTRIES only) --------------- #
            # Consolidated policy check. Every input that cannot be proven is
            # passed through as unknown and fails closed in the evaluator.
            # The setup id is the GOVERNED runtime strategy, never a research
            # hypothesis id from the per-symbol playbook.
            shared_filter_reason = ""
            if self.shared_filters_enabled and analysis.signal in {"BUY", "SELL"}:
                shared_filter_reason = self._shared_filter_block_reason(
                    utc_now=utc_now,
                    account_login=login,
                    symbol=pair.requested_symbol,
                    setup_id=analysis.strategy_id,
                    spread=pair.spread,
                    atr=analysis.atr,
                    atr_percentile=self._shared_filter_atr_percentile(pair),
                    high_impact_event=bool(high_impact_events),
                    risk_guard_allows_new_entries=can_open,
                )

            action = risk_actions.get(pair.requested_symbol, "No action.")
            if analysis.signal in {"BUY", "SELL"} and not auto_demo_enabled and action == "No action.":
                action = "BLOCKED: auto trading is disabled"
            if analysis.signal in {"BUY", "SELL"}:
                details = "; ".join(
                    (analysis.reason, *challenge.reasons)
                )
                self.journal.record_decision(
                    symbol=pair.symbol,
                    side=analysis.signal,
                    signal=analysis.signal,
                    challenge=challenge.verdict,
                    action="entry evaluation",
                    details=details,
                )
            if auto_demo_enabled and analysis.signal in {"BUY", "SELL"}:
                if pair.requested_symbol in risk_actions:
                    pass
                elif pair.error is not None:
                    action = f"BLOCKED: {pair.error}"
                else:
                    owned_positions = tuple(
                        position
                        for position in pair.positions
                        if position.magic == DESK_MAGIC
                    )
                    opposite_side = "SELL" if analysis.signal == "BUY" else "BUY"
                    opposite_positions = tuple(
                        position
                        for position in owned_positions
                        if position.side == opposite_side
                    )
                    same_side_positions = tuple(
                        position
                        for position in owned_positions
                        if position.side == analysis.signal
                    )
                    if can_manage and opposite_positions:
                        close_actions = []
                        for position in opposite_positions:
                            if not continue_check():
                                close_actions.append("Stopped before sending the close request.")
                                break
                            close_actions.append(
                                self._close_position(
                                    position.ticket,
                                    pair.symbol,
                                    broker.account,
                                    allow_live_orders=allow_live_orders,
                                )
                            )
                        action = " ".join(close_actions)
                    elif same_side_positions:
                        action = (
                            f"Existing desk {analysis.signal} position already open; "
                            "no duplicate entry sent."
                        )
                    elif not can_open:
                        action = "BLOCKED: new entries are disabled by the account or risk guard."
                    elif self.session_gate_enabled and not session.allows_new_entries:
                        # NEW ENTRIES ONLY. Opposite-side closes above and
                        # exit management elsewhere in the cycle still run.
                        action = f"BLOCKED: session gate — {session.reason}"
                    elif edge_assessment is not None and edge_assessment.blocking:
                        # Sticky, human-resettable demotion. No automatic
                        # recovery and no effect on open positions.
                        action = (
                            "BLOCKED: realized edge decay — "
                            f"{edge_assessment.reason} "
                            "Reset: run_edge_decay.py --reset "
                            "--i-understand --by \"Risk Owner\"."
                        )
                    elif shared_filter_reason:
                        # NEW ENTRIES ONLY: closes above and exit management
                        # elsewhere in the cycle are unaffected.
                        action = f"BLOCKED: shared filters — {shared_filter_reason}"
                    elif open_position_count >= MAX_OPEN_DESK_POSITIONS:
                        action = (
                            f"BLOCKED: the desk-wide limit of {MAX_OPEN_DESK_POSITIONS} "
                            "open positions is already reached."
                        )
                    elif not continue_check():
                        action = "Automation stopped before submitting this entry."
                    elif not challenge.approved:
                        action = "BLOCKED: " + "; ".join(challenge.reasons)
                    elif agent_verdict is not None and not agent_verdict.approved:
                        action = (
                            "BLOCKED: agent debate rejected the signal ("
                            + agent_verdict.rationale
                            + ")"
                        )
                    elif lot_preview is None:
                        action = f"BLOCKED: {lot_note}"
                    elif risk_check is not None and risk_check.blocked:
                        action = f"BLOCKED: risk guard — {risk_check.reason}"
                    elif memory_review is not None and memory_review.blocks_entry:
                        action = f"BLOCKED: trade memory — {memory_review.message}"
                    elif self.portfolio_kill_switch.is_stopped(
                        self.journal, broker.account.login if broker.account else None
                    ):
                        action = (
                            "BLOCKED: portfolio kill switch is active "
                            f"({self.portfolio_kill_switch.status.consecutive_losses} "
                            f"consecutive losses >= threshold "
                            f"{self.portfolio_kill_switch.status.loss_threshold}). "
                            "New entries are halted until the switch is manually reset."
                        )
                    elif (shared_filter_block := self._record_shared_filter_attempt(
                        utc_now=utc_now,
                        account_login=login,
                        symbol=pair.requested_symbol,
                        setup_id=analysis.strategy_id,
                    )):
                        # Count the attempt only after EVERY other gate has
                        # passed, immediately before submission. If the
                        # durable counter cannot be written, block the order
                        # rather than silently bypassing the daily cap. When
                        # shared filters are disabled this returns "" and the
                        # order path is completely unchanged.
                        action = shared_filter_block
                    else:
                        existing_desk_positions = tuple(
                            position for candidate in broker.pairs
                            for position in candidate.positions
                            if position.magic == DESK_MAGIC
                        )
                        pair_currencies = set(PAIR_CURRENCIES.get(pair.requested_symbol, ()))
                        correlated_count = sum(
                            1 for position in existing_desk_positions
                            if pair_currencies.intersection(
                                PAIR_CURRENCIES.get(position.symbol, ())
                            )
                        )
                        risk_check = self._risk_guard.validate_entry(
                            pair=pair,
                            analysis=analysis,
                            equity=broker.account.equity,
                            free_margin=broker.account.free_margin,
                            risk_percent=risk_percent,
                            reward_risk=reward_risk,
                            open_position_count=open_position_count,
                            correlated_position_count=correlated_count,
                        )
                        # Durable, crash-safe one-bar dedup: record the
                        # attempt BEFORE the broker call so a restart can
                        # reconcile an ambiguous fill.
                        if not risk_check.blocked and m5_close is not None and self.order_state is not None:
                            try:
                                self.order_state.record_order_attempt(
                                    symbol=pair.requested_symbol,
                                    side=analysis.signal,
                                    closed_bar_timestamp=m5_close,
                                    volume=float(lot_preview or 0.0),
                                    stop_loss=None,
                                    take_profit=None,
                                    order_type=analysis.signal,
                                )
                            except Exception:
                                pass
                        if risk_check.blocked:
                            action = "BLOCKED: " + risk_check.reason
                        elif m5_close is None:
                            action = "BLOCKED: completed M5 bar is unavailable; order state cannot be persisted."
                        else:
                            # LLM trader is advisory-only: its decision is logged for
                            # context but deterministic rules own sizing and execution.
                            # Use desk-default risk and reward/risk, never the LLM's.
                            advisory_note = ""
                            if trader_decision is not None and trader_decision.available:
                                advisory_note = (
                                    f" LLM advisory: {trader_decision.action} "
                                    f"(conf {trader_decision.confidence}%) — "
                                    f"{trader_decision.reasoning[:80]}"
                            )
                        if m5_close is not None:
                            self._orders_attempted_bars.add(
                                (pair.requested_symbol, m5_close)
                            )
                        if advisory_note:
                            action += advisory_note
                        order_result = parse_gateway_result(action)
                        if order_result.ticket is not None and self.order_state is not None and m5_close is not None:
                            try:
                                if order_result.is_filled:
                                    self.order_state.mark_order_filled(
                                        symbol=pair.requested_symbol,
                                        closed_bar_timestamp=m5_close,
                                        broker_ticket=order_result.ticket,
                                        magic_number=DESK_MAGIC,
                                    )
                                elif order_result.is_blocked:
                                    self.order_state.mark_order_rejected(
                                        symbol=pair.requested_symbol,
                                        closed_bar_timestamp=m5_close,
                                        reason=order_result.reason[:200],
                                    )
                            except Exception:
                                pass
                        if "filled;" in action:
                                )
                            entry_price = pair.ask if analysis.signal == "BUY" else pair.bid
                            assert entry_price is not None and analysis.stop_distance is not None
                            stop_loss = entry_price - analysis.stop_distance if analysis.signal == "BUY" else entry_price + analysis.stop_distance
                            take_profit = entry_price + analysis.stop_distance * reward_risk if analysis.signal == "BUY" else entry_price - analysis.stop_distance * reward_risk
                            try:
                                self.order_state.record_order_attempt(
                                    symbol=pair.requested_symbol,
                                    side=analysis.signal,
                                    closed_bar_timestamp=m5_close,
                                    volume=lot_preview,
                                    stop_loss=stop_loss,
                                    take_profit=take_profit,
                                    order_type=analysis.signal,
                                )
                            except (OSError, sqlite3.Error, ValueError) as error:
                                action = f"BLOCKED: durable order state could not be recorded ({error})."
                            else:
                                action = self._place_order(
                                    pair,
                                    analysis,
                                    broker.account,
                                    risk_percent=risk_percent,
                                    reward_risk=reward_risk,
                                    allow_live_orders=allow_live_orders,
                                )
                                self._orders_attempted_bars.add(
                                    (pair.requested_symbol, m5_close)
                                )
                                ticket_match = re.search(r"\bticket\s+(\d+)", action, re.IGNORECASE)
                                if ticket_match is not None and "filled" in action.lower():
                                    self.order_state.mark_order_filled(
                                        symbol=pair.requested_symbol,
                                        closed_bar_timestamp=m5_close,
                                        broker_ticket=int(ticket_match.group(1)),
                                        magic_number=DESK_MAGIC,
                                        comment=action,
                                    )
                                context = {
                                    "strategy_version": STRATEGY_LIBRARY_VERSION,
                                    "strategy_id": analysis.strategy_id,
                                    "market_regime": regime.regime,
                                    "regime_bias": regime.bias,
                                    "session": session.session,
                                    "thesis": thesis.thesis,
                                    "invalidation": thesis.invalidation,
                                    "net_currency_exposure": exposure.net_currency_exposure,
                                    "signal": analysis.signal,
                                    "rationale": analysis.reason,
                                    "timeframes": analysis.timeframe_status,
                                    "challenge": challenge.verdict,
                                    "challenge_reasons": challenge.reasons,
                                    "risk_percent": risk_percent,
                                    "reward_risk": reward_risk,
                                    "stop_distance": analysis.stop_distance,
                                    "tick_size": pair.tick_size,
                                    "tick_value": pair.tick_value,
                                    "atr": analysis.atr,
                                    "spread": pair.spread,
                                    "matched_news": [
                                        item.headline for item in matched_news
                                    ],
                                    "relevant_high_impact_events": [
                                        event.event
                                        for event in relevant_high_impact_events(
                                            pair.requested_symbol,
                                            calendar_events,
                                        )
                                    ],
                                    "lot_preview": lot_preview,
                                }
                                try:
                                    if broker.account.login is None:
                                        raise ValueError(
                                            "account login is unavailable for context attribution"
                                        )
                                    self.journal.record_trade_context(
                                        account_login=broker.account.login,
                                        order_ticket=int(ticket_match),
                                        symbol=pair.symbol,
                                        side=analysis.signal,
                                        context=context,
                                    )
                                    )
                                elif "blocked" in action.lower() or "rejected" in action.lower():
                                    self.order_state.mark_order_rejected(
                                        symbol=pair.requested_symbol,
                                        closed_bar_timestamp=m5_close,
                                        reason=action,
                                    )
                                else:
                                    self.order_state.mark_order_unknown(
                                        symbol=pair.requested_symbol,
                                        closed_bar_timestamp=m5_close,
                                        reason=action,
                                    )
                            if advisory_note:
                                action += advisory_note
                            if "filled;" in action:
                                ticket_match = re.search(
                                    r"\bfilled;\s*ticket\s+(\d+)",
                                    action,
                                    re.IGNORECASE,
                                )
                                if ticket_match is None:
                                    action += (
                                        " Learning review warning: filled order ticket "
                                        "could not be parsed, so entry context may not link."
                                    )
                                else:
                                    context = {
                                        "strategy_version": "mtf-h4-h1-m30-m15-m5-v2",
                                        "signal": analysis.signal,
                                        "rationale": analysis.reason,
                                        "timeframes": analysis.timeframe_status,
                                        "challenge": challenge.verdict,
                                        "challenge_reasons": challenge.reasons,
                                        "risk_percent": risk_percent,
                                        "reward_risk": reward_risk,
                                        "stop_distance": analysis.stop_distance,
                                        "tick_size": pair.tick_size,
                                        "tick_value": pair.tick_value,
                                        "atr": analysis.atr,
                                        "spread": pair.spread,
                                        "matched_news": [
                                            item.headline for item in matched_news
                                        ],
                                        "relevant_high_impact_events": [
                                            event.event
                                            for event in relevant_high_impact_events(
                                                pair.requested_symbol,
                                                calendar_events,
                                            )
                                        ],
                                        "lot_preview": lot_preview,
                                    }
                                    try:
                                        if broker.account.login is None:
                                            raise ValueError(
                                                "account login is unavailable for context attribution"
                                            )
                                        self.journal.record_trade_context(
                                            account_login=broker.account.login,
                                            order_ticket=int(ticket_match.group(1)),
                                            symbol=pair.symbol,
                                            side=analysis.signal,
                                            context=context,
                                        )
                                    except (OSError, sqlite3.Error, ValueError) as error:
                                        action += (
                                            " Learning review warning: order was filled, "
                                            f"but its decision context could not be saved ({error})."
                                        )
                                    # Generate trade projection for the filled order
                                    try:
                                        m5_candles = pair.candles_by_timeframe.get("M5", ())
                                        ref_price = (
                                            pair.ask
                                            if analysis.signal == "BUY"
                                            else pair.bid
                                        )
                                        if ref_price is not None and analysis.stop_distance is not None:
                                            trade_projection = project_trade(
                                                symbol=pair.requested_symbol,
                                                side=analysis.signal,
                                                strategy_id=analysis.strategy_id,
                                                strategy_label=STRATEGY_LABELS.get(
                                                    analysis.strategy_id, analysis.strategy_id
                                                ),
                                                entry_price=ref_price,
                                                stop_distance=analysis.stop_distance,
                                                reward_risk=reward_risk,
                                                candles=m5_candles,
                                                entry_time=int(time.time()),
                                            )
                                    except Exception:
                                        trade_projection = None
                            open_position_count += 1
            if analysis.signal in {"BUY", "SELL"}:
                self.journal.record_decision(
                    symbol=pair.symbol,
                    side=analysis.signal,
                    signal=analysis.signal,
                    challenge=challenge.verdict,
                    action=action,
                    details=analysis.reason,
                )
            # Per-cycle signal log: one row per symbol per cycle,
            # only when (signal, reason) changes for that symbol.
            signal = analysis.signal
            reason = "; ".join(challenge.reasons) if challenge.reasons else ""
            log_key = (signal, reason)
            previous = self._signal_log.get(pair.requested_symbol)
            if previous != log_key:
                self._signal_log[pair.requested_symbol] = log_key
                self.journal.record_signal_log(
                    symbol=pair.symbol,
                    timestamp=int(time.time()),
                    signal=signal,
                    reason=reason,
                    action=action,
                )

            # Advisory research detector output — opt-in, never an order input.
            # A research failure must be silent, not a cycle crash.
            try:
                advisory_signals = self._advisory_playbook_signals(
                    pair_agent=pair_agent,
                    pair=pair,
                    analysis=analysis,
                    utc_now=utc_now,
                )
            except Exception:
                advisory_signals = ()

            reports.append(
                PairAgentReport(
                    snapshot=pair,
                    analysis=analysis,
                    challenge=challenge,
                    simulation=simulation,
                    matched_news=matched_news,
                    lot_preview=lot_preview,
                    lot_note=lot_note,
                    action=action,
                    memory_review=memory_review,
                    trader_decision=trader_decision,
                    trade_projection=trade_projection,
                    llm_advisory=llm_advisory,
                    agent_verdict=agent_verdict,
                    llm_debate=llm_debate_result,
                    portfolio_sizing=portfolio_sizing_result,
                    edge_decay=edge_assessment,
                    playbook_signals=advisory_signals,
                    **playbook_fields(playbook),
                )
            )

        if auto_demo_enabled and can_manage and not can_open:
            bot_status = (
                "Position monitoring remains active; new entries are disabled. "
                + bot_status
            )
        # --- Research worker: auto-propose parameter changes from outcomes --- #
        # Generates proposals after enough new trades have closed. The worker
        # never auto-promotes; proposals await human review via the CLI.
        self._maybe_run_research_cycle(account_login=login)

        return DeskCycle(
            account=broker.account,
            reports=tuple(reports),
            headlines=tuple(headlines[:12]),
            news_status=news_status,
            calendar_events=tuple(calendar_events),
            calendar_status=calendar_status,
            journal_status=journal_status,
            bot_status=bot_status,
        )

    def _review_trade_paths(
        self,
        gateway: TradePathGateway,
        account_login: int,
    ) -> str:
        candidates = self.journal.pending_path_reviews(account_login, limit=3)
        if not candidates:
            return ""
        completed = 0
        unavailable = 0
        for candidate in candidates:
            if candidate.stop_distance is None:
                metrics = TradePathMetrics(
                    "UNAVAILABLE",
                    "Entry stop distance was not captured; R-based path analysis is unavailable.",
                    0,
                    None,
                    None,
                    None,
                    None,
                    (),
                )
            else:
                try:
                    ticks, read_status = gateway.read_trade_ticks(
                        candidate.symbol,
                        candidate.opened_at_msc,
                        candidate.closed_at_msc,
                        expected_account_login=account_login,
                    )
                except (RuntimeError, ValueError) as error:
                    ticks = ()
                    read_status = f"Tick history could not be read: {error}"
                metrics = analyze_trade_path(
                    side=candidate.side,
                    entry_price=candidate.entry_price,
                    stop_distance=candidate.stop_distance,
                    opened_at_msc=candidate.opened_at_msc,
                    closed_at_msc=candidate.closed_at_msc,
                    ticks=ticks,
                )
                if read_status != "OK":
                    metrics = TradePathMetrics(
                        "PARTIAL" if metrics.tick_count else "UNAVAILABLE",
                        read_status,
                        metrics.tick_count,
                        metrics.mfe_r,
                        metrics.mae_r,
                        metrics.mfe_time_seconds,
                        metrics.mae_time_seconds,
                        (),
                    )
            actual_net_r = (
                candidate.net_pnl / candidate.risk_cash
                if candidate.risk_cash is not None
                else None
            )
            self.journal.record_path_review(
                account_login=account_login,
                position_id=candidate.position_id,
                metrics=metrics,
                actual_net_r=actual_net_r,
            )
            self._record_learned_setup(candidate, metrics, actual_net_r)
            completed += metrics.status == "COMPLETE"
            unavailable += metrics.status == "UNAVAILABLE"
        # The memory critic needs reflections to exist before it can veto a
        # repeat setup; previously reflect_completed_trades had no callers.
        try:
            self.journal.reflect_completed_trades(account_login)
            self.learned_setups.save()
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            pass
        partial = len(candidates) - completed - unavailable
        return (
            f"Tick-path review: {completed} complete, {partial} partial, "
            f"{unavailable} unavailable."
        )

    def _record_learned_setup(self, candidate, metrics, actual_net_r) -> None:
        """Persist a reviewed trade as a reusable learned setup.

        This closes the learning loop: completed trades become comparable
        setups that feed the memory critic on future entries.
        """
        if actual_net_r is None or not math.isfinite(float(actual_net_r)):
            return
        stop_distance = candidate.stop_distance or 0.0
        direction = 1.0 if candidate.side == "BUY" else -1.0
        entry = float(candidate.entry_price)
        try:
            review = SimpleNamespace(
                symbol=candidate.symbol,
                side=candidate.side,
                strategy_id=BASELINE_STRATEGY,
                strategy_label=STRATEGY_LABELS.get(
                    BASELINE_STRATEGY, BASELINE_STRATEGY
                ),
                entry_price=entry,
                stop_price=entry - direction * stop_distance,
                target_price=entry + direction * stop_distance * 2.0,
                actual_net_r=float(actual_net_r),
                actual_outcome=(
                    "WIN" if actual_net_r > 0
                    else "LOSS" if actual_net_r < 0
                    else "BREAKEVEN"
                ),
                mfe_r=getattr(metrics, "mfe_r", None),
                mae_r=getattr(metrics, "mae_r", None),
                time_in_trade_seconds=max(
                    0,
                    int(
                        (candidate.closed_at_msc - candidate.opened_at_msc) / 1000
                    ),
                ),
                challenge_verdict="REVIEWED_FROM_PATH",
                should_have_been_blocked=False,
                improvement_note=getattr(metrics, "message", "") or "",
                lessons_learned=(
                    f"Realized {float(actual_net_r):+.2f}R with "
                    f"{metrics.status.lower()} tick-path coverage."
                ),
                alternative_exit_suggestions=(),
            )
            self.learned_setups = record_trade_as_learned_setup(
                self.learned_setups, review=review, source="MT5_PATH_REVIEW"
            )
        except (OSError, ValueError, TypeError, AttributeError):
            return

    def _close_position(
        self,
        ticket: int,
        symbol: str,
        account: AccountSnapshot,
        *,
        allow_live_orders: bool,
    ) -> str:
        if account.is_real:
            if not allow_live_orders or account.login is None:
                return "BLOCKED: live position closing requires authorization and a verified account login."
            if not isinstance(self.gateway, LiveOrderGateway):
                return "BLOCKED: configured MT5 gateway does not support live position closing."
            return self.gateway.close_live_position(
                ticket,
                symbol,
                live_authorized=allow_live_orders,
                expected_account_login=account.login,
            )
        return self.gateway.close_demo_position(ticket, symbol)

    def _place_order(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        account: AccountSnapshot,
        *,
        risk_percent: float,
        reward_risk: float,
        allow_live_orders: bool,
    ) -> str:
        if account.is_real:
            if not allow_live_orders or account.login is None:
                return "BLOCKED: live order submission requires authorization and a verified account login."
            if not hasattr(self.gateway, 'place_live_buy'):
                return "BLOCKED: configured MT5 gateway does not support live order submission."
            place_order = (
                self.gateway.place_live_buy
                if analysis.signal == "BUY"
                else self.gateway.place_live_sell
            )
            return place_order(
                pair,
                analysis,
                risk_percent=risk_percent,
                reward_risk=reward_risk,
                live_authorized=allow_live_orders,
                expected_account_login=account.login,
            )
        place_order = (
            self.gateway.place_demo_buy
            if analysis.signal == "BUY"
            else self.gateway.place_demo_sell
        )
        return place_order(
            pair,
            analysis,
            risk_percent=risk_percent,
            reward_risk=reward_risk,
        )
