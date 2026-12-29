import sys
import threading
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

import native_desk


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class ImmediateThread:
    def __init__(self, *, target, name, daemon):
        self.target = target
        self.name = name
        self.daemon = daemon

    def start(self):
        self.target()


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class PortfolioKillSwitchUITests(unittest.TestCase):
    def test_reset_requires_confirmation_and_uses_verified_account(self):
        desk: Any = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.set()
        desk.auto_after_id = None
        desk.busy = False
        desk.last_cycle = SimpleNamespace(
            account=SimpleNamespace(login=77, server="Practice-A", trade_mode=0, is_demo=True, is_real=False)
        )
        desk.allow_live_var = Value(False)
        desk.root = object()
        desk.baseline_buttons = ()
        desk.events = SimpleNamespace(put=mock.Mock())
        desk.coordinator = SimpleNamespace(
            reset_portfolio_kill_switch=mock.Mock(
                return_value="Portfolio kill-switch reset."
            )
        )

        with (
            mock.patch.object(native_desk.messagebox, "askyesno", return_value=True),
            mock.patch.object(native_desk.threading, "Thread", ImmediateThread),
        ):
            desk.reset_portfolio_kill_switch()

        desk.coordinator.reset_portfolio_kill_switch.assert_called_once_with(
            allow_live_orders=False,
            expected_account_login=77,
            expected_account_server="Practice-A",
            expected_trade_mode=0,
        )
        desk.events.put.assert_called_once_with(
            ("reset", "Portfolio kill-switch reset.")
        )

    def test_reset_requires_confirmation_before_state_change(self):
        desk: Any = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.stop_event = threading.Event()
        desk.stop_event.set()
        desk.auto_after_id = None
        desk.busy = False
        desk.last_cycle = SimpleNamespace(
            account=SimpleNamespace(login=77, server="Practice-A", trade_mode=0, is_demo=True, is_real=False)
        )
        desk.allow_live_var = Value(False)
        desk.root = object()
        desk.baseline_buttons = ()
        desk.events = SimpleNamespace(put=mock.Mock())
        desk.coordinator = SimpleNamespace(
            reset_portfolio_kill_switch=mock.Mock()
        )

        with mock.patch.object(native_desk.messagebox, "askyesno", return_value=False):
            desk.reset_portfolio_kill_switch()

        desk.coordinator.reset_portfolio_kill_switch.assert_not_called()
        desk.events.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
