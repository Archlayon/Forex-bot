from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot


class FakeGateway:
    def __init__(self, accounts, *, deals=(), status="Synced fixture history"):
        self.accounts = list(accounts)
        self.deals = tuple(deals)
        self.status = status
        self.history_calls = []

    def read_snapshot(self, symbols):
        _ = symbols
        account = self.accounts.pop(0)
        return SimpleNamespace(account=account)

    def read_demo_deals(self, days=30, *, expected_account_login=None, expected_server=None, expected_trade_mode=None):
        self.history_calls.append((days, expected_account_login))
        if expected_server is not None and expected_server != "Practice-A":
            return (), "BLOCKED: server mismatch"
        if expected_trade_mode is not None and expected_trade_mode != 0:
            return (), "BLOCKED: mode mismatch"
        return self.deals, self.status


class FakeLiveGateway(FakeGateway):
    def read_live_deals(self, days=30, *, expected_account_login, expected_server, expected_trade_mode):
        self.history_calls.append((days, expected_account_login))
        return self.deals, self.status


def account(login=77, *, server="Practice-A", mode=0):
    return AccountSnapshot(10_000, 10_000, mode, "USD", login, server=server)


def coordinator(gateway):
    obj = object.__new__(DeskAgentCoordinator)
    obj.gateway = gateway
    obj.daily_guard = SimpleNamespace(reset_overall_baseline=Mock(return_value="baseline reset"))
    obj.order_state = SimpleNamespace(unresolved_order_attempts=lambda: ())
    obj.journal = SimpleNamespace(record_deals=Mock())
    obj.portfolio_kill_switch = SimpleNamespace(reset=Mock())
    return obj


class StrictResetIdentityTests(unittest.TestCase):
    def test_overall_baseline_requires_positive_expected_login_for_demo(self):
        for expected_login in (None, 0, -7):
            with self.subTest(expected_login=expected_login):
                target = coordinator(FakeGateway([account()]))
                with self.assertRaisesRegex(RuntimeError, "verified login"):
                    target.reset_overall_baseline(expected_account_login=expected_login)
                target.daily_guard.reset_overall_baseline.assert_not_called()

    def test_overall_baseline_requires_positive_matching_broker_login(self):
        for broker_login, expected_login in ((None, 77), (0, 77), (-2, 77), (78, 77)):
            with self.subTest(broker_login=broker_login, expected_login=expected_login):
                target = coordinator(FakeGateway([account(broker_login)]))
                with self.assertRaises(RuntimeError):
                    target.reset_overall_baseline(expected_account_login=expected_login)
                target.daily_guard.reset_overall_baseline.assert_not_called()

    def test_overall_baseline_requires_explicit_server_and_mode_without_adopting_snapshot(self):
        for missing in ("server", "mode"):
            with self.subTest(missing=missing):
                target = coordinator(FakeGateway([account()]))
                kwargs = {"expected_account_login": 77}
                if missing != "server":
                    kwargs["expected_account_server"] = "Practice-A"
                if missing != "mode":
                    kwargs["expected_trade_mode"] = 0
                with self.assertRaisesRegex(RuntimeError, "expected server"):
                    target.reset_overall_baseline(**kwargs)
                self.assertEqual(target.gateway.accounts, [account()])
                target.daily_guard.reset_overall_baseline.assert_not_called()

    def test_overall_baseline_ui_compatible_verified_demo_reset_succeeds(self):
        target = coordinator(FakeGateway([account()]))

        result = target.reset_overall_baseline(
            allow_live_orders=False,
            expected_account_login=77,
            expected_account_server="Practice-A",
            expected_trade_mode=0,
        )

        self.assertEqual(result, "baseline reset")
        target.daily_guard.reset_overall_baseline.assert_called_once_with(
            10_000, 77, "Practice-A", 0
        )

    def test_kill_switch_rejects_nonpositive_login_and_blank_server(self):
        invalid_accounts = (
            (account(0), 0),
            (account(-1), -1),
            (account(77, server=""), 77),
            (account(77, server="   "), 77),
        )
        for invalid_account, expected_login in invalid_accounts:
            with self.subTest(account=invalid_account):
                target = coordinator(FakeGateway([invalid_account]))
                with self.assertRaises(RuntimeError):
                    target.reset_portfolio_kill_switch(
                        expected_account_login=expected_login,
                        expected_account_server="Practice-A",
                        expected_trade_mode=0,
                    )
                target.journal.record_deals.assert_not_called()
                target.portfolio_kill_switch.reset.assert_not_called()

    def test_kill_switch_requires_positive_expected_login(self):
        for expected_login in (None, 0, -77):
            with self.subTest(expected_login=expected_login):
                target = coordinator(FakeGateway([account()]))
                with self.assertRaises(RuntimeError):
                    target.reset_portfolio_kill_switch(
                        expected_account_login=expected_login,
                        expected_account_server="Practice-A",
                        expected_trade_mode=0,
                    )
                target.journal.record_deals.assert_not_called()
                target.portfolio_kill_switch.reset.assert_not_called()

    def test_initial_expected_server_and_trade_mode_must_match_snapshot(self):
        cases = (
            {"expected_account_server": "Practice-B", "expected_trade_mode": 0},
            {"expected_account_server": "Practice-A", "expected_trade_mode": 2},
        )
        for identity in cases:
            with self.subTest(identity=identity):
                target = coordinator(FakeGateway([account(), account()]))
                with self.assertRaisesRegex(RuntimeError, "MT5 account changed"):
                    target.reset_portfolio_kill_switch(
                        expected_account_login=77, **identity
                    )
                self.assertEqual(len(target.gateway.accounts), 1)
                target.journal.record_deals.assert_not_called()
                target.portfolio_kill_switch.reset.assert_not_called()

    def test_recheck_rejects_server_becoming_blank_after_history_sync(self):
        target = coordinator(
            FakeGateway([account(), account(server=" ")])
        )

        with self.assertRaisesRegex(RuntimeError, "account changed during deal-history sync"):
            target.reset_portfolio_kill_switch(
                expected_account_login=77, expected_account_server="Practice-A", expected_trade_mode=0
            )

        self.assertEqual(target.gateway.history_calls, [(365, 77)])
        target.journal.record_deals.assert_not_called()
        target.portfolio_kill_switch.reset.assert_not_called()

    def test_kill_switch_rejects_missing_expected_server_and_mode_without_adopting_snapshot(self):
        for missing in ("server", "mode"):
            with self.subTest(missing=missing):
                target = coordinator(FakeGateway([account(), account()]))
                kwargs = {"expected_account_login": 77}
                if missing != "server":
                    kwargs["expected_account_server"] = "Practice-A"
                if missing != "mode":
                    kwargs["expected_trade_mode"] = 0
                with self.assertRaisesRegex(RuntimeError, "expected positive login, server, and trade mode"):
                    target.reset_portfolio_kill_switch(**kwargs)
                self.assertEqual(target.gateway.accounts, [account(), account()])
                target.journal.record_deals.assert_not_called()
                target.portfolio_kill_switch.reset.assert_not_called()

    def test_kill_switch_requires_actual_bool_live_authorization(self):
        for value in ("false", "true", 0, 1, None):
            with self.subTest(value=value):
                target = coordinator(FakeGateway([account(), account()]))
                with self.assertRaisesRegex(RuntimeError, "explicit boolean"):
                    target.reset_portfolio_kill_switch(
                        allow_live_orders=value,
                        expected_account_login=77,
                        expected_account_server="Practice-A",
                        expected_trade_mode=0,
                    )
                target.journal.record_deals.assert_not_called()
                target.portfolio_kill_switch.reset.assert_not_called()

    def test_real_account_requires_literal_true_live_authorization(self):
        for value in (False,):
            with self.subTest(value=value):
                target = coordinator(FakeGateway([account(mode=2)]))
                with self.assertRaisesRegex(RuntimeError, "requires current live authorization"):
                    target.reset_portfolio_kill_switch(
                        allow_live_orders=value,
                        expected_account_login=77,
                        expected_account_server="Practice-A",
                        expected_trade_mode=2,
                    )
                target.journal.record_deals.assert_not_called()
                target.portfolio_kill_switch.reset.assert_not_called()

    def test_literal_true_allows_verified_real_account_reset_path(self):
        target = coordinator(FakeLiveGateway([account(mode=2), account(mode=2)]))
        result = target.reset_portfolio_kill_switch(
            allow_live_orders=True,
            expected_account_login=77,
            expected_account_server="Practice-A",
            expected_trade_mode=2,
        )
        self.assertIn("reset for the verified account", result)
        self.assertEqual(target.gateway.history_calls, [(365, 77)])
        target.journal.record_deals.assert_called_once_with((), account_server="Practice-A")
        target.portfolio_kill_switch.reset.assert_called_once_with(
            target.journal, 77, "Practice-A"
        )

    def test_missing_server_on_synced_deal_rejects_reset(self):
        deal = SimpleNamespace(account_login=77, account_server=None)
        target = coordinator(FakeGateway([account(), account()], deals=(deal,)))
        with self.assertRaisesRegex(RuntimeError, "must carry the verified account server"):
            target.reset_portfolio_kill_switch(
                expected_account_login=77,
                expected_account_server="Practice-A",
                expected_trade_mode=0,
            )
        target.journal.record_deals.assert_not_called()
        target.portfolio_kill_switch.reset.assert_not_called()

    def test_mismatched_server_on_synced_deal_rejects_reset(self):
        deal = SimpleNamespace(account_login=77, account_server="Practice-B")
        target = coordinator(FakeGateway([account(), account()], deals=(deal,)))
        with self.assertRaisesRegex(RuntimeError, "must carry the verified account server"):
            target.reset_portfolio_kill_switch(
                expected_account_login=77,
                expected_account_server="Practice-A",
                expected_trade_mode=0,
            )
        target.journal.record_deals.assert_not_called()
        target.portfolio_kill_switch.reset.assert_not_called()

    def test_recheck_rejects_bool_or_float_identity_after_history_sync(self):
        cases = (
            (account(1), account(True), 1),
            (account(), account(77, mode=False), 77),
            (account(), account(77, mode=0.0), 77),
        )
        for initial, refreshed, expected_login in cases:
            with self.subTest(refreshed=refreshed):
                target = coordinator(FakeGateway([initial, refreshed]))
                with self.assertRaisesRegex(
                    RuntimeError, "account changed during deal-history sync"
                ):
                    target.reset_portfolio_kill_switch(
                        expected_account_login=expected_login,
                        expected_account_server="Practice-A",
                        expected_trade_mode=0,
                    )

                self.assertEqual(target.gateway.history_calls, [(365, expected_login)])
                target.journal.record_deals.assert_not_called()
                target.portfolio_kill_switch.reset.assert_not_called()

    def test_kill_switch_accepts_current_ui_identity_and_empty_synced_history(self):
        target = coordinator(FakeGateway([account(), account()]))

        result = target.reset_portfolio_kill_switch(
            allow_live_orders=False, expected_account_login=77,
            expected_account_server="Practice-A", expected_trade_mode=0,
        )

        self.assertIn("reset for the verified account", result)
        self.assertEqual(target.gateway.history_calls, [(365, 77)])
        target.journal.record_deals.assert_called_once_with((), account_server="Practice-A")
        target.portfolio_kill_switch.reset.assert_called_once_with(target.journal, 77, "Practice-A")


if __name__ == "__main__":
    unittest.main()
