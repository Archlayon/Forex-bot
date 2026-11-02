import json
import unittest
from unittest import mock

from telegram_alerts import send_telegram, send_telegram_status

TEST_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


class TelegramAlertsTests(unittest.TestCase):
    def test_sends_form_encoded_message_and_checks_api_ok(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = json.dumps({"ok": True}).encode()
        opener = mock.patch(
            "telegram_alerts.urllib.request.urlopen",
            return_value=response,
        )

        with opener as urlopen:
            result = send_telegram_status(
                "Test alert",
                TEST_TOKEN,
                "98765",
            )

        self.assertEqual(result, (True, "Telegram message sent."))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.method, "POST")
        self.assertIn(TEST_TOKEN, request.full_url)
        self.assertEqual(
            request.data.decode(),
            "chat_id=98765&text=Test+alert",
        )

    def test_rejects_api_error_without_exposing_token(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = json.dumps(
            {"ok": False, "description": "Unauthorized"}
        ).encode()
        with mock.patch(
            "telegram_alerts.urllib.request.urlopen",
            return_value=response,
        ):
            success, status = send_telegram_status(
                "Test",
                TEST_TOKEN,
                "98765",
            )

        self.assertFalse(success)
        self.assertIn("Unauthorized", status)
        self.assertNotIn(TEST_TOKEN, status)

    def test_validates_configuration_and_message_size(self):
        success, status = send_telegram_status("Test", "", "")
        self.assertFalse(success)
        self.assertIn("required", status)
        success, status = send_telegram_status(
            "x" * 4097,
            TEST_TOKEN,
            "98765",
        )
        self.assertFalse(success)
        self.assertIn("4096", status)

    def test_boolean_compatibility_wrapper(self):
        with mock.patch(
            "telegram_alerts.send_telegram_status",
            return_value=(True, "sent"),
        ):
            self.assertTrue(send_telegram("Test", TEST_TOKEN, "98765"))


if __name__ == "__main__":
    unittest.main()
