import queue
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from native_desk import POLL_SECONDS, NativeDesk


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class NativeAutoRecoveryTests(unittest.TestCase):
    def test_worker_error_keeps_session_authorized_for_next_poll(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.events = queue.Queue()
        desk.events.put(
            (
                "cycle_error",
                (True, RuntimeError("MT5 terminal temporarily unavailable")),
            )
        )
        desk.busy = True
        desk.cycle_busy = True
        desk.background_tasks = {}
        desk.background_task_issue = ""
        desk.background_task_status = Mock()
        desk.root = Mock()
        desk.exit_pending = False
        desk.bot_status = Mock()
        desk.header_status = Mock()
        desk.status_indicator = Mock()

        with patch("native_desk.LOGGER.error"):
            desk._process_events()

        self.assertFalse(desk.stop_event.is_set())
        self.assertIn("Retrying", desk.bot_status.set.call_args.args[0])
        self.assertEqual(
            desk.header_status.set.call_args.args[0],
            "●  EA STATUS: RETRYING",
        )

    def test_auto_loop_retries_worker_start_failure_without_stopping(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.auto_after_id = "previous-timer"
        desk.root = Mock()
        desk.root.after.return_value = "next-timer"
        desk._start_worker = Mock(side_effect=RuntimeError("worker unavailable"))
        desk.background_tasks = {}
        desk.background_task_issue = ""
        desk.background_task_status = Mock()
        desk.bot_status = Mock()
        desk.header_status = Mock()
        desk.status_indicator = Mock()

        with patch("native_desk.LOGGER.error"):
            desk._auto_loop()

        self.assertFalse(desk.stop_event.is_set())
        self.assertEqual(desk.auto_after_id, "next-timer")
        desk.root.after.assert_called_once_with(POLL_SECONDS * 1000, desk._auto_loop)
        self.assertIn("worker unavailable", desk.bot_status.set.call_args.args[0])

    def test_event_polling_does_not_report_ui_error_as_automation_retry(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.root = Mock()
        desk.exit_pending = False
        desk.bot_status = Mock()
        desk.header_status = Mock()
        desk.status_indicator = Mock()
        desk._process_events = Mock(side_effect=RuntimeError("render failed"))

        with (
            patch("native_desk.LOGGER.exception"),
            patch("native_desk.LOGGER.error"),
        ):
            desk._drain_events()

        self.assertFalse(desk.stop_event.is_set())
        desk.root.after.assert_called_once_with(150, desk._drain_events)
        self.assertIn("render failed", desk.bot_status.set.call_args.args[0])
        self.assertIn("Automation state is unchanged", desk.bot_status.set.call_args.args[0])
        desk.header_status.set.assert_not_called()
        desk.status_indicator.configure.assert_not_called()

    def test_strategy_selection_skips_destroyed_or_inactive_page_table(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.strategy_candidate_table = Mock()
        desk.strategy_candidate_table.winfo_exists.return_value = False

        for current_page in ("Dashboard", "Strategy Lab"):
            with self.subTest(current_page=current_page):
                desk.current_page = current_page
                desk._render_strategy_selection()

        desk.strategy_candidate_table.get_children.assert_not_called()

    def test_daily_strategy_sweep_runs_as_a_background_task_during_automation(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.strategy_sweep_status = Mock()
        desk.busy = False
        desk.strategy_sweep_busy = False
        desk.coordinator = SimpleNamespace(
            gateway=SimpleNamespace(read_backtest_pair=Mock()),
            strategy_selection=SimpleNamespace(should_evaluate=Mock(return_value=True)),
        )
        desk._launch_strategy_sweep = Mock()
        desk._strategy_sweep_settings = Mock(return_value=(1_000, 2, 10_000, 0.25, object()))
        desk.background_tasks = {}
        desk.background_task_issue = ""
        desk.background_task_status = Mock()
        cycle = SimpleNamespace(
            account=SimpleNamespace(login=77, is_demo=True),
            reports=(
                SimpleNamespace(
                    analysis=SimpleNamespace(symbol="EURUSD"),
                    snapshot=SimpleNamespace(
                        requested_symbol="EURUSD",
                        candles_by_timeframe={"M5": (SimpleNamespace(timestamp=1_000),)},
                    ),
                ),
            ),
        )

        with patch("native_desk.latest_completed_bar_timestamp", return_value=1_000):
            desk._maybe_schedule_daily_strategy_sweep(cycle)

        desk._launch_strategy_sweep.assert_called_once()
        self.assertEqual(desk._launch_strategy_sweep.call_args.args[0], ("EURUSD",))
        self.assertTrue(desk._launch_strategy_sweep.call_args.kwargs["auto_select_demo"])

    def test_candidate_sweep_does_not_change_live_demo_selection_mid_automation(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.strategy_sweep_busy = False
        desk.strategy_sweep_status = Mock()
        desk.background_tasks = {}
        desk.background_task_issue = ""
        desk.background_task_status = Mock()
        desk.events = queue.Queue()
        desk.coordinator = SimpleNamespace(run_strategy_sweep=Mock(return_value="result"))
        settings = (1_000, 2.0, 10_000, 0.25, object())

        with patch("native_desk.threading.Thread") as thread_type:
            desk._launch_strategy_sweep(
                ("EURUSD",),
                settings,
                account_login=77,
                auto_select_demo=True,
            )
            target = thread_type.call_args.kwargs["target"]
            target()

        self.assertFalse(
            desk.coordinator.run_strategy_sweep.call_args.kwargs["auto_select_demo"]
        )


if __name__ == "__main__":
    unittest.main()
