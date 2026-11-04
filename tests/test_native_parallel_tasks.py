import queue
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mt5_demo import MT5DemoGateway
from native_desk import NativeDesk


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class NativeParallelTaskTests(unittest.TestCase):
    def test_market_cycle_can_start_while_read_only_tasks_are_running(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.busy = False
        desk.cycle_busy = False
        desk.strategy_lab_busy = True
        desk.backtest_busy = True
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk._settings = Mock(return_value=(0.25, 2.0, 5.0, 10.0))
        desk.live_session_approved = False
        desk.session_account_login = 77
        desk.session_trade_mode = 0
        desk.coordinator = SimpleNamespace(run_cycle=Mock())
        desk.events = queue.Queue()

        with patch("native_desk.threading.Thread") as thread_type:
            desk._start_worker(automatic=True)

        self.assertTrue(desk.busy)
        self.assertTrue(desk.cycle_busy)
        thread_type.assert_called_once()
        thread_type.return_value.start.assert_called_once()

    def test_backtest_can_start_during_automation_without_changing_ea_status(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.busy = False
        desk.backtest_busy = False
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.events = queue.Queue()
        desk.background_tasks = {}
        desk.background_task_issue = ""
        desk.background_task_status = Mock()
        desk.header_status = Mock()
        desk.status_indicator = Mock()
        desk.backtest_bars = Mock(get=Mock(return_value="1000"))
        desk.reward_risk = Mock(get=Mock(return_value="2"))
        desk.backtest_starting_equity = Mock(get=Mock(return_value="10000"))
        desk.risk_percent = Mock(get=Mock(return_value="0.25"))
        desk.daily_loss_limit = Mock(get=Mock(return_value="5"))
        desk.overall_loss_limit = Mock(get=Mock(return_value="10"))
        desk.backtest_commission = Mock(get=Mock(return_value="0"))
        desk.backtest_slippage = Mock(get=Mock(return_value="1"))
        desk.backtest_swap_long = Mock(get=Mock(return_value="0"))
        desk.backtest_swap_short = Mock(get=Mock(return_value="0"))
        desk.backtest_symbol = Mock(get=Mock(return_value="EURUSD"))
        desk.coordinator = SimpleNamespace(run_backtest=Mock())
        dialog = Mock()

        with patch("native_desk.threading.Thread") as thread_type:
            desk._start_backtest(dialog)

        self.assertTrue(desk.backtest_busy)
        self.assertFalse(desk.busy)
        self.assertFalse(desk.stop_event.is_set())
        desk.header_status.set.assert_not_called()
        desk.status_indicator.configure.assert_not_called()
        thread_type.return_value.start.assert_called_once()
        dialog.destroy.assert_called_once()

    def test_validation_result_does_not_stop_active_ea(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.events = queue.Queue()
        desk.events.put(("validation", "Backtest report"))
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.start_button = Mock()
        desk.stop_button = Mock()
        desk.busy = False
        desk.backtest_busy = True
        desk.background_tasks = {"backtest": "Backtest (EURUSD)"}
        desk.background_task_issue = ""
        desk.background_task_status = Mock()
        desk.header_status = Mock()
        desk.status_indicator = Mock()
        desk._show_validation_report = Mock()

        desk._process_events()

        self.assertFalse(desk.backtest_busy)
        desk.header_status.set.assert_not_called()
        desk.status_indicator.configure.assert_not_called()
        desk._show_validation_report.assert_called_once_with("Backtest report")

    def test_trade_learning_review_can_run_during_automation(self):
        desk = NativeDesk.__new__(NativeDesk)
        desk.learning_review_busy = False
        desk.stop_event = threading.Event()
        desk.stop_event.clear()
        desk.forward_test_active = True
        desk.coordinator = SimpleNamespace(
            local_llm_reviewer=SimpleNamespace(enabled=True),
            journal=SimpleNamespace(recent_trade_reflections=Mock()),
        )
        desk.last_cycle = SimpleNamespace(
            account=SimpleNamespace(login=77),
        )
        desk.learning_llm_review_status = Mock()
        desk.background_tasks = {}
        desk.background_task_issue = ""
        desk.background_task_status = Mock()
        desk.events = queue.Queue()

        with patch("native_desk.threading.Thread") as thread_type:
            desk.review_learning_memory()

        self.assertTrue(desk.learning_review_busy)
        self.assertFalse(desk.stop_event.is_set())
        thread_type.return_value.start.assert_called_once()

    def test_mt5_history_calls_are_serialized_across_background_workers(self):
        state_lock = threading.Lock()
        active_calls = 0
        maximum_active_calls = 0

        class FakeMT5:
            @staticmethod
            def initialize():
                nonlocal active_calls, maximum_active_calls
                with state_lock:
                    active_calls += 1
                    maximum_active_calls = max(maximum_active_calls, active_calls)
                time.sleep(0.02)
                with state_lock:
                    active_calls -= 1
                return False

            @staticmethod
            def last_error():
                return "test connection unavailable"

        gateway = MT5DemoGateway()
        gateway._module = Mock(return_value=FakeMT5())
        errors = []

        def read_history():
            try:
                gateway.read_backtest_pair("EURUSD", 1_000)
            except RuntimeError as error:
                errors.append(error)

        workers = [threading.Thread(target=read_history) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self.assertEqual(len(errors), 4)
        self.assertEqual(maximum_active_calls, 1)


if __name__ == "__main__":
    unittest.main()
