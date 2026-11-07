"""Durable per-cycle and per-order state store.

Persists signal-log and order state to SQLite so that:

- One-bar dedup survives restarts (keyed on symbol + closed M5 bar).
- Order attempts are recorded before submission so a crash cannot
  silently duplicate an entry.
- Order lifecycle (submitted -> filled/rejected/unknown) is tracked.
- Risk state (consecutive losses, equity high-water mark) is durable.

All writes are atomic (single transaction per change). On restart,
DeskRuntime reconciles this store against live broker state and fails
closed if anything cannot be matched.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class OrderStateRecord:
    """A persisted order-attempt record."""

    symbol: str
    side: str
    closed_bar_timestamp: int
    order_attempted_at: int
    order_type: str  # "BUY" or "SELL"
    volume: float
    stop_loss: float | None
    take_profit: float | None
    broker_ticket: int | None = None
    magic_number: int | None = None
    comment: str | None = None
    state: str = "submitted"  # submitted | filled | rejected | cancelled | unknown
    updated_at: int | None = None


@dataclass(frozen=True)
class DailyRiskState:
    """Persisted daily risk state."""

    trade_date: str  # YYYY-MM-DD in broker server timezone
    consecutive_losses: int = 0
    equity_high_water_mark: float | None = None
    daily_realized_loss: float = 0.0
    equity_including_floating_low: float | None = None
    updated_at: int | None = None


class DemoOrderStateStore:
    """In-memory + SQLite backed store for order and risk state.

    The in-memory dict is the fast path; SQLite is the durable source of
    truth. Every state-changing write commits to SQLite before returning.
    """

    def __init__(self, journal_path: Path):
        self._db_path = journal_path.parent / "desk_order_state.sqlite3"
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self._init_schema()
        # In-memory cache: keyed on (symbol, closed_bar_timestamp)
        self._order_states: dict[tuple[str, int], OrderStateRecord] = {}
        self._daily_state: Optional[DailyRiskState] = None
        self._load_from_db()
        self.close()

    def _open_connection(self) -> None:
        """Open a short-lived SQLite handle for one atomic state operation.

        Windows will not remove a SQLite database while a handle is open. The
        desk keeps its authoritative state in memory between operations, so
        closing after each committed operation is both safe and restart-durable.
        """
        if self._conn is None:
            self._conn = sqlite3.connect(str(self._db_path))
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")

    def _init_schema(self) -> None:
        self._open_connection()
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS order_state (
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                closed_bar_timestamp INTEGER NOT NULL,
                order_attempted_at INTEGER NOT NULL,
                order_type TEXT NOT NULL,
                volume REAL NOT NULL,
                stop_loss REAL,
                take_profit REAL,
                broker_ticket INTEGER,
                magic_number INTEGER,
                comment TEXT,
                state TEXT NOT NULL DEFAULT 'submitted',
                updated_at INTEGER,
                PRIMARY KEY (symbol, closed_bar_timestamp)
            );
            CREATE TABLE IF NOT EXISTS daily_risk_state (
                trade_date TEXT PRIMARY KEY,
                consecutive_losses INTEGER NOT NULL DEFAULT 0,
                equity_high_water_mark REAL,
                daily_realized_loss REAL NOT NULL DEFAULT 0.0,
                equity_including_floating_low REAL,
                updated_at INTEGER
            );
            """
        )
        self._conn.commit()
        self.close()

    def _load_from_db(self) -> None:
        self._open_connection()
        rows = self._conn.execute(
            "SELECT symbol, side, closed_bar_timestamp, order_attempted_at, "
            "order_type, volume, stop_loss, take_profit, broker_ticket, "
            "magic_number, comment, state, updated_at FROM order_state"
        ).fetchall()
        for row in rows:
            record = OrderStateRecord(
                symbol=row[0],
                side=row[1],
                closed_bar_timestamp=row[2],
                order_attempted_at=row[3],
                order_type=row[4],
                volume=row[5],
                stop_loss=row[6],
                take_profit=row[7],
                broker_ticket=row[8],
                magic_number=row[9],
                comment=row[10],
                state=row[11],
                updated_at=row[12],
            )
            self._order_states[(record.symbol, record.closed_bar_timestamp)] = record

        row = self._conn.execute(
            "SELECT trade_date, consecutive_losses, equity_high_water_mark, "
            "daily_realized_loss, equity_including_floating_low, updated_at "
            "FROM daily_risk_state LIMIT 1"
        ).fetchone()
        if row is not None:
            self._daily_state = DailyRiskState(
                trade_date=row[0],
                consecutive_losses=row[1],
                equity_high_water_mark=row[2],
                daily_realized_loss=row[3],
                equity_including_floating_low=row[4],
                updated_at=row[5],
            )

    def record_order_attempt(
        self,
        *,
        symbol: str,
        side: str,
        closed_bar_timestamp: int,
        volume: float,
        stop_loss: float | None,
        take_profit: float | None,
        order_type: str = "BUY",
    ) -> OrderStateRecord:
        self._open_connection()
        """Record that an order attempt was made for this bar.

        Call this BEFORE placing the order. If the process crashes after
        this but before the fill, the next restart will see the record
        and can reconcile against broker state.
        """
        now = int(time.time())
        record = OrderStateRecord(
            symbol=symbol,
            side=side,
            closed_bar_timestamp=closed_bar_timestamp,
            order_attempted_at=now,
            order_type=order_type,
            volume=volume,
            stop_loss=stop_loss,
            take_profit=take_profit,
            state="submitted",
            updated_at=now,
        )
        self._conn.execute(
            """
            INSERT INTO order_state
                (symbol, side, closed_bar_timestamp, order_attempted_at,
                 order_type, volume, stop_loss, take_profit, state, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, closed_bar_timestamp) DO UPDATE SET
                order_attempted_at=excluded.order_attempted_at,
                order_type=excluded.order_type,
                volume=excluded.volume,
                stop_loss=excluded.stop_loss,
                take_profit=excluded.take_profit,
                state=excluded.state,
                updated_at=excluded.updated_at
            """,
            (
                record.symbol,
                record.side,
                record.closed_bar_timestamp,
                record.order_attempted_at,
                record.order_type,
                record.volume,
                record.stop_loss,
                record.take_profit,
                record.state,
                record.updated_at,
            ),
        )
        self._conn.commit()
        self.close()
        self._order_states[(symbol, closed_bar_timestamp)] = record
        return record

    def mark_order_filled(
        self,
        *,
        symbol: str,
        closed_bar_timestamp: int,
        broker_ticket: int,
        magic_number: int | None = None,
        comment: str | None = None,
    ) -> None:
        self._open_connection()
        """Mark an order attempt as filled by the broker."""
        now = int(time.time())
        self._conn.execute(
            """
            UPDATE order_state
            SET state='filled', broker_ticket=?, magic_number=?,
                comment=COALESCE(?, comment), updated_at=?
            WHERE symbol=? AND closed_bar_timestamp=?
            """,
            (
                broker_ticket,
                magic_number,
                comment,
                now,
                symbol,
                closed_bar_timestamp,
            ),
        )
        self._conn.commit()
        self.close()
        key = (symbol, closed_bar_timestamp)
        if key in self._order_states:
            old = self._order_states[key]
            self._order_states[key] = OrderStateRecord(
                symbol=old.symbol,
                side=old.side,
                closed_bar_timestamp=old.closed_bar_timestamp,
                order_attempted_at=old.order_attempted_at,
                order_type=old.order_type,
                volume=old.volume,
                stop_loss=old.stop_loss,
                take_profit=old.take_profit,
                broker_ticket=broker_ticket,
                magic_number=magic_number,
                comment=comment if comment is not None else old.comment,
                state="filled",
                updated_at=now,
            )

    def mark_order_rejected(
        self,
        *,
        symbol: str,
        closed_bar_timestamp: int,
        reason: str | None = None,
    ) -> None:
        self._open_connection()
        """Mark an order attempt as rejected by the broker."""
        now = int(time.time())
        self._conn.execute(
            """
            UPDATE order_state
            SET state='rejected', comment=COALESCE(?, comment), updated_at=?
            WHERE symbol=? AND closed_bar_timestamp=?
            """,
            (reason, now, symbol, closed_bar_timestamp),
        )
        self._conn.commit()
        self.close()
        key = (symbol, closed_bar_timestamp)
        if key in self._order_states:
            old = self._order_states[key]
            self._order_states[key] = OrderStateRecord(
                symbol=old.symbol,
                side=old.side,
                closed_bar_timestamp=old.closed_bar_timestamp,
                order_attempted_at=old.order_attempted_at,
                order_type=old.order_type,
                volume=old.volume,
                stop_loss=old.stop_loss,
                take_profit=old.take_profit,
                broker_ticket=old.broker_ticket,
                magic_number=old.magic_number,
                comment=reason if reason is not None else old.comment,
                state="rejected",
                updated_at=now,
            )

    def mark_order_unknown(
        self,
        *,
        symbol: str,
        closed_bar_timestamp: int,
        reason: str | None = None,
    ) -> None:
        self._open_connection()
        """Mark an attempt unresolved. New entries must halt pending review."""
        now = int(time.time())
        self._conn.execute(
            """
            UPDATE order_state
            SET state='unknown', comment=COALESCE(?, comment), updated_at=?
            WHERE symbol=? AND closed_bar_timestamp=?
            """,
            (reason, now, symbol, closed_bar_timestamp),
        )
        self._conn.commit()
        self.close()
        key = (symbol, closed_bar_timestamp)
        if key in self._order_states:
            old = self._order_states[key]
            self._order_states[key] = OrderStateRecord(
                symbol=old.symbol, side=old.side,
                closed_bar_timestamp=old.closed_bar_timestamp,
                order_attempted_at=old.order_attempted_at,
                order_type=old.order_type, volume=old.volume,
                stop_loss=old.stop_loss, take_profit=old.take_profit,
                broker_ticket=old.broker_ticket, magic_number=old.magic_number,
                comment=reason if reason is not None else old.comment,
                state="unknown", updated_at=now,
            )

    def unresolved_order_attempts(self) -> tuple[OrderStateRecord, ...]:
        """Submitted/unknown records require broker reconciliation before entry."""
        return tuple(
            record for record in self._order_states.values()
            if record.state in {"submitted", "unknown"}
        )

    def get_order_state(
        self, symbol: str, closed_bar_timestamp: int
    ) -> Optional[OrderStateRecord]:
        """Return the persisted state for a symbol/bar, or None."""
        return self._order_states.get((symbol, closed_bar_timestamp))

    def has_order_attempt(self, symbol: str, closed_bar_timestamp: int) -> bool:
        """True if an order was already attempted on this closed bar."""
        return (symbol, closed_bar_timestamp) in self._order_states

    def update_daily_risk(
        self,
        *,
        trade_date: str,
        consecutive_losses: int,
        equity_high_water_mark: float | None,
        daily_realized_loss: float,
        equity_including_floating_low: float | None,
    ) -> None:
        self._open_connection()
        """Persist daily risk state."""
        now = int(time.time())
        state = DailyRiskState(
            trade_date=trade_date,
            consecutive_losses=consecutive_losses,
            equity_high_water_mark=equity_high_water_mark,
            daily_realized_loss=daily_realized_loss,
            equity_including_floating_low=equity_including_floating_low,
            updated_at=now,
        )
        self._conn.execute(
            """
            INSERT INTO daily_risk_state
                (trade_date, consecutive_losses, equity_high_water_mark,
                 daily_realized_loss, equity_including_floating_low, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date) DO UPDATE SET
                consecutive_losses=excluded.consecutive_losses,
                equity_high_water_mark=excluded.equity_high_water_mark,
                daily_realized_loss=excluded.daily_realized_loss,
                equity_including_floating_low=excluded.equity_including_floating_low,
                updated_at=excluded.updated_at
            """,
            (
                state.trade_date,
                state.consecutive_losses,
                state.equity_high_water_mark,
                state.daily_realized_loss,
                state.equity_including_floating_low,
                state.updated_at,
            ),
        )
        self._conn.commit()
        self.close()
        self._daily_state = state

    def get_daily_risk_state(self) -> Optional[DailyRiskState]:
        return self._daily_state

    def close(self) -> None:
        """Release the SQLite handle; safe to call more than once."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
