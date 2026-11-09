"""Durable per-setup daily trade counter for the shared EA filters.

The counter records *order attempts* per UTC date, account, symbol and the
governed runtime strategy id. It is deliberately separate from the research
playbook: unvalidated playbook hypothesis ids are never counted or selectable
as live setups.

A failed read/write is allowed to bubble to the coordinator, which fails
closed and blocks the new entry rather than bypassing the cap.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

__all__ = ["DEFAULT_FILENAME", "DailySetupTradeCap", "SetupTradeCount"]

DEFAULT_FILENAME = "daily_setup_trade_counts.sqlite3"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_setup_trade_counts (
    trade_date TEXT NOT NULL,
    account_login INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    setup_id TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER,
    PRIMARY KEY (trade_date, account_login, symbol, setup_id)
);
"""


@dataclass(frozen=True)
class SetupTradeCount:
    trade_date: str
    account_login: int
    symbol: str
    setup_id: str
    attempts: int
    updated_at: int | None = None


class DailySetupTradeCap:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA_SQL)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path), timeout=10)
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _normalize(
        *,
        trade_date: str,
        account_login: int,
        symbol: str,
        setup_id: str,
    ) -> tuple[str, int, str, str]:
        date_token = str(trade_date or "").strip()
        symbol_token = str(symbol or "").strip().upper()
        setup_token = str(setup_id or "").strip()
        if len(date_token) != 10 or date_token[4] != "-" or date_token[7] != "-":
            raise ValueError("trade_date must be YYYY-MM-DD in UTC.")
        if not symbol_token or not setup_token:
            raise ValueError("symbol and setup_id are required.")
        return date_token, int(account_login or 0), symbol_token, setup_token

    def count(
        self,
        *,
        trade_date: str,
        account_login: int,
        symbol: str,
        setup_id: str,
    ) -> int:
        key = self._normalize(
            trade_date=trade_date,
            account_login=account_login,
            symbol=symbol,
            setup_id=setup_id,
        )
        with self._connect() as connection:
            row = connection.execute(
                "SELECT attempts FROM daily_setup_trade_counts "
                "WHERE trade_date = ? AND account_login = ? AND symbol = ? AND setup_id = ?",
                key,
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def record(
        self,
        *,
        trade_date: str,
        account_login: int,
        symbol: str,
        setup_id: str,
    ) -> SetupTradeCount:
        key = self._normalize(
            trade_date=trade_date,
            account_login=account_login,
            symbol=symbol,
            setup_id=setup_id,
        )
        now = int(time.time())
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO daily_setup_trade_counts
                    (trade_date, account_login, symbol, setup_id, attempts, updated_at)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(trade_date, account_login, symbol, setup_id) DO UPDATE SET
                    attempts = attempts + 1,
                    updated_at = excluded.updated_at
                """,
                (*key, now),
            )
            row = connection.execute(
                "SELECT attempts, updated_at FROM daily_setup_trade_counts "
                "WHERE trade_date = ? AND account_login = ? AND symbol = ? AND setup_id = ?",
                key,
            ).fetchone()
        return SetupTradeCount(
            trade_date=key[0],
            account_login=key[1],
            symbol=key[2],
            setup_id=key[3],
            attempts=int(row[0]),
            updated_at=int(row[1]) if row[1] is not None else None,
        )
