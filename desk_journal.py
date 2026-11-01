from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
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


class DemoTradeJournal:
    def __init__(self, path: Path | None = None):
        self.path = JOURNAL_PATH if path is None else path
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
                    account_login INTEGER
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
                        account_login INTEGER
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO journal_events_rebuild
                        (id, timestamp, timestamp_msc, kind, symbol, side, ticket, price, volume,
                         pnl, signal, challenge, action, details, order_ticket,
                         position_id, account_login)
                    SELECT id, timestamp, timestamp_msc, kind, symbol, side, ticket, price, volume,
                           pnl, signal, challenge, action, details, order_ticket,
                           position_id, account_login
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
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS journal_events_account_ticket
                ON journal_events(account_login, ticket)
                WHERE kind = 'deal' AND ticket IS NOT NULL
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
                "CREATE INDEX IF NOT EXISTS journal_events_timestamp "
                "ON journal_events(timestamp DESC, id DESC)"
            )

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.execute("PRAGMA busy_timeout = 5000")
            with connection:
                yield connection
        finally:
            connection.close()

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
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO journal_events
                    (timestamp, kind, symbol, side, signal, challenge, action, details)
                VALUES (?, 'decision', ?, ?, ?, ?, ?, ?)
                """,
                (int(time.time()), symbol, side, signal, challenge, action, details),
            )

    def record_deals(self, deals: Sequence[DemoDeal]) -> int:
        inserted = 0
        with self._connect() as connection:
            for deal in deals:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO journal_events
                        (timestamp, timestamp_msc, kind, symbol, side, ticket, price, volume, pnl,
                         signal, challenge, action, details, order_ticket, position_id,
                         account_login)
                    VALUES (?, ?, 'deal', ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?)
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
                        deal.account_login if deal.account_login is not None else -1,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def record_trade_context(
        self,
        *,
        account_login: int,
        order_ticket: int,
        symbol: str,
        side: str,
        context: dict[str, object],
        timestamp: int | None = None,
    ) -> None:
        if account_login <= 0:
            raise ValueError("A valid MT5 account login is required for trade context.")
        if order_ticket <= 0:
            raise ValueError("A valid MT5 entry order ticket is required.")
        if side not in {"BUY", "SELL"}:
            raise ValueError("Trade context side must be BUY or SELL.")
        context_json = json.dumps(context, ensure_ascii=False, sort_keys=True)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO trade_contexts
                    (account_login, order_ticket, symbol, side, timestamp, context_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_login, order_ticket) DO UPDATE SET
                    symbol = excluded.symbol,
                    side = excluded.side,
                    timestamp = excluded.timestamp,
                    context_json = excluded.context_json
                """,
                (
                    account_login,
                    order_ticket,
                    symbol,
                    side,
                    int(time.time()) if timestamp is None else timestamp,
                    context_json,
                ),
            )

    def learning_report(self, limit: int = 25) -> TradeLearningReport:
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
                GROUP BY p.account_login, p.position_id, p.symbol
                HAVING SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END) > 0
                   AND SUM(CASE WHEN action IN
                       ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                       THEN volume ELSE 0 END)
                       >= SUM(CASE WHEN action = 'MT5 deal IN' THEN volume ELSE 0 END) - 0.00000001
                ORDER BY MAX(p.timestamp) DESC
                """
            ).fetchall()
            contexts = {
                (int(account_login), int(order_ticket)): context_json
                for account_login, order_ticket, context_json in connection.execute(
                    "SELECT account_login, order_ticket, context_json FROM trade_contexts"
                ).fetchall()
            }
            path_reviews = {
                (int(account_login), int(position_id)): tuple(row)
                for account_login, position_id, *row in connection.execute(
                    """
                    SELECT account_login, position_id, status, message, tick_count,
                           mfe_r, mae_r, mfe_time_seconds, mae_time_seconds,
                           actual_net_r, alternatives_json
                    FROM trade_path_reviews
                    """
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
                    contexts.get((int(row[2]), int(row[10] or 0)), "")
                    if row[2] is not None
                    else ""
                ),
                actual_net_r=(
                    path_reviews[(int(row[2]), int(row[0]))][7]
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else None
                ),
                path_status=(
                    str(path_reviews[(int(row[2]), int(row[0]))][0])
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else "PENDING"
                ),
                path_message=(
                    str(path_reviews[(int(row[2]), int(row[0]))][1])
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else "Tick-path analysis is queued for the next MT5 sync."
                ),
                tick_count=(
                    int(path_reviews[(int(row[2]), int(row[0]))][2])
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else 0
                ),
                mfe_r=(
                    path_reviews[(int(row[2]), int(row[0]))][3]
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else None
                ),
                mae_r=(
                    path_reviews[(int(row[2]), int(row[0]))][4]
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else None
                ),
                mfe_time_seconds=(
                    path_reviews[(int(row[2]), int(row[0]))][5]
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else None
                ),
                mae_time_seconds=(
                    path_reviews[(int(row[2]), int(row[0]))][6]
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else None
                ),
                alternatives_json=(
                    str(path_reviews[(int(row[2]), int(row[0]))][8])
                    if row[2] is not None
                    and (int(row[2]), int(row[0])) in path_reviews
                    else "[]"
                ),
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

    def pending_path_reviews(
        self,
        account_login: int,
        *,
        limit: int = 5,
        retry_after_seconds: int = 6 * 60 * 60,
    ) -> tuple[TradePathCandidate, ...]:
        if account_login <= 0:
            return ()
        if not 1 <= limit <= 20 or retry_after_seconds < 0:
            raise ValueError("Trade-path review batch or retry interval is invalid.")
        retry_before = int(time.time()) - retry_after_seconds
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT p.position_id, p.symbol,
                       MIN(CASE WHEN p.action = 'MT5 deal IN' THEN p.side END),
                       MIN(CASE WHEN p.action = 'MT5 deal IN' THEN p.timestamp_msc END),
                       MAX(p.timestamp_msc),
                       SUM(p.pnl),
                       SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END),
                       SUM(CASE WHEN p.action IN
                           ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                           THEN p.volume ELSE 0 END),
                       MIN(CASE WHEN p.action = 'MT5 deal IN' THEN p.order_ticket END),
                       SUM(CASE WHEN p.action = 'MT5 deal IN'
                           THEN p.price * p.volume ELSE 0 END)
                           / NULLIF(SUM(CASE WHEN p.action = 'MT5 deal IN'
                               THEN p.volume ELSE 0 END), 0)
                FROM journal_events p
                WHERE p.kind = 'deal' AND p.account_login = ?
                    AND p.position_id IS NOT NULL AND p.position_id > 0
                GROUP BY p.account_login, p.position_id, p.symbol
                HAVING SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END) > 0
                   AND SUM(CASE WHEN p.action IN
                       ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                       THEN p.volume ELSE 0 END)
                       >= SUM(CASE WHEN p.action = 'MT5 deal IN' THEN p.volume ELSE 0 END) - 0.00000001
                   AND NOT EXISTS (
                       SELECT 1 FROM trade_path_reviews review
                       WHERE review.account_login = p.account_login
                         AND review.position_id = p.position_id
                         AND (
                             review.status = 'COMPLETE'
                             OR review.updated_at > ?
                         )
                   )
                ORDER BY MAX(p.timestamp) DESC
                LIMIT ?
                """,
                (account_login, retry_before, limit),
            ).fetchall()
            contexts = {
                int(order_ticket): context_json
                for order_ticket, context_json in connection.execute(
                    """
                    SELECT order_ticket, context_json FROM trade_contexts
                    WHERE account_login = ?
                    """,
                    (account_login,),
                ).fetchall()
            }

        candidates = []
        for row in rows:
            order_ticket = int(row[8] or 0)
            raw_context = contexts.get(order_ticket, "")
            try:
                context = json.loads(raw_context) if raw_context else {}
            except json.JSONDecodeError:
                context = {}
            raw_stop_distance = context.get("stop_distance")
            stop_distance = (
                float(raw_stop_distance)
                if isinstance(raw_stop_distance, (int, float))
                and not isinstance(raw_stop_distance, bool)
                and math.isfinite(raw_stop_distance)
                and raw_stop_distance > 0
                else None
            )
            entry_volume = float(row[6] or 0)
            raw_tick_size = context.get("tick_size")
            raw_tick_value = context.get("tick_value")
            risk_cash = None
            if (
                stop_distance is not None
                and isinstance(raw_tick_size, (int, float))
                and not isinstance(raw_tick_size, bool)
                and isinstance(raw_tick_value, (int, float))
                and not isinstance(raw_tick_value, bool)
                and math.isfinite(raw_tick_size)
                and math.isfinite(raw_tick_value)
                and raw_tick_size > 0
                and raw_tick_value > 0
            ):
                risk_cash = (
                    stop_distance / raw_tick_size * raw_tick_value * entry_volume
                )
            if (
                risk_cash is not None
                and (not math.isfinite(risk_cash) or risk_cash <= 0)
            ):
                risk_cash = None
            if (
                row[1] is None
                or row[2] not in {"BUY", "SELL"}
                or row[3] is None
                or row[4] is None
                or row[9] is None
            ):
                continue
            candidates.append(
                TradePathCandidate(
                    account_login=account_login,
                    position_id=int(row[0]),
                    symbol=str(row[1]),
                    side=str(row[2]),
                    opened_at_msc=int(row[3]),
                    closed_at_msc=int(row[4]),
                    entry_price=float(row[9]),
                    stop_distance=stop_distance,
                    net_pnl=float(row[5] or 0),
                    risk_cash=risk_cash,
                )
            )
        return tuple(candidates)

    def record_path_review(
        self,
        *,
        account_login: int,
        position_id: int,
        metrics: TradePathMetrics,
        actual_net_r: float | None,
    ) -> None:
        alternatives = [
            {
                "name": item.name,
                "gross_r": item.gross_r,
                "exit_reason": item.exit_reason,
            }
            for item in metrics.alternatives
        ]
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO trade_path_reviews
                    (account_login, position_id, status, message, tick_count,
                     mfe_r, mae_r, mfe_time_seconds, mae_time_seconds,
                     actual_net_r, alternatives_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_login, position_id) DO UPDATE SET
                    status = excluded.status,
                    message = excluded.message,
                    tick_count = excluded.tick_count,
                    mfe_r = excluded.mfe_r,
                    mae_r = excluded.mae_r,
                    mfe_time_seconds = excluded.mfe_time_seconds,
                    mae_time_seconds = excluded.mae_time_seconds,
                    actual_net_r = excluded.actual_net_r,
                    alternatives_json = excluded.alternatives_json,
                    updated_at = excluded.updated_at
                """,
                (
                    account_login,
                    position_id,
                    metrics.status,
                    metrics.message,
                    metrics.tick_count,
                    metrics.mfe_r,
                    metrics.mae_r,
                    metrics.mfe_time_seconds,
                    metrics.mae_time_seconds,
                    actual_net_r,
                    json.dumps(alternatives, ensure_ascii=False),
                    int(time.time()),
                ),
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

    def summary(self, day_start_timestamp: int) -> JournalSummary:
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
                  AND action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                """,
                (day_start_timestamp,),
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
                    GROUP BY account_login, position_id, symbol
                )
                SELECT COUNT(*),
                       COALESCE(SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END), 0)
                FROM position_totals
                WHERE entry_volume > 0
                  AND exit_volume >= entry_volume - 0.00000001
                """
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

    def daily_net_history(
        self,
        days: int = 7,
        *,
        end_timestamp: int | None = None,
    ) -> tuple[tuple[int, float], ...]:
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
                  AND action IN ('MT5 deal OUT', 'MT5 deal OUT_BY', 'MT5 deal INOUT')
                  AND timestamp >= ?
                  AND timestamp < ?
                GROUP BY CAST(timestamp / 86400 AS INTEGER)
                """,
                (first_day, end_of_day + 86400),
            ).fetchall()
        totals = {int(timestamp): float(net) for timestamp, net in rows}
        return tuple(
            (day_start, totals.get(day_start, 0.0))
            for day_start in range(first_day, end_of_day + 1, 86400)
        )
