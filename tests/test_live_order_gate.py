from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import native_desk


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class LiveOrderGateTests(unittest.TestCase):
    def test_ui_cannot_enable_live_orders_when_environment_disallows_them(self):
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.allow_live_var = Value(True)
        desk.live_orders_allowed_by_config = False
        desk.live_session_approved = True
        desk.stop_event = threading.Event()
        desk.stop_event.set()
        desk.root = object()
        messagebox = SimpleNamespace(showwarning=mock.Mock())

        with mock.patch.object(native_desk, "messagebox", messagebox):
            desk._on_live_authorization_change()

        self.assertFalse(desk.allow_live_var.get())
        self.assertFalse(desk.live_session_approved)
        messagebox.showwarning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
