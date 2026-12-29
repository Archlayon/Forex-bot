"""Offline regression tests for MT5 symbol filling flags versus request enums."""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from desk_agents import Candle, PairAnalysis
from mt5_demo import MT5DemoGateway, PairSnapshot


# Actual MT5 numeric relationships are intentionally represented here:
# SYMBOL_FILLING_FOK/IOC are bit flags 1/2, while ORDER_FILLING_FOK/IOC/RETURN
# are request enum values 0/1/2. Treating one namespace as the other is unsafe.
MT5_CONSTANTS = dict(
    ACCOUNT_TRADE_MODE_DEMO=0,
    ACCOUNT_TRADE_MODE_REAL=2,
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
    TRADE_RETCODE_DONE=10009,
)


def _pair() -> PairSnapshot:
    candles = tuple(
        Candle(index, 1.0, 1.002, 0.998, 1.0) for index in range(20)
    )
    return PairSnapshot(
        requested_symbol="EURUSD", symbol="EURUSD", candles=candles,
        bid=1.1, ask=1.1001, spread=0.0001, tick_size=0.0001,
        tick_value=10.0, volume_min=0.01, volume_max=10.0,
        volume_step=0.01, digits=5, stop_level=0.00001, positions=(),
    )


def _analysis() -> PairAnalysis:
    return PairAnalysis(
        "EURUSD", "BUY", 1.1, None, None, None, 0.002, 0.003,
        "offline test", "filling mode regression", ("offline",),
    )


def _gateway_and_mt5(*, execution: int, flags: int, check_results=None):
    info = SimpleNamespace(
        trade_tick_size=0.0001,
        trade_tick_value_loss=10.0,
        trade_tick_value=10.0,
        volume_min=0.01,
        volume_max=10.0,
        volume_step=0.01,
        digits=5,
        trade_stops_level=1,
        point=0.00001,
        trade_exemode=execution,
        filling_mode=flags,
    )
    account = SimpleNamespace(
        trade_mode=0, equity=10_000, login=123, server="Broker-Demo"
    )
    checked_requests = []
    sent_requests = []
    answers = iter(check_results if check_results is not None else [0])

    def order_check(request):
        checked_requests.append(dict(request))
        retcode = next(answers)
        return SimpleNamespace(
            retcode=retcode,
            comment="ok" if retcode == 0 else "invalid filling mode",
        )

    def order_send(request):
        sent_requests.append(request)
        return SimpleNamespace(
            retcode=10009, order=987, deal=988, volume=request["volume"],
            request_id=3, comment="Done",
        )

    mt5 = SimpleNamespace(
        **MT5_CONSTANTS,
        initialize=mock.Mock(return_value=True),
        shutdown=mock.Mock(),
        account_info=mock.Mock(return_value=account),
        symbol_info=mock.Mock(return_value=info),
        symbol_info_tick=mock.Mock(return_value=SimpleNamespace(
            ask=1.1001, bid=1.1, time=int(time.time())
        )),
        symbol_select=mock.Mock(return_value=True),
        positions_get=mock.Mock(return_value=()),
        orders_get=mock.Mock(return_value=()),
        order_check=mock.Mock(side_effect=order_check),
        order_send=mock.Mock(side_effect=order_send),
        last_error=mock.Mock(return_value=(0, "ok")),
    )
    gateway = MT5DemoGateway()
    return gateway, mt5, checked_requests, sent_requests


def _place(gateway, *, expected_mode=0):
    return gateway._place_demo_order(
        _pair(), _analysis(), side="BUY", risk_percent=0.1, reward_risk=1,
        expected_account_login=123, expected_server="Broker-Demo",
        expected_trade_mode=expected_mode,
    )


class MT5FillingModeTests(unittest.TestCase):
    def test_market_execution_maps_symbol_ioc_bit_to_order_ioc_enum(self):
        gateway, mt5, checks, sends = _gateway_and_mt5(
            execution=2, flags=2,
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = _place(gateway)

        self.assertEqual(result.state, "filled")
        self.assertEqual([request["type_filling"] for request in checks], [1])
        self.assertIs(sends[0], mt5.order_check.call_args.args[0])
        self.assertEqual(sends[0]["type_filling"], 1)
        mt5.order_send.assert_called_once()

    def test_market_execution_maps_fok_flag_to_enum_zero(self):
        gateway, mt5, checks, sends = _gateway_and_mt5(
            execution=2, flags=1,
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = _place(gateway)

        self.assertEqual(result.state, "filled")
        self.assertEqual([request["type_filling"] for request in checks], [0])
        self.assertEqual(sends[0]["type_filling"], 0)

    def test_market_execution_never_tries_return_and_fails_closed_without_flags(self):
        gateway, mt5, checks, sends = _gateway_and_mt5(
            execution=2, flags=0,
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = _place(gateway)

        self.assertEqual(result.state, "not_sent")
        self.assertIn("no valid MT5 filling policy", result)
        self.assertEqual(checks, [])
        mt5.order_check.assert_not_called()
        mt5.order_send.assert_not_called()
        self.assertEqual(sends, [])

    def test_non_market_execution_can_use_return_even_when_symbol_flags_empty(self):
        gateway, mt5, checks, sends = _gateway_and_mt5(
            execution=0, flags=0,
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = _place(gateway)

        self.assertEqual(result.state, "filled")
        self.assertEqual([request["type_filling"] for request in checks], [2])
        self.assertEqual(sends[0]["type_filling"], 2)

    def test_market_execution_tries_only_supported_modes_and_sends_exact_checked_request(self):
        gateway, mt5, checks, sends = _gateway_and_mt5(
            execution=2, flags=3, check_results=[10030, 0],
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = _place(gateway)

        self.assertEqual(result.state, "filled")
        self.assertEqual([request["type_filling"] for request in checks], [1, 0])
        self.assertEqual(sends[0]["type_filling"], 0)
        self.assertIs(sends[0], mt5.order_check.call_args_list[1].args[0])

    def test_rejected_supported_policies_do_not_send(self):
        gateway, mt5, checks, sends = _gateway_and_mt5(
            execution=2, flags=3, check_results=[10030, 10030],
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = _place(gateway)

        self.assertEqual(result.state, "not_sent")
        self.assertEqual(len(checks), 2)
        self.assertIn("pre-trade check failed", result)
        self.assertEqual(sends, [])
        mt5.order_send.assert_not_called()

    def test_unknown_execution_metadata_fails_closed(self):
        gateway, mt5, checks, sends = _gateway_and_mt5(
            execution=99, flags=3,
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = _place(gateway)

        self.assertEqual(result.state, "not_sent")
        self.assertEqual(checks, [])
        self.assertEqual(sends, [])
        mt5.order_send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
