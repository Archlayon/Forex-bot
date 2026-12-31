"""Focused offline regressions for runtime history and receipt handling."""

import time
import unittest
from unittest import mock

from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot, OrderReceipt
from test_demo_forward_safety import FakeGateway


class RuntimeRegressionTests(unittest.TestCase):
    def setUp(self):
        from test_demo_forward_safety import DefaultDenyTests

        self.fixture = DefaultDenyTests()
        self.fixture.setUp()

    def tearDown(self):
        self.fixture.tearDown()

    def _gateway_and_coordinator(self):
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
            self.fixture._make_candles(300, 60, server_now),
        )
        coordinator = self.fixture._make_coordinator(
            gateway, news_available=True, calendar_available=True, news_gate_mode="off"
        )
        return gateway, coordinator

    def test_verified_reset_does_not_bypass_source_stop(self):
        gateway, coordinator = self._gateway_and_coordinator()
        gateway.read_demo_deals = mock.Mock(return_value=((), "Synced fixture history"))
        coordinator.reset_portfolio_kill_switch(
            expected_account_login=77, expected_account_server="Practice-A", expected_trade_mode=0
        )

        report = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )

        self.assertEqual(gateway.orders, [])
        self.assertFalse(report.can_open)
        self.assertIn("source-code safety stop", report.bot_status.lower())

        # Missing history cannot make the source stop permissive either.
        del gateway.read_demo_deals
        orders_before = len(gateway.orders)
        blocked = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self.assertEqual(gateway.orders[orders_before:], [])
        self.assertFalse(blocked.can_open)
        self.assertIn("source-code safety stop", blocked.bot_status.lower())

    def test_source_stop_prevents_receipt_projection(self):
        gateway, coordinator = self._gateway_and_coordinator()
        gateway.place_demo_buy = mock.Mock(
            side_effect=lambda pair, analysis, **kwargs: (
                gateway.orders.append(("demo", "BUY", pair.requested_symbol, kwargs))
                or OrderReceipt(
                    "filled; ticket 31",
                    state="filled",
                    broker_ticket=31,
                    executed_volume=0.01,
                    requested_volume=0.01,
                )
            )
        )

        report = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )

        self.assertEqual(gateway.orders, [])
        gateway.place_demo_buy.assert_not_called()
        self.assertFalse(report.can_open)
        self.assertIn("source-code safety stop", report.bot_status.lower())
        self.assertIsNone(report.reports[0].trade_projection)


if __name__ == "__main__":
    unittest.main()
