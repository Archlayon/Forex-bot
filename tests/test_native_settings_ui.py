import os
import sys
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


TELEGRAM_TEST_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class NativeSettingsUITests(unittest.TestCase):
    def test_saves_telegram_credentials_to_user_environment_only(self):
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.telegram_enabled_var = Value(True)
        desk.telegram_token_var = Value(TELEGRAM_TEST_TOKEN)
        desk.telegram_chat_id_var = Value("67890")
        desk.telegram_status = Value("")
        registry_key = mock.MagicMock()
        registry_key.__enter__.return_value = registry_key
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(
                native_desk.winreg,
                "CreateKeyEx",
                return_value=registry_key,
            ),
            mock.patch.object(native_desk.winreg, "SetValueEx") as set_value,
        ):
            desk._save_telegram_settings()

            self.assertEqual(os.environ["TELEGRAM_BOT_TOKEN"], TELEGRAM_TEST_TOKEN)
            self.assertEqual(os.environ["TELEGRAM_CHAT_ID"], "67890")
            self.assertEqual(os.environ["TELEGRAM_ALERTS_ENABLED"], "1")

        self.assertEqual(set_value.call_count, 3)
        self.assertNotIn(TELEGRAM_TEST_TOKEN, desk.telegram_status.get())

    def test_requires_credentials_to_enable_telegram_alerts(self):
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.telegram_enabled_var = Value(True)
        desk.telegram_token_var = Value("")
        desk.telegram_chat_id_var = Value("")
        desk.telegram_status = Value("")

        with mock.patch.object(native_desk.winreg, "CreateKeyEx") as create_key:
            desk._save_telegram_settings()

        create_key.assert_not_called()
        self.assertIn("bot token and chat ID are required", desk.telegram_status.get())

    def test_trade_notification_is_backgrounded_and_minimizes_trade_details(self):
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)

        class Events:
            def __init__(self):
                self.items = []

            def put(self, item):
                self.items.append(item)

        class ImmediateThread:
            def __init__(self, *, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

            def is_alive(self):
                return False

        desk.events = Events()
        report = SimpleNamespace(
            action="BUY filled; ticket 123456",
            analysis=SimpleNamespace(signal="BUY", strategy_id="trend"),
            snapshot=SimpleNamespace(requested_symbol="EURUSD"),
        )
        cycle = SimpleNamespace(reports=(report,))
        with (
            mock.patch.dict(
                os.environ,
                {
                    "TELEGRAM_ALERTS_ENABLED": "1",
                    "TELEGRAM_BOT_TOKEN": TELEGRAM_TEST_TOKEN,
                    "TELEGRAM_CHAT_ID": "67890",
                },
                clear=True,
            ),
            mock.patch.object(native_desk.threading, "Thread", ImmediateThread),
            mock.patch.object(
                native_desk,
                "send_telegram_status",
                return_value=(True, "Telegram message sent."),
            ) as send,
        ):
            desk._queue_telegram_trade_alerts(cycle)

        message = send.call_args.args[0]
        self.assertIn("BUY EURUSD", message)
        self.assertIn("strategy trend", message)
        self.assertNotIn("123456", message)
        self.assertEqual(
            desk.events.items,
            [("telegram_alert", (True, "Telegram message sent."))],
        )


if __name__ == "__main__":
    unittest.main()
