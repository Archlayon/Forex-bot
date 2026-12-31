from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from desk_runtime import DeskAgentCoordinator
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    DemoDeal,
    MT5DemoGateway,
    PendingOrder,
)

try:
    import test_demo_forward_safety as _demo_safety
except ImportError:  # pytest may import test files as the tests package
    from tests import test_demo_forward_safety as _demo_safety

FakeGateway = _demo_safety.FakeGateway


class RestartGateway(FakeGateway):
    def __init__(self, account, candles, *, deals=(), history_ok=True, pending=()):
        super().__init__(account, candles)
        self.deals = tuple(deals)
        self.history_ok = history_ok
        self.pending = pending
        self.pending_calls = []
        self.change_account_after_pending = False

    def read_demo_deals(
        self, days=30, *, expected_account_login, expected_server, expected_trade_mode
    ):
        if not self.history_ok:
            return (), "MT5 deal history unavailable: test failure."
        return self.deals, f"Synced {len(self.deals)} recent MT5 trade(s)."

    def read_open_orders(
        self, *, allow_live_orders, expected_account_login, expected_server, expected_trade_mode
    ):
        self.pending_calls.append((expected_account_login, expected_server, expected_trade_mode))
        if self.change_account_after_pending:
            self.account = AccountSnapshot(
                10_000, 10_000, 0, "USD", 77, server="Practice-B", free_margin=8_000
            )
        return self.pending, "Verified test pending orders."


class RestartPendingReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.harness = _demo_safety.DefaultDenyTests()
        self.harness.setUp()
        self.account = AccountSnapshot(
            10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000
        )
        self.now = int(time.time())

    def tearDown(self):
        self.harness.tearDown()

    def _deal(self, volume: float, *, order_ticket: int = 7001, ticket: int = 8001):
        return DemoDeal(
            ticket=ticket,
            timestamp=self.now * 1000,
            symbol="EURUSD",
            side="BUY",
            entry="IN",
            volume=volume,
            price=1.1,
            profit=0.0,
            commission=0.0,
            swap=0.0,
            fee=0.0,
            reason="",
            position_id=9001,
            order_ticket=order_ticket,
            account_login=77,
            account_server="Practice-A",
            magic_number=DESK_MAGIC,
        )

    def _make_cycle(self, *, deals=(), history_ok=True, pending=(), broker_ticket=7001):
        gateway = RestartGateway(
            self.account,
            self.harness._make_candles(300, 60, self.now),
            deals=deals,
            history_ok=history_ok,
            pending=pending,
        )
        coordinator = self.harness._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reservation = coordinator.order_state.reserve_order_attempt(
            symbol="EURUSD",
            side="BUY",
            closed_bar_timestamp=self.now - 300,
            volume=0.12,
            stop_loss=1.09,
            take_profit=1.12,
            order_type="BUY",
            account_login=77,
            account_server="Practice-A",
            account_trade_mode=0,
        )
        coordinator.order_state.mark_order_unknown(
            symbol="EURUSD",
            closed_bar_timestamp=self.now - 300,
            reservation_token=reservation.owner_token,
            broker_ticket=broker_ticket,
            deal_ticket=None,
            reason="Crash after send; acknowledgement not persisted.",
        )
        return gateway, coordinator

    def _run(self, coordinator):
        return coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )

    def test_full_fill_needs_verified_empty_pending_state_and_full_identity(self):
        gateway, coordinator = self._make_cycle(deals=(self._deal(0.12),), pending=())
        self._run(coordinator)
        state = coordinator.order_state.get_order_state("EURUSD", self.now - 300)
        self.assertEqual(state.state, "filled")
        self.assertEqual(gateway.pending_calls, [(77, "Practice-A", 0)])
        self.assertEqual(gateway.orders, [])

    def test_open_pending_remainder_keeps_order_unresolved(self):
        remainder = PendingOrder(
            7001, "EURUSD", "BUY", 0.12, 0.07, DESK_MAGIC, self.now, 77
        )
        gateway, coordinator = self._make_cycle(
            deals=(self._deal(0.05),), pending=(remainder,)
        )
        self._run(coordinator)
        state = coordinator.order_state.get_order_state("EURUSD", self.now - 300)
        self.assertEqual(state.state, "partial")
        self.assertEqual(gateway.orders, [])

    def test_account_change_after_pending_query_discards_absence_evidence(self):
        gateway, coordinator = self._make_cycle(deals=(self._deal(0.12),), pending=())
        gateway.change_account_after_pending = True
        self._run(coordinator)
        state = coordinator.order_state.get_order_state("EURUSD", self.now - 300)
        self.assertEqual(state.state, "unknown")
        self.assertEqual(gateway.orders, [])

    def test_history_failure_retains_unknown_attempt_and_skips_pending_query(self):
        gateway, coordinator = self._make_cycle(history_ok=False, pending=())
        self._run(coordinator)
        state = coordinator.order_state.get_order_state("EURUSD", self.now - 300)
        self.assertEqual(state.state, "unknown")
        self.assertEqual(gateway.pending_calls, [])
        self.assertEqual(gateway.orders, [])

    def test_unknown_ticket_after_crash_is_not_retried_without_identity_evidence(self):
        unrelated = self._deal(0.12, order_ticket=9999, ticket=8999)
        gateway, coordinator = self._make_cycle(
            deals=(unrelated,), pending=(), broker_ticket=None
        )
        self._run(coordinator)
        state = coordinator.order_state.get_order_state("EURUSD", self.now - 300)
        self.assertEqual(state.state, "unknown")
        self.assertEqual(gateway.orders, [])
        self.assertEqual(len(coordinator.order_state.unresolved_order_attempts()), 1)

    def test_mt5_open_order_query_requires_complete_and_stable_identity(self):
        identity = SimpleNamespace(login=77, server="Practice-A", trade_mode=0)
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            shutdown=mock.Mock(),
            account_info=mock.Mock(side_effect=(identity, identity)),
            orders_get=mock.Mock(return_value=()),
            last_error=mock.Mock(return_value=(0, "ok")),
            ACCOUNT_TRADE_MODE_DEMO=0,
            ACCOUNT_TRADE_MODE_REAL=2,
        )
        gateway = MT5DemoGateway()
        gateway._module = lambda: mt5
        incomplete, _ = gateway.read_open_orders(expected_account_login=77)
        self.assertIsNone(incomplete)
        mt5.orders_get.assert_not_called()
        orders, status = gateway.read_open_orders(
            expected_account_login=77,
            expected_server="Practice-A",
            expected_trade_mode=0,
        )
        self.assertEqual(orders, ())
        self.assertIn("Verified", status)
        self.assertEqual(mt5.account_info.call_count, 2)

        mt5.account_info.reset_mock(side_effect=True)
        mt5.account_info.side_effect = (
            identity,
            SimpleNamespace(login=77, server="Practice-B", trade_mode=0),
        )
        orders, _ = gateway.read_open_orders(
            expected_account_login=77,
            expected_server="Practice-A",
            expected_trade_mode=0,
        )
        self.assertIsNone(orders)


if __name__ == "__main__":
    unittest.main()
