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


class DemoReviewUITests(unittest.TestCase):
    def _desk(self, account):
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.last_cycle = SimpleNamespace(account=account)
        desk.stop_event = threading.Event()
        desk.stop_event.set()
        desk.busy = False
        desk.coordinator = mock.Mock()
        desk.coordinator.note_demo_review_session.return_value = 2
        desk.demo_review_status = Value("")
        desk.root = object()
        return desk

    def test_records_review_for_the_verified_demo_login(self):
        desk = self._desk(SimpleNamespace(is_demo=True, login=1234))

        desk._record_demo_review_session()

        desk.coordinator.note_demo_review_session.assert_called_once_with(1234)
        self.assertIn("2/5", desk.demo_review_status.get())

    def test_refuses_review_without_a_verified_demo_account(self):
        desk = self._desk(SimpleNamespace(is_demo=False, login=1234))
        messagebox = SimpleNamespace(showerror=mock.Mock())
        with mock.patch.object(native_desk, "messagebox", messagebox):
            desk._record_demo_review_session()

        desk.coordinator.note_demo_review_session.assert_not_called()
        messagebox.showerror.assert_called_once()


if __name__ == "__main__":
    unittest.main()
