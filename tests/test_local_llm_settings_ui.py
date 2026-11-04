import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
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
class LocalLLMSettingsUITests(unittest.TestCase):
    def test_saves_local_only_settings_and_preserves_existing_preferences(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "desk_settings.json"
            path.write_text(
                json.dumps({"kronos_enabled": True}),
                encoding="utf-8",
            )
            desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
            desk.local_llm_enabled_var = Value(True)
            desk.local_llm_url_var = Value("http://127.0.0.1:11434")
            desk.local_llm_model_var = Value("qwen2.5:3b")
            desk.local_llm_status = Value("")
            desk.coordinator = SimpleNamespace()

            with mock.patch.object(native_desk, "KRONOS_SETTINGS_PATH", path):
                desk._save_local_llm_settings()

            settings = json.loads(path.read_text(encoding="utf-8"))

        self.assertTrue(settings["kronos_enabled"])
        self.assertTrue(settings["local_llm_enabled"])
        self.assertEqual(settings["local_llm_model"], "qwen2.5:3b")
        self.assertTrue(desk.coordinator.local_llm_reviewer.enabled)
        self.assertIn("advisory only", desk.local_llm_status.get())

    def test_rejects_non_local_endpoint_without_saving_or_enabling(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "desk_settings.json"
            desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
            desk.local_llm_enabled_var = Value(True)
            desk.local_llm_url_var = Value("https://example.com")
            desk.local_llm_model_var = Value("qwen2.5:3b")
            desk.local_llm_status = Value("")
            desk.coordinator = SimpleNamespace()

            with mock.patch.object(native_desk, "KRONOS_SETTINGS_PATH", path):
                desk._save_local_llm_settings()

            self.assertFalse(path.exists())
            self.assertFalse(hasattr(desk.coordinator, "local_llm_reviewer"))
            self.assertIn("loopback", desk.local_llm_status.get())

    def test_learning_review_is_account_scoped_and_runs_in_worker(self):
        reflection = SimpleNamespace(
            symbol="EURUSD",
            side="BUY",
            strategy_id="trend",
            session="London",
            market_regime="trending",
            high_impact_event=False,
            net_pnl=-5.0,
            actual_net_r=-0.5,
            account_login=77,
            position_id=1234,
        )
        journal = SimpleNamespace(
            recent_trade_reflections=mock.Mock(return_value=(reflection,))
        )
        reviewer = SimpleNamespace(
            enabled=True,
            review_trade_outcomes=mock.Mock(
                return_value=SimpleNamespace(
                    available=True,
                    summary="One loss is not a pattern.",
                    cautions=("Sample too small.",),
                    status="advisory only",
                )
            ),
        )
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.busy = False
        desk.learning_review_busy = False
        desk.stop_event = threading.Event()
        desk.stop_event.set()
        desk.forward_test_active = False
        desk.last_cycle = SimpleNamespace(account=SimpleNamespace(login=77))
        desk.coordinator = SimpleNamespace(
            journal=journal,
            local_llm_reviewer=reviewer,
        )
        desk.learning_llm_review_status = Value("")
        desk.background_tasks = {}
        desk.background_task_issue = ""
        desk.background_task_status = Value("")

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

        desk.events = Events()
        with mock.patch.object(native_desk.threading, "Thread", ImmediateThread):
            desk.review_learning_memory()

        journal.recent_trade_reflections.assert_called_once_with(
            limit=10,
            account_login=77,
        )
        outcomes = reviewer.review_trade_outcomes.call_args.args[0]
        self.assertEqual(outcomes[0]["net_r"], -0.5)
        self.assertNotIn("account_login", outcomes[0])
        self.assertEqual(
            desk.events.items[0],
            (
                "llm_learning_review",
                "Local model reflection (verify against journal metrics): "
                "One loss is not a pattern.\nCaution: Sample too small.",
            ),
        )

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
