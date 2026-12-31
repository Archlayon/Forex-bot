import queue
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from desk_agents import Candle, PairAnalysis
from desk_runtime import SYMBOLS
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    MT5DemoGateway,
    PairSnapshot,
    _quote_age_seconds,
)
from native_desk import NativeDesk


def demo_pair(symbol="EURUSD"):
    candles = tuple(
        Candle(
            timestamp=index,
            open=1.0,
            high=1.002,
            low=0.998,
            close=1.0,
        )
        for index in range(20)
    )
    return PairSnapshot(
        requested_symbol=symbol,
        symbol=symbol,
        candles=candles,
        bid=1.1,
        ask=1.1001,
        spread=0.0001,
        tick_size=0.0001,
        tick_value=10.0,
        volume_min=0.01,
        volume_max=10.0,
        volume_step=0.01,
        digits=5,
        stop_level=0.0001,
        positions=(),
    )


def make_desk_for(account):
    desk = NativeDesk.__new__(NativeDesk)
    desk.root = object()
    desk.stop_event = threading.Event()
    desk.stop_event.set()
    desk.busy = False
    desk.cycle_busy = False
    desk.demo_order_test_busy = False
    desk.demo_order_test_requires_close = False
    desk.demo_order_test_symbol = None
    desk.demo_order_test_login = None
    desk.last_cycle = SimpleNamespace(account=account)
    desk.selected_symbol = "EURUSD"
    desk.events = queue.Queue()
    desk.demo_order_test_button = mock.Mock()
    desk.start_button = mock.Mock()
    desk.bot_status = mock.Mock()
    desk.coordinator = SimpleNamespace(gateway=SimpleNamespace())
    return desk


class DemoOrderTestGatewayTests(unittest.TestCase):
    def test_metaquotes_demo_server_clock_offset_is_normalized_without_ignoring_age(self):
        winter_now = 1793575374.0
        fresh_winter_tick = SimpleNamespace(
            time=int(winter_now + 2 * 60 * 60),
            time_msc=int((winter_now + 2 * 60 * 60) * 1000),
        )
        stale_winter_tick = SimpleNamespace(
            time=int(winter_now + 2 * 60 * 60 - 181),
            time_msc=int((winter_now + 2 * 60 * 60 - 181) * 1000),
        )
        summer_now = 1780000000.0
        summer_offset = 3 * 60 * 60
        fresh_summer_tick = SimpleNamespace(
            time=int(summer_now + summer_offset),
            time_msc=int((summer_now + summer_offset) * 1000),
        )

        self.assertAlmostEqual(
            _quote_age_seconds(fresh_winter_tick, "MetaQuotes-Demo", now=winter_now),
            0,
            delta=0.01,
        )
        self.assertAlmostEqual(
            _quote_age_seconds(stale_winter_tick, "MetaQuotes-Demo", now=winter_now),
            181,
            delta=0.01,
        )
        self.assertAlmostEqual(
            _quote_age_seconds(fresh_summer_tick, "MetaQuotes-Demo", now=summer_now),
            0,
            delta=0.01,
        )

    def test_test_order_uses_demo_account_atr_stop_and_low_risk_cap(self):
        account = AccountSnapshot(
            balance=10_000,
            equity=10_000,
            trade_mode=0,
            currency="USD",
            login=123,
            server="Broker-Demo",
        )
        pair = demo_pair()
        gateway = MT5DemoGateway()
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(
                gateway,
                "read_snapshot",
                return_value=BrokerSnapshot(account, (pair,)),
            ),
            mock.patch.object(
                gateway,
                "_place_demo_order",
                return_value="TEST COMPLETE: BUY EURUSD was filled and immediately closed.",
            ) as place_order,
        ):
            result = gateway.place_demo_test_order(
                "EURUSD",
                "BUY",
                expected_account_login=123,
                expected_server="Broker-Demo",
                expected_trade_mode=0,
            )

        self.assertTrue(result.startswith("TEST COMPLETE:"))
        args, kwargs = place_order.call_args
        analysis = args[1]
        self.assertIsInstance(analysis, PairAnalysis)
        self.assertEqual(analysis.signal, "BUY")
        self.assertAlmostEqual(analysis.stop_distance, analysis.atr * 1.0)
        self.assertEqual(kwargs["risk_percent"], 0.1)
        self.assertEqual(kwargs["reward_risk"], 1)
        self.assertEqual(kwargs["expected_account_login"], 123)
        self.assertEqual(kwargs["required_trade_mode"], 0)
        self.assertTrue(kwargs["close_after_fill"])
        self.assertTrue(kwargs["test_order"])
        self.assertEqual(kwargs["order_comment"], "ForexDesk demo test")

    def test_test_order_refuses_live_or_changed_account(self):
        pair = demo_pair()
        gateway = MT5DemoGateway()
        for account, expected_login in (
            (
                AccountSnapshot(10_000, 10_000, 2, "USD", login=123, server="Broker-Demo"),
                123,
            ),
            (
                AccountSnapshot(10_000, 10_000, 0, "USD", login=456, server="Broker-Demo"),
                123,
            ),
        ):
            with (
                mock.patch.object(
                    gateway,
                    "read_snapshot",
                    return_value=BrokerSnapshot(account, (pair,)),
                ),
                mock.patch.object(gateway, "_place_demo_order") as place_order,
            ):
                result = gateway.place_demo_test_order(
                    "EURUSD",
                    "SELL",
                    expected_account_login=expected_login,
                    expected_server="Broker-Demo",
                    expected_trade_mode=0,
                )
            self.assertIn("BLOCKED:", result)
            place_order.assert_not_called()

    def test_one_shot_order_is_closed_only_after_exact_ticket_is_verified(self):
        symbol_info = SimpleNamespace(
            trade_tick_size=0.0001,
            trade_tick_value_loss=10.0,
            trade_tick_value=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=5,
            trade_stops_level=1,
            point=0.00001,
            trade_exemode=2,
            filling_mode=2,
        )
        position = SimpleNamespace(
            ticket=987,
            identifier=987,
            symbol="EURUSD",
            magic=DESK_MAGIC,
            type=0,
            volume=0.03,
        )
        entry_request = {}
        close_request = {}
        position_state = {"open": False}

        def positions_get(*, symbol=None, ticket=None):
            if ticket == 987:
                return (position,) if position_state["open"] else ()
            if symbol == "EURUSD":
                return (position,) if position_state["open"] else ()
            return None

        def send_order(request):
            if "position" in request:
                close_request.update(request)
                receipt = SimpleNamespace(
                    retcode=10009,
                    order=988,
                    volume=request["volume"],
                    comment="Done",
                )
                if request["position"] == 987:
                    position_state["open"] = False
                return receipt
            entry_request.update(request)
            position_state["open"] = True
            return SimpleNamespace(
                retcode=10009,
                order=987,
                volume=request["volume"],
                comment="Done",
            )

        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(
                return_value=SimpleNamespace(
                    trade_mode=0,
                    equity=10_000,
                    login=123,
                    server="Broker-Demo",
                )
            ),
            ACCOUNT_TRADE_MODE_DEMO=0,
            ACCOUNT_TRADE_MODE_REAL=2,
            symbol_info=mock.Mock(return_value=symbol_info),
            symbol_info_tick=mock.Mock(
                return_value=SimpleNamespace(
                    ask=1.1001,
                    bid=1.1,
                    time=int(time.time()),
                )
            ),
            symbol_select=mock.Mock(return_value=True),
            positions_get=mock.Mock(side_effect=positions_get),
            orders_get=mock.Mock(return_value=()),
            TRADE_ACTION_DEAL=1,
            ORDER_TYPE_BUY=0,
            ORDER_TYPE_SELL=1,
            POSITION_TYPE_BUY=0,
            POSITION_TYPE_SELL=1,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_IOC=1,
            ORDER_FILLING_RETURN=2,
            SYMBOL_FILLING_FOK=1,
            SYMBOL_FILLING_IOC=2,
            SYMBOL_TRADE_EXECUTION_REQUEST=0,
            SYMBOL_TRADE_EXECUTION_INSTANT=1,
            SYMBOL_TRADE_EXECUTION_MARKET=2,
            SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
            TRADE_RETCODE_DONE=10009,
            order_check=mock.Mock(
                return_value=SimpleNamespace(retcode=0, comment="Done")
            ),
            order_send=mock.Mock(side_effect=send_order),
            shutdown=mock.Mock(),
            last_error=mock.Mock(return_value=(0, "ok")),
        )
        pair = demo_pair()
        analysis = PairAnalysis(
            "EURUSD",
            "BUY",
            1.1,
            None,
            None,
            None,
            0.002,
            0.003,
            "Demo test",
            "explicit one-shot test",
            ("One-shot demo test",),
        )
        gateway = MT5DemoGateway()
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            result = gateway._place_demo_order(
                pair,
                analysis,
                side="BUY",
                risk_percent=0.1,
                reward_risk=1,
                expected_account_login=123,
                expected_server="Broker-Demo",
                expected_trade_mode=0,
                close_after_fill=True,
                test_order=True,
                order_comment="ForexDesk demo test",
            )

        self.assertTrue(result.startswith("TEST COMPLETE:"))
        self.assertEqual(entry_request["comment"], "ForexDesk demo test")
        self.assertEqual(entry_request["volume"], 0.03)
        self.assertEqual(close_request["position"], 987)
        self.assertEqual(close_request["volume"], position.volume)
        self.assertEqual(mt5.positions_get(ticket=987), ())
        self.assertEqual(mt5.order_send.call_count, 2)
        self.assertTrue(
            any(
                check.args[0] is mt5.order_send.call_args_list[0].args[0]
                for check in mt5.order_check.call_args_list
            )
        )

    def test_order_check_none_blocks_without_sending(self):
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(
                return_value=SimpleNamespace(
                    trade_mode=0,
                    equity=10_000,
                    login=123,
                    server="Broker-Demo",
                )
            ),
            ACCOUNT_TRADE_MODE_DEMO=0,
            ACCOUNT_TRADE_MODE_REAL=2,
            symbol_info=mock.Mock(
                return_value=SimpleNamespace(
                    trade_tick_size=0.0001,
                    trade_tick_value_loss=10.0,
                    trade_tick_value=10.0,
                    volume_min=0.01,
                    volume_max=10.0,
                    volume_step=0.01,
                    digits=5,
                    trade_stops_level=1,
                    point=0.00001,
                    trade_exemode=2,
                    filling_mode=2,
                )
            ),
            symbol_info_tick=mock.Mock(
                return_value=SimpleNamespace(
                    ask=1.1001,
                    bid=1.1,
                    time=int(time.time()),
                )
            ),
            symbol_select=mock.Mock(return_value=True),
            positions_get=mock.Mock(return_value=()),
            orders_get=mock.Mock(return_value=()),
            TRADE_ACTION_DEAL=1,
            ORDER_TYPE_BUY=0,
            ORDER_TYPE_SELL=1,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_IOC=1,
            ORDER_FILLING_RETURN=2,
            SYMBOL_FILLING_FOK=1,
            SYMBOL_FILLING_IOC=2,
            SYMBOL_TRADE_EXECUTION_REQUEST=0,
            SYMBOL_TRADE_EXECUTION_INSTANT=1,
            SYMBOL_TRADE_EXECUTION_MARKET=2,
            SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
            order_check=mock.Mock(return_value=None),
            order_send=mock.Mock(),
            shutdown=mock.Mock(),
            last_error=mock.Mock(return_value=(1, "check unavailable")),
        )
        pair = demo_pair()
        analysis = PairAnalysis(
            "EURUSD",
            "BUY",
            1.1,
            None,
            None,
            None,
            0.002,
            0.003,
            "Demo test",
            "explicit one-shot test",
            ("One-shot demo test",),
        )
        gateway = MT5DemoGateway()
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            result = gateway._place_demo_order(
                pair,
                analysis,
                side="BUY",
                risk_percent=0.1,
                reward_risk=1,
                expected_account_login=123,
                expected_server="Broker-Demo",
                expected_trade_mode=0,
                close_after_fill=True,
                test_order=True,
                order_comment="ForexDesk demo test",
            )

        self.assertIn("BLOCKED: MT5 pre-trade check failed", result)
        mt5.order_check.assert_called_once()
        mt5.order_send.assert_not_called()


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class DemoOrderTestUiTests(unittest.TestCase):
    def setUp(self):
        self.account = AccountSnapshot(
            balance=10_000,
            equity=10_000,
            trade_mode=0,
            currency="USD",
            login=123,
        )
        self.desk = make_desk_for(self.account)

    def test_test_order_requires_explicit_confirmation(self):
        gateway = self.desk.coordinator.gateway
        gateway.place_demo_test_order = mock.Mock()
        with mock.patch(
            "native_desk.messagebox.askyesno",
            return_value=False,
        ):
            self.desk._submit_demo_order_test("EURUSD", "BUY")

        gateway.place_demo_test_order.assert_not_called()
        self.assertFalse(self.desk.demo_order_test_busy)

    def test_confirmed_test_order_uses_only_demo_gateway_and_verified_login(self):
        gateway = self.desk.coordinator.gateway
        gateway.place_demo_test_order = mock.Mock(
            return_value="TEST COMPLETE: SELL EURUSD was filled and immediately closed."
        )

        class ImmediateThread:
            def __init__(self, *, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        with (
            mock.patch("native_desk.messagebox.askyesno", return_value=True),
            mock.patch("native_desk.threading.Thread", ImmediateThread),
        ):
            self.desk._submit_demo_order_test("EURUSD", "SELL")

        gateway.place_demo_test_order.assert_called_once_with(
            "EURUSD",
            "SELL",
            expected_account_login=123,
        )
        kind, result = self.desk.events.get_nowait()
        self.assertEqual(kind, "demo_order_test")
        self.assertTrue(result.startswith("TEST COMPLETE:"))
        self.assertTrue(self.desk.demo_order_test_busy)
        with mock.patch("native_desk.messagebox.showinfo") as showinfo:
            self.desk._submit_demo_order_test("EURUSD", "BUY")
        showinfo.assert_called_once()
        gateway.place_demo_test_order.assert_called_once()

    def test_test_order_is_blocked_for_live_account_or_running_ea(self):
        self.desk.last_cycle = SimpleNamespace(
            account=AccountSnapshot(10_000, 10_000, 2, "USD", login=123)
        )
        gateway = self.desk.coordinator.gateway
        gateway.place_demo_test_order = mock.Mock()
        with mock.patch("native_desk.messagebox.showerror") as showerror:
            self.desk.open_demo_order_test()
        showerror.assert_called_once()
        gateway.place_demo_test_order.assert_not_called()

        self.desk.last_cycle = SimpleNamespace(account=self.account)
        self.desk.stop_event.clear()
        with mock.patch("native_desk.messagebox.showinfo") as showinfo:
            self.desk.open_demo_order_test()
        showinfo.assert_called_once()

    def test_test_order_rejects_unknown_symbols_and_sides(self):
        self.assertIn("EURUSD", SYMBOLS)
        gateway = self.desk.coordinator.gateway
        gateway.place_demo_test_order = mock.Mock()
        with mock.patch("native_desk.messagebox.showerror") as showerror:
            self.desk._submit_demo_order_test("UNKNOWN", "BUY")
        showerror.assert_called_once()
        gateway.place_demo_test_order.assert_not_called()

    def test_automation_stays_blocked_until_refresh_confirms_test_position_closed(self):
        self.desk.demo_order_test_requires_close = True
        self.desk.demo_order_test_symbol = "EURUSD"
        self.desk.demo_order_test_login = 123
        with mock.patch("native_desk.messagebox.showwarning") as showwarning:
            self.desk.start_auto()
        showwarning.assert_called_once()

        report = SimpleNamespace(
            snapshot=SimpleNamespace(
                requested_symbol="EURUSD",
                positions_available=True,
                positions=(),
            )
        )
        cycle = SimpleNamespace(account=self.account, reports=(report,))
        self.desk._verify_demo_test_position(cycle)

        self.assertFalse(self.desk.demo_order_test_requires_close)
        self.assertIsNone(self.desk.demo_order_test_symbol)
        self.assertIsNone(self.desk.demo_order_test_login)
        self.desk.start_button.configure.assert_called_with(state="normal")


if __name__ == "__main__":
    unittest.main()
