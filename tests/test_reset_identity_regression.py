from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot


class FakeDemoHistoryGateway:
    def __init__(self, accounts_after_snapshot, deals=(), status="Synced fixture history"):
        self.accounts_after_snapshot = list(accounts_after_snapshot)
        self.deals = tuple(deals)
        self.status = status
        self.history_calls = []
        self.snapshot_calls = []

    def read_snapshot(self, symbols):
        self.snapshot_calls.append(symbols)
        account = self.accounts_after_snapshot.pop(0)
        return SimpleNamespace(account=account)

    def read_demo_deals(self, days=30, *, expected_account_login=None):
        self.history_calls.append((days, expected_account_login))
        return self.deals, self.status


def demo_account(login=77, *, server="Practice-A"):
    return AccountSnapshot(
        balance=10_000,
        equity=10_000,
        trade_mode=0,
        currency="USD",
        login=login,
        server=server,
    )


def make_coordinator(gateway):
    coordinator = object.__new__(DeskAgentCoordinator)
    coordinator.gateway = gateway
    coordinator.order_state = SimpleNamespace(unresolved_order_attempts=lambda: ())
    coordinator.journal = SimpleNamespace(record_deals=Mock())
    coordinator.portfolio_kill_switch = SimpleNamespace(reset=Mock())
    return coordinator


class ResetIdentityRegressionTests(unittest.TestCase):
    def test_empty_history_is_bound_and_account_is_rechecked_before_reset(self):
        account = demo_account()
        gateway = FakeDemoHistoryGateway([account, account])
        coordinator = make_coordinator(gateway)

        result = coordinator.reset_portfolio_kill_switch(
            expected_account_login=77, expected_account_server="Practice-A", expected_trade_mode=0
        )

        self.assertIn("reset for the verified account", result)
        self.assertEqual(gateway.history_calls, [(365, 77)])
        self.assertEqual(len(gateway.snapshot_calls), 2)
        coordinator.journal.record_deals.assert_called_once_with((), account_server="Practice-A")
        coordinator.portfolio_kill_switch.reset.assert_called_once_with(
            coordinator.journal, 77, "Practice-A"
        )

    def test_empty_history_cannot_hide_account_switch_during_sync(self):
        gateway = FakeDemoHistoryGateway([demo_account(77), demo_account(78)])
        coordinator = make_coordinator(gateway)

        with self.assertRaisesRegex(RuntimeError, "account changed during deal-history sync"):
            coordinator.reset_portfolio_kill_switch(
                expected_account_login=77,
                expected_account_server="Practice-A",
                expected_trade_mode=0,
            )

        self.assertEqual(gateway.history_calls, [(365, 77)])
        self.assertEqual(len(gateway.snapshot_calls), 2)
        coordinator.journal.record_deals.assert_not_called()
        coordinator.portfolio_kill_switch.reset.assert_not_called()

    def test_changed_server_is_rejected_even_when_login_is_unchanged(self):
        gateway = FakeDemoHistoryGateway(
            [demo_account(77, server="Practice-A"), demo_account(77, server="Practice-B")]
        )
        coordinator = make_coordinator(gateway)

        with self.assertRaisesRegex(RuntimeError, "account changed during deal-history sync"):
            coordinator.reset_portfolio_kill_switch(
                expected_account_login=77,
                expected_account_server="Practice-A",
                expected_trade_mode=0,
            )

        coordinator.journal.record_deals.assert_not_called()
        coordinator.portfolio_kill_switch.reset.assert_not_called()


if __name__ == "__main__":
    unittest.main()
