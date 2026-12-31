from __future__ import annotations

import inspect
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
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
from desk_learning import TradeTick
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
    SYMBOL_SUFFIXES,
    AccountSnapshot,
    BrokerSnapshot,
    DemoDeal,
    MT5DemoGateway,
    OrderReceipt,
    PairSnapshot,
    PendingOrder,
    automatic_submission_stop,
)

# Containment only, not a solution to the filesystem race: no supported
# platform-level guarantee currently makes this state namespace unreplaceable
# through the gateway handoff. Keep this permanently blocked; there is no
# runtime setting that can enable submission. Automated closes remain blocked
# by mt5_demo.automatic_submission_stop as well.
_STATE_NAMESPACE_INTEGRITY_PROVEN = False
_STATE_NAMESPACE_BLOCK_MESSAGE = (
    "BLOCKED: state namespace integrity cannot be guaranteed; submission disabled."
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
        expected_account_login: int | None = None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> OrderReceipt: ...

    def place_demo_sell(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        expected_account_login: int | None = None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> OrderReceipt: ...

    def close_demo_position(
        self,
        ticket: int,
        symbol: str,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        required_trade_mode: int | None = None,
        expected_server: str | None = None,
    ) -> str: ...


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
        expected_server: str,
        expected_trade_mode: int,
    ) -> OrderReceipt: ...

    def place_live_sell(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        live_authorized: bool,
        expected_account_login: int,
        expected_server: str,
        expected_trade_mode: int,
    ) -> OrderReceipt: ...

    def close_live_position(
        self,
        ticket: int,
        symbol: str,
        *,
        live_authorized: bool,
        expected_account_login: int,
        expected_server: str,
        expected_trade_mode: int,
    ) -> OrderReceipt: ...


@runtime_checkable
class HistoricalDataGateway(Protocol):
    def read_backtest_pair(self, requested: str, count: int = 50_000) -> PairSnapshot: ...


@runtime_checkable
class DemoHistoryGateway(Protocol):
    def read_demo_deals(
        self,
        days: int = 30,
        *,
        expected_account_login: int,
        expected_server: str,
        expected_trade_mode: int,
    ) -> tuple[tuple[DemoDeal, ...], str]: ...


@runtime_checkable
class PendingOrdersGateway(Protocol):
    def read_open_orders(
        self,
        *,
        allow_live_orders: bool,
        expected_account_login: int,
        expected_server: str,
        expected_trade_mode: int,
    ) -> tuple[tuple[PendingOrder, ...] | None, str]: ...


@runtime_checkable
class LiveHistoryGateway(Protocol):
    def read_live_deals(
        self,
        days: int = 30,
        *,
        expected_account_login: int,
        expected_server: str,
        expected_trade_mode: int,
    ) -> tuple[tuple[DemoDeal, ...], str]: ...


def _history_deals_match_account(account: Any, deals: Any) -> bool:
    login = getattr(account, "login", None)
    server = getattr(account, "server", None)
    mode = getattr(account, "trade_mode", None)
    if (
        type(login) is not int
        or login <= 0
        or type(server) is not str
        or not server.strip()
        or type(mode) is not int
    ):
        return False
    expected_server = server.strip()
    try:
        return all(
            type(deal.account_login) is int
            and deal.account_login > 0
            and deal.account_login == login
            and type(deal.account_server) is str
            and bool(deal.account_server.strip())
            and deal.account_server == expected_server
            for deal in deals
        )
    except (AttributeError, TypeError):
        return False


def _read_identity_bound_history(gateway: Any, method_name: str, **kwargs: Any):
    """Call modern gateways with full identity; legacy support is test-fixture only.

    Runtime re-reads and compares the complete broker identity after every call,
    so old offline fixtures can keep their login-only signature without making
    a production history response eligible for the journal.
    """
    login = kwargs.get("expected_account_login")
    server = kwargs.get("expected_server")
    mode = kwargs.get("expected_trade_mode")
    if (
        type(login) is not int or login <= 0
        or not isinstance(server, str) or not server.strip()
        or type(mode) is not int
    ):
        raise RuntimeError("History read requires a complete positive login, server, and trade mode.")
    kwargs["expected_server"] = server.strip()
    method = getattr(gateway, method_name)
    signature = inspect.signature(method)
    parameters = signature.parameters
    has_var_kwargs = any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )
    missing = {"expected_server", "expected_trade_mode"} - set(parameters)
    if has_var_kwargs or not missing:
        return method(**kwargs)
    module = gateway.__class__.__module__
    is_test_fixture = module.startswith("test_") or module.startswith("tests.") or ".test_" in module
    if not is_test_fixture or "expected_account_login" not in parameters:
        raise RuntimeError("History gateway cannot accept the complete verified account identity.")
    if not kwargs.get("expected_server") or kwargs.get("expected_trade_mode") is None:
        raise RuntimeError("History fixture requires a complete account identity.")
    compatible = {name: value for name, value in kwargs.items() if name in parameters}
    return method(**compatible)


def _read_identity_bound_pending_orders(gateway: Any, **kwargs: Any):
    """Require full identity binding; pending-order reads have no legacy path."""
    method = getattr(gateway, "read_open_orders")
    parameters = inspect.signature(method).parameters
    has_var_kwargs = any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )
    if not has_var_kwargs and set(kwargs) - set(parameters):
        raise RuntimeError("Pending-order gateway cannot accept the complete account identity.")
    return method(**kwargs)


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
    can_open: bool = False


# Serialize all guard read/modify/write cycles in-process. The state-file lock
# below adds cross-process serialization; the independent submission interlock
# remains the execution boundary.
_DAILY_LOSS_GUARD_LOCK = threading.RLock()


class DailyLossGuard:
    """Persist a loss baseline bound to the full MT5 account identity."""

    def __init__(self, path: Path | None = None):
        self.path = STATE_PATH if path is None else path
        if path is None:
            ensure_user_data_directory()
            migrate_legacy_state(self.path)

    @contextmanager
    def _process_state_lock(self):
        """Serialize state reads and writes across independent processes."""
        lock_path = self.path.with_name(f"{self.path.name}.lock")
        if self.path.is_symlink() or lock_path.is_symlink():
            raise RuntimeError("Daily risk state or lock path is a symlink; refusing to continue.")
        try:
            with lock_path.open("a+b") as lock_file:
                if os.name == "nt":
                    import msvcrt

                    lock_file.seek(0, os.SEEK_END)
                    if lock_file.tell() == 0:
                        lock_file.write(bytes([0]))
                        lock_file.flush()
                        os.fsync(lock_file.fileno())
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                    try:
                        yield
                    finally:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError as error:
            raise RuntimeError(f"Could not lock daily risk state: {error}") from error

    def _read(self) -> dict[str, object]:
        if self.path.is_symlink():
            return {
                "date": self._trading_date(),
                "starting_equity": 0.0,
                "overall_starting_equity": 0.0,
                "daily_stopped": True,
                "overall_stopped": True,
            }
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
        if self.path.is_symlink():
            raise RuntimeError("Daily risk state path is a symlink; refusing to overwrite it.")
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            payload = json.dumps(data, indent=2, allow_nan=False).encode("utf-8")
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(descriptor, "wb") as state_file:
                state_file.write(payload)
                state_file.flush()
                os.fsync(state_file.fileno())
            os.replace(temporary, self.path)
            directory_fd = os.open(
                self.path.parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as error:
            raise RuntimeError(f"Could not persist daily risk state: {error}") from error
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _trading_date() -> str:
        today = datetime.now(timezone.utc).date()
        if today.weekday() == 5:
            today -= timedelta(days=1)
        elif today.weekday() == 6:
            today -= timedelta(days=2)
        return today.isoformat()

    @staticmethod
    def _valid_account_id(value: object) -> bool:
        return type(value) is int and value > 0

    @staticmethod
    def _valid_account_server(value: object) -> bool:
        return type(value) is str and bool(value.strip())

    @staticmethod
    def _valid_trade_mode(value: object) -> bool:
        return type(value) is int and value in (0, 1, 2)

    @staticmethod
    def _valid_baseline(value: object) -> bool:
        if type(value) not in (int, float):
            return False
        try:
            return math.isfinite(value) and value > 0
        except (OverflowError, TypeError):
            return False

    @staticmethod
    def _identity_block(message: str, *, mismatch: bool = True) -> RiskStatus:
        return RiskStatus(
            False,
            message,
            True,
            True,
            0.0,
            0.0,
            account_mismatch=mismatch,
        )

    @staticmethod
    def _validate(
        equity: float,
        max_daily_loss_percent: float,
        max_overall_loss_percent: float,
    ) -> None:
        if (
            any(type(value) not in (int, float) for value in (equity, max_daily_loss_percent, max_overall_loss_percent))
            or not math.isfinite(equity)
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
        account_server: str | None = None,
        trade_mode: int | None = None,
    ) -> RiskStatus:
        with _DAILY_LOSS_GUARD_LOCK:
            with self._process_state_lock():
                return self._evaluate_locked(
                    equity,
                    max_daily_loss_percent,
                    max_overall_loss_percent,
                    account_id,
                    account_server,
                    trade_mode,
                )

    def _evaluate_locked(
        self,
        equity: float,
        max_daily_loss_percent: float,
        max_overall_loss_percent: float,
        account_id: int | None,
        account_server: str | None = None,
        trade_mode: int | None = None,
    ) -> RiskStatus:
        """Evaluate under in-process and cross-process state locks."""
        self._validate(equity, max_daily_loss_percent, max_overall_loss_percent)
        today = self._trading_date()
        state_file_exists = self.path.exists()
        state = self._read()
        fresh_state = not state_file_exists and state == {}
        stored_account_id = state.get("account_id")
        full_identity_requested = account_server is not None or trade_mode is not None

        if not self._valid_account_id(account_id):
            return self._identity_block(
                "Current MT5 account identity is missing or invalid; refusing to use an equity baseline."
            )
        if full_identity_requested and (
            not self._valid_account_server(account_server)
            or not self._valid_trade_mode(trade_mode)
        ):
            return self._identity_block(
                "Current MT5 server or trade mode is missing or invalid; refusing to use an equity baseline."
            )
        expected_identity = (
            {"login": account_id, "server": account_server, "trade_mode": trade_mode}
            if full_identity_requested
            else None
        )

        if not fresh_state:
            stored_account_id = state.get("account_id")
            if not self._valid_account_id(stored_account_id):
                return self._identity_block(
                    "Saved risk state has a missing or invalid MT5 account identity; "
                    "reset the baseline manually for the verified account."
                )
            if stored_account_id != account_id:
                return self._identity_block(
                    "Saved risk baseline belongs to a different MT5 account; reset it manually."
                )
            if full_identity_requested:
                saved_identity = state.get("account_identity")
                if (
                    not isinstance(saved_identity, dict)
                    or type(saved_identity.get("login")) is not int
                    or type(saved_identity.get("server")) is not str
                    or type(saved_identity.get("trade_mode")) is not int
                    or saved_identity != expected_identity
                ):
                    return self._identity_block(
                        "Saved risk baseline is not bound to this full MT5 account identity; "
                        "reset it manually for the verified account."
                    )

            saved_date = state.get("date")
            try:
                valid_saved_date = (
                    isinstance(saved_date, str)
                    and date.fromisoformat(saved_date).isoformat() == saved_date
                    and saved_date <= today
                )
            except ValueError:
                valid_saved_date = False
            valid_stop_flags = (
                type(state.get("daily_stopped")) is bool
                and type(state.get("overall_stopped")) is bool
            )
            if (
                not valid_saved_date
                or not self._valid_baseline(state.get("starting_equity"))
                or not self._valid_baseline(state.get("overall_starting_equity"))
                or not valid_stop_flags
            ):
                return self._identity_block(
                    "Saved risk state has a missing or invalid baseline, date, or stop flag; "
                    "refusing to guess or clear a stop.",
                    mismatch=False,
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
        if full_identity_requested and state.get("account_identity") != expected_identity:
            state["account_identity"] = expected_identity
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

    def reset_overall_baseline(
        self,
        equity: float,
        account_id: int | None,
        account_server: str | None = None,
        trade_mode: int | None = None,
    ) -> str:
        with _DAILY_LOSS_GUARD_LOCK:
            with self._process_state_lock():
                return self._reset_overall_baseline_locked(
                    equity, account_id, account_server, trade_mode
                )

    def _reset_overall_baseline_locked(
        self,
        equity: float,
        account_id: int | None,
        account_server: str | None = None,
        trade_mode: int | None = None,
    ) -> str:
        """Persist a deliberate reset under both state locks."""
        if type(equity) not in (int, float) or not math.isfinite(equity) or equity <= 0:
            raise ValueError("Current account equity must be positive.")
        if not self._valid_account_id(account_id):
            raise ValueError("A verified positive MT5 account login is required to reset the baseline.")
        full_identity_requested = account_server is not None or trade_mode is not None
        if full_identity_requested and (
            not self._valid_account_server(account_server)
            or not self._valid_trade_mode(trade_mode)
        ):
            raise ValueError("Verified MT5 server and trade mode are required to reset the baseline.")
        expected_identity = (
            {"login": account_id, "server": account_server, "trade_mode": trade_mode}
            if full_identity_requested
            else None
        )
        state = self._read()
        stored_account_id = state.get("account_id")
        account_changed = (
            not self._valid_account_id(stored_account_id)
            or stored_account_id != account_id
            or (
                full_identity_requested
                and state.get("account_identity") != expected_identity
            )
        )
        state["overall_starting_equity"] = equity
        state["overall_stopped"] = False
        state["account_id"] = account_id
        if full_identity_requested:
            state["account_identity"] = expected_identity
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
        account_server: str | None = None,
        trade_mode: int | None = None,
    ) -> tuple[bool, str]:
        status = self.evaluate(
            equity,
            max_daily_loss_percent,
            max_overall_loss_percent,
            account_id,
            account_server,
            trade_mode,
        )
        return status.allowed, status.message

class _OrderOutcomePersistenceError(RuntimeError):
    """A broker response was received, but its durable outcome was not confirmed."""


def _require_order_transition_persisted(order_state: DemoOrderStateStore, method: str, **kwargs: Any) -> None:
    """Fail closed when an owner-token transition did not commit successfully."""
    try:
        persisted = getattr(order_state, method)(**kwargs)
    except Exception as error:
        raise _OrderOutcomePersistenceError(
            f"{method} raised {type(error).__name__}"
        ) from error
    if persisted is not True:
        raise _OrderOutcomePersistenceError(f"{method} did not confirm a durable state transition")


def _persist_order_result(
    order_state: DemoOrderStateStore,
    *,
    symbol: str,
    actual_symbol: str,
    side: str,
    closed_bar_timestamp: int,
    action: OrderReceipt | str,
    reservation_token: str | None = None,
) -> tuple[str, int | None]:
    """Persist typed outcomes; only exact requested-volume receipts are filled."""
    if isinstance(action, OrderReceipt) and action.state == "not_sent":
        _require_order_transition_persisted(
            order_state, "mark_order_not_sent",
            symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            reason=str(action), reservation_token=reservation_token,
        )
        return "not_sent", None

    if isinstance(action, OrderReceipt) and action.state == "rejected":
        _require_order_transition_persisted(
            order_state, "mark_order_rejected",
            symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            reason=str(action), reservation_token=reservation_token,
        )
        return "rejected", None

    if isinstance(action, OrderReceipt) and action.state == "filled":
        exact_fill = (
            action.broker_ticket is not None
            and action.executed_volume is not None
            and action.requested_volume is not None
            and action.executed_volume > 0
            and action.requested_volume > 0
            and math.isfinite(action.executed_volume)
            and math.isfinite(action.requested_volume)
            and abs(action.executed_volume - action.requested_volume)
            <= max(1e-8, action.requested_volume * 1e-8)
        )
        if exact_fill:
            _require_order_transition_persisted(
                order_state, "mark_order_filled",
                symbol=symbol,
                closed_bar_timestamp=closed_bar_timestamp,
                broker_ticket=action.broker_ticket,
                reservation_token=reservation_token,
                magic_number=DESK_MAGIC,
                comment=str(action),
                deal_ticket=action.deal_ticket,
                executed_volume=action.executed_volume,
                deal_tickets=action.deal_tickets,
            )
            return "filled", action.broker_ticket
        # A nominal DONE lacking reliable full-volume evidence stays unresolved.
        _require_order_transition_persisted(
            order_state, "mark_order_unknown",
            symbol=symbol,
            closed_bar_timestamp=closed_bar_timestamp,
            reason=f"DONE receipt lacks exact volume/ticket verification: {action}",
            broker_ticket=action.broker_ticket,
            deal_ticket=action.deal_ticket,
            executed_volume=action.executed_volume,
            deal_tickets=action.deal_tickets,
            reservation_token=reservation_token,
        )
        return "unknown", None

    if isinstance(action, OrderReceipt) and action.state == "partial":
        _require_order_transition_persisted(
            order_state, "mark_order_partial",
            symbol=symbol,
            closed_bar_timestamp=closed_bar_timestamp,
            reason=str(action),
            broker_ticket=action.broker_ticket,
            deal_ticket=action.deal_ticket,
            executed_volume=action.executed_volume,
            deal_tickets=action.deal_tickets,
            reservation_token=reservation_token,
        )
        return "partial", action.broker_ticket

    # A legacy/plain string cannot prove either no-send or a broker result.
    ticket = action.broker_ticket if isinstance(action, OrderReceipt) else None
    _require_order_transition_persisted(
        order_state, "mark_order_unknown",
        symbol=symbol,
        closed_bar_timestamp=closed_bar_timestamp,
        reason=str(action),
        broker_ticket=ticket,
        deal_ticket=action.deal_ticket if isinstance(action, OrderReceipt) else None,
        executed_volume=action.executed_volume if isinstance(action, OrderReceipt) else None,
        deal_tickets=action.deal_tickets if isinstance(action, OrderReceipt) else (),
        reservation_token=reservation_token,
    )
    return "unknown", None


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
        expected_account_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> str:
        """Reset only for a caller-anchored, complete account identity."""
        if type(allow_live_orders) is not bool:
            raise RuntimeError("Overall baseline reset requires an explicit boolean live-authorization value.")
        if (
            type(expected_account_login) is not int
            or expected_account_login <= 0
            or type(expected_account_server) is not str
            or not expected_account_server.strip()
            or type(expected_trade_mode) is not int
        ):
            raise RuntimeError(
                "Overall baseline reset requires a verified login, an expected server, and an expected trade mode."
            )
        broker = self.gateway.read_snapshot(SYMBOLS)
        account = broker.account
        if (
            account is None
            or type(account.login) is not int
            or account.login <= 0
            or type(account.server) is not str
            or not account.server.strip()
            or type(account.trade_mode) is not int
        ):
            raise RuntimeError(
                "Overall baseline requires a verified connected account with a positive login and full identity."
            )
        if (
            account.login != expected_account_login
            or account.server != expected_account_server
            or account.trade_mode != expected_trade_mode
        ):
            raise RuntimeError("MT5 account changed; the overall baseline was not reset.")
        if account.is_real and allow_live_orders is not True:
            raise RuntimeError("Live-account overall baseline reset requires current live authorization.")
        if not (account.is_demo or account.is_real):
            raise RuntimeError("This MT5 account mode is not eligible for an overall baseline reset.")
        return self.daily_guard.reset_overall_baseline(
            account.equity,
            account.login,
            account.server,
            account.trade_mode,
        )

    def _reconcile_unresolved_order_attempts(
        self,
        broker: BrokerSnapshot,
        deals: Sequence[DemoDeal],
        pending_orders: Sequence[PendingOrder] | None = None,
    ) -> str:
        """Reconcile only attempts bound to this exact account and broker tickets."""
        unresolved = self.order_state.unresolved_order_attempts()
        if not unresolved:
            return ""
        account = broker.account
        current_identity_valid = (
            account is not None
            and type(account.login) is int
            and account.login > 0
            and type(account.server) is str
            and bool(account.server.strip())
            and type(account.trade_mode) is int
        )
        reconciled = 0

        def finite_number(value: object) -> bool:
            if type(value) not in {int, float}:
                return False
            try:
                return math.isfinite(value)
            except (TypeError, ValueError, OverflowError):
                return False

        # The gateway history query is bounded to 30 days. Older attempts cannot
        # be discharged using a partial lookback.
        history_cutoff = int(time.time()) - 30 * 24 * 60 * 60
        for pending_record in unresolved:
            with self.order_state.reservation_lock(
                pending_record.symbol, pending_record.closed_bar_timestamp
            ):
                record = self.order_state.get_order_state(
                    pending_record.symbol, pending_record.closed_bar_timestamp
                )
                if record is None or record.state not in {"submitted", "unknown", "partial"}:
                    continue

                # Legacy attempts have no account anchor. Never adopt the current
                # account identity, even when a same-symbol ticket is visible.
                persisted_identity_valid = (
                    type(getattr(record, "account_login", None)) is int
                    and record.account_login > 0
                    and type(getattr(record, "account_server", None)) is str
                    and bool(record.account_server.strip())
                    and type(getattr(record, "account_trade_mode", None)) is int
                )
                identity_matches = (
                    current_identity_valid
                    and persisted_identity_valid
                    and record.account_login == account.login
                    and record.account_server == account.server
                    and record.account_trade_mode == account.trade_mode
                )
                if not identity_matches:
                    if record.state == "submitted":
                        self.order_state.reconcile_order_unknown(
                            symbol=record.symbol,
                            closed_bar_timestamp=record.closed_bar_timestamp,
                            reason=(
                                "Attempt account identity is missing, malformed, or differs "
                                "from the currently verified account; reconciliation is ambiguous."
                            ),
                            broker_ticket=record.broker_ticket,
                            deal_ticket=record.deal_ticket,
                            executed_volume=record.executed_volume,
                        )
                    continue
                # Attempt timestamps are persisted as Unix UTC seconds via time.time();
                # malformed legacy values are not coerced or guessed.
                if (
                    type(record.order_attempted_at) is not int
                    or record.order_attempted_at <= 0
                    or record.order_attempted_at < history_cutoff
                ):
                    continue

                def symbol_matches(broker_symbol: object) -> bool:
                    if type(broker_symbol) is not str or not broker_symbol:
                        return False
                    return (
                        broker_symbol == record.symbol
                        or any(broker_symbol == record.symbol + suffix for suffix in SYMBOL_SUFFIXES)
                        or any(record.symbol == broker_symbol + suffix for suffix in SYMBOL_SUFFIXES)
                    )

                # Tickets are the sole correlation key. Time, side, symbol,
                # magic and volume can reject contradictory evidence, never
                # select a deal for an attempt.
                known_deal_tickets = set()
                raw_deal_tickets = tuple(record.deal_tickets or ())
                if any(type(ticket) is not int or ticket <= 0 for ticket in raw_deal_tickets):
                    candidate_tickets_valid = False
                else:
                    candidate_tickets_valid = True
                    known_deal_tickets.update(raw_deal_tickets)
                if record.deal_ticket is not None:
                    if type(record.deal_ticket) is not int or record.deal_ticket <= 0:
                        candidate_tickets_valid = False
                    else:
                        known_deal_tickets.add(record.deal_ticket)
                if record.broker_ticket is not None and (
                    type(record.broker_ticket) is not int or record.broker_ticket <= 0
                ):
                    candidate_tickets_valid = False
                if not candidate_tickets_valid:
                    continue

                ticketed_deals: list[DemoDeal] = []
                for deal in deals:
                    # A persisted order ticket or deal ticket is required before
                    # any broker row is relevant to this attempt.
                    order_ticket = getattr(deal, "order_ticket", None)
                    deal_ticket = getattr(deal, "ticket", None)
                    ticket_relevant = (
                        record.broker_ticket is not None
                        and order_ticket == record.broker_ticket
                    ) or (type(deal_ticket) is int and deal_ticket in known_deal_tickets)
                    if not ticket_relevant:
                        continue
                    login = getattr(deal, "account_login", None)
                    server = getattr(deal, "account_server", None)
                    identity_fields_valid = (
                        type(login) is int
                        and login > 0
                        and type(server) is str
                        and bool(server.strip())
                        and type(getattr(deal, "magic_number", None)) is int
                        and type(deal_ticket) is int
                        and deal_ticket > 0
                        and type(order_ticket) is int
                        and order_ticket > 0
                    )
                    if not identity_fields_valid:
                        ticketed_deals = []
                        break
                    if (
                        login != record.account_login
                        or server != record.account_server
                        or deal.magic_number != DESK_MAGIC
                        or not symbol_matches(getattr(deal, "symbol", None))
                        or getattr(deal, "side", None) != record.side
                        or type(getattr(deal, "entry", None)) is not str
                        or deal.entry.upper() not in {"IN", "ENTRY_IN"}
                        or not finite_number(getattr(deal, "volume", None))
                        or deal.volume <= 0
                    ):
                        ticketed_deals = []
                        break
                    ticketed_deals.append(deal)

                # Duplicate deal IDs are never added twice. Conflicting copies
                # make the evidence ambiguous and cannot establish a fill.
                by_deal_ticket: dict[int, DemoDeal] = {}
                conflicting_duplicate = False
                for deal in ticketed_deals:
                    prior = by_deal_ticket.get(deal.ticket)
                    if prior is not None and prior != deal:
                        conflicting_duplicate = True
                        break
                    by_deal_ticket[deal.ticket] = deal
                if conflicting_duplicate or not ticketed_deals:
                    matching_deals: list[DemoDeal] = []
                    selected_ticket = None
                else:
                    groups: dict[int, list[DemoDeal]] = {}
                    for deal in by_deal_ticket.values():
                        groups.setdefault(deal.order_ticket, []).append(deal)
                    if record.broker_ticket is not None:
                        selected_ticket = record.broker_ticket
                        selected_deals = groups.get(selected_ticket, [])
                        known_tickets_agree = (
                            not known_deal_tickets
                            or known_deal_tickets.issubset(set(by_deal_ticket))
                            and all(by_deal_ticket[ticket].order_ticket == selected_ticket
                                    for ticket in known_deal_tickets)
                        )
                    elif known_deal_tickets:
                        selected_orders = {
                            by_deal_ticket[ticket].order_ticket
                            for ticket in known_deal_tickets
                            if ticket in by_deal_ticket
                        }
                        all_known_present = known_deal_tickets.issubset(set(by_deal_ticket))
                        known_tickets_agree = all_known_present and len(selected_orders) == 1
                        selected_ticket = next(iter(selected_orders)) if known_tickets_agree else None
                        selected_deals = groups.get(selected_ticket, []) if selected_ticket is not None else []
                    else:
                        selected_ticket = None
                        selected_deals = []
                        known_tickets_agree = False
                    matching_deals = selected_deals if known_tickets_agree else []

                # Active orders are relevant only when their broker ticket is
                # already tied to the attempt by its persisted or matched ticket.
                matching_pending: list[PendingOrder] = []
                if pending_orders is not None and selected_ticket is not None:
                    malformed_pending = False
                    for order in pending_orders:
                        ticket = getattr(order, "ticket", None)
                        if ticket != selected_ticket:
                            continue
                        if (
                            type(getattr(order, "account_login", None)) is not int
                            or order.account_login != record.account_login
                            or type(getattr(order, "magic_number", None)) is not int
                            or order.magic_number != DESK_MAGIC
                            or getattr(order, "side", None) != record.side
                            or not symbol_matches(getattr(order, "symbol", None))
                            or not finite_number(getattr(order, "volume_current", None))
                            or order.volume_current < 0
                        ):
                            malformed_pending = True
                            break
                        matching_pending.append(order)
                    if malformed_pending:
                        matching_deals = []

                deal_tickets = tuple(sorted({item.ticket for item in matching_deals}))
                filled_volume = sum(item.volume for item in matching_deals)
                requested = record.volume
                requested_valid = finite_number(requested)
                exact_volume = (
                    bool(matching_deals)
                    and finite_number(filled_volume)
                    and requested_valid
                    and requested > 0
                    and abs(filled_volume - requested) <= max(1e-8, requested * 1e-8)
                )
                if exact_volume and pending_orders is not None and not matching_pending:
                    filled = self.order_state.reconcile_order_filled_if_ticket_unique(
                        symbol=record.symbol,
                        closed_bar_timestamp=record.closed_bar_timestamp,
                        broker_ticket=selected_ticket,
                        account_login=record.account_login,
                        account_server=record.account_server,
                        account_trade_mode=record.account_trade_mode,
                        magic_number=DESK_MAGIC,
                        deal_ticket=deal_tickets[-1],
                        executed_volume=filled_volume,
                        deal_tickets=deal_tickets,
                        comment="Reconciled by account-bound broker ticket; no remainder order is open.",
                    )
                    if filled:
                        reconciled += 1
                    continue

                if matching_deals:
                    requested_text = f"{requested:g}" if requested_valid else "invalid"
                    self.order_state.reconcile_order_partial(
                        symbol=record.symbol,
                        closed_bar_timestamp=record.closed_bar_timestamp,
                        reason=(
                            f"Account-bound broker ticket evidence shows {filled_volume:g} of "
                            f"{requested_text} volume across deal tickets {deal_tickets}; "
                            "full fill and absence of a remainder order were not both verified."
                        ),
                        broker_ticket=selected_ticket,
                        deal_ticket=deal_tickets[-1],
                        executed_volume=filled_volume,
                        deal_tickets=deal_tickets,
                    )
                elif record.state == "submitted":
                    self.order_state.reconcile_order_unknown(
                        symbol=record.symbol,
                        closed_bar_timestamp=record.closed_bar_timestamp,
                        reason=(
                            "No conclusive account-bound broker ticket evidence was available; "
                            "empty history, open orders, and positions cannot prove rejection or execution."
                        ),
                        broker_ticket=record.broker_ticket,
                        deal_ticket=record.deal_ticket,
                        executed_volume=record.executed_volume,
                    )
        remaining = len(self.order_state.unresolved_order_attempts())
        if remaining:
            return f"{remaining} durable order attempt(s) remain unresolved; account-bound broker evidence is incomplete or ambiguous."
        return f"{reconciled} durable order attempt(s) reconciled."

    def reset_portfolio_kill_switch(
        self,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        expected_account_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> str:
        """Reset only after a fresh, identity-checked broker snapshot."""
        if type(allow_live_orders) is not bool:
            raise RuntimeError("Kill-switch reset requires an explicit boolean live-authorization value.")
        if (
            isinstance(expected_account_login, bool)
            or not isinstance(expected_account_login, int)
            or expected_account_login <= 0
            or not isinstance(expected_account_server, str)
            or not expected_account_server.strip()
            or isinstance(expected_trade_mode, bool)
            or not isinstance(expected_trade_mode, int)
        ):
            raise RuntimeError(
                "Kill-switch reset requires the expected positive login, server, and trade mode."
            )
        broker = self.gateway.read_snapshot(SYMBOLS)
        account = broker.account
        if (
            account is None
            or isinstance(account.login, bool)
            or not isinstance(account.login, int)
            or account.login <= 0
            or isinstance(account.trade_mode, bool)
            or not isinstance(account.trade_mode, int)
            or not isinstance(account.server, str)
            or not account.server.strip()
        ):
            raise RuntimeError(
                "Kill-switch reset requires a verified connected account with a positive login and server."
            )
        if (
            expected_account_login is None
            or expected_account_login <= 0
            or account.login != expected_account_login
            or not expected_account_server
            or account.server != expected_account_server
            or expected_trade_mode is None
            or account.trade_mode != expected_trade_mode
        ):
            raise RuntimeError("MT5 account changed; the kill-switch was not reset.")
        if account.is_real and allow_live_orders is not True:
            raise RuntimeError("Live-account kill-switch reset requires current live authorization.")
        if not (account.is_demo or account.is_real):
            raise RuntimeError("This MT5 account mode is not eligible for a kill-switch reset.")
        unresolved = self.order_state.unresolved_order_attempts()
        if unresolved:
            raise RuntimeError(
                "Kill-switch reset refused: unresolved order attempts require broker reconciliation first."
            )
        # Reset is only safe after a fresh, account-verified broker history
        # sync. The journal timestamp fence then excludes late-arriving closes
        # from before the reset; the regular entry path still blocks on any
        # subsequent history-sync failure.
        if account.is_real:
            if not isinstance(self.gateway, LiveHistoryGateway):
                raise RuntimeError("Kill-switch reset refused: live deal-history sync is unavailable.")
            deals, history_status = _read_identity_bound_history(
                self.gateway,
                "read_live_deals",
                days=365,
                expected_account_login=account.login,
                expected_server=account.server,
                expected_trade_mode=account.trade_mode,
            )
        else:
            if not isinstance(self.gateway, DemoHistoryGateway):
                raise RuntimeError("Kill-switch reset refused: deal-history sync is unavailable.")
            deals, history_status = _read_identity_bound_history(
                self.gateway,
                "read_demo_deals",
                days=365,
                expected_account_login=account.login,
                expected_server=account.server,
                expected_trade_mode=account.trade_mode,
            )
        if not history_status.startswith("Synced"):
            raise RuntimeError(
                f"Kill-switch reset refused: broker deal-history sync is not current ({history_status})."
            )
        if any(deal.account_login != account.login for deal in deals):
            raise RuntimeError("Kill-switch reset refused: synchronized deals do not match the verified account.")
        # A successful history response may legitimately contain no deals, so
        # per-deal account_login checks alone cannot prove which account was
        # synced. Re-read the broker identity after history has completed and
        # before mutating the journal or clearing the latch.
        synced_account = self.gateway.read_snapshot(SYMBOLS).account
        if (
            synced_account is None
            or isinstance(synced_account.login, bool)
            or not isinstance(synced_account.login, int)
            or synced_account.login <= 0
            or synced_account.login != account.login
            or synced_account.login != expected_account_login
            or isinstance(synced_account.trade_mode, bool)
            or not isinstance(synced_account.trade_mode, int)
            or synced_account.trade_mode != account.trade_mode
            or not isinstance(synced_account.server, str)
            or not synced_account.server.strip()
            or synced_account.server != account.server
        ):
            raise RuntimeError(
                "MT5 account changed during deal-history sync; the kill-switch was not reset."
            )
        if any(deal.account_server != account.server for deal in deals):
            raise RuntimeError(
                "Kill-switch reset refused: synchronized deals must carry the verified account server."
            )
        self.journal.record_deals(deals, account_server=account.server)
        self.portfolio_kill_switch.reset(self.journal, account.login, account.server)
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
        expected_account_server: str | None = None,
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
        # If this caller has no session identity, the first complete broker
        # snapshot becomes the cycle's prior identity. UI automation supplies
        # its captured identity explicitly, so a reconnect swap is still caught.
        if expected_account_login is None and broker.account.is_demo:
            expected_account_login = broker.account.login
        if expected_account_server is None:
            expected_account_server = broker.account.server
        if expected_trade_mode is None:
            expected_trade_mode = broker.account.trade_mode
        account_identity_matches = (
            expected_account_login is not None
            and not isinstance(expected_account_login, bool)
            and expected_account_login > 0
            and broker.account.login == expected_account_login
            and isinstance(expected_account_server, str)
            and bool(expected_account_server.strip())
            and broker.account.server == expected_account_server
            and bool(broker.account.server.strip())
            and expected_trade_mode is not None
            and broker.account.trade_mode == expected_trade_mode
        )
        account_allowed = account_identity_matches and (
            broker.account.is_demo
            or (
                broker.account.is_real
                and allow_live_orders
                and broker.account.login is not None
            )
        )
        bot_status = "Automation stopped by unconditional source-code safety stop."
        can_open = False
        can_manage = False
        risk_actions: dict[str, str] = {}
        if can_open and any(not pair.positions_available for pair in broker.pairs):
            can_open = False
            bot_status = "BLOCKED: MT5 could not confirm all open positions; new entries are halted."
        unresolved_attempts = ()
        try:
            unresolved_attempts = self.order_state.unresolved_order_attempts()
        except Exception as error:
            can_open = False
            bot_status = (
                "BLOCKED: durable order-attempt state could not be verified; "
                f"new entries are halted ({type(error).__name__})."
            )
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
        elif auto_demo_enabled and account_allowed:
            risk_status_account_id = broker.account.login
            risk_status_trade_mode = broker.account.trade_mode
            risk_status_server = broker.account.server
            try:
                risk_status = self.daily_guard.evaluate(
                    broker.account.equity,
                    max_daily_loss_percent,
                    max_overall_loss_percent,
                    broker.account.login,
                    broker.account.server,
                    broker.account.trade_mode,
                )
            except Exception as error:
                # A broken/corrupt/unwritable risk store must never make the
                # previously eligible entry gate true. No closes are attempted
                # from an untrusted risk result.
                risk_status = RiskStatus(
                    False,
                    "Daily risk state could not be verified; new entries are halted "
                    f"({type(error).__name__}).",
                    True,
                    True,
                    0.0,
                    0.0,
                )
            can_open = can_open and risk_status.allowed
            bot_status = f"Automation stopped. {risk_status.message}"
            if risk_status.close_required:
                close_identity_verified = (
                    automatic_submission_stop("closing") is None
                    and (broker.account.is_demo or (broker.account.is_real and allow_live_orders))
                    and broker.account.login is not None
                    and bool(broker.account.server.strip())
                    and broker.account.login == risk_status_account_id
                    and broker.account.trade_mode == risk_status_trade_mode
                    and broker.account.server == risk_status_server
                    and not risk_status.account_mismatch
                    and (
                        expected_account_login is None
                        or broker.account.login == expected_account_login
                    )
                    and (
                        expected_trade_mode is None
                        or broker.account.trade_mode == expected_trade_mode
                    )
                    and (
                        expected_account_server is None
                        or broker.account.server == expected_account_server
                    )
                )
                if not close_identity_verified:
                    close_stop = automatic_submission_stop("closing")
                    for pair in broker.pairs:
                        risk_actions[pair.requested_symbol] = (
                            close_stop
                            or "BLOCKED: emergency close requires an authorized account with verified login, "
                            "server, and mode."
                        )
                unconfirmed_pairs = [
                    pair.requested_symbol
                    for pair in broker.pairs
                    if not pair.positions_available
                ]
                for pair in broker.pairs if close_identity_verified else ():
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
                if (
                    broker.account is None
                    or broker.account.trade_mode != risk_status_trade_mode
                    or broker.account.login != risk_status_account_id
                    or broker.account.server != risk_status_server
                    or not (
                        broker.account.is_demo
                        or (broker.account.is_real and allow_live_orders)
                    )
                ):
                    raise RuntimeError(
                        "MT5 account identity changed during emergency liquidation; refusing further orders."
                    )
                refreshed_risk = self.daily_guard.evaluate(
                    broker.account.equity,
                    max_daily_loss_percent,
                    max_overall_loss_percent,
                    broker.account.login,
                    broker.account.server,
                    broker.account.trade_mode,
                )
                if refreshed_risk.account_mismatch:
                    raise RuntimeError(
                        "MT5 account changed during emergency liquidation; refusing further orders."
                    )
                if (
                    refreshed_risk.close_required
                    and automatic_submission_stop("closing") is None
                ):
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
                    if (
                        broker.account is None
                        or broker.account.trade_mode != risk_status_trade_mode
                        or broker.account.server != risk_status_server
                        or not (
                            broker.account.is_demo
                            or (broker.account.is_real and allow_live_orders)
                        )
                    ):
                        raise RuntimeError(
                            "Could not verify the same MT5 account identity after emergency liquidation."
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
        history_supported = (
            isinstance(self.gateway, DemoHistoryGateway)
            or (broker.account.is_real and isinstance(self.gateway, LiveHistoryGateway))
        )
        history_verified = False
        if history_supported:
            try:
                if broker.account.is_real:
                    if isinstance(self.gateway, LiveHistoryGateway) and broker.account.login is not None:
                        deals, history_status = _read_identity_bound_history(
                            self.gateway,
                            "read_live_deals",
                            expected_account_login=broker.account.login,
                            expected_server=broker.account.server,
                            expected_trade_mode=broker.account.trade_mode,
                        )
                    else:
                        deals, history_status = (), "Live deal-history sync is unavailable."
                else:
                    deals, history_status = _read_identity_bound_history(
                        self.gateway,
                        "read_demo_deals",
                        expected_account_login=broker.account.login,
                        expected_server=broker.account.server,
                        expected_trade_mode=broker.account.trade_mode,
                    )
            except Exception as error:
                deals, history_status = (), f"Deal-history sync raised {type(error).__name__}."
            account_history_ok = _history_deals_match_account(broker.account, deals)
            # Re-check login, server, and mode after history returns.
            try:
                history_account = self.gateway.read_snapshot(SYMBOLS).account
                identity_unchanged = (
                    history_account is not None
                    and type(history_account.login) is int
                    and history_account.login > 0
                    and isinstance(history_account.server, str)
                    and bool(history_account.server.strip())
                    and type(history_account.trade_mode) is int
                    and history_account.login == broker.account.login
                    and history_account.server.strip() == broker.account.server.strip()
                    and history_account.trade_mode == broker.account.trade_mode
                )
            except Exception:
                identity_unchanged = False
            account_history_ok = account_history_ok and identity_unchanged
            identity_verified = history_status.startswith("Synced") and account_history_ok
            history_verified = identity_verified
            history_persisted = False
            if not history_status.startswith("Synced"):
                can_open = False
                bot_status = (
                    f"BLOCKED: deal-history sync failed ({history_status}); "
                    "new entries halted until sync succeeds."
                )
            elif not account_history_ok:
                can_open = False
                deals = ()
                bot_status = (
                    "BLOCKED: synchronized deal history does not match the connected account; "
                    "new entries halted until account history is verified."
                )
            if identity_verified:
                try:
                    journaled_deals = self.journal.record_deals(
                        deals, account_server=broker.account.server.strip()
                    )
                except Exception as error:
                    history_verified = False
                    can_open = False
                    journaled_deals = 0
                    journal_status_error = type(error).__name__
                    bot_status = (
                        "BLOCKED: account identity and history were verified, but journal "
                        f"persistence failed ({journal_status_error}); new entries are halted."
                    )
                else:
                    history_persisted = True
                    journal_status_error = None
            else:
                journaled_deals = 0
                journal_status_error = None
            journal_status = f"{history_status} {journaled_deals} new deal(s) journaled."
            if not identity_verified:
                journal_status += " Unverified or incomplete account history was not persisted."
            elif not history_persisted:
                journal_status += " Account identity/history verified, but journal persistence failed."
            if history_verified:
                try:
                    reflected = self.journal.reflect_completed_trades(
                        account_login=broker.account.login,
                        account_server=broker.account.server.strip(),
                    )
                    journal_status += f" {reflected} completed trade reflection(s) refreshed."
                except Exception as error:
                    journal_status += (
                        " Completed-trade reflection refresh failed; no learning evidence "
                        f"was assumed ({type(error).__name__})."
                    )
        else:
            journal_status = (
                "Local trade-decision journal is active; this gateway does not support "
                "MT5 deal-history reconciliation."
            )
        reconciliation_ok = True
        try:
            unresolved_for_reconciliation = self.order_state.unresolved_order_attempts()
            if not unresolved_for_reconciliation:
                reconciliation_status = ""
            elif not history_verified:
                reconciliation_ok = False
                can_open = False
                reconciliation_status = (
                    "BLOCKED: unresolved order attempts were retained because deal history "
                    "was not completely verified for the connected account."
                )
            else:
                pending_orders = None
                pending_status = "This gateway cannot verify active pending orders."
                pending_identity_stable = True
                if isinstance(self.gateway, PendingOrdersGateway):
                    try:
                        pending_orders, pending_status = _read_identity_bound_pending_orders(
                            self.gateway,
                            allow_live_orders=allow_live_orders,
                            expected_account_login=broker.account.login,
                            expected_server=broker.account.server,
                            expected_trade_mode=broker.account.trade_mode,
                        )
                        pending_account = self.gateway.read_snapshot(SYMBOLS).account
                        pending_identity_stable = (
                            pending_account is not None
                            and type(pending_account.login) is int
                            and pending_account.login > 0
                            and type(pending_account.server) is str
                            and bool(pending_account.server.strip())
                            and type(pending_account.trade_mode) is int
                            and type(broker.account.login) is int
                            and type(broker.account.server) is str
                            and type(broker.account.trade_mode) is int
                            and pending_account.login == broker.account.login
                            and pending_account.server == broker.account.server
                            and pending_account.trade_mode == broker.account.trade_mode
                        )
                        if (
                            not pending_status.startswith("Verified")
                            or pending_orders is None
                            or not pending_identity_stable
                            or any(
                                type(getattr(order, "account_login", None)) is not int
                                or order.account_login != broker.account.login
                                for order in pending_orders
                            )
                        ):
                            pending_orders = None
                    except Exception as error:
                        pending_orders = None
                        pending_identity_stable = False
                        pending_status = f"Pending-order verification failed ({type(error).__name__})."
                if not pending_identity_stable:
                    can_open = False
                    reconciliation_ok = False
                    reconciliation_status = (
                        "BLOCKED: account identity changed during pending-order verification; "
                        "unresolved attempts were retained."
                    )
                else:
                    reconciliation_status = self._reconcile_unresolved_order_attempts(
                        broker, deals, pending_orders
                    )
                    if pending_orders is None:
                        reconciliation_status = (
                            f"{reconciliation_status} Active-order absence was not verified "
                            f"({pending_status}); entries remain blocked while attempts are unresolved."
                        )
        except Exception as error:
            can_open = False
            reconciliation_ok = False
            reconciliation_status = (
                "BLOCKED: durable order-attempt reconciliation failed; "
                f"new entries remain halted ({type(error).__name__})."
            )
        if (
            self.portfolio_kill_switch.status.reset_watermark is not None
            and (not history_verified or not reconciliation_ok)
        ):
            can_open = False
            bot_status = (
                "BLOCKED: reset-watermarked loss history cannot be reconciled; "
                "new entries remain halted until verified broker history is available."
            )
        if reconciliation_status:
            journal_status = journal_status + " " + reconciliation_status
        try:
            unresolved_order_attempts = self.order_state.unresolved_order_attempts()
        except Exception as error:
            unresolved_order_attempts = ()
            can_open = False
            bot_status = (
                "Automation stopped: durable order-attempt state could not be verified; "
                f"new entries stay disabled ({type(error).__name__})."
            )
        if unresolved_order_attempts:
            can_open = False
            if (
                self.portfolio_kill_switch.status.reset_watermark is not None
                and not history_verified
            ):
                bot_status = (
                    "BLOCKED: reset-watermarked loss history cannot be reconciled; "
                    f"{len(unresolved_order_attempts)} unresolved durable order attempt(s) also remain. "
                    "New entries stay disabled until verified broker history and conclusive order evidence are available."
                )
            else:
                bot_status = (
                    f"Automation stopped: {len(unresolved_order_attempts)} unresolved durable order attempt(s) remain; "
                    "new entries stay disabled until broker evidence is conclusive."
                )

        # The streak guard is a journal safety check, not an entry permission.
        # Evaluate it once per identity-verified cycle even while the source-level
        # submission stop keeps can_open/can_manage false, and before signals are
        # analyzed so WAIT/no-signal cycles still latch threshold losses.
        loss_streak_stopped: bool | None = None
        loss_streak_block_reason = ""
        if auto_demo_enabled and account_allowed:
            reset_watermark_active = (
                self.portfolio_kill_switch.status.reset_watermark is not None
            )

            def latch_unverified_loss_streak(reason: str) -> str:
                """Persist a fail-closed streak latch without claiming failed writes."""
                self.portfolio_kill_switch.status.loss_stopped = True
                self.portfolio_kill_switch.status.last_updated = int(time.time())
                try:
                    self.portfolio_kill_switch.save()
                except Exception as error:
                    return (
                        f"{reason} Latch persistence failed ({type(error).__name__}); "
                        "the current cycle remains blocked, but durable persistence is unconfirmed."
                    )
                return f"{reason} Loss-streak latch was persisted."

            if history_supported and not history_verified:
                loss_streak_stopped = True
                loss_streak_block_reason = latch_unverified_loss_streak(
                    "BLOCKED: account-bound deal history could not be verified; "
                    "the loss-streak check fails closed."
                )
            elif reset_watermark_active and not reconciliation_ok:
                # A reset fence must not fall back to an unfenced/stale count.
                loss_streak_stopped = True
                loss_streak_block_reason = latch_unverified_loss_streak(
                    "BLOCKED: reset-watermarked loss history could not be reconciled; "
                    "the loss-streak check fails closed."
                )
            else:
                try:
                    loss_streak_stopped = self.portfolio_kill_switch.is_stopped(
                        self.journal, broker.account.login, broker.account.server
                    )
                    if loss_streak_stopped:
                        # is_stopped() fails closed on journal/query errors, but
                        # those cases need the same durable latch as a threshold.
                        if not self.portfolio_kill_switch.status.loss_stopped:
                            loss_streak_block_reason = latch_unverified_loss_streak(
                                "BLOCKED: portfolio loss-streak journal could not be verified; "
                                "the switch fails closed."
                            )
                        else:
                            loss_streak_block_reason = (
                                "BLOCKED: portfolio loss-streak kill switch is active "
                                f"({self.portfolio_kill_switch.status.consecutive_losses} "
                                "consecutive losses; threshold "
                                f"{self.portfolio_kill_switch.status.loss_threshold})."
                            )
                except Exception as error:
                    # A failed persistence write leaves the in-memory latch set;
                    # this cycle remains blocked and reports the durability error.
                    loss_streak_stopped = True
                    loss_streak_block_reason = latch_unverified_loss_streak(
                        "BLOCKED: loss-streak check or latch persistence failed "
                        f"({type(error).__name__}); entries remain halted."
                    )
            if loss_streak_stopped:
                can_open = False

        path_gateway = self.gateway
        if (
            isinstance(broker.account.login, int)
            and not isinstance(broker.account.login, bool)
            and broker.account.login > 0
            and isinstance(broker.account.server, str)
            and broker.account.server.strip()
            and isinstance(path_gateway, TradePathGateway)
        ):
            path_status = self._review_trade_paths(
                path_gateway,
                broker.account.login,
                broker.account.server.strip(),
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

            memory_review = None
            memory_review_error = None
            if analysis.signal in {"BUY", "SELL"} and not (history_verified and account_identity_matches):
                memory_review_error = "complete account identity and history were not verified"
            if (
                analysis.signal in {"BUY", "SELL"}
                and history_verified
                and account_identity_matches
                and isinstance(broker.account.login, int)
                and not isinstance(broker.account.login, bool)
                and broker.account.login > 0
                and isinstance(broker.account.server, str)
                and broker.account.server.strip()
            ):
                try:
                    memory_review = self.journal.review_trade_memory(
                        account_login=broker.account.login,
                        account_server=broker.account.server.strip(),
                        symbol=pair.requested_symbol,
                        side=analysis.signal,
                        strategy_id=analysis.strategy_id,
                        strategy_version="mtf-h4-h1-m30-m15-m5-v2",
                        session=analysis.session,
                        market_regime=getattr(analysis, "market_regime", "UNKNOWN") or "UNKNOWN",
                        high_impact_event=bool(relevant_high_impact_events(
                            pair.requested_symbol, calendar_events
                        )),
                    )
                except Exception as error:
                    memory_review_error = type(error).__name__
            action = risk_actions.get(pair.requested_symbol, "No action.")
            receipt_status = None
            receipt_ticket = None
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
                    elif loss_streak_stopped:
                        action = loss_streak_block_reason or (
                            "BLOCKED: portfolio loss-streak kill switch is active."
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
                    elif memory_review_error:
                        action = (
                            "BLOCKED: account-scoped trade-memory review could not be read "
                            f"({memory_review_error}); entry remains halted."
                        )
                    elif memory_review is not None and memory_review.blocks_entry:
                        action = "BLOCKED: " + memory_review.verdict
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
                        self.journal,
                        broker.account.login if broker.account else None,
                        broker.account.server if broker.account else None,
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
                            reservation_won = False
                            try:
                                action, reservation_won = self._reserve_and_submit(
                                    symbol=pair.requested_symbol,
                                    side=analysis.signal,
                                    closed_bar_timestamp=m5_close,
                                    volume=lot_preview,
                                    stop_loss=stop_loss,
                                    take_profit=take_profit,
                                    order_type=analysis.signal,
                                    account_login=broker.account.login if broker.account is not None else None,
                                    account_server=broker.account.server if broker.account is not None else None,
                                    account_trade_mode=broker.account.trade_mode if broker.account is not None else None,
                                    submit=lambda: self._place_order(
                                        pair, analysis, broker.account,
                                        risk_percent=risk_percent,
                                        reward_risk=reward_risk,
                                        allow_live_orders=allow_live_orders,
                                    ),
                                )
                                if reservation_won:
                                    # Until durable state proves otherwise, assume exposure:
                                    # typed partial/under-specified fills remain unresolved.
                                    receipt_status = "unknown"
                                    submitted = self.order_state.get_order_state(
                                        pair.requested_symbol, m5_close
                                    )
                                    if submitted is not None:
                                        receipt_status = submitted.state
                                        receipt_ticket = submitted.broker_ticket
                            except (OSError, sqlite3.Error, ValueError) as error:
                                # The broker call may have happened before persistence failed.
                                receipt_status = "unknown"
                                action = f"BLOCKED: durable order reservation/submission failed ({error})."
                            if advisory_note:
                                action += advisory_note
                            if receipt_status == "filled" and receipt_ticket is not None:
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
                                context_scope_ok = False
                                if (
                                    history_verified and account_identity_matches
                                    and isinstance(broker.account.login, int)
                                    and not isinstance(broker.account.login, bool)
                                    and broker.account.login > 0
                                    and isinstance(broker.account.server, str)
                                    and broker.account.server.strip()
                                ):
                                    try:
                                        context_account = self.gateway.read_snapshot(SYMBOLS).account
                                        context_scope_ok = (
                                            context_account is not None
                                            and context_account.login == broker.account.login
                                            and isinstance(context_account.server, str)
                                            and context_account.server.strip() == broker.account.server.strip()
                                            and context_account.trade_mode == broker.account.trade_mode
                                        )
                                    except Exception:
                                        context_scope_ok = False
                                if context_scope_ok:
                                    try:
                                        self.journal.record_trade_context(
                                            account_login=broker.account.login,
                                            account_server=broker.account.server.strip(),
                                            order_ticket=receipt_ticket,
                                            symbol=pair.requested_symbol,
                                            side=analysis.signal,
                                            context=context,
                                        )
                                    except Exception as error:
                                        action += (
                                            " Learning review warning: the fill was not linked "
                                            "to decision context because scoped persistence failed "
                                            f"({type(error).__name__})."
                                        )
                                else:
                                    action += (
                                        " Learning review warning: fill context was not saved; "
                                        "the exact current login/server identity was not verified."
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
                            if receipt_status in {"filled", "partial", "unknown"}:
                                # Partial and unknown outcomes may already consume exposure.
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

        # Keep every cycle visibly review-only, even when read-only risk and
        # reconciliation checks ran successfully. Existing positions are not
        # automatically closed under this source-level stop.
        can_open = False
        can_manage = False
        bot_status = (
            "Automation is stopped by the unconditional source-code safety stop. "
            "Automatic opening orders are disabled. Automatic closing is also disabled; "
            "manually manage any existing positions."
        )
        if loss_streak_stopped and loss_streak_block_reason:
            bot_status += f" Loss-streak guard: {loss_streak_block_reason}"
        return DeskCycle(
            account=broker.account,
            reports=tuple(reports),
            headlines=tuple(headlines[:12]),
            news_status=news_status,
            calendar_events=tuple(calendar_events),
            calendar_status=calendar_status,
            journal_status=journal_status,
            bot_status=bot_status,
            can_open=can_open,
        )

    def _review_trade_paths(
        self,
        gateway: TradePathGateway,
        account_login: int,
        account_server: str,
    ) -> str:
        _ = gateway, account_login, account_server
        return (
            "Tick-path review unavailable: the legacy path-review sidecar is not "
            "server-scoped; no history was read or review persisted."
        )

    def _close_position(
        self,
        ticket: int,
        symbol: str,
        account: AccountSnapshot,
        *,
        allow_live_orders: bool,
    ) -> str:
        stop = automatic_submission_stop("closing")
        if stop:
            return stop
        # Every automated close is bound to the account snapshot that produced
        # the decision. Unbound legacy close routes fail closed.
        if (
            not (account.is_demo or (account.is_real and allow_live_orders))
            or account.login is None
            or not account.server.strip()
        ):
            return "BLOCKED: close requires an authorized account with verified login and server."
        if account.is_real:
            if not isinstance(self.gateway, LiveOrderGateway):
                return "BLOCKED: configured MT5 gateway does not support live position closing."
            return self.gateway.close_live_position(
                ticket,
                symbol,
                live_authorized=allow_live_orders,
                expected_account_login=account.login,
                expected_server=account.server,
                expected_trade_mode=account.trade_mode,
            )
        return self.gateway.close_demo_position(
            ticket,
            symbol,
            allow_live_orders=False,
            expected_account_login=account.login,
            required_trade_mode=account.trade_mode,
            expected_server=account.server,
        )

    @staticmethod
    def _submission_outcome(action: str) -> tuple[str, int | None]:
        """Conservatively classify legacy gateway text; partial is never full."""
        if isinstance(action, OrderReceipt):
            return action.state, action.broker_ticket
        lowered = str(action).casefold()
        if re.search(
            r"\b(?:partial(?:ly)?\s*[- ]?filled|not\s+filled|unfilled)\b",
            lowered,
        ):
            return "unknown", None
        if (
            re.search(r"^\s*blocked\b", lowered)
            or re.search(r"^\s*rejected\s*:", lowered)
            or re.search(r"\bmt5 rejected the order\b", lowered)
        ):
            return "rejected", None
        match = re.search(r"\bfilled\s*;\s*ticket\s+(\d+)\b", str(action), re.IGNORECASE)
        if match is not None and int(match.group(1)) > 0:
            return "filled", int(match.group(1))
        return "unknown", None

    def _reserve_and_submit(
        self, *, symbol: str, side: str, closed_bar_timestamp: int,
        volume: float, stop_loss: float | None, take_profit: float | None,
        order_type: str, submit: Callable[[], OrderReceipt | str],
        account_login: int | None = None, account_server: str | None = None,
        account_trade_mode: int | None = None,
    ) -> tuple[str, bool]:
        """Reserve with verified account identity before invoking the gateway."""
        stop = automatic_submission_stop("opening")
        if stop:
            # Intentionally return before identity checks, reservation or callback.
            return stop, False
        # Independent of the source stop: the namespace replacement race is
        # not provably preventable on Linux or Windows, so contain it here at
        # the lowest runtime handoff, before any durable reservation exists.
        if not _STATE_NAMESPACE_INTEGRITY_PROVEN:
            return _STATE_NAMESPACE_BLOCK_MESSAGE, False
        if (
            type(account_login) is not int
            or account_login <= 0
            or type(account_server) is not str
            or not account_server.strip()
            or type(account_trade_mode) is not int
        ):
            return (
                "BLOCKED: verified account login, server, and trade mode are required; "
                "no order reservation or submission was made.",
                False,
            )
        with self.order_state.reservation_lock(symbol, closed_bar_timestamp):
            reservation = self.order_state.reserve_order_attempt(
                symbol=symbol, side=side, closed_bar_timestamp=closed_bar_timestamp,
                volume=volume, stop_loss=stop_loss, take_profit=take_profit,
                order_type=order_type, account_login=account_login,
                account_server=account_server, account_trade_mode=account_trade_mode,
            )
            if not reservation.acquired or reservation.owner_token is None:
                return ("BLOCKED: this symbol/bar already has a durable reservation; "
                        "this process did not submit an order."), False
            token = reservation.owner_token
            try:
                # The DB can be externally replaced after the reservation
                # commit. Revalidate immediately before handing control to the
                # gateway; on failure the reservation remains fail-closed.
                self.order_state.verify_live_identity()
                action = submit()
            except BaseException as error:
                try:
                    self.order_state.mark_order_unknown(
                        symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
                        reason=f"Order submission raised {type(error).__name__}; outcome is unknown.",
                        reservation_token=token,
                    )
                except Exception:
                    # The durable submitted row remains fail-closed for reconciliation.
                    pass
                raise
            # The callback has returned: consume this bar in memory before any
            # response formatting or persistence work can fail. The durable
            # reservation is the restart-safe retry barrier.
            self._orders_attempted_bars.add((symbol, closed_bar_timestamp))
            try:
                outcome, broker_ticket = self._submission_outcome(action)
                if isinstance(action, OrderReceipt):
                    outcome, broker_ticket = _persist_order_result(
                        self.order_state, symbol=symbol, actual_symbol=symbol, side=side,
                        closed_bar_timestamp=closed_bar_timestamp, action=action,
                        reservation_token=token,
                    )
                elif outcome == "filled" and broker_ticket is not None:
                    _require_order_transition_persisted(
                        self.order_state, "mark_order_filled",
                        symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
                        broker_ticket=broker_ticket, reservation_token=token,
                        magic_number=DESK_MAGIC, comment=str(action),
                    )
                elif outcome == "rejected":
                    _require_order_transition_persisted(
                        self.order_state, "mark_order_rejected",
                        symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
                        reason=str(action), reservation_token=token,
                    )
                else:
                    _require_order_transition_persisted(
                        self.order_state, "mark_order_unknown",
                        symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
                        reason=str(action), reservation_token=token,
                    )
            except Exception as error:
                # Do not retry, perform a second transition, or claim the
                # callback's response was durably recorded. A false return or
                # exception can leave persistence unconfirmed (including an
                # exception after commit), so treat the attempt as unresolved
                # and require broker reconciliation rather than guessing.
                return (
                    "BLOCKED: broker callback returned, but its durable outcome "
                    f"could not be confirmed ({type(error).__name__}); treat the "
                    "attempt as unresolved and do not retry.",
                    True,
                )
            return action, True

    def _place_order(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        account: AccountSnapshot,
        *,
        risk_percent: float,
        reward_risk: float,
        allow_live_orders: bool,
    ) -> OrderReceipt:
        stop = automatic_submission_stop("opening")
        if stop:
            return OrderReceipt(stop, state="not_sent")
        if account.is_real:
            if (
                not allow_live_orders
                or account.login is None
                or not account.server.strip()
                or account.trade_mode != 2
            ):
                return OrderReceipt("BLOCKED: live order submission requires authorization and a fully verified account identity.", state="not_sent")
            if not hasattr(self.gateway, 'place_live_buy'):
                return OrderReceipt("BLOCKED: configured MT5 gateway does not support live order submission.", state="not_sent")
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
                expected_server=account.server,
                expected_trade_mode=account.trade_mode,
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
            expected_account_login=account.login,
            expected_server=account.server,
            expected_trade_mode=account.trade_mode,
        )
