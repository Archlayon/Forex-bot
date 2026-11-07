from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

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
from desk_journal import DemoTradeJournal, TradeMemoryReview
from desk_kill_switch import PortfolioKillSwitch
from desk_kronos import KronosAdapter
from desk_learned_setups import LearnedSetupsStore
from desk_learning import TradePathMetrics, TradeTick, analyze_trade_path
from desk_order_state import DemoOrderStateStore
from desk_paths import (
    STATE_PATH,
    ensure_user_data_directory,
    migrate_legacy_state,
)
from desk_projection import TradeProjection, project_trade
from desk_risk import RiskGuard
from desk_strategy import FAST_PERIOD, SLOW_PERIOD, STOP_ATR_MULTIPLIER, STRATEGY_LABELS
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


@dataclass(frozen=True)
class StrategyLabResult:
    symbol: str
    report_text: str
    report: object
    candles: tuple


@dataclass(frozen=True)
class StrategySweepResult:
    symbol: str
    scores: tuple
    best_strategy_id: str | None


def latest_completed_bar_timestamp(candles: tuple) -> int | None:
    if not candles:
        return None
    return max(c.timestamp for c in candles)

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
        news_gate_mode: str = "required",
    ):
        self.gateway = gateway or MT5DemoGateway()
        self.news_agent = news_agent or NewsResearchAgent()
        self.calendar_agent = calendar_agent or FinanceCalendarAgent()
        self.journal = journal or DemoTradeJournal()
        self.pair_agents = {symbol: PairResearchAgent() for symbol in SYMBOLS}
        self.challenge_agent = ChallengeAgent(
            local_llm_reviewer=local_llm_reviewer,
            blocked_trades_store=BlockedTradeStore.load(),
            news_gate_mode=news_gate_mode,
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
            max_correlated_exposure_percent=5.0,
        )
        self.order_state = DemoOrderStateStore(self.journal.path)
        self._orders_attempted_bars: set[tuple[str, int]] = set()
        self._signal_log: dict[str, tuple[str, str]] = {}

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
        calendar_events, calendar_status = self.calendar_agent.fetch()
        calendar_available = calendar_status.startswith("FinanceCalendar:")
        now = int(time.time())
        news_available = news_status.startswith("Finnhub:") and any(
            0 <= now - item.timestamp <= 24 * 60 * 60 for item in headlines
        )
        if news_status.startswith("Finnhub:") and not news_available:
            news_status = "Finnhub returned no fresh Forex headlines; new entries are blocked."
        open_position_count = sum(
            1
            for pair in broker.pairs
            for position in pair.positions
            if position.magic == DESK_MAGIC
        )

        reports = []
        for pair in broker.pairs:
            trade_projection = None
            trader_decision = None
            pair_agent = self.pair_agents.get(pair.requested_symbol)
            if pair_agent is None:
                pair_agent = PairResearchAgent()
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
                if (
                    (pair.requested_symbol, m5_close) in self._orders_attempted_bars
                    or self.order_state.has_order_attempt(pair.requested_symbol, m5_close)
                ):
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
            simulation = self.scenario_agent.simulate(pair.candles, matched_news)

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
                        h1_bias="UP" if analysis.fast_sma and analysis.slow_sma and analysis.fast_sma > analysis.slow_sma else "DOWN",
                        m15_bias="UP" if analysis.fast_sma and analysis.slow_sma and analysis.fast_sma > analysis.slow_sma else "DOWN",
                        m5_crossover="UP",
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
                    "session": analysis.session,
                    "regime": analysis.market_regime if hasattr(analysis, "market_regime") else "UNKNOWN",
                    "confluence": analysis.confluence_score,
                    "memory": "No comparable setups stored.",
                    "deterministic_risk_veto": not challenge.approved,
                    "research_summary": analysis.reason,
                    "timeframe_context": "; ".join(analysis.timeframe_status),
                }
                llm_advisory = self.local_llm_reviewer.review(setup, purpose="setup")
            except Exception:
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

            # Agent debate with dynamic confluence threshold
            agent_verdict = None
            if analysis.signal in {"BUY", "SELL"}:
                try:
                    # Compute dynamic confluence based on recent performance
                    # Use a simple heuristic: if daily guard is near limit, tighten
                    dynamic_min_confluence = compute_dynamic_confluence(
                        recent_win_rate=None,  # Will be populated from trade history
                        recent_drawdown_r=None,  # Will be populated from equity curve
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
                    memory_review=None,
                    trader_decision=trader_decision,
                    trade_projection=trade_projection,
                    llm_advisory=llm_advisory,
                    agent_verdict=agent_verdict,
                )
            )

        if auto_demo_enabled and can_manage and not can_open:
            bot_status = (
                "Position monitoring remains active; new entries are disabled. "
                + bot_status
            )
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
            completed += metrics.status == "COMPLETE"
            unavailable += metrics.status == "UNAVAILABLE"
        partial = len(candidates) - completed - unavailable
        return (
            f"Tick-path review: {completed} complete, {partial} partial, "
            f"{unavailable} unavailable."
        )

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
