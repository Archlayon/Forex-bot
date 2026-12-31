from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Generator, Sequence

from desk_learning import TradePathMetrics
from desk_paths import JOURNAL_PATH, ensure_user_data_directory, migrate_legacy_journal
from mt5_demo import DemoDeal


@dataclass(frozen=True)
class JournalEntry:
    timestamp: int
    kind: str
    symbol: str
    side: str
    price: float | None
    volume: float | None
    pnl: float | None
    signal: str
    challenge: str
    action: str
    details: str


@dataclass(frozen=True)
class JournalSummary:
    today_net: float
    closed_deals: int
    positive_deals: int
    closed_positions: int
    positive_positions: int
    total_net: float
    average_net: float


@dataclass(frozen=True)
class CompletedTradeReview:
    account_login: int | None
    position_id: int
    symbol: str
    side: str
    opened_at: int
    closed_at: int
    net_pnl: float
    exit_reasons: str
    decision_context: str
    actual_net_r: float | None = None
    path_status: str = "PENDING"
    path_message: str = "Tick-path analysis has not run."
    tick_count: int = 0
    mfe_r: float | None = None
    mae_r: float | None = None
    mfe_time_seconds: int | None = None
    mae_time_seconds: int | None = None
    alternatives_json: str = "[]"
    account_server: str = ""


@dataclass(frozen=True)
class TradePathCandidate:
    account_login: int
    position_id: int
    symbol: str
    side: str
    opened_at_msc: int
    closed_at_msc: int
    entry_price: float
    stop_distance: float | None
    net_pnl: float
    risk_cash: float | None
    account_server: str = ""


@dataclass(frozen=True)
class TradePattern:
    symbol: str
    side: str
    trades: int
    wins: int
    losses: int
    net_pnl: float
    average_pnl: float


@dataclass(frozen=True)
class TradeLearningReport:
    completed_trades: int
    wins: int
    losses: int
    breakeven: int
    net_pnl: float
    patterns: tuple[TradePattern, ...]
    recent_trades: tuple[CompletedTradeReview, ...]


@dataclass(frozen=True)
class TradeReflection:
    account_login: int
    position_id: int
    symbol: str
    side: str
    strategy_id: str
    session: str
    market_regime: str
    high_impact_event: bool
    net_pnl: float
    actual_net_r: float | None
    closed_at: int
    reflection: str
    account_server: str = ""


@dataclass(frozen=True)
class TradeMemoryReview:
    similar_positions: int = 0
    scored_positions: int = 0
    wins: int = 0
    losses: int = 0
    net_r: float = 0.0
    average_net_r: float | None = None
    blocks_entry: bool = False
    message: str = "No comparable completed setups are stored in local memory."


class DemoTradeJournal:
    def __init__(self, path: Path | None = None, read_only: bool = False):
        self.path = JOURNAL_PATH if path is None else path
        self._read_only = read_only
        if not read_only:
            if path is None:
                ensure_user_data_directory()
                migrate_legacy_journal(self.path)
            with self._connect() as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS journal_events (
                        id INTEGER PRIMARY KEY,
                        timestamp INTEGER NOT NULL,
                        timestamp_msc INTEGER,
                        kind TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        ticket INTEGER,
                        price REAL,
                        volume REAL,
                        pnl REAL,
                        signal TEXT NOT NULL,
                        challenge TEXT NOT NULL,
                        action TEXT NOT NULL,
                        details TEXT NOT NULL,
                        order_ticket INTEGER,
                        position_id INTEGER,
                        account_login INTEGER,
                        account_server TEXT
                    )
                    """
                )
                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(journal_events)"
                    ).fetchall()
                }
                if "order_ticket" not in columns:
                    connection.execute(
                        "ALTER TABLE journal_events ADD COLUMN order_ticket INTEGER"
                    )
                if "timestamp_msc" not in columns:
                    connection.execute(
                        "ALTER TABLE journal_events ADD COLUMN timestamp_msc INTEGER"
                    )
                if "position_id" not in columns:
                    connection.execute(
                        "ALTER TABLE journal_events ADD COLUMN position_id INTEGER"
                    )
                if "account_login" not in columns:
                    connection.execute(
                        "ALTER TABLE journal_events ADD COLUMN account_login INTEGER"
                    )
                if "account_server" not in columns:
                    # Historical rows are deliberately left NULL: a login-only
                    # record cannot be safely assigned to a broker server.
                    connection.execute(
                        "ALTER TABLE journal_events ADD COLUMN account_server TEXT"
                    )
                unique_ticket_index = False
                for index_row in connection.execute(
                    "PRAGMA index_list(journal_events)"
                ).fetchall():
                    if not index_row[2]:
                        continue
                    index_columns = [
                        row[2]
                        for row in connection.execute(
                            f"PRAGMA index_info({index_row[1]})"
                        ).fetchall()
                    ]
                    if index_columns == ["ticket"]:
                        unique_ticket_index = True
                        break
                if unique_ticket_index:
                    connection.execute(
                        """
                        CREATE TABLE journal_events_rebuild (
                            id INTEGER PRIMARY KEY,
                            timestamp INTEGER NOT NULL,
                            timestamp_msc INTEGER,
                            kind TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            side TEXT NOT NULL,
                            ticket INTEGER,
                            price REAL,
                            volume REAL,
                            pnl REAL,
                            signal TEXT NOT NULL,
                            challenge TEXT NOT NULL,
                            action TEXT NOT NULL,
                            details TEXT NOT NULL,
                            order_ticket INTEGER,
                            position_id INTEGER,
                            account_login INTEGER,
                            account_server TEXT
                        )
                        """
                    )
                    connection.execute(
                        """
                        INSERT INTO journal_events_rebuild
                            (id, timestamp, timestamp_msc, kind, symbol, side, ticket, price, volume,
                             pnl, signal, challenge, action, details, order_ticket,
                             position_id, account_login, account_server)
                        SELECT id, timestamp, timestamp_msc, kind, symbol, side, ticket, price, volume,
                               pnl, signal, challenge, action, details, order_ticket,
                               position_id, account_login, account_server
                        FROM journal_events
                        """
                    )
                    connection.execute("DROP TABLE journal_events")
                    connection.execute(
                        "ALTER TABLE journal_events_rebuild RENAME TO journal_events"
                    )
                legacy_deals = connection.execute(
                    """
                    SELECT id, details FROM journal_events
                    WHERE kind = 'deal' AND position_id IS NULL
                    """
                ).fetchall()
                for event_id, details in legacy_deals:
                    match = re.search(r"\bPosition\s+(\d+)\b", str(details))
                    if match is not None:
                        connection.execute(
                            "UPDATE journal_events SET position_id = ? WHERE id = ?",
                            (int(match.group(1)), event_id),
                        )
                connection.execute(
                    """
                    UPDATE journal_events SET timestamp_msc = timestamp * 1000
                    WHERE kind = 'deal' AND timestamp_msc IS NULL
                    """
                )
                connection.execute(
                    """
                    UPDATE journal_events SET account_login = -1
                    WHERE kind = 'deal' AND account_login IS NULL
                    """
                )
                # Login-only uniqueness merges tickets from distinct broker
                # servers. Retire it and scope deal deduplication by full identity.
                connection.execute("DROP INDEX IF EXISTS journal_events_account_ticket")
                connection.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS journal_events_account_server_ticket
                    ON journal_events(account_login, account_server, ticket)
                    WHERE kind = 'deal' AND ticket IS NOT NULL
                      AND account_login IS NOT NULL AND account_server IS NOT NULL
                    """
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS journal_events_position "
                    "ON journal_events(position_id, action)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS journal_events_account_position "
                    "ON journal_events(account_login, position_id, action)"
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trade_contexts (
                        account_login INTEGER NOT NULL,
                        order_ticket INTEGER NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        timestamp INTEGER NOT NULL,
                        context_json TEXT NOT NULL,
                        PRIMARY KEY (account_login, order_ticket)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trade_path_reviews (
                        account_login INTEGER NOT NULL,
                        position_id INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        message TEXT NOT NULL,
                        tick_count INTEGER NOT NULL,
                        mfe_r REAL,
                        mae_r REAL,
                        mfe_time_seconds INTEGER,
                        mae_time_seconds INTEGER,
                        actual_net_r REAL,
                        alternatives_json TEXT NOT NULL,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (account_login, position_id)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trade_reflections (
                        account_login INTEGER NOT NULL,
                        position_id INTEGER NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        strategy_id TEXT NOT NULL,
                        strategy_version TEXT NOT NULL,
                        session TEXT NOT NULL,
                        market_regime TEXT NOT NULL,
                        high_impact_event INTEGER NOT NULL,
                        net_pnl REAL NOT NULL,
                        actual_net_r REAL,
                        closed_at INTEGER NOT NULL,
                        reflection TEXT NOT NULL,
                        PRIMARY KEY (account_login, position_id)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trade_contexts_v2 (
                        account_login INTEGER NOT NULL,
                        account_server TEXT NOT NULL,
                        order_ticket INTEGER NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        timestamp INTEGER NOT NULL,
                        context_json TEXT NOT NULL,
                        PRIMARY KEY (account_login, account_server, order_ticket)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trade_path_reviews_v2 (
                        account_login INTEGER NOT NULL,
                        account_server TEXT NOT NULL,
                        position_id INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        message TEXT NOT NULL,
                        tick_count INTEGER NOT NULL,
                        mfe_r REAL,
                        mae_r REAL,
                        mfe_time_seconds INTEGER,
                        mae_time_seconds INTEGER,
                        actual_net_r REAL,
                        alternatives_json TEXT NOT NULL,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (account_login, account_server, position_id)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trade_reflections_v2 (
                        account_login INTEGER NOT NULL,
                        account_server TEXT NOT NULL,
                        position_id INTEGER NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        strategy_id TEXT NOT NULL,
                        strategy_version TEXT NOT NULL,
                        session TEXT NOT NULL,
                        market_regime TEXT NOT NULL,
                        high_impact_event INTEGER NOT NULL,
                        net_pnl REAL NOT NULL,
                        actual_net_r REAL,
                        closed_at INTEGER NOT NULL,
                        reflection TEXT NOT NULL,
                        PRIMARY KEY (account_login, account_server, position_id)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS trade_reflections_v2_memory_lookup
                    ON trade_reflections_v2(
                        account_login, account_server, symbol, strategy_id, side,
                        market_regime, session, high_impact_event, closed_at DESC
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_journal_notes (
                        journal_date TEXT PRIMARY KEY,
                        note TEXT NOT NULL,
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS journal_events_timestamp "
                    "ON journal_events(timestamp DESC, id DESC)"
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS trade_reflections_memory_lookup
                    ON trade_reflections(
                        account_login, symbol, strategy_id, side, market_regime,
                        session, high_impact_event, closed_at DESC
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS journal_metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    "INSERT OR IGNORE INTO journal_metadata(key, value) VALUES (?, ?)",
                    ("journal_id", str(uuid.uuid4())),
                )

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        if self._read_only:
            uri = f"file:{self.path}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5)
        else:
            connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.execute("PRAGMA busy_timeout = 5000")
            if self._read_only:
                yield connection
            else:
                with connection:
                    yield connection
        finally:
            connection.close()

    def _require_write_mode(self) -> None:
        if self._read_only:
            raise RuntimeError(
                "This journal was opened read-only; write operations are not permitted."
            )

    @staticmethod
    def _validate_account_identity(account_login: int, account_server: str) -> None:
        if (
            isinstance(account_login, bool)
            or not isinstance(account_login, int)
            or account_login <= 0
        ):
            raise ValueError("A positive verified MT5 account login is required.")
        if not isinstance(account_server, str) or not account_server.strip():
            raise ValueError("A non-empty verified MT5 account server is required.")

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone() is not None

    def record_decision(
        self,
        *,
        symbol: str,
        side: str,
        signal: str,
        challenge: str,
        action: str,
        details: str,
    ) -> None:
        self._require_write_mode()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO journal_events
                    (timestamp, kind, symbol, side, signal, challenge, action, details)
                    VALUES (?, 'decision', ?, ?, ?, ?, ?, ?)
                """,
                (int(time.time()), symbol, side, signal, challenge, action, details),
            )

    def record_signal_log(
        self,
        *,
        symbol: str,
        timestamp: int,
        signal: str,
        reason: str,
        action: str,
    ) -> None:
        """Write a per-cycle signal log row only when (signal, reason) changes."""
        self._require_write_mode()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO journal_events
                    (timestamp, kind, symbol, side, signal, challenge, action, details)
                VALUES (?, 'signal_log', ?, '', ?, ?, ?, ?)
                """,
                (timestamp, symbol, signal, reason, action, ""),
            )

    def record_deals(
        self, deals: Sequence[DemoDeal], *, account_server: str | None = None
    ) -> int:
        """Persist deals without guessing the identity of unscoped history.

        A repeated ticket with incomplete identity is ambiguous, not a safe
        duplicate: reject the entire batch rather than discard or repeat it.
        """
        self._require_write_mode()
        if account_server is not None and (
            not isinstance(account_server, str) or not account_server.strip()
        ):
            raise ValueError("A non-empty MT5 account server is required.")
        inserted = 0
        with self._connect() as connection:
            # Serialize the ambiguity check and inserts across journal writers.
            connection.execute("BEGIN IMMEDIATE")
            for deal in deals:
                server = account_server if account_server is not None else deal.account_server
                if server is not None and (
                    not isinstance(server, str) or not server.strip()
                ):
                    raise ValueError("A non-empty MT5 account server is required.")
                if account_server is not None and deal.account_server not in (None, account_server):
                    raise ValueError("Deal server does not match the verified account server.")
                login = deal.account_login
                login_known = isinstance(login, int) and not isinstance(login, bool) and login > 0
                if isinstance(deal.ticket, bool) or not isinstance(deal.ticket, int) or deal.ticket <= 0:
                    raise ValueError("A deal requires a valid positive ticket.")
                overlap = connection.execute(
                    """SELECT 1 FROM journal_events
                       WHERE kind = 'deal' AND ticket = ?
                         AND (account_login = ? OR account_login IS NULL
                              OR account_login <= 0 OR ? = 0)
                         AND (account_server = ? OR account_server IS NULL OR ? IS NULL)
                         AND (? = 0 OR ? IS NULL OR account_login IS NULL
                              OR account_login <= 0 OR account_server IS NULL)
                       LIMIT 1""",
                    (deal.ticket, login if login_known else -1, int(login_known),
                     server, server, int(login_known), server),
                ).fetchone()
                if overlap is not None:
                    raise RuntimeError(
                        "Ambiguous unscoped deal ticket; reconcile account identity before recording."
                    )
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO journal_events
                        (timestamp, timestamp_msc, kind, symbol, side, ticket, price, volume, pnl,
                         signal, challenge, action, details, order_ticket, position_id,
                         account_login, account_server)
                    VALUES (?, ?, 'deal', ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        deal.timestamp // 1000,
                        deal.timestamp,
                        deal.symbol,
                        deal.side,
                        deal.ticket,
                        deal.price,
                        deal.volume,
                        deal.profit + deal.commission + deal.swap + deal.fee,
                        f"MT5 deal {deal.entry}",
                        (
                            f"Position {deal.position_id}; reason {deal.reason}; "
                            f"profit {deal.profit:+.2f}, commission {deal.commission:+.2f}, "
                            f"swap {deal.swap:+.2f}, fee {deal.fee:+.2f}."
                        ),
                        deal.order_ticket,
                        deal.position_id,
                        login if login_known else -1,
                        server,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def record_trade_context(
        self,
        *,
        account_login: int,
        account_server: str,
        order_ticket: int,
        symbol: str,
        side: str,
        context: dict[str, object],
        timestamp: int | None = None,
    ) -> None:
        self._validate_account_identity(account_login, account_server)
        self._require_write_mode()
        if isinstance(order_ticket, bool) or not isinstance(order_ticket, int) or order_ticket <= 0:
            raise ValueError("A valid MT5 entry order ticket is required.")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("Trade context requires a symbol.")
        if side not in {"BUY", "SELL"}:
            raise ValueError("Trade context side must be BUY or SELL.")
        if not isinstance(context, dict):
            raise ValueError("Trade context must be a JSON-compatible object.")
        context_json = json.dumps(context, ensure_ascii=False, sort_keys=True, allow_nan=False)
        if timestamp is not None and (isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0):
            raise ValueError("Trade context timestamp must be a non-negative integer.")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO trade_contexts_v2
                    (account_login, account_server, order_ticket, symbol, side, timestamp, context_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_login, account_server, order_ticket) DO UPDATE SET
                    symbol = excluded.symbol,
                    side = excluded.side,
                    timestamp = excluded.timestamp,
                    context_json = excluded.context_json
                """,
                (account_login, account_server, order_ticket, symbol, side,
                 int(time.time()) if timestamp is None else timestamp, context_json),
            )

    def account_logins(self) -> list[tuple[int, str]]:
        """List only fully identified accounts; omit all legacy/unscoped rows."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT account_login, account_server
                FROM journal_events
                WHERE kind = 'deal'
                  AND account_login > 0
                  AND account_server IS NOT NULL
                  AND length(trim(account_server)) > 0
                ORDER BY account_login, account_server
                """
            ).fetchall()
        return [(int(login), str(server)) for login, server in rows]

    def learning_report(
        self,
        limit: int = 25,
        *,
        account_login: int,
        account_server: str,
    ) -> TradeLearningReport:
        self._validate_account_identity(account_login, account_server)
        if not 1 <= limit <= 100:
            raise ValueError("Learning report limit must be between 1 and 100.")
        with self._connect() as connection:
            groups = connection.execute(
                """
                SELECT p.position_id, p.symbol,
                       p.account_login,
                       MIN(CASE WHEN action = 'MT5 deal IN' THEN side END),
                       MIN(CASE WHEN action = 'MT5 deal IN' THEN timestamp END),
                       MAX(timestamp),
                       SUM(pnl),
                       SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END),
                       SUM(CASE WHEN action IN
                           ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                           THEN volume ELSE 0 END),
                       GROUP_CONCAT(DISTINCT CASE
                           WHEN action IN
                           ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                           THEN substr(details, instr(details, 'reason ') + 7,
                               instr(details, '; profit') - instr(details, 'reason ') - 7)
                       END),
                       MIN(CASE WHEN action = 'MT5 deal IN' THEN order_ticket END),
                       SUM(CASE WHEN action = 'MT5 deal IN' THEN price * volume ELSE 0 END)
                           / NULLIF(SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END), 0),
                       SUM(CASE WHEN action IN
                           ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                           THEN price * volume ELSE 0 END)
                           / NULLIF(SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN volume ELSE 0 END), 0)
                FROM journal_events p
                WHERE p.kind = 'deal' AND p.position_id IS NOT NULL AND p.position_id > 0
                  AND p.account_login = ? AND p.account_server = ?
                GROUP BY p.account_login, p.account_server, p.position_id, p.symbol
                HAVING SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END) > 0
                   AND SUM(CASE WHEN action IN
                       ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                       THEN volume ELSE 0 END)
                       >= SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END) - 0.00000001
                ORDER BY MAX(p.timestamp) DESC
                """,
                (account_login, account_server),
            ).fetchall()
            contexts: dict[tuple[int, str, int], str] = {}
            path_reviews: dict[tuple[int, str, int], tuple[object, ...]] = {}
            if self._table_exists(connection, "trade_contexts_v2"):
                contexts = {
                    (int(login), str(server), int(ticket)): str(context_json)
                    for login, server, ticket, context_json in connection.execute(
                        """
                        SELECT account_login, account_server, order_ticket, context_json
                        FROM trade_contexts_v2
                        WHERE account_login = ? AND account_server = ?
                        """,
                        (account_login, account_server),
                    ).fetchall()
                }
            if self._table_exists(connection, "trade_path_reviews_v2"):
                path_reviews = {
                    (int(login), str(server), int(position_id)): tuple(values)
                    for login, server, position_id, *values in connection.execute(
                        """
                        SELECT account_login, account_server, position_id, status, message,
                               tick_count, mfe_r, mae_r, mfe_time_seconds, mae_time_seconds,
                               actual_net_r, alternatives_json
                        FROM trade_path_reviews_v2
                        WHERE account_login = ? AND account_server = ?
                        """,
                        (account_login, account_server),
                    ).fetchall()
                }

        reviews = tuple(
            CompletedTradeReview(
                account_login=int(row[2]) if row[2] is not None else None,
                position_id=int(row[0]),
                symbol=str(row[1]),
                side=str(row[3] or "UNKNOWN"),
                opened_at=int(row[4] or 0),
                closed_at=int(row[5] or 0),
                net_pnl=float(row[6] or 0),
                exit_reasons=str(row[9] or "Exit reason unavailable"),
                decision_context=(
                    contexts.get((int(row[2]), account_server, int(row[10] or 0)), "")
                    if row[2] is not None
                    else ""
                ),
                actual_net_r=(
                    path_reviews[(int(row[2]), account_server, int(row[0]))][7]
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else None
                ),
                path_status=(
                    str(path_reviews[(int(row[2]), account_server, int(row[0]))][0])
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else "UNAVAILABLE"
                ),
                path_message=(
                    str(path_reviews[(int(row[2]), account_server, int(row[0]))][1])
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else "Tick-path analysis is unavailable until path-review storage is server-scoped."
                ),
                tick_count=(
                    int(path_reviews[(int(row[2]), account_server, int(row[0]))][2])
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else 0
                ),
                mfe_r=(
                    path_reviews[(int(row[2]), account_server, int(row[0]))][3]
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else None
                ),
                mae_r=(
                    path_reviews[(int(row[2]), account_server, int(row[0]))][4]
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else None
                ),
                mfe_time_seconds=(
                    path_reviews[(int(row[2]), account_server, int(row[0]))][5]
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else None
                ),
                mae_time_seconds=(
                    path_reviews[(int(row[2]), account_server, int(row[0]))][6]
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else None
                ),
                alternatives_json=(
                    str(path_reviews[(int(row[2]), account_server, int(row[0]))][8])
                    if row[2] is not None
                    and (int(row[2]), account_server, int(row[0])) in path_reviews
                    else "[]"
                ),
                account_server=account_server,
            )
            for row in groups
        )
        pattern_totals: dict[tuple[str, str], list[float]] = {}
        for trade in reviews:
            totals = pattern_totals.setdefault(
                (trade.symbol, trade.side),
                [0.0, 0.0, 0.0, 0.0],
            )
            totals[0] += 1
            totals[1] += trade.net_pnl > 0
            totals[2] += trade.net_pnl < 0
            totals[3] += trade.net_pnl
        patterns = tuple(
            TradePattern(
                symbol=symbol,
                side=side,
                trades=int(totals[0]),
                wins=int(totals[1]),
                losses=int(totals[2]),
                net_pnl=totals[3],
                average_pnl=totals[3] / totals[0],
            )
            for (symbol, side), totals in sorted(
                pattern_totals.items(),
                key=lambda item: item[1][3] / item[1][0],
                reverse=True,
            )
        )
        wins = sum(trade.net_pnl > 0 for trade in reviews)
        losses = sum(trade.net_pnl < 0 for trade in reviews)
        return TradeLearningReport(
            completed_trades=len(reviews),
            wins=wins,
            losses=losses,
            breakeven=len(reviews) - wins - losses,
            net_pnl=sum(trade.net_pnl for trade in reviews),
            patterns=patterns,
            recent_trades=reviews[:limit],
        )

    def reflect_completed_trades(
        self, *, account_login: int, account_server: str
    ) -> int:
        self._validate_account_identity(account_login, account_server)
        self._require_write_mode()
        report = self.learning_report(
            limit=100, account_login=account_login, account_server=account_server
        )
        reflected = 0
        with self._connect() as connection:
            for trade in report.recent_trades:
                try:
                    context = json.loads(trade.decision_context)
                except (json.JSONDecodeError, TypeError):
                    context = {}
                if not isinstance(context, dict):
                    context = {}
                strategy_id = context.get("strategy_id")
                strategy_version = context.get("strategy_version")
                session = context.get("session")
                market_regime = context.get("market_regime")
                high_impact_event = context.get("high_impact_event") is True
                strategy_id = strategy_id if isinstance(strategy_id, str) else ""
                strategy_version = strategy_version if isinstance(strategy_version, str) else ""
                session = session if isinstance(session, str) else ""
                market_regime = market_regime if isinstance(market_regime, str) else ""
                outcome = "positive" if trade.net_pnl > 0 else "negative" if trade.net_pnl < 0 else "breakeven"
                details = [f"Observed {outcome} net P/L {trade.net_pnl:+.2f}", f"exit reason: {trade.exit_reasons}"]
                if strategy_id:
                    details.append(f"strategy: {strategy_id}")
                if trade.actual_net_r is not None:
                    details.append(f"realized result: {trade.actual_net_r:+.2f}R")
                rationale = context.get("rationale")
                if isinstance(rationale, str) and rationale:
                    details.append(f"entry rationale: {rationale}")
                challenge_reasons = context.get("challenge_reasons")
                if isinstance(challenge_reasons, (list, tuple)):
                    notes = [item for item in challenge_reasons if isinstance(item, str) and item]
                    if notes:
                        details.append("entry challenge notes: " + ", ".join(notes))
                if high_impact_event:
                    event_names = context.get("relevant_high_impact_events")
                    names = [item for item in event_names if isinstance(item, str) and item] if isinstance(event_names, (list, tuple)) else []
                    details.append("relevant high-impact events: " + ", ".join(names) if names else "entry context included a relevant high-impact event")
                committee = context.get("agent_committee")
                if isinstance(committee, str) and committee:
                    details.append(f"committee review: {committee}")
                if session or market_regime:
                    details.append(f"market tags: session={session or 'unknown'}, regime={market_regime or 'unknown'}")
                if trade.mfe_r is not None and trade.mae_r is not None:
                    details.append(f"observed path MFE {trade.mfe_r:+.2f}R / MAE {trade.mae_r:+.2f}R")
                reflection = "; ".join(details) + ". Observation only; a single trade does not establish causation."
                cursor = connection.execute(
                    """
                    INSERT INTO trade_reflections_v2
                        (account_login, account_server, position_id, symbol, side, strategy_id,
                         strategy_version, session, market_regime, high_impact_event, net_pnl,
                         actual_net_r, closed_at, reflection)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_login, account_server, position_id) DO UPDATE SET
                        symbol = excluded.symbol,
                        side = excluded.side,
                        strategy_id = excluded.strategy_id,
                        strategy_version = excluded.strategy_version,
                        session = excluded.session,
                        market_regime = excluded.market_regime,
                        high_impact_event = excluded.high_impact_event,
                        net_pnl = excluded.net_pnl,
                        actual_net_r = COALESCE(excluded.actual_net_r, trade_reflections_v2.actual_net_r),
                        closed_at = excluded.closed_at,
                        reflection = excluded.reflection
                    WHERE symbol IS NOT excluded.symbol OR side IS NOT excluded.side
                       OR strategy_id IS NOT excluded.strategy_id
                       OR strategy_version IS NOT excluded.strategy_version
                       OR session IS NOT excluded.session
                       OR market_regime IS NOT excluded.market_regime
                       OR high_impact_event IS NOT excluded.high_impact_event
                       OR net_pnl IS NOT excluded.net_pnl
                       OR actual_net_r IS NOT COALESCE(excluded.actual_net_r, trade_reflections_v2.actual_net_r)
                       OR closed_at IS NOT excluded.closed_at
                       OR reflection IS NOT excluded.reflection
                    """,
                    (account_login, account_server, trade.position_id, trade.symbol, trade.side,
                     strategy_id, strategy_version, session, market_regime, int(high_impact_event),
                     trade.net_pnl, trade.actual_net_r, trade.closed_at, reflection),
                )
                reflected += cursor.rowcount > 0
        return reflected

    def review_trade_memory(
        self,
        *,
        account_login: int,
        account_server: str,
        symbol: str,
        side: str,
        strategy_id: str,
        strategy_version: str,
        session: str,
        market_regime: str,
        high_impact_event: bool,
        limit: int = 10,
    ) -> TradeMemoryReview:
        self._validate_account_identity(account_login, account_server)
        if not symbol or side not in {"BUY", "SELL"} or not strategy_id:
            raise ValueError("Memory lookup requires a symbol, strategy, and directional signal.")
        if not 1 <= limit <= 20:
            raise ValueError("Memory lookup limit must be between 1 and 20.")
        if not market_regime:
            return TradeMemoryReview()
        with self._connect() as connection:
            if not self._table_exists(connection, "trade_reflections_v2"):
                return TradeMemoryReview()
            rows = connection.execute(
                """
                SELECT actual_net_r, net_pnl, session, high_impact_event, reflection
                FROM trade_reflections_v2
                WHERE account_login = ? AND account_server = ?
                  AND symbol = ? AND side = ? AND strategy_id = ?
                  AND strategy_version = ? AND market_regime = ?
                ORDER BY (session = ?) DESC, (high_impact_event = ?) DESC, closed_at DESC
                LIMIT ?
                """,
                (account_login, account_server, symbol, side, strategy_id,
                 strategy_version, market_regime, session, int(high_impact_event), limit),
            ).fetchall()
        scored = [float(row[0]) for row in rows if row[0] is not None and math.isfinite(float(row[0]))]
        if not scored:
            if not rows:
                return TradeMemoryReview()
            return TradeMemoryReview(similar_positions=len(rows), message=(
                f"Found {len(rows)} similar completed setup(s), but none have "
                "a verified net-R result; memory remains advisory."
            ))
        losses = sum(value < 0 for value in scored)
        wins = sum(value > 0 for value in scored)
        net_r = sum(scored)
        average_net_r = net_r / len(scored)
        blocks_entry = len(scored) >= 5 and losses / len(scored) >= 0.8 and net_r < 0
        verdict = (
            "Memory critic veto: at least five same-pair, same-strategy, same-side "
            "and same-regime outcomes show >=80% losses and negative total R."
            if blocks_entry else "Memory is advisory; the evidence threshold for a veto was not met."
        )
        return TradeMemoryReview(
            similar_positions=len(rows), scored_positions=len(scored), wins=wins, losses=losses,
            net_r=net_r, average_net_r=average_net_r, blocks_entry=blocks_entry,
            message=(f"{len(scored)} scored similar setup(s): {wins} wins / {losses} losses, "
                     f"net {net_r:+.2f}R, average {average_net_r:+.2f}R. {verdict}"),
        )

    def recent_trade_reflections(
        self,
        limit: int = 20,
        *,
        account_login: int,
        account_server: str,
    ) -> tuple[TradeReflection, ...]:
        self._validate_account_identity(account_login, account_server)
        if not 1 <= limit <= 100:
            raise ValueError("Trade-reflection limit must be between 1 and 100.")
        with self._connect() as connection:
            if not self._table_exists(connection, "trade_reflections_v2"):
                return ()
            rows = connection.execute(
                """
                SELECT account_login, account_server, position_id, symbol, side, strategy_id,
                       session, market_regime, high_impact_event, net_pnl, actual_net_r,
                       closed_at, reflection
                FROM trade_reflections_v2
                WHERE account_login = ? AND account_server = ?
                ORDER BY closed_at DESC
                LIMIT ?
                """,
                (account_login, account_server, limit),
            ).fetchall()
        return tuple(
            TradeReflection(
                account_login=int(row[0]), account_server=str(row[1]), position_id=int(row[2]),
                symbol=str(row[3]), side=str(row[4]), strategy_id=str(row[5]), session=str(row[6]),
                market_regime=str(row[7]), high_impact_event=bool(row[8]), net_pnl=float(row[9]),
                actual_net_r=float(row[10]) if row[10] is not None else None,
                closed_at=int(row[11]), reflection=str(row[12]),
            ) for row in rows
        )

    def pending_path_reviews(
        self,
        *,
        account_login: int,
        account_server: str,
        limit: int = 5,
        retry_after_seconds: int = 6 * 60 * 60,
    ) -> tuple[TradePathCandidate, ...]:
        self._validate_account_identity(account_login, account_server)
        if not 1 <= limit <= 20 or retry_after_seconds < 0:
            raise ValueError("Trade-path review batch or retry interval is invalid.")
        retry_before = int(time.time()) - retry_after_seconds
        with self._connect() as connection:
            has_reviews = self._table_exists(connection, "trade_path_reviews_v2")
            review_filter = """AND NOT EXISTS (
                    SELECT 1 FROM trade_path_reviews_v2 review
                    WHERE review.account_login = p.account_login
                      AND review.account_server = p.account_server
                      AND review.position_id = p.position_id
                      AND (review.status = 'COMPLETE' OR review.updated_at > ?)
                )""" if has_reviews else ""
            params: tuple[object, ...] = (account_login, account_server, retry_before, limit) if has_reviews else (account_login, account_server, limit)
            rows = connection.execute(
                f"""
                SELECT p.position_id, p.symbol,
                       MIN(CASE WHEN p.action = 'MT5 deal IN' THEN p.side END),
                       MIN(CASE WHEN p.action = 'MT5 deal IN' THEN p.timestamp_msc END),
                       MAX(p.timestamp_msc), SUM(p.pnl),
                       SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END),
                       SUM(CASE WHEN p.action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT') THEN p.volume ELSE 0 END),
                       MIN(CASE WHEN p.action = 'MT5 deal IN' THEN p.order_ticket END),
                       SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.price * p.volume ELSE 0 END)
                           / NULLIF(SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END), 0)
                FROM journal_events p
                WHERE p.kind = 'deal' AND p.account_login = ? AND p.account_server = ?
                  AND p.position_id IS NOT NULL AND p.position_id > 0
                GROUP BY p.account_login, p.account_server, p.position_id, p.symbol
                HAVING SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END) > 0
                   AND SUM(CASE WHEN p.action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT') THEN p.volume ELSE 0 END)
                       >= SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END) - 0.00000001
                {review_filter}
                ORDER BY MAX(p.timestamp) DESC LIMIT ?
                """,
                params,
            ).fetchall()
            contexts: dict[int, str] = {}
            if self._table_exists(connection, "trade_contexts_v2"):
                contexts = {
                    int(ticket): str(context_json)
                    for ticket, context_json in connection.execute(
                        """SELECT order_ticket, context_json FROM trade_contexts_v2
                           WHERE account_login = ? AND account_server = ?""",
                        (account_login, account_server),
                    ).fetchall()
                }
        candidates = []
        for row in rows:
            try:
                context = json.loads(contexts.get(int(row[8] or 0), "{}"))
            except (json.JSONDecodeError, TypeError):
                context = {}
            if not isinstance(context, dict):
                context = {}
            raw_stop_distance = context.get("stop_distance")
            stop_distance = float(raw_stop_distance) if isinstance(raw_stop_distance, (int, float)) and not isinstance(raw_stop_distance, bool) and math.isfinite(raw_stop_distance) and raw_stop_distance > 0 else None
            entry_volume = float(row[6] or 0)
            raw_tick_size, raw_tick_value = context.get("tick_size"), context.get("tick_value")
            risk_cash = None
            if stop_distance is not None and isinstance(raw_tick_size, (int, float)) and not isinstance(raw_tick_size, bool) and isinstance(raw_tick_value, (int, float)) and not isinstance(raw_tick_value, bool) and math.isfinite(raw_tick_size) and math.isfinite(raw_tick_value) and raw_tick_size > 0 and raw_tick_value > 0:
                risk_cash = stop_distance / raw_tick_size * raw_tick_value * entry_volume
                if not math.isfinite(risk_cash) or risk_cash <= 0:
                    risk_cash = None
            if row[1] is None or row[2] not in {"BUY", "SELL"} or row[3] is None or row[4] is None or row[9] is None:
                continue
            candidates.append(TradePathCandidate(
                account_login=account_login, account_server=account_server,
                position_id=int(row[0]), symbol=str(row[1]), side=str(row[2]),
                opened_at_msc=int(row[3]), closed_at_msc=int(row[4]), entry_price=float(row[9]),
                stop_distance=stop_distance, net_pnl=float(row[5] or 0), risk_cash=risk_cash,
            ))
        return tuple(candidates)

    def record_path_review(
        self,
        *,
        account_login: int,
        account_server: str,
        position_id: int,
        metrics: TradePathMetrics,
        actual_net_r: float | None,
    ) -> None:
        self._validate_account_identity(account_login, account_server)
        self._require_write_mode()
        if isinstance(position_id, bool) or not isinstance(position_id, int) or position_id <= 0:
            raise ValueError("A valid MT5 position ID is required.")
        if actual_net_r is not None and (isinstance(actual_net_r, bool) or not isinstance(actual_net_r, (int, float)) or not math.isfinite(actual_net_r)):
            raise ValueError("Actual net R must be finite or None.")
        alternatives = [
            {"name": item.name, "gross_r": item.gross_r, "exit_reason": item.exit_reason}
            for item in metrics.alternatives
        ]
        alternatives_json = json.dumps(alternatives, ensure_ascii=False, allow_nan=False)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO trade_path_reviews_v2
                    (account_login, account_server, position_id, status, message, tick_count,
                     mfe_r, mae_r, mfe_time_seconds, mae_time_seconds, actual_net_r,
                     alternatives_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_login, account_server, position_id) DO UPDATE SET
                    status = excluded.status, message = excluded.message, tick_count = excluded.tick_count,
                    mfe_r = excluded.mfe_r, mae_r = excluded.mae_r,
                    mfe_time_seconds = excluded.mfe_time_seconds, mae_time_seconds = excluded.mae_time_seconds,
                    actual_net_r = excluded.actual_net_r, alternatives_json = excluded.alternatives_json,
                    updated_at = excluded.updated_at
                """,
                (account_login, account_server, position_id, metrics.status, metrics.message,
                 metrics.tick_count, metrics.mfe_r, metrics.mae_r, metrics.mfe_time_seconds,
                 metrics.mae_time_seconds, actual_net_r, alternatives_json, int(time.time())),
            )

    def recent(self, limit: int = 300) -> tuple[JournalEntry, ...]:
        if not 1 <= limit <= 1000:
            raise ValueError("Journal row limit must be between 1 and 1,000.")
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT timestamp, kind, symbol, side, price, volume, pnl, signal,
                       challenge, action, details
                FROM journal_events
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return tuple(JournalEntry(*row) for row in rows)

    def recent_deals_for_account(
        self,
        *,
        account_login: int,
        account_server: str,
        since_timestamp: int = 0,
        limit: int = 100,
    ) -> tuple[JournalEntry, ...]:
        self._validate_account_identity(account_login, account_server)
        if since_timestamp < 0:
            raise ValueError("The deal-history start time cannot be negative.")
        if not 1 <= limit <= 1000:
            raise ValueError("Journal row limit must be between 1 and 1,000.")
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT timestamp, kind, symbol, side, price, volume, pnl, signal,
                       challenge, action, details
                FROM journal_events
                WHERE kind = 'deal'
                  AND account_login = ? AND account_server = ?
                  AND timestamp >= ?
                  AND action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                (account_login, account_server, since_timestamp, limit),
            ).fetchall()
        return tuple(JournalEntry(*row) for row in rows)

    @staticmethod
    def _validated_journal_date(journal_date: str) -> date:
        try:
            parsed = date.fromisoformat(journal_date)
        except (TypeError, ValueError) as error:
            raise ValueError("Journal date must use YYYY-MM-DD format.") from error
        if parsed.isoformat() != journal_date:
            raise ValueError("Journal date must use YYYY-MM-DD format.")
        return parsed

    def daily_note(self, journal_date: str) -> str:
        self._validated_journal_date(journal_date)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT note FROM daily_journal_notes WHERE journal_date = ?",
                (journal_date,),
            ).fetchone()
        return str(row[0]) if row else ""

    def save_daily_note(self, journal_date: str, note: str) -> None:
        self._require_write_mode()
        self._validated_journal_date(journal_date)
        if not isinstance(note, str):
            raise ValueError("Journal note must be text.")
        if len(note) > 20_000:
            raise ValueError("Journal note must be 20,000 characters or fewer.")
        with self._connect() as connection:
            if not note.strip():
                connection.execute(
                    "DELETE FROM daily_journal_notes WHERE journal_date = ?",
                    (journal_date,),
                )
                return
            connection.execute(
                """
                INSERT INTO daily_journal_notes (journal_date, note, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(journal_date) DO UPDATE SET
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (journal_date, note, int(time.time())),
            )

    def daily_pnl_for_month(
        self,
        year: int,
        month: int,
        *,
        account_login: int,
        account_server: str,
    ) -> dict[int, float]:
        self._validate_account_identity(account_login, account_server)
        try:
            month_start = datetime(year, month, 1, tzinfo=timezone.utc)
        except ValueError as error:
            raise ValueError("A valid calendar year and month are required.") from error
        if month == 12:
            next_month = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            next_month = datetime(year, month + 1, 1, tzinfo=timezone.utc)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT date(timestamp, 'unixepoch'), COALESCE(SUM(pnl), 0)
                FROM journal_events
                WHERE kind = 'deal'
                  AND account_login = ? AND account_server = ?
                  AND action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                  AND timestamp >= ?
                  AND timestamp < ?
                GROUP BY date(timestamp, 'unixepoch')
                """,
                (
                    account_login,
                    account_server,
                    int(month_start.timestamp()),
                    int(next_month.timestamp()),
                ),
            ).fetchall()
        return {int(str(day).rsplit("-", 1)[1]): float(pnl) for day, pnl in rows}

    def summary(
        self,
        day_start_timestamp: int,
        *,
        account_login: int,
        account_server: str,
    ) -> JournalSummary:
        self._validate_account_identity(account_login, account_server)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN timestamp >= ? THEN pnl ELSE 0 END), 0),
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(pnl), 0),
                    COALESCE(AVG(pnl), 0)
                FROM journal_events
                WHERE kind = 'deal'
                  AND account_login = ? AND account_server = ?
                  AND action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                """,
                (day_start_timestamp, account_login, account_server),
            ).fetchone()
            positions = connection.execute(
                """
                WITH position_totals AS (
                    SELECT account_login, position_id, symbol,
                           SUM(pnl) AS net_pnl,
                           SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END)
                               AS entry_volume,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN volume ELSE 0 END) AS exit_volume
                    FROM journal_events
                    WHERE kind = 'deal' AND position_id IS NOT NULL AND position_id > 0
                      AND account_login = ? AND account_server = ?
                    GROUP BY account_login, account_server, position_id, symbol
                )
                SELECT COUNT(*),
                       COALESCE(SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END), 0)
                FROM position_totals
                WHERE entry_volume > 0
                  AND exit_volume >= entry_volume - 0.00000001
                """,
                (account_login, account_server),
            ).fetchone()
        if row is None:
            raise RuntimeError("Could not calculate the trade journal summary.")
        if positions is None:
            raise RuntimeError("Could not calculate completed-position performance.")
        return JournalSummary(
            today_net=float(row[0]),
            closed_deals=int(row[1]),
            positive_deals=int(row[2]),
            closed_positions=int(positions[0]),
            positive_positions=int(positions[1]),
            total_net=float(row[3]),
            average_net=float(row[4]),
        )

    @staticmethod
    def _assert_loss_history_identity_known(
        connection: sqlite3.Connection, account_login: int, account_server: str
    ) -> None:
        """Fail closed if a deal may belong to this account but is not fully scoped.

        Legacy rows can contain NULL, non-integer, or non-positive logins and
        NULL/blank/non-text servers. A bad login paired with this server is
        potentially relevant; a bad server paired with this login is too. If
        both identity parts are invalid, the row is ambiguous for every scope.
        Fully valid identities for other accounts/servers do not block this one.
        """
        unknown = connection.execute(
            """
            SELECT 1 FROM journal_events
            WHERE kind = 'deal'
              AND (
                    (
                        (typeof(account_login) != 'integer' OR account_login <= 0)
                        AND (
                            typeof(account_server) != 'text'
                            OR length(trim(account_server)) = 0
                            OR trim(account_server) = trim(?)
                        )
                    )
                    OR (
                        account_login = ?
                        AND (
                            typeof(account_server) != 'text'
                            OR length(trim(account_server)) = 0
                        )
                    )
              )
            LIMIT 1
            """,
            (account_server, account_login),
        ).fetchone()
        if unknown is not None:
            raise RuntimeError(
                "Unscoped deal history has incomplete account identity; attribution is unknown and loss-streak safety is blocked."
            )

    def consecutive_losses(
        self, account_login: int, account_server: str, limit: int = 3
    ) -> int:
        if isinstance(account_login, bool) or not isinstance(account_login, int) or account_login <= 0:
            raise ValueError("A valid MT5 account login is required.")
        if not isinstance(account_server, str) or not account_server.strip():
            raise ValueError("A verified MT5 account server is required.")
        if not 1 <= limit <= 100:
            raise ValueError("Loss-streak lookback must be between 1 and 100 positions.")
        with self._connect() as connection:
            self._assert_loss_history_identity_known(
                connection, account_login, account_server
            )
            rows = connection.execute(
                """
                WITH position_totals AS (
                    SELECT position_id, symbol,
                           SUM(pnl) AS net_pnl,
                           SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END)
                               AS entry_volume,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN volume ELSE 0 END) AS exit_volume,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN COALESCE(timestamp_msc, timestamp * 1000) END) AS closed_at_msc,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN id END) AS last_close_event_id
                    FROM journal_events
                    WHERE kind = 'deal'
                      AND account_login = ?
                      AND account_server = ?
                      AND position_id IS NOT NULL
                      AND position_id > 0
                    GROUP BY position_id, symbol
                    HAVING entry_volume > 0
                       AND exit_volume >= entry_volume - 0.00000001
                )
                SELECT net_pnl
                FROM position_totals
                ORDER BY closed_at_msc DESC, last_close_event_id DESC, position_id DESC
                LIMIT ?
                """,
                (account_login, account_server, limit),
            ).fetchall()
        streak = 0
        for (net_pnl,) in rows:
            if float(net_pnl) >= 0:
                break
            streak += 1
        return streak

    def loss_streak_watermark(self, account_login: int, account_server: str) -> dict[str, int | str]:
        """Return the durable journal/event fence and reset-time cutoff."""
        if isinstance(account_login, bool) or not isinstance(account_login, int) or account_login <= 0:
            raise ValueError("A valid MT5 account login is required.")
        if not isinstance(account_server, str) or not account_server.strip():
            raise ValueError("A verified MT5 account server is required.")
        with self._connect() as connection:
            connection.execute("BEGIN")
            self._assert_loss_history_identity_known(
                connection, account_login, account_server
            )
            identity = connection.execute(
                "SELECT value FROM journal_metadata WHERE key = 'journal_id'"
            ).fetchone()
            maximum = connection.execute(
                "SELECT COALESCE(MAX(id), 0) FROM journal_events"
            ).fetchone()
            reset_at_msc = time.time_ns() // 1_000_000
        if (
            identity is None
            or not isinstance(identity[0], str)
            or not identity[0].strip()
        ):
            raise RuntimeError("Journal identity is unavailable; entries must remain blocked.")
        if maximum is None or isinstance(maximum[0], bool) or not isinstance(maximum[0], int):
            raise RuntimeError("Journal event watermark is unavailable; entries must remain blocked.")
        return {
            "account_login": account_login,
            "account_server": account_server,
            "journal_id": identity[0],
            "event_id": maximum[0],
            "reset_at_msc": reset_at_msc,
        }

    def consecutive_losses_after(
        self,
        account_login: int,
        account_server: str,
        watermark: dict[str, int | str],
        limit: int = 3,
    ) -> int:
        """Count consecutive closed-position losses after a reset event fence."""
        if isinstance(account_login, bool) or not isinstance(account_login, int) or account_login <= 0:
            raise ValueError("A valid MT5 account login is required.")
        if not isinstance(account_server, str) or not account_server.strip():
            raise ValueError("A verified MT5 account server is required.")
        if not 1 <= limit <= 100:
            raise ValueError("Loss-streak lookback must be between 1 and 100 positions.")
        if (watermark.get("account_login") != account_login
                or watermark.get("account_server") != account_server):
            raise ValueError("Loss-streak reset watermark belongs to another account identity.")
        journal_id = watermark.get("journal_id")
        event_id = watermark.get("event_id")
        reset_at_msc = watermark.get("reset_at_msc")
        if not isinstance(journal_id, str) or not journal_id.strip():
            raise ValueError("Loss-streak reset watermark has no journal identity.")
        if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id < 0:
            raise ValueError("Loss-streak reset watermark has an invalid event ID.")
        if (isinstance(reset_at_msc, bool) or not isinstance(reset_at_msc, int)
                or reset_at_msc <= 0):
            raise ValueError("Loss-streak reset watermark has an invalid reset time.")
        with self._connect() as connection:
            connection.execute("BEGIN")
            identity = connection.execute(
                "SELECT value FROM journal_metadata WHERE key = 'journal_id'"
            ).fetchone()
            maximum = connection.execute(
                "SELECT COALESCE(MAX(id), 0) FROM journal_events"
            ).fetchone()
            if identity is None or identity[0] != journal_id:
                raise RuntimeError("Trade journal changed since kill-switch reset.")
            if maximum is None or int(maximum[0]) < event_id:
                raise RuntimeError("Trade journal was reset or truncated since kill-switch reset.")
            self._assert_loss_history_identity_known(
                connection, account_login, account_server
            )
            boundary = connection.execute(
                """
                WITH position_totals AS (
                    SELECT position_id, symbol,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN pnl ELSE 0 END) AS net_pnl,
                           SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END)
                               AS entry_volume,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN volume ELSE 0 END) AS exit_volume,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN COALESCE(timestamp_msc, timestamp * 1000) END) AS closed_at_msc,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN id END) AS last_close_event_id
                    FROM journal_events
                    WHERE kind = 'deal'
                      AND account_login = ?
                      AND account_server = ?
                      AND position_id IS NOT NULL
                      AND position_id > 0
                    GROUP BY position_id, symbol
                    HAVING entry_volume > 0
                       AND exit_volume >= entry_volume - 0.00000001
                )
                SELECT 1 FROM position_totals
                WHERE last_close_event_id > ? AND closed_at_msc = ?
                LIMIT 1
                """,
                (account_login, account_server, event_id, reset_at_msc),
            ).fetchone()
            if boundary is not None:
                raise RuntimeError(
                    "A broker close shares the reset millisecond; loss-streak ordering is ambiguous."
                )
            incomplete = connection.execute(
                """
                WITH position_totals AS (
                    SELECT position_id, symbol,
                           SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END)
                               AS entry_volume,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN volume ELSE 0 END) AS exit_volume,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                                    AND COALESCE(timestamp_msc, timestamp * 1000) > ?
                               THEN 1 ELSE 0 END) AS has_post_reset_exit
                    FROM journal_events
                    WHERE kind = 'deal'
                      AND account_login = ?
                      AND account_server = ?
                      AND position_id IS NOT NULL
                      AND position_id > 0
                    GROUP BY position_id, symbol
                )
                SELECT 1 FROM position_totals
                WHERE has_post_reset_exit = 1
                  AND exit_volume > entry_volume + 0.00000001
                LIMIT 1
                """,
                (reset_at_msc, account_login, account_server),
            ).fetchone()
            if incomplete is not None:
                raise RuntimeError(
                    "Post-reset broker exits have incomplete entry history; "
                    "loss-streak ordering cannot be trusted."
                )
            unassigned_exit = connection.execute(
                """
                SELECT 1 FROM journal_events
                WHERE kind = 'deal'
                  AND account_login = ?
                  AND account_server = ?
                  AND action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                  AND COALESCE(timestamp_msc, timestamp * 1000) > ?
                  AND (position_id IS NULL OR position_id <= 0)
                LIMIT 1
                """,
                (account_login, account_server, reset_at_msc),
            ).fetchone()
            if unassigned_exit is not None:
                raise RuntimeError(
                    "Post-reset broker exit has no usable position ID; "
                    "loss-streak ordering cannot be trusted."
                )
            ambiguous_order = connection.execute(
                """
                WITH position_totals AS (
                    SELECT position_id, symbol,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN pnl ELSE 0 END) AS net_pnl,
                           SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END)
                               AS entry_volume,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN volume ELSE 0 END) AS exit_volume,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN COALESCE(timestamp_msc, timestamp * 1000) END) AS closed_at_msc,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN id END) AS last_close_event_id
                    FROM journal_events
                    WHERE kind = 'deal'
                      AND account_login = ?
                      AND account_server = ?
                      AND position_id IS NOT NULL
                      AND position_id > 0
                    GROUP BY position_id, symbol
                    HAVING entry_volume > 0
                       AND exit_volume >= entry_volume - 0.00000001
                       AND last_close_event_id > ?
                ), post_reset_positions AS (
                    SELECT position_id, closed_at_msc
                    FROM position_totals
                    WHERE closed_at_msc > ?
                )
                SELECT 1 FROM post_reset_positions
                GROUP BY closed_at_msc
                HAVING COUNT(*) > 1
                LIMIT 1
                """,
                (account_login, account_server, event_id, reset_at_msc),
            ).fetchone()
            if ambiguous_order is not None:
                raise RuntimeError(
                    "Multiple broker positions closed in the same millisecond; "
                    "loss-streak ordering is ambiguous."
                )
            rows = connection.execute(
                """
                WITH position_totals AS (
                    SELECT position_id, symbol,
                           SUM(pnl) AS net_pnl,
                           SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END)
                               AS entry_volume,
                           SUM(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN volume ELSE 0 END) AS exit_volume,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN COALESCE(timestamp_msc, timestamp * 1000) END) AS closed_at_msc,
                           MAX(CASE WHEN action IN
                               ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                               THEN id END) AS last_close_event_id
                    FROM journal_events
                    WHERE kind = 'deal'
                      AND account_login = ?
                      AND account_server = ?
                      AND position_id IS NOT NULL
                      AND position_id > 0
                    GROUP BY position_id, symbol
                    HAVING entry_volume > 0
                       AND exit_volume >= entry_volume - 0.00000001
                       AND last_close_event_id > ?
                )
                SELECT net_pnl
                FROM position_totals
                WHERE closed_at_msc > ?
                ORDER BY closed_at_msc DESC, last_close_event_id DESC, position_id DESC
                LIMIT ?
                """,
                (account_login, account_server, event_id, reset_at_msc, limit),
            ).fetchall()
        streak = 0
        for (net_pnl,) in rows:
            if float(net_pnl) >= 0:
                break
            streak += 1
        return streak

    def daily_net_history(
        self,
        days: int = 7,
        *,
        account_login: int,
        account_server: str,
        end_timestamp: int | None = None,
    ) -> tuple[tuple[int, float], ...]:
        self._validate_account_identity(account_login, account_server)
        if not 1 <= days <= 90:
            raise ValueError("Journal history must include between 1 and 90 days.")
        end_of_day = (int(time.time()) if end_timestamp is None else end_timestamp)
        end_of_day = end_of_day // 86400 * 86400
        first_day = end_of_day - (days - 1) * 86400
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT CAST(timestamp / 86400 AS INTEGER) * 86400, SUM(pnl)
                FROM journal_events
                WHERE kind = 'deal'
                  AND account_login = ? AND account_server = ?
                  AND action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                  AND timestamp >= ?
                  AND timestamp < ?
                GROUP BY CAST(timestamp / 86400 AS INTEGER)
                """,
                (account_login, account_server, first_day, end_of_day + 86400),
            ).fetchall()
        totals = {int(timestamp): float(net) for timestamp, net in rows}
        return tuple(
            (day_start, totals.get(day_start, 0.0))
            for day_start in range(first_day, end_of_day + 1, 86400)
        )
