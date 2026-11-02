import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mt5_demo import AccountSnapshot
from native_desk import NativeDesk


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


def desk_for(account):
    desk = NativeDesk.__new__(NativeDesk)
    stop_event = threading.Event()
    stop_event.set()
    auto_loop = Mock()
    for name, value in {
        "root": None,
        "stop_event": stop_event,
        "busy": False,
        "demo_order_test_busy": False,
        "demo_order_test_requires_close": False,
        "last_cycle": SimpleNamespace(account=account),
        "risk_percent": Value("0.25"),
        "reward_risk": Value("2"),
        "daily_loss_limit": Value("5"),
        "overall_loss_limit": Value("10"),
        "start_button": Mock(),
        "stop_button": Mock(),
        "header_status": Mock(),
        "status_indicator": Mock(),
        "bot_status": Mock(),
        "forward_test_status": Mock(),
        "forward_test_active": False,
        "_auto_loop": auto_loop,
    }.items():
        setattr(desk, name, value)
    return desk, auto_loop


class DemoForwardSafetyTests(unittest.TestCase):
    def test_forward_test_refuses_real_account_before_confirmation(self):
        account = AccountSnapshot(
            balance=10_000,
            equity=10_000,
            trade_mode=2,
            currency="USD",
            login=123,
        )
        desk, auto_loop = desk_for(account)

        showerror = Mock()
        askyesno = Mock()
        with (
            patch("native_desk.messagebox.showerror", new=showerror),
            patch("native_desk.messagebox.askyesno", new=askyesno),
        ):
            desk.start_auto(demo_forward_test=True)

        showerror.assert_called_once()
        askyesno.assert_not_called()
        auto_loop.assert_not_called()
        self.assertTrue(desk.stop_event.is_set())
        self.assertFalse(desk.forward_test_active)

    def test_forward_test_starts_only_after_demo_confirmation(self):
        account = AccountSnapshot(
            balance=10_000,
            equity=10_000,
            trade_mode=0,
            currency="USD",
            login=456,
        )
        desk, auto_loop = desk_for(account)

        askyesno = Mock(return_value=True)
        with patch("native_desk.messagebox.askyesno", new=askyesno):
            desk.start_auto(demo_forward_test=True)

        askyesno.assert_called_once()
        self.assertIn("DEMO", askyesno.call_args.args[1])
        self.assertTrue(desk.forward_test_active)
        self.assertFalse(desk.stop_event.is_set())
        self.assertEqual(desk.session_account_login, 456)
        self.assertEqual(desk.session_trade_mode, 0)
        auto_loop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
