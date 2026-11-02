import json
import unittest
from unittest import mock

import setup_telegram


TEST_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


class TelegramSetupTests(unittest.TestCase):
    def test_extracts_unique_user_and_group_chats_without_message_text(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = json.dumps(
            {
                "ok": True,
                "result": [
                    {
                        "update_id": 1,
                        "message": {
                            "chat": {
                                "id": 7890123,
                                "type": "private",
                                "first_name": "Alex",
                            },
                            "text": "private text must not be printed",
                        },
                    },
                    {
                        "update_id": 2,
                        "message": {
                            "chat": {
                                "id": 7890123,
                                "type": "private",
                                "first_name": "Alex",
                            },
                            "text": "another message",
                        },
                    },
                    {
                        "update_id": 3,
                        "message": {
                            "chat": {
                                "id": -12345,
                                "type": "group",
                                "title": "Trading group",
                            }
                        },
                    },
                ],
            }
        ).encode()

        with mock.patch(
            "setup_telegram.urllib.request.urlopen",
            return_value=response,
        ):
            chats = setup_telegram.fetch_telegram_chats(TEST_TOKEN)

        self.assertEqual(
            chats,
            (
                setup_telegram.TelegramChat("7890123", "Alex"),
                setup_telegram.TelegramChat("-12345", "Trading group"),
            ),
        )

    def test_setup_tests_chat_then_saves_enabled_settings(self):
        output = []
        choices = iter(("1", ""))
        with (
            mock.patch.object(
                setup_telegram,
                "fetch_telegram_chats",
                return_value=(setup_telegram.TelegramChat("7890123", "Alex"),),
            ),
            mock.patch.object(
                setup_telegram,
                "send_telegram_status",
                return_value=(True, "Telegram message sent."),
            ) as send,
            mock.patch.object(setup_telegram, "save_telegram_settings") as save,
        ):
            result = setup_telegram.configure_telegram(
                read_secret=lambda _prompt: TEST_TOKEN,
                read_text=lambda _prompt: next(choices),
                write=output.append,
            )

        self.assertTrue(result)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], "7890123")
        save.assert_called_once_with(TEST_TOKEN, "7890123", True)
        self.assertTrue(any("restart the native desk" in line for line in output))

    def test_empty_updates_instructs_user_and_does_not_save(self):
        output = []
        with (
            mock.patch.object(setup_telegram, "fetch_telegram_chats", return_value=()),
            mock.patch.object(setup_telegram, "send_telegram_status") as send,
            mock.patch.object(setup_telegram, "save_telegram_settings") as save,
        ):
            result = setup_telegram.configure_telegram(
                read_secret=lambda _prompt: TEST_TOKEN,
                write=output.append,
            )

        self.assertFalse(result)
        send.assert_not_called()
        save.assert_not_called()
        self.assertTrue(any("send /start" in line for line in output))


if __name__ == "__main__":
    unittest.main()
