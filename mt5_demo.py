from __future__ import annotations

import calendar
import importlib
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable, Mapping, ParamSpec, TypeVar

from desk_agents import Candle, PairAnalysis, calculate_volume
from desk_learning import TradeTick
from desk_strategy import ATR_PERIOD, STOP_ATR_MULTIPLIER, atr

SYMBOL_SUFFIXES = ("m", ".m", "_m", "c", "pro")
DESK_MAGIC = 234001
MAX_TRADE_PATH_TICKS = 250_000
MAX_TRADE_PATH_DAYS = 90
_MT5_API_LOCK = threading.RLock()
_P = ParamSpec("_P")
_R = TypeVar("_R")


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
    # Optional broker detail used by the active exit manager. Defaults keep
    # every existing positional constructor (and equality assertion) valid.
    entry_price: float | None = None
    opened_at: int | None = None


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
    ) -> tuple[tuple[DemoDeal, ...], str]:
        if not 1 <= days <= 365:
            raise ValueError("MT5 deal-history lookback must be from 1 to 365 days.")
        mt5 = self._module()
        if not mt5.initialize():
            return (), f"MT5 deal history unavailable: {mt5.last_error()}."
        try:
            account = mt5.account_info()
            if account is None:
                return (), "MT5 deal history is unavailable because account state could not be read."
            trade_mode = int(account.trade_mode)
            allowed = trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO or (
                allow_live_orders
                and trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
            )
            if not allowed:
                return (), "MT5 deal history is unavailable for this account mode."
            if expected_account_login is not None and int(account.login) != expected_account_login:
                return (), "MT5 account changed; deal history sync was blocked."
            now = datetime.now(timezone.utc)
            history = mt5.history_deals_get(now - timedelta(days=days), now)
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
                    account_login=(
                        int(account.login)
                        if getattr(account, "login", None) is not None
                        else None
                    ),
                )
                for deal in history
                if int(getattr(deal, "magic", 0)) == DESK_MAGIC
            )
            return deals, f"Synced {len(deals)} recent MT5 trade(s)."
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
                entry_price=float(getattr(position, "price_open", 0) or 0) or None,
                opened_at=int(getattr(position, "time", 0) or 0) or None,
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
        tick_size = (
            float(info.trade_tick_size)
            if info and info.trade_tick_size
            else None
        )
        tick_value, risk_error = self._account_currency_tick_value(
            mt5,
            actual,
            info,
            bid,
            ask,
            tick_size,
        )
        if risk_error:
            quote_error = f"{quote_error}; {risk_error}" if quote_error else risk_error
        return PairSnapshot(
            requested_symbol=requested,
            symbol=actual,
            candles=candles,
            bid=bid,
            ask=ask,
            spread=ask - bid if bid is not None and ask is not None else None,
            tick_size=tick_size,
            tick_value=tick_value,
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

    @staticmethod
    def _account_currency_tick_value(
        mt5: Any,
        symbol: str,
        info: Any,
        bid: float | None,
        ask: float | None,
        tick_size: float | None,
    ) -> tuple[float | None, str | None]:
        if (
            info is None
            or tick_size is None
            or not math.isfinite(tick_size)
            or tick_size <= 0
            or bid is None
            or ask is None
            or not math.isfinite(bid)
            or not math.isfinite(ask)
            or bid <= 0
            or ask < bid
            or ask <= tick_size
        ):
            return None, "MT5 tick size or quote is invalid for risk sizing."

        order_calc_profit = getattr(mt5, "order_calc_profit", None)
        if not callable(order_calc_profit):
            return None, "MT5 account-currency risk calculation is unavailable."

        try:
            buy_loss = order_calc_profit(
                mt5.ORDER_TYPE_BUY,
                symbol,
                1.0,
                ask,
                ask - tick_size,
            )
            sell_loss = order_calc_profit(
                mt5.ORDER_TYPE_SELL,
                symbol,
                1.0,
                bid,
                bid + tick_size,
            )
            if not isinstance(buy_loss, (int, float)) or not isinstance(
                sell_loss, (int, float)
            ):
                return None, (
                    "MT5 did not return numeric account-currency loss "
                    "calculations for both trade directions; new entries are blocked."
                )
            calculated_losses = (float(buy_loss), float(sell_loss))
        except (AttributeError, TypeError, ValueError, OverflowError) as error:
            return None, f"MT5 account-currency risk calculation failed: {error}"

        if any(
            not math.isfinite(loss) or loss >= 0
            for loss in calculated_losses
        ):
            return None, (
                "MT5 did not return valid account-currency losses for both "
                "trade directions; new entries are blocked."
            )

        reported_values: list[float] = []
        for attribute in ("trade_tick_value_loss", "trade_tick_value"):
            try:
                value = float(getattr(info, attribute, 0) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(value) and value > 0:
                reported_values.append(value)

        tick_values = [abs(loss) for loss in calculated_losses]
        tick_values.extend(reported_values)
        return max(tick_values), None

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
    ) -> str:
        return self._place_demo_order(
            pair,
            analysis,
            side="BUY",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=allow_live_orders,
            expected_account_login=expected_account_login,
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
    ) -> str:
        return self._place_demo_order(
            pair,
            analysis,
            side="SELL",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=allow_live_orders,
            expected_account_login=expected_account_login,
        )

    @_serialize_mt5_call
    def place_demo_test_order(
        self,
        symbol: str,
        side: str,
        *,
        expected_account_login: int,
    ) -> str:
        if side not in {"BUY", "SELL"}:
            return "BLOCKED: demo test side must be BUY or SELL."

        snapshot = self.read_snapshot((symbol,))
        account = snapshot.account
        if account is None or not account.is_demo:
            return "BLOCKED: demo test orders are disabled unless MT5 confirms a demo account."
        if account.login != expected_account_login:
            return "BLOCKED: the connected MT5 account changed; no test order was sent."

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
    ) -> str:
        if not live_authorized:
            return "BLOCKED: live order submission was not authorized."
        return self._place_demo_order(
            pair,
            analysis,
            side="BUY",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=live_authorized,
            expected_account_login=expected_account_login,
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
    ) -> str:
        if not live_authorized:
            return "BLOCKED: live order submission was not authorized."
        return self._place_demo_order(
            pair,
            analysis,
            side="SELL",
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            allow_live_orders=live_authorized,
            expected_account_login=expected_account_login,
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
        required_trade_mode: int | None = None,
        close_after_fill: bool = False,
        test_order: bool = False,
        order_comment: str | None = None,
    ) -> str:
        if (
            analysis.signal != side
            or analysis.stop_distance is None
            or analysis.close is None
            or not analysis.timeframe_status
        ):
            return f"No valid multi-timeframe {side.lower()} proposal was supplied."
        if not 1 <= reward_risk <= 5:
            return "BLOCKED: reward/risk target must be from 1:1 through 1:5."
        mt5 = self._module()
        if not mt5.initialize():
            return f"MT5 initialize failed; no order sent: {mt5.last_error()}"
        try:
            account = mt5.account_info()
            if account is None:
                return "BLOCKED: MT5 account state could not be read; no order was sent."
            trade_mode = int(account.trade_mode)
            is_live = trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
            if required_trade_mode is not None and trade_mode != required_trade_mode:
                return "BLOCKED: MT5 account mode changed; no order was sent."
            allowed = trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO or (
                allow_live_orders and is_live
            )
            if not allowed:
                return "BLOCKED: account mode is not authorized for order submission."
            if expected_account_login is not None and int(account.login) != expected_account_login:
                return "BLOCKED: the connected MT5 account changed; no order was sent."

            actual = self._resolve_symbol(mt5, pair.symbol)
            if actual is None:
                return f"BLOCKED: MT5 symbol {pair.symbol} is unavailable."
            if not mt5.symbol_select(actual, True):
                return f"BLOCKED: MT5 could not select symbol {actual}."
            open_positions = mt5.positions_get(symbol=actual)
            if open_positions is None:
                return f"BLOCKED: MT5 could not verify open positions for {actual}."
            if open_positions:
                return f"BLOCKED: an open position already exists for {actual}."
            if test_order:
                pending_orders = mt5.orders_get(symbol=actual)
                if pending_orders is None:
                    return f"BLOCKED: MT5 could not verify pending orders for {actual}."
                if pending_orders:
                    return f"BLOCKED: a pending order already exists for {actual}."

            info = mt5.symbol_info(actual)
            tick = mt5.symbol_info_tick(actual)
            if info is None or tick is None:
                return "BLOCKED: MT5 symbol specifications or live prices are unavailable."
            quote_age = _quote_age_seconds(tick, str(getattr(account, "server", "")))
            if quote_age > 120 or quote_age < -30:
                return "BLOCKED: live MT5 quote is stale or has an invalid timestamp."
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
                return f"BLOCKED: {risk_message}"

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
                return "BLOCKED: calculated SL/TP is inside the broker's minimum stop distance."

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
            filling_modes = []
            fill_mode_flag = int(getattr(info, "trade_filling_mode", 0) or 0)
            for flag_name, mode_name, default_flag, default_mode in (
                ("SYMBOL_FILLING_FOK", "ORDER_FILLING_FOK", 1, 0),
                ("SYMBOL_FILLING_IOC", "ORDER_FILLING_IOC", 2, 1),
            ):
                symbol_flag = int(getattr(mt5, flag_name, default_flag))
                if fill_mode_flag & symbol_flag:
                    order_mode = int(getattr(mt5, mode_name, default_mode))
                    if order_mode not in filling_modes:
                        filling_modes.append(order_mode)
            trade_execution = getattr(info, "trade_exemode", None)
            market_execution = getattr(
                mt5, "SYMBOL_TRADE_EXECUTION_MARKET", None
            )
            if (
                trade_execution is not None
                and market_execution is not None
                and trade_execution != market_execution
            ):
                return_mode = int(getattr(mt5, "ORDER_FILLING_RETURN", 2))
                if return_mode not in filling_modes:
                    filling_modes.append(return_mode)
            if not filling_modes:
                return "BLOCKED: broker reported no supported market-order filling mode."
            last_check_error = None
            precheck_passed = False
            for fill_mode in filling_modes:
                trial_request = dict(request)
                trial_request["type_filling"] = fill_mode
                checked = mt5.order_check(trial_request)
                if checked is not None and getattr(checked, "retcode", None) == 0:
                    request = trial_request
                    precheck_passed = True
                    break
                detail = (
                    "no result"
                    if checked is None
                    else (
                        f"{getattr(checked, 'comment', 'no comment')} "
                        f"(retcode {getattr(checked, 'retcode', 'unknown')})"
                    )
                )
                last_check_error = (
                    f"filling mode {fill_mode}: {detail}"
                )
            if not precheck_passed:
                error_detail = last_check_error or (
                    f"MT5 order_check returned no result: {mt5.last_error()}"
                )
                return f"BLOCKED: MT5 pre-trade check failed: {error_detail}"
            result = mt5.order_send(request)
            if result is None:
                if close_after_fill:
                    return (
                        "TEST ORDER STATUS UNKNOWN: MT5 returned no result for order_send; "
                        f"check positions and Journal for {actual} before retrying."
                    )
                return f"MT5 order_send returned no result: {mt5.last_error()}"
            if result.retcode != mt5.TRADE_RETCODE_DONE:
                if close_after_fill:
                    return (
                        "TEST ORDER STATUS UNKNOWN: MT5 did not confirm a complete test fill: "
                        f"{result.comment} (retcode {result.retcode}). Check positions and "
                        "Journal before retrying."
                    )
                return (
                    f"MT5 rejected the order: {result.comment} "
                    f"(retcode {result.retcode})."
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
                    required_trade_mode=0,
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
            return (
                f"{side} {actual} filled; ticket {result.order}, volume {volume:g}, "
                f"entry {price:g}, SL {stop_loss:g}, TP {take_profit:g}. {risk_message}"
            )
        finally:
            mt5.shutdown()

    @_serialize_mt5_call
    def close_demo_position(
        self,
        ticket: int,
        symbol: str,
        *,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        required_trade_mode: int | None = None,
        volume: float | None = None,
    ) -> str:
        mt5 = self._module()
        requested_volume = None
        if volume is not None:
            try:
                requested_volume = float(volume)
            except (TypeError, ValueError):
                requested_volume = float("nan")
            if not math.isfinite(requested_volume) or requested_volume <= 0:
                return f"BLOCKED: invalid partial-close volume for {ticket}."
        if not mt5.initialize():
            return f"MT5 initialize failed; no close sent: {mt5.last_error()}"
        try:
            account = mt5.account_info()
            if account is None:
                return "BLOCKED: MT5 account state could not be read; no close was sent."
            trade_mode = int(account.trade_mode)
            is_live = trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
            if required_trade_mode is not None and trade_mode != required_trade_mode:
                return f"BLOCKED: MT5 account mode changed; position {ticket} was not closed."
            allowed = trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO or (
                allow_live_orders and is_live
            )
            if not allowed:
                return "BLOCKED: account mode is not authorized for position closing."
            if expected_account_login is not None and int(account.login) != expected_account_login:
                return f"BLOCKED: the connected MT5 account changed; position {ticket} was not closed."
            positions = mt5.positions_get(ticket=ticket)
            if positions is None:
                return f"Cannot close {ticket}: MT5 could not verify the position state."
            if not positions:
                return f"Position {ticket} is no longer open."
            position = positions[0]
            if int(position.magic) != DESK_MAGIC:
                return f"BLOCKED: position {ticket} was not opened by this desk."
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                return f"Cannot close {ticket}: current MT5 tick is unavailable."
            quote_age = _quote_age_seconds(tick, str(getattr(account, "server", "")))
            if quote_age > 120 or quote_age < -30:
                return f"Cannot close {ticket}: live MT5 quote is stale or has an invalid timestamp."
            is_buy = int(position.type) == mt5.POSITION_TYPE_BUY
            position_volume = float(position.volume)
            comment = "ForexDesk crossover exit"
            if requested_volume is None or requested_volume >= position_volume - 1e-9:
                closed_volume = position_volume
                is_partial = False
            else:
                is_partial = True
                closed_volume = requested_volume
                symbol_info_fn = getattr(mt5, "symbol_info", None)
                info = symbol_info_fn(symbol) if symbol_info_fn is not None else None
                volume_step = (
                    float(getattr(info, "volume_step", 0) or 0)
                    if info is not None else 0.0
                )
                volume_min = (
                    float(getattr(info, "volume_min", 0) or 0)
                    if info is not None else 0.0
                )
                if volume_step > 0:
                    steps = math.floor(round(closed_volume / volume_step, 8))
                    closed_volume = round(steps * volume_step, 8)
                if closed_volume <= 0 or (
                    volume_min > 0 and closed_volume < volume_min - 1e-9
                ):
                    return (
                        f"BLOCKED: partial-close volume for {ticket} is below the "
                        f"minimum tradable volume; no close was sent."
                    )
                comment = "ForexDesk partial exit"
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "position": ticket,
                "volume": closed_volume,
                "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
                "price": float(tick.bid if is_buy else tick.ask),
                "deviation": 20,
                "magic": DESK_MAGIC,
                "comment": comment,
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            checked = mt5.order_check(request)
            if checked is None or checked.retcode != 0:
                return (
                    f"Close pre-trade check failed for {ticket}: "
                    f"{getattr(checked, 'comment', 'no result')} "
                    f"(retcode {getattr(checked, 'retcode', 'unknown')})."
                )
            result = mt5.order_send(request)
            if result is None:
                return f"MT5 close returned no result: {mt5.last_error()}"
            if result.retcode != mt5.TRADE_RETCODE_DONE:
                return f"MT5 rejected close {ticket}: {result.comment} (retcode {result.retcode})."
            if is_partial:
                return f"Position {ticket} partially closed; volume {closed_volume:g}."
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
        volume: float | None = None,
    ) -> str:
        if not live_authorized:
            return "BLOCKED: live position closing was not authorized."
        return self.close_demo_position(
            ticket,
            symbol,
            volume=volume,
            allow_live_orders=live_authorized,
            expected_account_login=expected_account_login,
            required_trade_mode=2,
        )

    @_serialize_mt5_call
    def modify_position_sl_tp(
        self,
        ticket: int,
        symbol: str,
        *,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        allow_live_orders: bool = False,
        expected_account_login: int | None = None,
        required_trade_mode: int | None = None,
    ) -> str:
        mt5 = self._module()
        if not mt5.initialize():
            return f"MT5 initialize failed; no SL/TP update sent: {mt5.last_error()}"
        try:
            account = mt5.account_info()
            if account is None:
                return "BLOCKED: MT5 account state could not be read; no SL/TP update was sent."
            trade_mode = int(account.trade_mode)
            is_live = trade_mode == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
            if required_trade_mode is not None and trade_mode != required_trade_mode:
                return f"BLOCKED: MT5 account mode changed; position {ticket} was not modified."
            allowed = trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO or (
                allow_live_orders and is_live
            )
            if not allowed:
                return "BLOCKED: account mode is not authorized for position modification."
            if (
                expected_account_login is not None
                and int(getattr(account, "login", 0) or 0) != expected_account_login
            ):
                return f"BLOCKED: the connected MT5 account changed; position {ticket} was not modified."
            positions = mt5.positions_get(ticket=ticket)
            if positions is None:
                return f"Cannot modify {ticket}: MT5 could not verify the position state."
            if not positions:
                return f"Position {ticket} is no longer open."
            position = positions[0]
            if int(getattr(position, "magic", 0) or 0) != DESK_MAGIC:
                return f"BLOCKED: position {ticket} was not opened by this desk."

            current_sl = float(getattr(position, "sl", 0.0) or 0.0)
            current_tp = float(getattr(position, "tp", 0.0) or 0.0)
            sl = current_sl if stop_loss is None else float(stop_loss)
            tp = current_tp if take_profit is None else float(take_profit)
            if abs(sl - current_sl) <= 1e-9 and abs(tp - current_tp) <= 1e-9:
                return f"Position {ticket} SL/TP unchanged."

            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                return f"Cannot modify {ticket}: current MT5 tick is unavailable."
            quote_age = _quote_age_seconds(tick, str(getattr(account, "server", "")))
            if quote_age > 120 or quote_age < -30:
                return f"Cannot modify {ticket}: live MT5 quote is stale or has an invalid timestamp."
            bid = float(getattr(tick, "bid", 0.0) or 0.0)
            ask = float(getattr(tick, "ask", 0.0) or 0.0)
            is_buy = int(getattr(position, "type", 0) or 0) == mt5.POSITION_TYPE_BUY
            epsilon = 1e-9
            if is_buy:
                if sl != 0.0 and sl >= bid - epsilon:
                    return f"BLOCKED: stop loss for {ticket} must be strictly below the current bid."
                if tp != 0.0 and tp <= ask + epsilon:
                    return f"BLOCKED: take profit for {ticket} must be strictly above the current ask."
            else:
                if sl != 0.0 and sl <= ask + epsilon:
                    return f"BLOCKED: stop loss for {ticket} must be strictly above the current ask."
                if tp != 0.0 and tp >= bid - epsilon:
                    return f"BLOCKED: take profit for {ticket} must be strictly below the current bid."

            request = {
                "action": mt5.TRADE_ACTION_SLTP,
                "position": ticket,
                "symbol": symbol,
                "sl": sl,
                "tp": tp,
                "magic": DESK_MAGIC,
            }
            checked = mt5.order_check(request)
            if checked is None or getattr(checked, "retcode", None) != 0:
                return (
                    f"MT5 SL/TP pre-trade check failed for {ticket}: "
                    f"{getattr(checked, 'comment', 'no result')} "
                    f"(retcode {getattr(checked, 'retcode', 'unknown')})."
                )
            result = mt5.order_send(request)
            if result is None:
                return f"MT5 SL/TP modify returned no result: {mt5.last_error()}"
            if getattr(result, "retcode", None) != mt5.TRADE_RETCODE_DONE:
                return (
                    f"MT5 rejected SL/TP modify for {ticket}: "
                    f"{getattr(result, 'comment', 'no comment')} "
                    f"(retcode {getattr(result, 'retcode', 'unknown')})."
                )
            return f"Position {ticket} SL/TP updated to SL {sl:g}, TP {tp:g}."
        finally:
            mt5.shutdown()

    def modify_live_position_sl_tp(
        self,
        ticket,
        symbol,
        *,
        stop_loss=None,
        take_profit=None,
        live_authorized: bool,
        expected_account_login: int,
    ) -> str:
        if not live_authorized:
            return "BLOCKED: live position modification was not authorized."
        return self.modify_position_sl_tp(
            ticket,
            symbol,
            stop_loss=stop_loss,
            take_profit=take_profit,
            allow_live_orders=live_authorized,
            expected_account_login=expected_account_login,
            required_trade_mode=2,
        )

    def read_live_deals(
        self,
        days: int = 30,
        *,
        expected_account_login: int | None,
    ) -> tuple[tuple[DemoDeal, ...], str]:
        return self.read_demo_deals(
            days,
            allow_live_orders=True,
            expected_account_login=expected_account_login,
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
