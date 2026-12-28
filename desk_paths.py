from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

APP_DATA_DIRECTORY = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    / "ForexTradingDesk"
    / "data"
)
PROJECT_DIRECTORY = Path(__file__).resolve().parent
STATE_PATH = APP_DATA_DIRECTORY / "native_desk_state.json"
JOURNAL_PATH = APP_DATA_DIRECTORY / "demo_trade_journal.sqlite3"
KILL_SWITCH_PATH = APP_DATA_DIRECTORY / "portfolio_kill_switch.json"
STRATEGY_SELECTION_PATH = APP_DATA_DIRECTORY / "strategy_selection.json"
LOG_DIRECTORY = APP_DATA_DIRECTORY.parent / "logs"
HEARTBEAT_PATH = APP_DATA_DIRECTORY / "desk_heartbeat.json"
# Human-owned edge-demotion latch. Recovery never clears it automatically.
EDGE_DECAY_STATE_PATH = APP_DATA_DIRECTORY / "edge_decay_state.json"
# Sandboxed research proposals are deliberately kept out of the live config
# path: nothing here is ever auto-promoted into running strategy parameters.
RESEARCH_PROPOSALS_DIRECTORY = APP_DATA_DIRECTORY / "research_proposals"


def ensure_user_data_directory() -> None:
    try:
        APP_DATA_DIRECTORY.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RuntimeError(
            f"Could not create the Forex Trading Desk data directory "
            f"{APP_DATA_DIRECTORY}: {error}"
        ) from error


def migrate_legacy_state(destination: Path = STATE_PATH) -> None:
    source = PROJECT_DIRECTORY / "native_desk_state.json"
    if destination.exists() or not source.is_file() or source.resolve() == destination.resolve():
        return
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        content = source.read_text(encoding="utf-8")
        value = json.loads(content)
        if not isinstance(value, dict):
            raise ValueError("the saved risk state must be a JSON object")
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(destination)
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise RuntimeError(
            f"Could not migrate saved risk state from {source}: {error}"
        ) from error


def migrate_legacy_journal(destination: Path = JOURNAL_PATH) -> None:
    source = PROJECT_DIRECTORY / "demo_trade_journal.sqlite3"
    if destination.exists() or not source.is_file() or source.resolve() == destination.resolve():
        return
    temporary = destination.with_suffix(".migration.tmp")
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_connection = sqlite3.connect(source)
        try:
            target_connection = sqlite3.connect(temporary)
            try:
                source_connection.backup(target_connection)
            finally:
                target_connection.close()
        finally:
            source_connection.close()
        temporary.replace(destination)
    except sqlite3.Error as error:
        raise RuntimeError(
            f"Could not migrate the trade journal from {source}: {error}"
        ) from error
    except OSError as error:
        raise RuntimeError(
            f"Could not migrate the trade journal to {destination}: {error}"
        ) from error
