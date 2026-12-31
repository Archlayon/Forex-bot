"""Offline proof that the source-level submission stop cannot be configured away."""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

import mt5_demo
import test_demo_forward_safety as cycle_fakes
from desk_runtime import DeskAgentCoordinator, RiskStatus
from mt5_demo import MT5DemoGateway, automatic_submission_stop


class UnconditionalSubmissionStopTests(unittest.TestCase):
    def setUp(self):
        self.gateway = MT5DemoGateway.__new__(MT5DemoGateway)
        self.fake_mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            order_send=mock.Mock(return_value=object()),
        )
        self.gateway._module = mock.Mock(return_value=self.fake_mt5)

    def test_environment_and_account_flags_cannot_enable_the_stop(self):
        bypass_attempts = {
            "FOREX_AUTOMATED_ORDER_SUBMISSION_ENABLED": "1",
            "ENABLE_LIVE_TRADING": "true",
            "ALLOW_LIVE_ORDERS": "1",
            "MT5_DEMO_ONLY": "0",
        }
        # A stale legacy-named attribute is inert because the stop reads no toggle.
        with (
            mock.patch.dict(os.environ, bypass_attempts, clear=False),
            mock.patch.object(
                mt5_demo, "AUTOMATED_ORDER_SUBMISSION_ENABLED", True, create=True
            ),
        ):
            self.assertIn("opening orders are disabled", automatic_submission_stop("opening"))
            close_message = automatic_submission_stop("closing")
        self.assertIn("closing is disabled", close_message)
        self.assertIn("will not be automatically closed", close_message)

    def test_run_cycle_reports_stopped_eligibility_and_blocks_fake_open_close(self):
        harness = cycle_fakes.DefaultDenyTests()
        harness.setUp()
        try:
            now = cycle_fakes.time.time()
            account = cycle_fakes.AccountSnapshot(
                10_000, 10_000, 0, "USD", 77,
                free_margin=8_000, server="Broker-A",
            )
            gateway = cycle_fakes.FakeGateway(
                account, harness._make_candles(300, 60, int(now)),
            )
            coordinator = harness._make_coordinator(
                gateway, news_available=True, calendar_available=True,
            )
            coordinator.daily_guard.evaluate = mock.Mock(
                return_value=RiskStatus(
                    False, "risk stop active", True, False, 9_500, 9_000,
                    close_required=True,
                )
            )
            coordinator._reconcile_unresolved_order_attempts = mock.Mock(
                return_value="No unresolved order attempt was reconciled."
            )

            cycle = harness._run_cycle(coordinator, gateway, account)

            self.assertFalse(cycle.can_open)
            self.assertIn("automation is stopped", cycle.bot_status.lower())
            self.assertIn("opening orders are disabled", cycle.bot_status.lower())
            self.assertIn("automatic closing is also disabled", cycle.bot_status.lower())
            self.assertIn("manually manage", cycle.bot_status.lower())
            self.assertEqual(gateway.orders, [])
            self.assertEqual(gateway.closes, [])
            self.assertEqual(gateway.close_attempts, [])
            self.assertEqual(coordinator.daily_guard.evaluate.call_count, 2)
        finally:
            harness.tearDown()

    def test_runtime_stops_before_reservation_or_fake_submit(self):
        coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
        coordinator.order_state = mock.Mock()
        coordinator._orders_attempted_bars = set()
        submit = mock.Mock(return_value="fake submit must not be reached")

        message, acquired = coordinator._reserve_and_submit(
            symbol="EURUSD",
            side="BUY",
            closed_bar_timestamp=123,
            volume=0.01,
            stop_loss=1.09,
            take_profit=1.12,
            order_type="BUY",
            submit=submit,
        )

        self.assertIn("opening orders are disabled", message)
        self.assertFalse(acquired)
        submit.assert_not_called()
        coordinator.order_state.assert_not_called()

    def test_runtime_direct_open_and_close_are_blocked(self):
        coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
        coordinator.gateway = mock.Mock()

        receipt = coordinator._place_order(
            None, None, None, risk_percent=1, reward_risk=2,
            allow_live_orders=True,
        )
        close_message = coordinator._close_position(
            42, "EURUSD", None, allow_live_orders=True,
        )

        self.assertEqual(receipt.state, "not_sent")
        self.assertIn("opening orders are disabled", str(receipt))
        self.assertIn("closing is disabled", close_message)
        self.assertIn("will not be automatically closed", close_message)
        coordinator.gateway.assert_not_called()

    def test_direct_gateway_open_and_close_paths_never_reach_mt5(self):
        demo_buy = self.gateway.place_demo_buy(
            None, None, risk_percent=1, reward_risk=2,
        )
        demo_sell = self.gateway.place_demo_sell(
            None, None, risk_percent=1, reward_risk=2,
        )
        live_buy = self.gateway.place_live_buy(
            None, None, risk_percent=1, reward_risk=2,
            live_authorized=True, expected_account_login=1,
            expected_server="offline", expected_trade_mode=2,
        )
        live_sell = self.gateway.place_live_sell(
            None, None, risk_percent=1, reward_risk=2,
            live_authorized=True, expected_account_login=1,
            expected_server="offline", expected_trade_mode=2,
        )
        # Exercise the private gateway send implementation directly as well as
        # its public entry wrappers; it must stop before even loading MT5.
        direct_open = self.gateway._place_demo_order(
            None, None, side="BUY", risk_percent=1, reward_risk=2,
        )
        test_order = self.gateway.place_demo_test_order(
            "EURUSD", "BUY", expected_account_login=1,
            expected_server="offline", expected_trade_mode=0,
        )
        demo_close = self.gateway.close_demo_position(
            42, "EURUSD", expected_account_login=1,
            expected_server="offline", required_trade_mode=0,
        )
        live_close = self.gateway.close_live_position(
            42, "EURUSD", live_authorized=True,
            expected_account_login=1, expected_server="offline",
            expected_trade_mode=2,
        )

        for receipt in (demo_buy, demo_sell, live_buy, live_sell, direct_open):
            self.assertEqual(receipt.state, "not_sent")
            self.assertIn("opening orders are disabled", str(receipt))
        self.assertIn("opening orders are disabled", test_order)
        for message in (demo_close, live_close):
            self.assertIn("closing is disabled", message)
            self.assertIn("will not be automatically closed", message)

        self.gateway._module.assert_not_called()
        self.fake_mt5.initialize.assert_not_called()
        self.fake_mt5.order_send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
