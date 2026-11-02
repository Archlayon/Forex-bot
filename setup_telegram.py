"""Interactive, local setup for Telegram notifications in the native desk."""

from __future__ import annotations

import getpass
import json
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass

try:
    import winreg
except ImportError:  # pragma: no cover - platform guard for non-Windows users
    winreg = None

from telegram_alerts import (
    BOT_TOKEN_PATTERN,
    send_telegram_status,
    validate_telegram_credentials,
)


@dataclass(frozen=True)
class TelegramChat:
    chat_id: str
    label: str


def fetch_telegram_chats(token: str) -> tuple[TelegramChat, ...]:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/getUpdates",
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status != 200:
                raise RuntimeError(f"Telegram returned HTTP {response.status}.")
            payload = json.loads(response.read(256 * 1024 + 1).decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Telegram returned HTTP {error.code}.") from None
    except (OSError, TimeoutError, urllib.error.URLError) as error:
        raise RuntimeError(
            f"Could not contact Telegram: {type(error).__name__}."
        ) from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise RuntimeError("Telegram returned an invalid response.") from None

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        description = (
            payload.get("description") if isinstance(payload, dict) else None
        )
        raise RuntimeError(
            description if isinstance(description, str) else "Telegram rejected the request."
        )
    updates = payload.get("result")
    if not isinstance(updates, list):
        raise RuntimeError("Telegram returned an invalid updates list.")

    chats: dict[str, TelegramChat] = {}
    for update in updates:
        if not isinstance(update, dict):
            continue
        message = update.get("message") or update.get("channel_post")
        if not isinstance(message, dict):
            continue
        chat = message.get("chat")
        if not isinstance(chat, dict):
            continue
        raw_chat_id = chat.get("id")
        if not isinstance(raw_chat_id, (str, int)) or isinstance(raw_chat_id, bool):
            continue
        chat_id = str(raw_chat_id)
        if validate_telegram_credentials(token, chat_id) is not None:
            continue
        username = chat.get("username")
        title = chat.get("title")
        first_name = chat.get("first_name")
        label = next(
            (
                value
                for value in (title, f"@{username}" if username else None, first_name)
                if isinstance(value, str) and value
            ),
            "Telegram chat",
        )
        chats[chat_id] = TelegramChat(chat_id, label)
    return tuple(chats.values())


def save_telegram_settings(token: str, chat_id: str, enabled: bool) -> None:
    if winreg is None:
        raise RuntimeError("Saving Telegram settings requires Windows.")
    validation_error = validate_telegram_credentials(token, chat_id)
    if validation_error:
        raise ValueError(validation_error)
    values = {
        "TELEGRAM_BOT_TOKEN": token,
        "TELEGRAM_CHAT_ID": chat_id,
        "TELEGRAM_ALERTS_ENABLED": "1" if enabled else "0",
    }
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def configure_telegram(
    *,
    read_secret=getpass.getpass,
    read_text=input,
    write=print,
) -> bool:
    if winreg is None:
        write("This setup helper is for Windows.")
        return False
    write("Use only the replacement token from @BotFather; do not reuse an exposed token.")
    token = read_secret("New Telegram bot token (input hidden): ").strip()
    if not BOT_TOKEN_PATTERN.fullmatch(token):
        write("Token format is invalid. No settings were saved.")
        return False

    write("Open the bot in Telegram, send /start, then send it any short message.")
    try:
        chats = fetch_telegram_chats(token)
    except RuntimeError as error:
        write(f"Could not read Telegram chats: {error}")
        return False
    if not chats:
        write(
            "No chats found yet. Send /start and a message to the bot, then run "
            "this script again."
        )
        return False

    write("Choose the chat that should receive Forex Desk alerts:")
    for index, chat in enumerate(chats, start=1):
        write(f"{index}. {chat.label} (chat ID {chat.chat_id})")
    choice = read_text(f"Chat number [1-{len(chats)}]: ").strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(chats):
        write("Invalid chat selection. No settings were saved.")
        return False
    selected = chats[int(choice) - 1]

    success, status = send_telegram_status(
        "Forex Desk test message. Telegram connection is working.",
        token,
        selected.chat_id,
    )
    write(status)
    if not success:
        write("Settings were not saved.")
        return False

    enabled_answer = read_text(
        "Enable automatic trade-open alerts now? [Y/n]: "
    ).strip().lower()
    enabled = enabled_answer not in {"n", "no"}
    try:
        save_telegram_settings(token, selected.chat_id, enabled)
    except (OSError, ValueError, RuntimeError) as error:
        write(f"Test succeeded, but settings could not be saved: {error}")
        return False
    write(
        "Telegram settings saved for this Windows user. "
        + (
            "Trade-open alerts are enabled; restart the native desk to load them."
            if enabled
            else "Trade-open alerts are disabled; enable them in Settings when ready."
        )
    )
    return True


if __name__ == "__main__":
    try:
        completed = configure_telegram()
    except KeyboardInterrupt:
        print("\nSetup cancelled. No additional settings were saved.")
        completed = False
    sys.exit(0 if completed else 1)
