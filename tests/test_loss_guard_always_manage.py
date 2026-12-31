"""Regression tests: entry blockers must not skip equity-risk evaluation.

The gateway, feeds, and stored state are local fakes. The production-level
unconditional submission stop remains active throughout these tests.
"""

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk_journal import DemoTradeJournal
from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot, PositionSnapshot, automatic_submission_stop
from test_demo_forward_safety import FakeCalendar, FakeGateway, FakeNews


class LossGuardAlwaysManageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _candles(now: int):
        from desk_agents import Candle

        return tuple(
            Candle(
                now - (60 - index) * 300,
                1.0 if index < 59 else 2.0,
                (1.0 if index < 59 else 2.0) + 0.01,
                (1.0 if index < 59 else 2.0) - 0.01,
                1.0 if index < 59 else 2.0,
            )
            for index in range(60)
        )

    def _run(self, *, unresolved: bool, positions_available: bool):
        # At 9,000 equity against the 10,000 stored baseline, the 10% overall
        # loss limit is breached and the guard requires liquidation.
        account = AccountSnapshot(
            10_000, 9_000, 0, "USD", 77, server="Practice-A", free_margin=8_000
        )
        gateway = FakeGateway(account, self._candles(int(time.time())))
        gateway.position_snapshot = (
            PositionSnapshot(501, "EURUSD", "BUY", 0.01, 0.0, 0.0, -12.0, 810001),
        )
        gateway.positions_available = positions_available
        coordinator = DeskAgentCoordinator(
            gateway=gateway,
            news_agent=FakeNews(available=True),
            calendar_agent=FakeCalendar(available=True),
            journal=DemoTradeJournal(self.root / "journal.sqlite3"),
            state_path=self.root / "risk.json",
            local_llm_reviewer=mock.MagicMock(),
            local_llm_trader=None,
            news_gate_mode="off",
        )
        coordinator.daily_guard._write({
            "date": coordinator.daily_guard._trading_date(),
            "starting_equity": 10_000.0,
            "overall_starting_equity": 10_000.0,
            "account_id": 77,
            "account_server": "Practice-A",
            "account_trade_mode": 0,
            "account_identity": {"login": 77, "server": "Practice-A", "trade_mode": 0},
            "daily_stopped": False,
            "overall_stopped": False,
        })
        actual_evaluate = coordinator.daily_guard.evaluate
        observed_results = []

        def evaluate_and_record(*args, **kwargs):
            result = actual_evaluate(*args, **kwargs)
            observed_results.append(result)
            return result

        evaluate = mock.Mock(side_effect=evaluate_and_record)
        coordinator.daily_guard.evaluate = evaluate
        if unresolved:
            coordinator.order_state.unresolved_order_attempts = mock.Mock(
                return_value=(SimpleNamespace(symbol="EURUSD"),)
            )
            coordinator._reconcile_unresolved_order_attempts = mock.Mock(
                return_value="Unresolved order attempt retained."
            )

        cycle = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        return gateway, evaluate, observed_results, cycle

    def _assert_loss_guard_ran_and_hard_stop_held(self, gateway, evaluate, observed_results, cycle):
        self.assertGreaterEqual(evaluate.call_count, 1)
        self.assertTrue(observed_results)
        breached = observed_results[0]
        self.assertFalse(breached.allowed)
        self.assertTrue(breached.close_required)
        self.assertEqual(evaluate.call_args_list[0].args[0], 9_000)
        self.assertTrue(automatic_submission_stop("closing"))
        self.assertEqual(gateway.orders, [])
        self.assertEqual(gateway.close_attempts, [])
        self.assertEqual(gateway.closes, [])
        self.assertFalse(cycle.can_open)

    def test_unresolved_order_does_not_skip_loss_evaluation(self):
        gateway, evaluate, observed_results, cycle = self._run(
            unresolved=True, positions_available=True
        )
        self._assert_loss_guard_ran_and_hard_stop_held(
            gateway, evaluate, observed_results, cycle
        )

    def test_unconfirmed_positions_do_not_skip_loss_evaluation(self):
        gateway, evaluate, observed_results, cycle = self._run(
            unresolved=False, positions_available=False
        )
        self._assert_loss_guard_ran_and_hard_stop_held(
            gateway, evaluate, observed_results, cycle
        )


if __name__ == "__main__":
    unittest.main()
