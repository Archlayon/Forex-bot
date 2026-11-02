"""Optional Telegram notifications for the native desk."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request


MAX_TELEGRAM_MESSAGE_LENGTH = 4096
BOT_TOKEN_PATTERN = re.compile(r"^[0-9]{5,20}:[A-Za-z0-9_-]{20,128}$")
CHAT_ID_PATTERN = re.compile(r"^(?:-?[0-9]{1,24}|@[A-Za-z0-9_]{5,32})$")


def validate_telegram_credentials(token: str, chat_id: str) -> str | None:
    if not token or not chat_id:
        return "Telegram bot token and chat ID are required."
    if not BOT_TOKEN_PATTERN.fullmatch(token):
        return "Telegram bot token format is invalid."
    if not CHAT_ID_PATTERN.fullmatch(chat_id):
        return "Telegram chat ID format is invalid."
    return None


def send_telegram_status(
    message: str,
    token: str | None = None,
    chat_id: str | None = None,
) -> tuple[bool, str]:
    token = (
        os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if token is None
        else token
    )
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "") if chat_id is None else chat_id
    validation_error = validate_telegram_credentials(token, chat_id)
    if validation_error:
        return False, validation_error
    if not isinstance(message, str) or not message.strip():
        return False, "Telegram message cannot be empty."
    if len(message) > MAX_TELEGRAM_MESSAGE_LENGTH:
        return False, "Telegram message exceeds the 4096-character limit."

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": message}
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.status != 200:
                return False, f"Telegram returned HTTP {response.status}."
            payload = json.loads(response.read(16 * 1024 + 1).decode("utf-8"))
    except urllib.error.HTTPError as error:
        return False, f"Telegram returned HTTP {error.code}."
    except (OSError, TimeoutError, urllib.error.URLError) as error:
        return False, f"Telegram request failed: {type(error).__name__}."
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False, "Telegram returned an invalid response."

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        description = (
            payload.get("description")
            if isinstance(payload, dict)
            else None
        )
        return False, (
            f"Telegram rejected the request: {description}"
            if isinstance(description, str)
            else "Telegram rejected the request."
        )
    return True, "Telegram message sent."


def send_telegram(
    message: str,
    token: str | None = None,
    chat_id: str | None = None,
) -> bool:
    success, _ = send_telegram_status(message, token, chat_id)
    return success


def dispatch_exception(exc: BaseException, context: str = "") -> bool:
    msg = f"[Forex Desk] Exception: {type(exc).__name__}: {exc}"
    if context:
        msg = f"{msg}\nContext: {context}"
    return send_telegram(msg)
