import queue
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from native_desk import POLL_SECONDS, NativeDesk


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class NativeAutoRecoveryTests(unittest.TestCase):
    def test_start_auto_rejects_live_account_with_mismatched_risk_baseline(self):
        account = SimpleNamespace(
            is_demo=False,
            is_real=True,
            login=12345,
            equity=1_000.0,
        )
        risk_status = SimpleNamespace(
            account_mismatch=True,
            message="Saved risk baseline belongs to a different MT5 account; reset it manually.",
        )
        desk = NativeDesk.__new__(NativeDesk)
        desk.demo_order_test_requires_close = False
        desk.demo_order_test_busy = False
        desk.strategy_sweep_busy = False
        desk.stop_event = threading.Event()
        desk.stop_event.set()
        desk.busy = False
        desk.last_cycle = SimpleNamespace(account=account)
        desk._settings = Mock(return_value=(0.25, 2.0, 5.0, 10.0))
        desk.allow_live_var = Mock()
        desk.allow_live_var.get.return_value = True
        desk.coordinator = SimpleNamespace(
            daily_guard=SimpleNamespace(
                evaluate=Mock(return_value=risk_status)
            )
        )
        desk.root = Mock()

        with (
            patch("native_desk.messagebox.showerror") as showerror,
            patch("native_desk.messagebox.askyesno") as askyesno,
        ):
            desk.start_auto()

        desk.coordinator.daily_guard.evaluate.assert_called_once_with(
            1_000.0, 5.0, 10.0, 12345
        )
        showerror.assert_called_once()
        self.assertIn("account is LIVE", showerror.call_args.args[1])
        self.assertIn("no orders were sent", showerror.call_args.args[1])
        askyesno.assert_not_called()
        self.assertTrue(desk.stop_event.is_set())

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

    def test_initial_account_refresh_runs_after_the_window_is_ready(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.exit_pending = False
        desk.last_cycle = None
        desk.refresh = Mock()

        desk._start_initial_refresh()

        desk.refresh.assert_called_once_with()

    def test_market_cycle_does_not_start_a_strategy_sweep_automatically(self):
        class CycleStub:
            pass

        desk = NativeDesk.__new__(NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.events = queue.Queue()
        desk.events.put(("cycle", CycleStub()))
        desk.busy = True
        desk.cycle_busy = True
        desk.demo_order_test_busy = False
        desk._render = Mock()
        desk._queue_telegram_trade_alerts = Mock()
        desk._render_strategy_selection = Mock()
        desk._launch_strategy_sweep = Mock()

        with patch("native_desk.DeskCycle", CycleStub):
            desk._process_events()

        desk._launch_strategy_sweep.assert_not_called()

    def test_strategy_sweep_requires_automation_to_be_stopped(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.root = Mock()
        desk.strategy_sweep_busy = False

        with patch("native_desk.messagebox.showinfo") as showinfo:
            desk._start_strategy_sweep()

        showinfo.assert_called_once()
        self.assertIn("Stop automation", showinfo.call_args.args[1])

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
