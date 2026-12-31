from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from desk_agents import PairAnalysis
from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot, MT5DemoGateway, PairSnapshot


def _pair_and_analysis():
    pair = PairSnapshot(
        requested_symbol="EURUSD",
        symbol="EURUSD",
        candles=(),
        bid=1.1,
        ask=1.1001,
        spread=0.0001,
        tick_size=0.0001,
        tick_value=10.0,
        volume_min=0.01,
        volume_max=10.0,
        volume_step=0.01,
        digits=5,
        stop_level=0.00001,
        positions=(),
    )
    analysis = PairAnalysis(
        symbol="EURUSD",
        signal="BUY",
        close=1.1001,
        fast_sma=None,
        slow_sma=None,
        rsi=None,
        atr=0.002,
        stop_distance=0.002,
        session="fixture",
        reason="offline account-binding regression",
        timeframe_status=("fixture",),
    )
    return pair, analysis


def _mt5(account_info):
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
        trade_exemode=2,
        filling_mode=2,
    )
    return SimpleNamespace(
        initialize=mock.Mock(return_value=True),
        account_info=account_info,
        ACCOUNT_TRADE_MODE_DEMO=0,
        ACCOUNT_TRADE_MODE_REAL=2,
        symbol_info=mock.Mock(return_value=info),
        symbol_info_tick=mock.Mock(return_value=SimpleNamespace(
            ask=1.1001, bid=1.1, time=int(time.time()),
        )),
        symbol_select=mock.Mock(return_value=True),
        positions_get=mock.Mock(return_value=()),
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
        order_check=mock.Mock(return_value=SimpleNamespace(retcode=0, comment="ok")),
        order_send=mock.Mock(side_effect=lambda request: SimpleNamespace(
            retcode=10009, order=501, deal=502,
            volume=request["volume"], comment="filled",
        )),
        shutdown=mock.Mock(),
        last_error=mock.Mock(return_value=(0, "ok")),
    )


class AccountBindingRegressionTests(unittest.TestCase):
    def test_runtime_passes_full_snapshot_identity_to_demo_entry(self):
        pair, analysis = _pair_and_analysis()
        account = AccountSnapshot(
            balance=10_000,
            equity=10_000,
            trade_mode=0,
            currency="USD",
            login=77,
            server="Practice-A",
        )
        recorder = mock.Mock()
        gateway = SimpleNamespace(place_demo_buy=recorder)
        coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
        coordinator.gateway = gateway

        receipt = coordinator._place_order(
            pair, analysis, account,
            risk_percent=0.25,
            reward_risk=2,
            allow_live_orders=False,
        )

        self.assertEqual(receipt.state, "not_sent")
        self.assertIn("source-code safety stop", str(receipt).lower())
        recorder.assert_not_called()

    def test_changed_login_server_or_mode_after_precheck_blocks_send(self):
        before = SimpleNamespace(login=77, trade_mode=0, server="Practice-A", equity=10_000)
        changes = (
            SimpleNamespace(login=88, trade_mode=0, server="Practice-A", equity=10_000),
            SimpleNamespace(login=77, trade_mode=0, server="Practice-B", equity=10_000),
            SimpleNamespace(login=77, trade_mode=2, server="Practice-A", equity=10_000),
        )
        pair, analysis = _pair_and_analysis()
        for after in changes:
            with self.subTest(after=(after.login, after.trade_mode, after.server)):
                mt5 = _mt5(mock.Mock(side_effect=(before, after)))
                gateway = MT5DemoGateway()
                with (
                    mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
                    mock.patch.object(gateway, "_module", return_value=mt5),
                ):
                    receipt = gateway.place_demo_buy(
                        pair,
                        analysis,
                        risk_percent=0.25,
                        reward_risk=2,
                        expected_account_login=77,
                        expected_server="Practice-A",
                        expected_trade_mode=0,
                    )
                self.assertEqual(receipt.state, "not_sent")
                self.assertIn("identity changed before order_send", str(receipt))
                mt5.order_check.assert_called_once()
                mt5.order_send.assert_not_called()
                mt5.shutdown.assert_called_once()

    def test_stable_expected_identity_allows_positive_demo_send(self):
        account = SimpleNamespace(login=77, trade_mode=0, server="Practice-A", equity=10_000)
        mt5 = _mt5(mock.Mock(return_value=account))
        gateway = MT5DemoGateway()
        pair, analysis = _pair_and_analysis()

        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            receipt = gateway.place_demo_buy(
                pair,
                analysis,
                risk_percent=0.25,
                reward_risk=2,
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

        self.assertEqual(receipt.state, "filled")
        self.assertEqual(receipt.broker_ticket, 501)
        self.assertEqual(mt5.account_info.call_count, 2)
        mt5.order_send.assert_called_once()
        mt5.shutdown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
