"""Loss-streak safety evaluation is independent of entry eligibility.

All market, history, and storage interactions are local fakes/temp files. The
unconditional MT5 submission stop remains active for every test.
"""
from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk_agents import PairAnalysis
from desk_journal import DemoTradeJournal
from desk_kill_switch import PortfolioKillSwitch
from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot, automatic_submission_stop
from test_demo_forward_safety import FakeCalendar, FakeGateway, FakeNews


class HistoryFakeGateway(FakeGateway):
    """Fake MT5 history with explicit account-bound sync status."""

    def __init__(self, account, candles):
        super().__init__(account, candles)
        self.history_calls = []
        self.history_status = "Synced local fixture history."

    def read_demo_deals(
        self,
        days=30,
        *,
        expected_account_login,
        expected_server,
        expected_trade_mode,
    ):
        self.history_calls.append((
            days, expected_account_login, expected_server, expected_trade_mode,
        ))
        return (), self.history_status


class LossStreakStopIndependenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journal_path = self.root / "journal.sqlite3"
        self.switch_path = self.root / "kill-switch.json"
        self.account = AccountSnapshot(
            10_000, 10_000, 0, "USD", 77,
            free_margin=8_000, server="Practice-A",
        )
        from desk_agents import Candle

        now = int(time.time())
        candles = tuple(
            Candle(now - (60 - index) * 300, 1.0, 1.01, 0.99, 1.0)
            for index in range(60)
        )
        self.gateway = HistoryFakeGateway(self.account, candles)
        self.journal = DemoTradeJournal(self.journal_path)
        self.coordinator = DeskAgentCoordinator(
            gateway=self.gateway,
            news_agent=FakeNews(available=True),
            calendar_agent=FakeCalendar(available=True),
            journal=self.journal,
            state_path=self.root / "daily-risk.json",
            kill_switch_path=self.switch_path,
            local_llm_reviewer=mock.MagicMock(),
            local_llm_trader=None,
            news_gate_mode="off",
        )
        # Force a WAIT so the threshold check must not depend on an entry signal.
        self.coordinator.pair_agents["EURUSD"].analyze = mock.Mock(
            return_value=PairAnalysis(
                "EURUSD", "WAIT", None, None, None, None, None, None,
                "London", "fixture has no signal",
            )
        )
        self.loss_query = mock.Mock(return_value=5)
        self.losses_after_query = mock.Mock(return_value=0)
        self.journal.consecutive_losses = self.loss_query
        self.journal.consecutive_losses_after = self.losses_after_query

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, **kwargs):
        options = {
            "auto_demo_enabled": True,
            "risk_percent": 0.5,
            "reward_risk": 2,
            "max_daily_loss_percent": 5,
            "max_overall_loss_percent": 10,
        }
        options.update(kwargs)
        return self.coordinator.run_cycle(**options)

    def _assert_fake_broker_untouched(self):
        self.assertTrue(automatic_submission_stop("opening"))
        self.assertTrue(automatic_submission_stop("closing"))
        self.assertEqual(self.gateway.orders, [])
        self.assertEqual(self.gateway.close_attempts, [])
        self.assertEqual(self.gateway.closes, [])

    def test_threshold_latches_on_no_signal_and_persists_with_stop_active(self):
        cycle = self._run()

        self.assertEqual(cycle.reports[0].analysis.signal, "WAIT")
        self.assertTrue(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.assertEqual(self.coordinator.portfolio_kill_switch.status.consecutive_losses, 5)
        self.assertEqual(self.loss_query.call_count, 1)
        self.assertEqual(len(self.gateway.history_calls), 1)
        self.assertFalse(cycle.can_open)
        self.assertIn("consecutive losses", cycle.bot_status)
        self._assert_fake_broker_untouched()

        restarted_switch = PortfolioKillSwitch(self.switch_path)
        self.assertTrue(restarted_switch.status.loss_stopped)

    def test_unverified_history_persists_latch_and_keeps_both_status_reasons(self):
        self.gateway.history_status = "History unavailable: fixture broker sync failed."

        cycle = self._run()

        self.assertTrue(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.loss_query.assert_not_called()
        self.assertFalse(cycle.can_open)
        self.assertIn("unconditional source-code safety stop", cycle.bot_status)
        self.assertIn("Automatic opening orders are disabled", cycle.bot_status)
        self.assertIn("Automatic closing is also disabled", cycle.bot_status)
        self.assertIn("deal history could not be verified", cycle.bot_status)
        self.assertIn("Loss-streak latch was persisted", cycle.bot_status)
        self.assertTrue(PortfolioKillSwitch(self.switch_path).status.loss_stopped)
        self._assert_fake_broker_untouched()

    def test_below_threshold_is_evaluated_once_but_does_not_latch(self):
        self.loss_query.return_value = 4

        cycle = self._run()

        self.assertFalse(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.assertEqual(self.loss_query.call_count, 1)
        self.assertFalse(cycle.can_open)  # the hard stop is still unconditional
        self._assert_fake_broker_untouched()

    def test_wrong_account_reset_watermark_fails_closed_without_stale_query(self):
        self.coordinator.portfolio_kill_switch.status.reset_watermark = {
            "account_login": 999,
            "journal_id": "fixture-journal",
            "event_id": 1,
            "reset_at_msc": time.time_ns() // 1_000_000,
        }

        self._run()

        self.assertTrue(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.loss_query.assert_not_called()
        self.losses_after_query.assert_not_called()
        self._assert_fake_broker_untouched()

    def test_valid_reset_watermark_uses_fenced_count_not_unfenced_count(self):
        watermark = {
            "account_login": 77,
            "account_server": "Practice-A",
            "journal_id": "fixture-journal",
            "event_id": 7,
            "reset_at_msc": time.time_ns() // 1_000_000,
        }
        self.coordinator.portfolio_kill_switch.status.reset_watermark = watermark
        self.losses_after_query.return_value = 2
        self.loss_query.return_value = 5

        self._run()

        self.loss_query.assert_not_called()
        self.losses_after_query.assert_called_once_with(
            77, "Practice-A", watermark, limit=5,
        )
        self.assertFalse(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self._assert_fake_broker_untouched()

    def test_unreadable_journal_persists_fail_closed_latch(self):
        self.loss_query.side_effect = sqlite3.Error("fixture database unavailable")

        cycle = self._run()

        self.assertFalse(cycle.can_open)
        self.assertTrue(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.assertTrue(PortfolioKillSwitch(self.switch_path).status.loss_stopped)
        self._assert_fake_broker_untouched()

    def test_unresolved_order_attempt_does_not_skip_streak_latch(self):
        unresolved = (SimpleNamespace(symbol="EURUSD"),)
        self.coordinator.order_state.unresolved_order_attempts = mock.Mock(
            return_value=unresolved
        )
        self.coordinator._reconcile_unresolved_order_attempts = mock.Mock(
            return_value="Unresolved fixture attempt retained."
        )

        cycle = self._run()

        self.assertTrue(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.assertEqual(self.loss_query.call_count, 1)
        self.assertFalse(cycle.can_open)
        self._assert_fake_broker_untouched()

    def test_failed_latch_persistence_keeps_cycle_blocked(self):
        self.coordinator.portfolio_kill_switch.save = mock.Mock(
            side_effect=OSError("fixture disk full")
        )

        cycle = self._run()

        self.assertTrue(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.assertFalse(cycle.can_open)
        self.assertIn("unconditional source-code safety stop", cycle.bot_status)
        self.assertIn("loss-streak check or latch persistence failed", cycle.bot_status)
        self.assertIn("Latch persistence failed", cycle.bot_status)
        self.assertIn("durable persistence is unconfirmed", cycle.bot_status)
        self.assertNotIn("Loss-streak latch was persisted", cycle.bot_status)
        self.coordinator.portfolio_kill_switch.save.assert_called()
        self._assert_fake_broker_untouched()

    def test_account_identity_mismatch_skips_loss_journal_evaluation(self):
        cycle = self._run(expected_account_login=999)

        self.loss_query.assert_not_called()
        self.assertFalse(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.assertFalse(cycle.can_open)
        self._assert_fake_broker_untouched()

    def test_automation_off_does_not_change_loss_switch_state(self):
        cycle = self._run(auto_demo_enabled=False)

        self.loss_query.assert_not_called()
        self.assertFalse(self.coordinator.portfolio_kill_switch.status.loss_stopped)
        self.assertFalse(cycle.can_open)
        self._assert_fake_broker_untouched()


if __name__ == "__main__":
    unittest.main()
