from __future__ import annotations

import calendar
import importlib
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import wraps
from numbers import Integral
from typing import Any, Callable, Mapping, ParamSpec, TypeVar

from desk_agents import Candle, PairAnalysis, calculate_volume
from desk_learning import TradeTick
from desk_strategy import ATR_PERIOD, STOP_ATR_MULTIPLIER, atr

SYMBOL_SUFFIXES = ("m", ".m", "_m", "c", "pro")
DESK_MAGIC = 234001
MAX_TRADE_PATH_TICKS = 250_000
MAX_TRADE_PATH_DAYS = 90
# An unconditional stop: there is intentionally no setting or mutable toggle.
_MT5_API_LOCK = threading.RLock()


def _strict_integral(value: object) -> bool:
    """Accept genuine integral values only; bool is an int subclass, but not identity."""
    return isinstance(value, Integral) and not isinstance(value, bool)


def automatic_submission_stop(action: str) -> str:
    """Always block automated opens and closes until reviewed source changes."""
    normalized = str(action).casefold()
    if normalized in {"close", "closing"}:
        return (
            "BLOCKED: automatic closing is disabled by the source-code safety stop. "
            "Open positions will not be automatically closed; manually manage any exposure."
        )
    return (
        "BLOCKED: automatic opening orders are disabled by the source-code safety stop; "
        "no order was submitted."
    )
_P = ParamSpec("_P")
_R = TypeVar("_R")


class OrderReceipt(str):
    """Human-readable broker response with typed, non-text-derived outcome fields."""

    def __new__(
        cls, message: str, *, state: str, broker_ticket: int | None = None,
        deal_ticket: int | None = None, executed_volume: float | None = None,
        requested_volume: float | None = None, deal_tickets: tuple[int, ...] = (),
    ):
        if state not in {"not_sent", "unknown", "partial", "filled", "rejected"}:
            raise ValueError(f"Unsupported order receipt state: {state}")
        instance = super().__new__(cls, message)
        instance.state = state
        instance.broker_ticket = broker_ticket if broker_ticket and broker_ticket > 0 else None
        instance.deal_ticket = deal_ticket if deal_ticket and deal_ticket > 0 else None
        instance.executed_volume = executed_volume
        instance.requested_volume = requested_volume
        tickets = {int(ticket) for ticket in deal_tickets if int(ticket) > 0}
        if deal_ticket is not None and deal_ticket > 0:
            tickets.add(int(deal_ticket))
        instance.deal_tickets = tuple(sorted(tickets))
        return instance


def _not_sent(message: str) -> OrderReceipt:
    """A typed proof that order_send was never reached for this attempt."""
    return OrderReceipt(message, state="not_sent")


def _serialize_mt5_call(function: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(function)
    def serialized(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with _MT5_API_LOCK:
            return function(*args, **kwargs)

    return serialized


def _metaquotes_demo_server_offset(now: float) -> int:
    current = datetime.fromtimestamp(now, timezone.utc)
    year = current.year
    march_last_day = calendar.monthrange(year, 3)[1]
    march_last_sunday = march_last_day - (
        datetime(year, 3, march_last_day).weekday() + 1
    ) % 7
    october_last_day = calendar.monthrange(year, 10)[1]
    october_last_sunday = october_last_day - (
        datetime(year, 10, october_last_day).weekday() + 1
    ) % 7
    daylight_start = datetime(
        year, 3, march_last_sunday, 1, tzinfo=timezone.utc
    ).timestamp()
    daylight_end = datetime(
        year, 10, october_last_sunday, 1, tzinfo=timezone.utc
    ).timestamp()
    return 3 * 60 * 60 if daylight_start <= now < daylight_end else 2 * 60 * 60


def _quote_age_seconds(tick: Any, server: str, *, now: float | None = None) -> float:
    current = time.time() if now is None else now
    timestamp_msc = int(getattr(tick, "time_msc", 0) or 0)
    timestamp = (
        timestamp_msc / 1000
        if timestamp_msc > 0
        else float(getattr(tick, "time", 0) or 0)
    )
    if timestamp <= 0:
        return float("inf")
    if server.casefold().startswith("metaquotes-demo"):
        timestamp -= _metaquotes_demo_server_offset(current)
    return current - timestamp


def _mt5_integer_constant(mt5: Any, name: str) -> int | None:
    value = getattr(mt5, name, None)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _supported_order_filling_modes(mt5: Any, info: Any) -> tuple[int, ...]:
    """Map SYMBOL_FILLING_* bit flags to ORDER_FILLING_* request values.

    RETURN is an execution-policy rule, not a symbol filling bit: MT5 forbids
    it for Market Execution and permits it for the other known execution modes.
    Missing or malformed broker metadata fails closed rather than guessing.
    """
    execution = getattr(info, "trade_exemode", None)
    if isinstance(execution, bool) or not isinstance(execution, int):
        return ()
    execution_values = tuple(
        _mt5_integer_constant(mt5, name)
        for name in (
            "SYMBOL_TRADE_EXECUTION_REQUEST",
            "SYMBOL_TRADE_EXECUTION_INSTANT",
            "SYMBOL_TRADE_EXECUTION_MARKET",
            "SYMBOL_TRADE_EXECUTION_EXCHANGE",
        )
    )
    if any(value is None for value in execution_values) or len(set(execution_values)) != 4:
        return ()
    if execution not in execution_values:
        return ()

    symbol_flags = getattr(info, "filling_mode", None)
    if isinstance(symbol_flags, bool) or not isinstance(symbol_flags, int) or symbol_flags < 0:
        return ()

    pairs = (
        ("SYMBOL_FILLING_IOC", "ORDER_FILLING_IOC"),
        ("SYMBOL_FILLING_FOK", "ORDER_FILLING_FOK"),
    )
    candidates: list[int] = []
    for symbol_name, order_name in pairs:
        symbol_bit = _mt5_integer_constant(mt5, symbol_name)
        order_value = _mt5_integer_constant(mt5, order_name)
        if symbol_bit is None or symbol_bit <= 0 or order_value is None or order_value < 0:
            return ()
        if symbol_flags & symbol_bit:
            candidates.append(order_value)

    market_execution = _mt5_integer_constant(mt5, "SYMBOL_TRADE_EXECUTION_MARKET")
    if execution != market_execution:
        return_value = _mt5_integer_constant(mt5, "ORDER_FILLING_RETURN")
        if return_value is None or return_value < 0:
            return ()
        candidates.append(return_value)
    if len(set(candidates)) != len(candidates):
        return ()
    return tuple(candidates)


def _order_check_with_supported_filling(
    mt5: Any, info: Any, request: dict[str, Any]
) -> tuple[dict[str, Any] | None, str]:
    """Return the exact prechecked request, or a fail-closed explanation."""
    modes = _supported_order_filling_modes(mt5, info)
    if not modes:
        return None, "no valid MT5 filling policy is supported by verified symbol metadata"
    last_error = ""
    for mode in modes:
        trial = dict(request)
        trial["type_filling"] = mode
        try:
            checked = mt5.order_check(trial)
        except Exception as error:
            last_error = f"filling mode {mode}: order_check error: {error}"
            continue
        if checked is not None and getattr(checked, "retcode", None) == 0:
            return trial, ""
        last_error = (
            f"filling mode {mode}: {getattr(checked, 'comment', 'no result')} "
            f"(retcode {getattr(checked, 'retcode', 'unknown')})"
        )
    return None, last_error or "MT5 order_check rejected all supported filling policies"


@dataclass(frozen=True)
class AccountSnapshot:
    balance: float
    equity: float
    trade_mode: int
    currency: str
    login: int | None = None
    margin: float | None = None
    free_margin: float | None = None
    margin_level: float | None = None
    server: str = ""

    @property
    def is_demo(self) -> bool:
        return self.trade_mode == 0

    @property
    def is_real(self) -> bool:
        return self.trade_mode == 2


@dataclass(frozen=True)
class PositionSnapshot:
    ticket: int
    symbol: str
    side: str
    volume: float
    stop_loss: float
    take_profit: float
    profit: float
    magic: int


@dataclass(frozen=True)
class PairSnapshot:
    requested_symbol: str
    symbol: str
    candles: tuple[Candle, ...]
    bid: float | None
    ask: float | None
    spread: float | None
    tick_size: float | None
    tick_value: float | None
    volume_min: float | None
    volume_max: float | None
    volume_step: float | None
    digits: int | None
    stop_level: float | None
    positions: tuple[PositionSnapshot, ...]
    error: str | None = None
    candles_by_timeframe: Mapping[str, tuple[Candle, ...]] = field(default_factory=dict)
    positions_available: bool = True
    point: float | None = None
    server_time: int | None = None


@dataclass(frozen=True)
class BrokerSnapshot:
    account: AccountSnapshot | None
    pairs: tuple[PairSnapshot, ...]


@dataclass(frozen=True)
class DemoDeal:
    ticket: int
    timestamp: int
    symbol: str
    side: str
    entry: str
    volume: float
    price: float
    profit: float
    commission: float
    swap: float
    fee: float
    reason: str
    position_id: int
    order_ticket: int = 0
    account_login: int | None = None
    account_server: str | None = None
    magic_number: int = 0


@dataclass(frozen=True)
class PendingOrder:
    ticket: int
    symbol: str
    side: str
    volume_initial: float
    volume_current: float
    magic_number: int
    timestamp: int
    account_login: int | None


def _filling_modes(mt5: Any, info: Any) -> list[int]:
    """Compatibility wrapper for the fail-closed symbol filling policy."""
    return list(_supported_order_filling_modes(mt5, info))


class MT5DemoGateway:
    def _module(self) -> Any:
        try:
            return importlib.import_module("MetaTrader5")
        except ImportError as error:
            raise RuntimeError(
                "MetaTrader5 is not installed in this Python environment."
            ) from error

    @staticmethod
    def _resolve_symbol(mt5: Any, requested: str) -> str | None:
        info = mt5.symbol_info(requested)
        if info is not None:
            return requested
        for suffix in SYMBOL_SUFFIXES:
            candidate = requested + suffix
            if mt5.symbol_info(candidate) is not None:
                return candidate
        return None

    @_serialize_mt5_call
    def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
        mt5 = self._module()
        if not mt5.initialize():
            raise RuntimeError(f"MetaTrader 5 initialize failed: {mt5.last_error()}")
        try:
            raw_account = mt5.account_info()
            if raw_account is None:
                raise RuntimeError(f"MT5 account information unavailable: {mt5.last_error()}")
            account = AccountSnapshot(
                balance=float(raw_account.balance),
                equity=float(raw_account.equity),
                trade_mode=int(raw_account.trade_mode),
                currency=str(getattr(raw_account, "currency", "")),
                login=int(raw_account.login) if getattr(raw_account, "login", None) is not None else None,
                margin=float(raw_account.margin) if getattr(raw_account, "margin", None) is not None else None,
                free_margin=float(raw_account.margin_free) if getattr(raw_account, "margin_free", None) is not None else None,
                margin_level=float(raw_account.margin_level) if getattr(raw_account, "margin_level", None) is not None else None,
                server=str(getattr(raw_account, "server", "")),
            )
            pairs = tuple(
                self._read_pair(mt5, symbol, server=account.server)
                for symbol in symbols
            )
            return BrokerSnapshot(account, pairs)
        finally:
            mt5.shutdown()

    @_serialize_mt5_call
    def read_backtest_pair(self, requested: str, count: int = 50_000) -> PairSnapshot:
        if not 1_000 <= count <= 100_000:
            raise ValueError("Historical M5 bar count must be between 1,000 and 100,000.")
        mt5 = self._module()
        if not mt5.initialize():
            raise RuntimeError(f"MetaTrader 5 initialize failed: {mt5.last_error()}")
        try:
            actual = self._resolve_symbol(mt5, requested)
            if actual is None or not mt5.symbol_select(actual, True):
                raise RuntimeError(f"Could not select MT5 history symbol {requested}.")
            info = mt5.symbol_info(actual)
            if info is None:
                raise RuntimeError(f"MT5 specifications are unavailable for {actual}.")
            timeframes = {
                "D1": mt5.TIMEFRAME_D1,
                "H4": mt5.TIMEFRAME_H4,
                "H1": mt5.TIMEFRAME_H1,
                "M30": mt5.TIMEFRAME_M30,
                "M15": mt5.TIMEFRAME_M15,
                "M5": mt5.TIMEFRAME_M5,
            }
            bars_per_m5_bar = {
                "D1": 288,
                "H4": 48,
                "H1": 12,
                "M30": 6,
                "M15": 3,
                "M5": 1,
            }
            candles_by_timeframe: dict[str, tuple[Candle, ...]] = {}
            for name, timeframe in timeframes.items():
                timeframe_count = max(
                    150,
                    (count + bars_per_m5_bar[name] - 1) // bars_per_m5_bar[name],
                )
                raw_rates = mt5.copy_rates_from_pos(
                    actual,
                    timeframe,
                    1,
                    timeframe_count,
                )
                if raw_rates is None:
                    raise RuntimeError(
                        f"MT5 could not load {name} history for {actual}: {mt5.last_error()}."
                    )
                candles_by_timeframe[name] = tuple(
                    Candle(
                        timestamp=int(row["time"]),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        spread_points=float(row["spread"]),
                    )
                    for row in raw_rates
                )
            if any(not candles for candles in candles_by_timeframe.values()):
                raise RuntimeError(f"MT5 returned empty historical bars for {actual}.")
            return PairSnapshot(
                requested_symbol=requested,
                symbol=actual,
                candles=candles_by_timeframe["H1"],
                bid=None,
                ask=None,
                spread=None,
                tick_size=float(info.trade_tick_size or 0),
                tick_value=float(
                    getattr(info, "trade_tick_value_loss", 0)
                    or getattr(info, "trade_tick_value", 0)
                    or 0
                ),
                volume_min=float(info.volume_min or 0),
                volume_max=float(info.volume_max or 0),
                volume_step=float(info.volume_step or 0),
                digits=int(info.digits),
                stop_level=float(info.trade_stops_level * info.point),
                positions=(),
                candles_by_timeframe=candles_by_timeframe,
                point=float(info.point) if info and info.point else None,
            )
        finally:
            mt5.shutdown()

    @_serialize_mt5_call
    def read_demo_deals(
        self,
        days: int = 30,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> tuple[tuple[DemoDeal, ...], str]:
        if not 1 <= days <= 365:
            raise ValueError("MT5 deal-history lookback must be from 1 to 365 days.")
        mt5 = self._module()
        if not mt5.initialize():
            return (), f"MT5 deal history unavailable: {mt5.last_error()}."
        try:
            def verified_identity(candidate: Any) -> tuple[int, int, str] | None:
                if candidate is None:
                    return None
                login = getattr(candidate, "login", None)
                server = getattr(candidate, "server", None)
                try:
                    trade_mode = int(candidate.trade_mode)
                except (AttributeError, TypeError, ValueError, OverflowError):
                    return None
                if (
                    isinstance(login, bool)
                    or not isinstance(login, int)
                    or login <= 0
                    or not isinstance(server, str)
                    or not server.strip()
                ):
                    return None
                return login, trade_mode, server

            account = mt5.account_info()
            identity_before = verified_identity(account)
            if identity_before is None:
                return (), "MT5 deal history is unavailable because account identity could not be verified."
            login, trade_mode, server = identity_before
            if (
                expected_account_login is None
                or expected_account_login <= 0
                or not isinstance(expected_server, str)
                or not expected_server.strip()
                or expected_trade_mode is None
            ):
                return (), "MT5 deal history is unavailable because the expected account identity is incomplete."
            if (
                login != expected_account_login
                or server != expected_server
                or trade_mode != expected_trade_mode
            ):
                return (), "MT5 account identity changed; deal history sync was blocked."
            allowed = trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO or (
                allow_live_orders
                and trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
            )
            if not allowed:
                return (), "MT5 deal history is unavailable for this account mode."
            now = datetime.now(timezone.utc)
            history = mt5.history_deals_get(now - timedelta(days=days), now)
            try:
                identity_after = verified_identity(mt5.account_info())
            except Exception:
                identity_after = None
            if identity_after is None or identity_after != identity_before:
                return (), "MT5 account changed during deal-history sync; history was discarded."
            if history is None:
                return (), f"MT5 deal history unavailable: {mt5.last_error()}."
            sides = {
                getattr(mt5, "DEAL_TYPE_BUY", -1): "BUY",
                getattr(mt5, "DEAL_TYPE_SELL", -2): "SELL",
            }
            entries = {
                getattr(mt5, "DEAL_ENTRY_IN", -1): "IN",
                getattr(mt5, "DEAL_ENTRY_OUT", -2): "OUT",
                getattr(mt5, "DEAL_ENTRY_INOUT", -3): "INOUT",
                getattr(mt5, "DEAL_ENTRY_OUT_BY", -4): "OUT_BY",
            }
            deals = tuple(
                DemoDeal(
                    ticket=int(deal.ticket),
                    timestamp=int(getattr(deal, "time_msc", 0) or int(deal.time) * 1000),
                    symbol=str(deal.symbol),
                    side=sides.get(int(deal.type), str(deal.type)),
                    entry=entries.get(int(deal.entry), str(deal.entry)),
                    volume=float(deal.volume),
                    price=float(deal.price),
                    profit=float(deal.profit),
                    commission=float(getattr(deal, "commission", 0.0)),
                    swap=float(getattr(deal, "swap", 0.0)),
                    fee=float(getattr(deal, "fee", 0.0)),
                    reason=str(getattr(deal, "reason", "")),
                    position_id=int(getattr(deal, "position_id", 0)),
                    order_ticket=int(getattr(deal, "order", 0)),
                    account_login=login,
                    account_server=server,
                    magic_number=int(getattr(deal, "magic", 0) or 0),
                )
                for deal in history
                if int(getattr(deal, "magic", 0)) == DESK_MAGIC
            )
            return deals, f"Synced {len(deals)} recent MT5 trade(s)."
        finally:
            mt5.shutdown()

    @_serialize_mt5_call
    def read_open_orders(
        self,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> tuple[tuple[PendingOrder, ...] | None, str]:
        """Read active orders only under a stable, complete account identity."""
        if (
            isinstance(expected_account_login, bool)
            or not isinstance(expected_account_login, int)
            or expected_account_login <= 0
            or not isinstance(expected_server, str)
            or not expected_server.strip()
            or isinstance(expected_trade_mode, bool)
            or not isinstance(expected_trade_mode, int)
        ):
            return None, "MT5 open-order state unavailable because expected account identity is incomplete."
        mt5 = self._module()
        if not mt5.initialize():
            return None, f"MT5 open-order state unavailable: {mt5.last_error()}."
        try:
            def verified_identity(candidate: Any) -> tuple[int, int, str] | None:
                if candidate is None:
                    return None
                login = getattr(candidate, "login", None)
                server = getattr(candidate, "server", None)
                trade_mode = getattr(candidate, "trade_mode", None)
                if (
                    isinstance(login, bool)
                    or not isinstance(login, int)
                    or login <= 0
                    or isinstance(trade_mode, bool)
                    or not isinstance(trade_mode, int)
                    or not isinstance(server, str)
                    or not server.strip()
                ):
                    return None
                return login, trade_mode, server

            identity_before = verified_identity(mt5.account_info())
            expected_identity = (expected_account_login, expected_trade_mode, expected_server)
            if identity_before is None or identity_before != expected_identity:
                return None, "MT5 account identity changed; open-order reconciliation was blocked."
            trade_mode = identity_before[1]
            allowed = trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO or (
                allow_live_orders
                and trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
            )
            if not allowed:
                return None, "MT5 open-order state unavailable for this account mode."
            raw_orders = mt5.orders_get()
            if raw_orders is None:
                return None, f"MT5 open-order state unavailable: {mt5.last_error()}."
            try:
                identity_after = verified_identity(mt5.account_info())
            except Exception:
                identity_after = None
            if identity_after is None or identity_after != identity_before:
                return None, "MT5 account changed during open-order query; evidence was discarded."

            type_to_side = {
                getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2): "BUY",
                getattr(mt5, "ORDER_TYPE_SELL_LIMIT", 3): "SELL",
                getattr(mt5, "ORDER_TYPE_BUY_STOP", 4): "BUY",
                getattr(mt5, "ORDER_TYPE_SELL_STOP", 5): "SELL",
                getattr(mt5, "ORDER_TYPE_BUY_STOP_LIMIT", 6): "BUY",
                getattr(mt5, "ORDER_TYPE_SELL_STOP_LIMIT", 7): "SELL",
            }
            orders = []
            try:
                for order in raw_orders:
                    magic_raw = getattr(order, "magic", None)
                    if isinstance(magic_raw, bool) or not isinstance(magic_raw, int):
                        return None, "MT5 open-order state is ambiguous; order identity is incomplete."
                    if magic_raw != DESK_MAGIC:
                        continue
                    ticket = getattr(order, "ticket", None)
                    symbol = getattr(order, "symbol", None)
                    order_type = getattr(order, "type", None)
                    side = type_to_side.get(order_type)
                    initial = float(getattr(order, "volume_initial"))
                    current = float(getattr(order, "volume_current"))
                    timestamp = int(getattr(order, "time_setup", 0) or 0)
                    if (
                        isinstance(ticket, bool)
                        or not isinstance(ticket, int)
                        or ticket <= 0
                        or not isinstance(symbol, str)
                        or not symbol.strip()
                        or side not in {"BUY", "SELL"}
                        or not math.isfinite(initial)
                        or initial <= 0
                        or not math.isfinite(current)
                        or current < 0
                        or timestamp < 0
                    ):
                        return None, "MT5 open-order state is ambiguous; a desk order is incomplete."
                    orders.append(PendingOrder(
                        ticket=ticket,
                        symbol=symbol,
                        side=side,
                        volume_initial=initial,
                        volume_current=current,
                        magic_number=magic_raw,
                        timestamp=timestamp,
                        account_login=identity_before[0],
                    ))
            except (AttributeError, TypeError, ValueError, OverflowError):
                return None, "MT5 open-order state is ambiguous; order fields could not be verified."
            if len({order.ticket for order in orders}) != len(orders):
                return None, "MT5 open-order state is ambiguous; duplicate desk order tickets were returned."
            return tuple(orders), f"Verified {len(orders)} active MT5 order(s) for the expected account."
        finally:
            mt5.shutdown()

    @_serialize_mt5_call
    def read_trade_ticks(
        self,
        symbol: str,
        opened_at_msc: int,
        closed_at_msc: int,
        *,
        expected_account_login: int,
    ) -> tuple[tuple[TradeTick, ...], str]:
        if expected_account_login <= 0:
            return (), "Tick history was blocked because the expected account login is invalid."
        if opened_at_msc <= 0 or closed_at_msc < opened_at_msc:
            return (), "Tick history was blocked because the position time range is invalid."
        if closed_at_msc - opened_at_msc > MAX_TRADE_PATH_DAYS * 24 * 60 * 60 * 1000:
            return (), (
                f"Tick history was not requested because this position spans more than "
                f"{MAX_TRADE_PATH_DAYS} days."
            )

        mt5 = self._module()
        if not mt5.initialize():
            return (), f"MT5 initialize failed while reading tick history: {mt5.last_error()}."
        try:
            account = mt5.account_info()
            if account is None:
                return (), "Tick history is unavailable because MT5 account state could not be read."
            if int(account.login) != expected_account_login:
                return (), "MT5 account changed; tick-history retrieval was blocked."
            actual_symbol = self._resolve_symbol(mt5, symbol)
            if actual_symbol is None or not mt5.symbol_select(actual_symbol, True):
                return (), f"Tick history is unavailable for MT5 symbol {symbol}."

            start = datetime.fromtimestamp(opened_at_msc / 1000, timezone.utc)
            end = datetime.fromtimestamp(closed_at_msc / 1000, timezone.utc)
            cursor = start.replace(hour=0, minute=0, second=0, microsecond=0)
            ticks: list[TradeTick] = []
            while cursor <= end:
                chunk_end = min(
                    cursor + timedelta(days=1) - timedelta(milliseconds=1),
                    end,
                )
                raw_ticks = mt5.copy_ticks_range(
                    actual_symbol,
                    max(cursor, start),
                    chunk_end,
                    mt5.COPY_TICKS_ALL,
                )
                if raw_ticks is None:
                    return tuple(ticks), (
                        f"MT5 tick history read failed: {mt5.last_error()}."
                    )
                remaining = MAX_TRADE_PATH_TICKS - len(ticks)
                if len(raw_ticks) > remaining:
                    ticks.extend(
                        TradeTick(
                            timestamp_msc=int(row["time_msc"]),
                            bid=float(row["bid"]),
                            ask=float(row["ask"]),
                        )
                        for row in raw_ticks[:remaining]
                    )
                    return tuple(ticks), (
                        f"Tick history exceeded the {MAX_TRADE_PATH_TICKS:,}-tick safety cap "
                        "and was truncated; alternative exits are unavailable."
                    )
                ticks.extend(
                    TradeTick(
                        timestamp_msc=int(row["time_msc"]),
                        bid=float(row["bid"]),
                        ask=float(row["ask"]),
                    )
                    for row in raw_ticks
                )
                cursor += timedelta(days=1)
            return tuple(ticks), "OK"
        finally:
            mt5.shutdown()

    def _read_pair(
        self,
        mt5: Any,
        requested: str,
        *,
        server: str = "",
    ) -> PairSnapshot:
        actual = self._resolve_symbol(mt5, requested)
        if actual is None:
            return PairSnapshot(
                requested, requested, (), None, None, None, None, None,
                None, None, None, None, None, (), "Symbol not found in the connected MT5 terminal.",
            )
        if not mt5.symbol_select(actual, True):
            return PairSnapshot(
                requested, actual, (), None, None, None, None, None,
                None, None, None, None, None, (), f"Could not select MT5 symbol {actual}.",
            )

        info = mt5.symbol_info(actual)
        tick = mt5.symbol_info_tick(actual)
        timeframe_constants = {
            "D1": mt5.TIMEFRAME_D1,
            "H4": mt5.TIMEFRAME_H4,
            "H1": mt5.TIMEFRAME_H1,
            "M30": mt5.TIMEFRAME_M30,
            "M15": mt5.TIMEFRAME_M15,
            "M5": mt5.TIMEFRAME_M5,
        }
        candles_by_timeframe = {}
        for timeframe, mt5_timeframe in timeframe_constants.items():
            raw_rates = mt5.copy_rates_from_pos(actual, mt5_timeframe, 1, 600)
            candles_by_timeframe[timeframe] = tuple(
                Candle(
                    timestamp=int(row["time"]),
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                )
                for row in (raw_rates if raw_rates is not None else ())
            )
        candles = candles_by_timeframe["H1"]
        missing_timeframes = [
            timeframe
            for timeframe, timeframe_candles in candles_by_timeframe.items()
            if len(timeframe_candles) < 31
        ]
        raw_positions = mt5.positions_get(symbol=actual)
        if raw_positions is None:
            return PairSnapshot(
                requested, actual, candles, float(tick.bid) if tick else None,
                float(tick.ask) if tick else None, None, None, None, None, None, None,
                None, None, (), f"MT5 could not confirm open positions for {actual}.",
                candles_by_timeframe=candles_by_timeframe,
                positions_available=False,
            )
        positions = tuple(
            PositionSnapshot(
                ticket=int(position.ticket),
                symbol=str(position.symbol),
                side="BUY" if int(position.type) == mt5.POSITION_TYPE_BUY else "SELL",
                volume=float(position.volume),
                stop_loss=float(position.sl),
                take_profit=float(position.tp),
                profit=float(position.profit),
                magic=int(position.magic),
            )
            for position in (raw_positions if raw_positions is not None else ())
        )
        bid = float(tick.bid) if tick is not None else None
        ask = float(tick.ask) if tick is not None else None
        quote_error = None
        if tick is None:
            quote_error = "Live MT5 tick unavailable."
        elif (
            _quote_age_seconds(tick, server) > 180
            or _quote_age_seconds(tick, server) < -30
        ):
            quote_error = "MT5 quote is stale or has an invalid timestamp."
        elif missing_timeframes:
            quote_error = (
                "Insufficient completed MT5 bars for "
                + ", ".join(missing_timeframes)
                + " (at least 31 required per timeframe)."
            )
        return PairSnapshot(
            requested_symbol=requested,
            symbol=actual,
            candles=candles,
            bid=bid,
            ask=ask,
            spread=ask - bid if bid is not None and ask is not None else None,
            tick_size=float(info.trade_tick_size) if info and info.trade_tick_size else None,
            tick_value=float(
                getattr(info, "trade_tick_value_loss", 0)
                or getattr(info, "trade_tick_value", 0)
                or 0
            ) if info else None,
            volume_min=float(info.volume_min) if info else None,
            volume_max=float(info.volume_max) if info else None,
            volume_step=float(info.volume_step) if info else None,
            digits=int(info.digits) if info else None,
            stop_level=float(info.trade_stops_level * info.point) if info else None,
            positions=positions,
            error=quote_error,
            candles_by_timeframe=candles_by_timeframe,
            point=float(info.point or 0),
            server_time=int(tick.time_msc // 1000) if tick and tick.time_msc else None,
        )

    def calculate_demo_volume(
        self,
        pair: PairSnapshot,
        equity: float,
        risk_percent: float,
        stop_distance: float,
    ) -> tuple[float | None, str]:
        if (
            pair.tick_size is None
            or pair.tick_value is None
            or pair.volume_min is None
            or pair.volume_max is None
            or pair.volume_step is None
        ):
            return None, "MT5 did not provide complete symbol risk-sizing specifications."
        return calculate_volume(
            equity=equity,
            risk_percent=risk_percent,
            stop_distance=stop_distance,
            tick_size=pair.tick_size,
            tick_value=pair.tick_value,
            volume_min=pair.volume_min,
            volume_max=pair.volume_max,
            volume_step=pair.volume_step,
        )

    def place_demo_buy(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> OrderReceipt:
        stop = automatic_submission_stop("opening")
        if stop:
            return _not_sent(stop)
        return self._place_demo_order(
            pair,
            analysis,
            side="BUY",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=allow_live_orders,
            expected_account_login=expected_account_login,
            expected_server=expected_server,
            expected_trade_mode=expected_trade_mode,
        )

    def place_demo_sell(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> OrderReceipt:
        stop = automatic_submission_stop("opening")
        if stop:
            return _not_sent(stop)
        return self._place_demo_order(
            pair,
            analysis,
            side="SELL",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=allow_live_orders,
            expected_account_login=expected_account_login,
            expected_server=expected_server,
            expected_trade_mode=expected_trade_mode,
        )

    @_serialize_mt5_call
    def place_demo_test_order(
        self,
        symbol: str,
        side: str,
        *,
        expected_account_login: int,
        expected_server: str,
        expected_trade_mode: int,
    ) -> str:
        stop = automatic_submission_stop("opening")
        if stop:
            return stop
        if side not in {"BUY", "SELL"}:
            return "BLOCKED: demo test side must be BUY or SELL."

        snapshot = self.read_snapshot((symbol,))
        account = snapshot.account
        if account is None or not account.is_demo:
            return "BLOCKED: demo test orders are disabled unless MT5 confirms a demo account."
        if (
            account.login != expected_account_login
            or account.server != expected_server
            or account.trade_mode != expected_trade_mode
            or not account.server.strip()
        ):
            return "BLOCKED: the connected MT5 account identity changed; no test order was sent."

        pair = snapshot.pairs[0]
        stop_atr = atr(pair.candles, ATR_PERIOD)
        if stop_atr is None or stop_atr <= 0:
            return f"BLOCKED: MT5 did not provide enough valid {pair.symbol} candles to size a test stop."
        close = pair.ask if side == "BUY" else pair.bid
        if close is None:
            return f"BLOCKED: MT5 did not provide a current {pair.symbol} quote."
        analysis = PairAnalysis(
            symbol=pair.symbol,
            signal=side,
            close=close,
            fast_sma=None,
            slow_sma=None,
            rsi=None,
            atr=stop_atr,
            stop_distance=stop_atr * STOP_ATR_MULTIPLIER,
            session="Demo test",
            reason="Explicit one-shot demo connectivity test; not a strategy signal.",
            timeframe_status=("One-shot demo test",),
        )
        return self._place_demo_order(
            pair,
            analysis,
            side=side,
            risk_percent=0.1,
            reward_risk=1,
            expected_account_login=expected_account_login,
            expected_server=expected_server,
            expected_trade_mode=expected_trade_mode,
            required_trade_mode=0,
            close_after_fill=True,
            test_order=True,
            order_comment="ForexDesk demo test",
        )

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
    ) -> OrderReceipt:
        stop = automatic_submission_stop("opening")
        if stop:
            return _not_sent(stop)
        if not live_authorized:
            return _not_sent("BLOCKED: live order submission was not authorized.")
        return self._place_demo_order(
            pair,
            analysis,
            side="BUY",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=live_authorized,
            expected_account_login=expected_account_login,
            expected_server=expected_server,
            expected_trade_mode=expected_trade_mode,
            required_trade_mode=2,
        )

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
    ) -> OrderReceipt:
        stop = automatic_submission_stop("opening")
        if stop:
            return _not_sent(stop)
        if not live_authorized:
            return _not_sent("BLOCKED: live order submission was not authorized.")
        return self._place_demo_order(
            pair,
            analysis,
            side="SELL",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=live_authorized,
            expected_account_login=expected_account_login,
            expected_server=expected_server,
            expected_trade_mode=expected_trade_mode,
            required_trade_mode=2,
        )

    @_serialize_mt5_call
    def _place_demo_order(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        side: str,
        risk_percent: float,
        reward_risk: float,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
        required_trade_mode: int | None = None,
        close_after_fill: bool = False,
        test_order: bool = False,
        order_comment: str | None = None,
    ) -> OrderReceipt:
        # Last gateway-level barrier covers demo, live, and direct calls.
        stop = automatic_submission_stop("opening")
        if stop:
            return _not_sent(stop)
        if (
            analysis.signal != side
            or analysis.stop_distance is None
            or analysis.close is None
            or not analysis.timeframe_status
        ):
            return _not_sent(f"No valid multi-timeframe {side.lower()} proposal was supplied.")
        if not 1 <= reward_risk <= 5:
            return _not_sent("BLOCKED: reward/risk target must be from 1:1 through 1:5.")
        try:
            mt5 = self._module()
            if not mt5.initialize():
                return _not_sent(f"MT5 initialize failed; no order sent: {mt5.last_error()}")
        except Exception as error:
            return _not_sent(f"MT5 initialization failed before order_send: {error}")
        send_started = False
        try:
            account = mt5.account_info()
            if account is None:
                return _not_sent("BLOCKED: MT5 account state could not be read; no order was sent.")
            try:
                account_login = int(getattr(account, "login", 0) or 0)
                trade_mode = int(account.trade_mode)
            except (AttributeError, TypeError, ValueError, OverflowError):
                return _not_sent("BLOCKED: MT5 account identity could not be verified before an entry.")
            account_server = str(getattr(account, "server", "") or "").strip()
            if account_login <= 0 or not account_server:
                return _not_sent("BLOCKED: MT5 account login and server identity must both be valid before an entry.")
            initial_identity = (account_login, trade_mode, account_server)
            is_live = trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
            if required_trade_mode is not None and trade_mode != required_trade_mode:
                return _not_sent("BLOCKED: MT5 account mode changed; no order was sent.")
            allowed = trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO or (
                allow_live_orders and is_live
            )
            if not allowed:
                return _not_sent("BLOCKED: account mode is not authorized for order submission.")
            if (
                expected_account_login is not None
                and account_login != expected_account_login
            ):
                return _not_sent("BLOCKED: the connected MT5 account changed; no order was sent.")
            if expected_server is not None and account_server != expected_server.strip():
                return _not_sent("BLOCKED: the connected MT5 server changed; no order was sent.")
            if expected_trade_mode is not None and trade_mode != expected_trade_mode:
                return _not_sent("BLOCKED: the connected MT5 account mode changed; no order was sent.")

            actual = self._resolve_symbol(mt5, pair.symbol)
            if actual is None:
                return _not_sent(f"BLOCKED: MT5 symbol {pair.symbol} is unavailable.")
            if not mt5.symbol_select(actual, True):
                return _not_sent(f"BLOCKED: MT5 could not select symbol {actual}.")
            open_positions = mt5.positions_get(symbol=actual)
            if open_positions is None:
                return _not_sent(f"BLOCKED: MT5 could not verify open positions for {actual}.")
            if open_positions:
                return _not_sent(f"BLOCKED: an open position already exists for {actual}.")
            if test_order:
                pending_orders = mt5.orders_get(symbol=actual)
                if pending_orders is None:
                    return _not_sent(f"BLOCKED: MT5 could not verify pending orders for {actual}.")
                if pending_orders:
                    return _not_sent(f"BLOCKED: a pending order already exists for {actual}.")

            info = mt5.symbol_info(actual)
            tick = mt5.symbol_info_tick(actual)
            if info is None or tick is None:
                return _not_sent("BLOCKED: MT5 symbol specifications or live prices are unavailable.")
            quote_age = _quote_age_seconds(tick, str(getattr(account, "server", "")))
            if quote_age > 120 or quote_age < -30:
                return _not_sent("BLOCKED: live MT5 quote is stale or has an invalid timestamp.")
            tick_value = float(
                getattr(info, "trade_tick_value_loss", 0)
                or getattr(info, "trade_tick_value", 0)
                or 0
            )
            volume, risk_message = calculate_volume(
                equity=float(account.equity),
                risk_percent=risk_percent,
                stop_distance=analysis.stop_distance,
                tick_size=float(info.trade_tick_size or 0),
                tick_value=tick_value,
                volume_min=float(info.volume_min or 0),
                volume_max=float(info.volume_max or 0),
                volume_step=float(info.volume_step or 0),
            )
            if volume is None:
                return _not_sent(f"BLOCKED: {risk_message}")

            is_buy = side == "BUY"
            price = float(tick.ask if is_buy else tick.bid)
            stop_loss = round(
                price + (-1 if is_buy else 1) * analysis.stop_distance,
                int(info.digits),
            )
            take_profit = round(
                price + (1 if is_buy else -1) * analysis.stop_distance * reward_risk,
                int(info.digits),
            )
            minimum_distance = float(info.trade_stops_level * info.point)
            if (
                abs(price - stop_loss) < minimum_distance
                or abs(take_profit - price) < minimum_distance
            ):
                return _not_sent("BLOCKED: calculated SL/TP is inside the broker's minimum stop distance.")

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": actual,
                "volume": volume,
                "type": mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL,
                "price": price,
                "sl": stop_loss,
                "tp": take_profit,
                "deviation": 20,
                "magic": DESK_MAGIC,
                "comment": (order_comment or f"ForexDesk {side.lower()}")[:32],
                "type_time": mt5.ORDER_TIME_GTC,
            }
            request, error_detail = _order_check_with_supported_filling(mt5, info, request)
            if request is None:
                return _not_sent(f"BLOCKED: MT5 pre-trade check failed: {error_detail}")

            # Account selection can change while the request is being prepared.
            # Re-read immediately before order_send and fail closed on any
            # login, server, or trade-mode difference from the snapshot.
            try:
                final_account = mt5.account_info()
                if final_account is None:
                    return _not_sent("BLOCKED: MT5 account identity could not be reverified before order_send.")
                final_identity = (
                    int(getattr(final_account, "login", 0) or 0),
                    int(final_account.trade_mode),
                    str(getattr(final_account, "server", "") or "").strip(),
                )
            except Exception:
                return _not_sent("BLOCKED: MT5 account identity could not be reverified before order_send.")
            if (
                final_identity != initial_identity
                or final_identity[0] <= 0
                or not final_identity[2]
                or (expected_account_login is not None and final_identity[0] != expected_account_login)
                or (expected_server is not None and final_identity[2] != expected_server.strip())
                or (expected_trade_mode is not None and final_identity[1] != expected_trade_mode)
                or (required_trade_mode is not None and final_identity[1] != required_trade_mode)
            ):
                return _not_sent("BLOCKED: MT5 account identity changed before order_send; no order was sent.")
            stop = automatic_submission_stop("opening")
            if stop:
                return _not_sent(stop)
            send_started = True
            result = mt5.order_send(request)
            if result is None:
                detail = (
                    f"no order_send result; requested volume={volume:g}; "
                    f"last_error={mt5.last_error()}"
                )
                if close_after_fill:
                    return (
                        "TEST ORDER STATUS UNKNOWN: MT5 returned no result for order_send; "
                        f"check positions and Journal for {actual} before retrying."
                    )
                return OrderReceipt(
                    f"ORDER STATUS UNKNOWN: {actual}; {detail}. Do not retry until broker state is checked.",
                    state="unknown",
                )

            retcode = getattr(result, "retcode", None)
            order_ticket = int(getattr(result, "order", 0) or 0)
            deal_ticket = int(getattr(result, "deal", 0) or 0)
            request_id = int(getattr(result, "request_id", 0) or 0)
            result_comment = str(getattr(result, "comment", ""))
            reported_volume = getattr(result, "volume", None)
            try:
                executed_volume = float(reported_volume) if reported_volume is not None else None
            except (TypeError, ValueError, OverflowError):
                executed_volume = None
            if executed_volume is not None and (
                executed_volume != executed_volume
                or executed_volume in {float("inf"), float("-inf")}
            ):
                executed_volume = None

            if retcode == getattr(mt5, "TRADE_RETCODE_DONE", object()):
                volume_mismatch = (
                    executed_volume is None
                    or abs(executed_volume - volume) > max(1e-8, volume * 1e-8)
                )
                if order_ticket <= 0 or (volume_mismatch and not close_after_fill):
                    detail = (
                        f"{actual}; order_ticket={order_ticket}; deal_ticket={deal_ticket}; "
                        f"requested_volume={volume:g}; reported_volume={executed_volume!r}; "
                        f"retcode={retcode!r}; request_id={request_id}; comment={result_comment!r}"
                    )
                    if close_after_fill:
                        return (
                            "TEST ORDER STATUS UNKNOWN: MT5 returned inconsistent fill details: "
                            f"{detail}. Check positions and Journal before retrying."
                        )
                    return OrderReceipt(
                        f"ORDER STATUS UNKNOWN: inconsistent DONE receipt; {detail}. Do not retry.",
                        state="unknown", broker_ticket=order_ticket, deal_ticket=deal_ticket,
                        executed_volume=executed_volume, requested_volume=volume,
                    )
            elif retcode == getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", object()):
                detail = (
                    f"{actual}; order ticket {order_ticket}; deal ticket {deal_ticket}; "
                    f"requested volume {volume:g}; executed volume {executed_volume!r}; "
                    f"retcode {retcode!r}; request_id {request_id}; comment={result_comment!r}"
                )
                if 0 < (executed_volume or 0) < volume:
                    return OrderReceipt(
                        f"{side} {actual} partial fill unresolved; {detail}. "
                        "Exposure may exist; do not retry. Broker reconciliation is required.",
                        state="partial", broker_ticket=order_ticket, deal_ticket=deal_ticket,
                        executed_volume=executed_volume, requested_volume=volume,
                    )
                if close_after_fill:
                    return (
                        "TEST ORDER STATUS UNKNOWN: MT5 reported partial or inconsistent fill details: "
                        f"{detail}. Check positions and Journal before retrying."
                    )
                return OrderReceipt(
                    f"ORDER STATUS UNKNOWN: partial-fill receipt lacked exact quantity; {detail}. Do not retry.",
                    state="unknown", broker_ticket=order_ticket,
                )
            elif (
                retcode in {
                    value
                    for name in (
                        "TRADE_RETCODE_REJECT",
                        "TRADE_RETCODE_CANCEL",
                        "TRADE_RETCODE_INVALID",
                        "TRADE_RETCODE_INVALID_VOLUME",
                        "TRADE_RETCODE_INVALID_PRICE",
                        "TRADE_RETCODE_INVALID_STOPS",
                        "TRADE_RETCODE_TRADE_DISABLED",
                        "TRADE_RETCODE_MARKET_CLOSED",
                        "TRADE_RETCODE_NO_MONEY",
                        "TRADE_RETCODE_INVALID_EXPIRATION",
                        "TRADE_RETCODE_INVALID_FILL",
                        "TRADE_RETCODE_LIMIT_ORDERS",
                        "TRADE_RETCODE_LIMIT_VOLUME",
                        "TRADE_RETCODE_INVALID_ORDER",
                    )
                    if (value := getattr(mt5, name, None)) is not None
                }
                and executed_volume == 0
                and order_ticket <= 0
                and deal_ticket <= 0
            ):
                detail = (
                    f"{actual}; order ticket {order_ticket}; deal ticket {deal_ticket}; "
                    f"requested volume {volume:g}; executed volume {executed_volume!r}; "
                    f"retcode {retcode!r}; request_id {request_id}; comment={result_comment!r}"
                )
                if close_after_fill:
                    return (
                        "TEST ORDER STATUS UNKNOWN: MT5 confirmed request rejection; "
                        f"{detail}. No test position was opened."
                    )
                return OrderReceipt(
                    f"ORDER REJECTED (zero fill confirmed): {detail}.",
                    state="rejected", broker_ticket=order_ticket,
                )
            else:
                detail = (
                    f"{actual}; order ticket {order_ticket}; deal ticket {deal_ticket}; "
                    f"requested volume {volume:g}; executed volume {executed_volume!r}; "
                    f"retcode {retcode!r}; request_id {request_id}; comment={result_comment!r}"
                )
                if close_after_fill:
                    return (
                        "TEST ORDER STATUS UNKNOWN: MT5 did not prove a complete test fill: "
                        f"{detail}. Check positions and Journal before retrying."
                    )
                return OrderReceipt(
                    f"ORDER STATUS UNKNOWN: {detail}. Do not retry until broker state is checked.",
                    state="unknown", broker_ticket=order_ticket,
                )
            if close_after_fill:
                order_ticket = int(getattr(result, "order", 0) or 0)
                positions = mt5.positions_get(symbol=actual)
                if positions is None:
                    return (
                        f"TEST ORDER OPEN: {side} {actual} filled; ticket {order_ticket}, "
                        "but MT5 could not verify the position for automatic closure. "
                        "Close it in MT5 before resuming automation."
                    )
                matched_positions = [
                    position
                    for position in positions
                    if int(getattr(position, "ticket", 0) or 0) == order_ticket
                    or int(getattr(position, "identifier", 0) or 0) == order_ticket
                ]
                if order_ticket <= 0 or len(matched_positions) != 1:
                    return (
                        f"TEST ORDER OPEN: {side} {actual} filled; ticket {order_ticket}, "
                        "but the exact position could not be verified for safe automatic "
                        "closure. Check MT5 and close it before resuming automation."
                    )
                position_ticket = int(matched_positions[0].ticket)
                close_status = self.close_demo_position(
                    position_ticket,
                    actual,
                    expected_account_login=expected_account_login,
                    required_trade_mode=trade_mode,
                    expected_server=getattr(account, "server", ""),
                )
                if close_status != f"Position {position_ticket} closed.":
                    return (
                        f"TEST ORDER OPEN: {side} {actual} filled; ticket {position_ticket}, "
                        f"but automatic closure was not confirmed: {close_status} "
                        "Check MT5 and close it before resuming automation."
                    )
                return (
                    f"TEST COMPLETE: {side} {actual} was filled and immediately closed; "
                    f"ticket {position_ticket}, volume {volume:g}. {risk_message}"
                )
            return OrderReceipt(
                f"{side} {actual} filled; ticket {order_ticket}, volume {volume:g}, "
                f"entry {price:g}, SL {stop_loss:g}, TP {take_profit:g}. "
                f"Broker receipt: deal_ticket={deal_ticket}, executed_volume={executed_volume:g}, "
                f"retcode={retcode}, request_id={request_id}, comment={result_comment!r}. "
                f"{risk_message}",
                state="filled", broker_ticket=order_ticket, deal_ticket=deal_ticket,
                executed_volume=executed_volume, requested_volume=volume,
            )
        except Exception as error:
            if send_started:
                return OrderReceipt(
                    f"ORDER STATUS UNKNOWN after order_send: {error}. Do not retry until broker state is checked.",
                    state="unknown",
                )
            return _not_sent(f"MT5 pre-send operation failed before order_send: {error}")
        finally:
            try:
                mt5.shutdown()
            except Exception:
                # Shutdown cannot replace the broker outcome after the send boundary.
                pass

    @_serialize_mt5_call
    def close_demo_position(
        self,
        ticket: int,
        symbol: str,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        required_trade_mode: int | None = None,
        expected_server: str | None = None,
    ) -> str:
        stop = automatic_submission_stop("closing")
        if stop:
            return stop
        # Automated closes must carry the identity captured when the close was
        # decided; deriving expectations from this new connection would permit
        # an account/server swap to redirect the request.
        if (
            expected_account_login is None
            or expected_account_login <= 0
            or required_trade_mode not in {0, 2}
            or not isinstance(expected_server, str)
            or not expected_server.strip()
            or not _strict_integral(ticket)
            or ticket <= 0
            or not symbol
        ):
            return "BLOCKED: close requires the original account login, server, mode, and position identity."
        mt5 = self._module()
        if not mt5.initialize():
            return f"MT5 initialize failed; no close sent: {mt5.last_error()}"
        try:
            account = mt5.account_info()
            if account is None:
                return "BLOCKED: MT5 account state could not be read; no close was sent."

            def account_matches(candidate) -> bool:
                if candidate is None:
                    return False
                mode = int(getattr(candidate, "trade_mode", -1))
                login = int(getattr(candidate, "login", 0) or 0)
                server = getattr(candidate, "server", None)
                if (
                    mode != required_trade_mode
                    or login != expected_account_login
                    or not isinstance(server, str)
                    or server != expected_server
                ):
                    return False
                return mode == 0 or (mode == 2 and allow_live_orders)

            if not account_matches(account):
                return f"BLOCKED: connected MT5 account identity or authorization changed; position {ticket} was not closed."
            positions = mt5.positions_get(ticket=ticket)
            if positions is None:
                return f"Cannot close {ticket}: MT5 could not verify the position state."
            if len(positions) != 1:
                return (
                    f"Position {ticket} is no longer open."
                    if not positions
                    else f"BLOCKED: MT5 did not return exactly one verified position for {ticket}."
                )
            position = positions[0]
            raw_position_ticket = getattr(position, "ticket", None)
            raw_position_magic = getattr(position, "magic", None)
            raw_position_type = getattr(position, "type", None)
            if not all(_strict_integral(value) for value in (
                raw_position_ticket, raw_position_magic, raw_position_type,
            )):
                return f"BLOCKED: MT5 position identity or side was not strictly integral for {ticket}; no close was sent."
            try:
                position_ticket = int(raw_position_ticket)
                position_symbol = str(getattr(position, "symbol", ""))
                position_magic = int(raw_position_magic)
                position_type = int(raw_position_type)
                position_volume = float(getattr(position, "volume", float("nan")))
            except (TypeError, ValueError, OverflowError):
                return f"BLOCKED: MT5 position data was invalid for {ticket}; no close was sent."
            if (
                position_ticket != ticket
                or position_symbol != symbol
                or not math.isfinite(position_volume)
                or position_volume <= 0
            ):
                return f"BLOCKED: MT5 position identity or volume was invalid for {ticket}; no close was sent."
            if position_magic != DESK_MAGIC:
                return f"BLOCKED: position {ticket} was not opened by this desk."
            buy_type = int(mt5.POSITION_TYPE_BUY)
            sell_type = int(mt5.POSITION_TYPE_SELL)
            if position_type not in {buy_type, sell_type}:
                return f"BLOCKED: MT5 position side was unsupported for {ticket}; no close was sent."
            original_position_identity = (
                position_ticket,
                position_symbol,
                position_magic,
                position_type,
                position_volume,
            )
            info = mt5.symbol_info(symbol)
            tick = mt5.symbol_info_tick(symbol)
            if info is None or tick is None:
                return f"Cannot close {ticket}: MT5 symbol specifications or current tick are unavailable."
            quote_age = _quote_age_seconds(tick, expected_server)
            if quote_age > 120 or quote_age < -30:
                return f"Cannot close {ticket}: live MT5 quote is stale or has an invalid timestamp."
            is_buy = position_type == buy_type
            try:
                close_price = float(tick.bid if is_buy else tick.ask)
            except (TypeError, ValueError, OverflowError):
                return f"BLOCKED: MT5 close price was invalid for {ticket}; no close was sent."
            if not math.isfinite(close_price) or close_price <= 0:
                return f"BLOCKED: MT5 close price was not finite and positive for {ticket}; no close was sent."
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "position": ticket,
                "volume": original_position_identity[4],
                "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
                "price": close_price,
                "deviation": 20,
                "magic": DESK_MAGIC,
                "comment": "ForexDesk crossover exit",
                "type_time": mt5.ORDER_TIME_GTC,
            }
            request, check_error = _order_check_with_supported_filling(mt5, info, request)
            if request is None:
                return f"Close pre-trade check failed for {ticket}: {check_error}."

            # Revalidate account and the exact position after order_check and
            # immediately before submission, to narrow the reconnect/replace race.
            final_account = mt5.account_info()
            if not account_matches(final_account):
                return f"BLOCKED: MT5 account identity changed before close submission; position {ticket} was not closed."
            final_positions = mt5.positions_get(ticket=ticket)
            if final_positions is None or len(final_positions) != 1:
                return f"BLOCKED: exact position {ticket} could not be reverified before close submission."
            final_position = final_positions[0]
            raw_final_ticket = getattr(final_position, "ticket", None)
            raw_final_magic = getattr(final_position, "magic", None)
            raw_final_type = getattr(final_position, "type", None)
            if not all(_strict_integral(value) for value in (
                raw_final_ticket, raw_final_magic, raw_final_type,
            )):
                return f"BLOCKED: exact position {ticket} identity or side was not strictly integral before close submission."
            try:
                final_identity = (
                    int(raw_final_ticket),
                    str(getattr(final_position, "symbol", "")),
                    int(raw_final_magic),
                    int(raw_final_type),
                    float(getattr(final_position, "volume", float("nan"))),
                )
            except (TypeError, ValueError, OverflowError):
                return f"BLOCKED: exact position {ticket} could not be validated before close submission."
            if (
                final_identity[3] not in {buy_type, sell_type}
                or not math.isfinite(final_identity[4])
                or final_identity[4] <= 0
                or final_identity != original_position_identity
            ):
                return f"BLOCKED: exact position {ticket} changed or became invalid before close submission."
            stop = automatic_submission_stop("closing")
            if stop:
                return stop
            result = mt5.order_send(request)
            if result is None:
                return f"MT5 close returned no result: {mt5.last_error()}"
            if result.retcode == getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", object()):
                return (
                    f"Close of position {ticket} was partial; exposure may remain. "
                    "Verify the position in MT5 before taking further action; do not retry blindly."
                )
            if result.retcode != mt5.TRADE_RETCODE_DONE:
                return f"MT5 did not confirm close {ticket}: {result.comment} (retcode {result.retcode}). Verify the position in MT5."

            # DONE is only the server's request result, not proof that the
            # requested quantity was closed. Verify the same account on both
            # sides of an exact-ticket position query, and require an exact
            # full-volume receipt plus broker-confirmed position absence.
            try:
                post_send_account = mt5.account_info()
                if not account_matches(post_send_account):
                    return (
                        f"Close status unknown for {ticket}: MT5 account identity changed "
                        "after submission; verify broker state before retrying."
                    )
                remaining_positions = mt5.positions_get(ticket=ticket)
                post_query_account = mt5.account_info()
                if not account_matches(post_query_account):
                    return (
                        f"Close status unknown for {ticket}: MT5 account identity changed "
                        "during post-close verification; verify broker state before retrying."
                    )
            except Exception as error:
                return (
                    f"Close status unknown for {ticket}: post-close broker verification "
                    f"failed ({error}); verify broker state before retrying."
                )
            if remaining_positions is None:
                return (
                    f"Close status unknown for {ticket}: MT5 could not verify the position "
                    "after submission; verify broker state before retrying."
                )

            try:
                reported_volume = float(getattr(result, "volume", None))
            except (TypeError, ValueError, OverflowError):
                reported_volume = float("nan")
            requested_volume = original_position_identity[4]
            if (
                reported_volume != reported_volume
                or reported_volume in {float("inf"), float("-inf")}
                or abs(reported_volume - requested_volume) > max(1e-8, requested_volume * 1e-8)
            ):
                remaining_detail = (
                    "the position is still present"
                    if remaining_positions
                    else "the position query reports absence"
                )
                return (
                    f"Close status unknown for {ticket}: DONE receipt volume "
                    f"{reported_volume!r} does not match requested {requested_volume:g}; "
                    f"{remaining_detail}. Verify broker state before retrying."
                )

            if remaining_positions:
                if len(remaining_positions) == 1:
                    remaining = remaining_positions[0]
                    remaining_identity = (
                        int(getattr(remaining, "ticket", -1)),
                        str(getattr(remaining, "symbol", "")),
                        int(getattr(remaining, "magic", -1)),
                        int(getattr(remaining, "type", -1)),
                    )
                    expected_remaining_identity = original_position_identity[:4]
                    remaining_volume = float(getattr(remaining, "volume", 0) or 0)
                    if (
                        remaining_identity == expected_remaining_identity
                        and remaining_volume > 0
                    ):
                        return (
                            f"Close of position {ticket} was not confirmed; "
                            f"{remaining_volume:g} volume remains open. Verify in MT5; "
                            "do not retry blindly."
                        )
                return (
                    f"Close status unknown for {ticket}: post-close position data was "
                    "inconsistent; verify broker state before retrying."
                )
            return f"Position {ticket} closed."
        finally:
            mt5.shutdown()

    def close_live_position(
        self,
        ticket: int,
        symbol: str,
        *,
        live_authorized: bool,
        expected_account_login: int,
        expected_server: str,
        expected_trade_mode: int = 2,
    ) -> str:
        stop = automatic_submission_stop("closing")
        if stop:
            return stop
        if not live_authorized:
            return "BLOCKED: live position closing was not authorized."
        if expected_trade_mode != 2:
            return "BLOCKED: live close requires the original real-account trade mode."
        return self.close_demo_position(
            ticket,
            symbol,
            allow_live_orders=live_authorized,
            expected_account_login=expected_account_login,
            required_trade_mode=expected_trade_mode,
            expected_server=expected_server,
        )

    def read_live_deals(
        self,
        days: int = 30,
        *,
        expected_account_login: int | None,
        expected_server: str | None = None,
        expected_trade_mode: int | None = None,
    ) -> tuple[tuple[DemoDeal, ...], str]:
        return self.read_demo_deals(
            days,
            allow_live_orders=True,
            expected_account_login=expected_account_login,
            expected_server=expected_server,
            expected_trade_mode=expected_trade_mode,
        )

    @_serialize_mt5_call
    def read_live_quotes(self, symbols: tuple[str, ...]) -> "DeskLiveQuote":  # noqa: F821  # type: ignore[name-defined]
        from desk_runtime import DeskLiveQuote, DeskPairQuote  # deferred to avoid circular import

        mt5 = self._module()
        if not mt5.initialize():
            raise RuntimeError(f"MetaTrader 5 initialize failed: {mt5.last_error()}")
        try:
            raw_account = mt5.account_info()
            if raw_account is None:
                raise RuntimeError(
                    f"MT5 account information unavailable: {mt5.last_error()}"
                )
            account = AccountSnapshot(
                balance=float(raw_account.balance),
                equity=float(raw_account.equity),
                trade_mode=int(raw_account.trade_mode),
                currency=str(getattr(raw_account, "currency", "")),
                login=int(raw_account.login) if getattr(raw_account, "login", None) is not None else None,
                margin=float(raw_account.margin) if getattr(raw_account, "margin", None) is not None else None,
                free_margin=float(raw_account.margin_free) if getattr(raw_account, "margin_free", None) is not None else None,
                margin_level=float(raw_account.margin_level) if getattr(raw_account, "margin_level", None) is not None else None,
                server=str(getattr(raw_account, "server", "")),
            )
            quotes = []
            for requested in symbols:
                actual = self._resolve_symbol(mt5, requested)
                if actual is None:
                    quotes.append(
                        DeskPairQuote(
                            symbol=requested,
                            bid=None,
                            ask=None,
                            spread=None,
                            positions=(),
                            timestamp=int(time.time()),
                        )
                    )
                    continue
                if not mt5.symbol_select(actual, True):
                    quotes.append(
                        DeskPairQuote(
                            symbol=requested,
                            bid=None,
                            ask=None,
                            spread=None,
                            positions=(),
                            timestamp=int(time.time()),
                        )
                    )
                    continue
                tick = mt5.symbol_info_tick(actual)
                bid = float(tick.bid) if tick is not None else None
                ask = float(tick.ask) if tick is not None else None
                spread = (ask - bid) if bid is not None and ask is not None else None
                raw_positions = mt5.positions_get(symbol=actual)
                positions = ()
                if raw_positions is not None:
                    positions = tuple(
                        PositionSnapshot(
                            ticket=int(position.ticket),
                            symbol=str(position.symbol),
                            side=(
                                "BUY"
                                if int(position.type) == mt5.POSITION_TYPE_BUY
                                else "SELL"
                            ),
                            volume=float(position.volume),
                            stop_loss=float(position.sl),
                            take_profit=float(position.tp),
                            profit=float(position.profit),
                            magic=int(position.magic),
                        )
                        for position in raw_positions
                    )
                quotes.append(
                    DeskPairQuote(
                        symbol=requested,
                        bid=bid,
                        ask=ask,
                        spread=spread,
                        positions=positions,
                        timestamp=int(time.time()),
                    )
                )
            return DeskLiveQuote(
                account=account,
                quotes=tuple(quotes),
                error=None,
            )
        finally:
            mt5.shutdown()
