import time
import unittest
from types import SimpleNamespace
from unittest import mock

from desk_agents import Candle, PairAnalysis
from mt5_demo import MT5DemoGateway, PairSnapshot, _filling_modes

MT5 = SimpleNamespace(ORDER_FILLING_FOK=0, ORDER_FILLING_IOC=1, ORDER_FILLING_RETURN=2)


class FillingModeTests(unittest.TestCase):
    def test_modes_follow_symbol_flags(self):
        for flags, expected in ((1, [0]), (2, [1]), (3, [0, 1]), (0, [2])):
            with self.subTest(flags=flags):
                info = SimpleNamespace(filling_mode=flags)
                self.assertEqual(_filling_modes(MT5, info), expected)

    def test_missing_order_check_result_sends_nothing(self):
        info = SimpleNamespace(
            trade_tick_size=0.0001, trade_tick_value=10.0, volume_min=0.01,
            volume_max=10.0, volume_step=0.01, digits=5, trade_stops_level=1,
            point=0.00001, filling_mode=1,
        )
        mt5 = mock.Mock(
            ACCOUNT_TRADE_MODE_DEMO=0, ACCOUNT_TRADE_MODE_REAL=2,
            ORDER_FILLING_FOK=0, TRADE_ACTION_DEAL=1, ORDER_TYPE_BUY=0,
            ORDER_TIME_GTC=0,
        )
        mt5.initialize.return_value = True
        mt5.account_info.return_value = SimpleNamespace(
            trade_mode=0, equity=10_000, login=123, server=""
        )
        mt5.symbol_select.return_value = True
        mt5.positions_get.return_value = ()
        mt5.orders_get.return_value = ()
        mt5.symbol_info.return_value = info
        mt5.symbol_info_tick.return_value = SimpleNamespace(
            ask=1.1001, bid=1.1, time=int(time.time())
        )
        mt5.order_check.return_value = None
        candles = tuple(Candle(i, 1.0, 1.002, 0.998, 1.0) for i in range(20))
        pair = PairSnapshot(
            requested_symbol="EURUSD", symbol="EURUSD", candles=candles,
            bid=1.1, ask=1.1001, spread=0.0001, tick_size=0.0001,
            tick_value=10.0, volume_min=0.01, volume_max=10.0,
            volume_step=0.01, digits=5, stop_level=0.0001, positions=(),
        )
        analysis = PairAnalysis(
            "EURUSD", "BUY", 1.1, None, None, None, 0.002, 0.003,
            "test", "test", ("test",),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = gateway._place_demo_order(
                pair, analysis, side="BUY", risk_percent=0.1, reward_risk=1,
                expected_account_login=123, required_trade_mode=0,
                test_order=True,
            )
        self.assertTrue(result.startswith("BLOCKED: MT5 pre-trade check"), result)
        mt5.order_send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
