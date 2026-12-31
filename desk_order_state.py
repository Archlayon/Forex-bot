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

import errno
import hashlib
import json
import math
import ntpath
import os
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Iterator, Optional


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
    state: str = "submitted"  # submitted | not_sent | filled | rejected | cancelled | unknown | partial
    updated_at: int | None = None
    deal_ticket: int | None = None
    executed_volume: float | None = None
    deal_tickets: tuple[int, ...] = ()
    # NULL for pre-binding rows. These fields describe durable account scope;
    # they are not broker correlation metadata.
    account_login: int | None = None
    account_server: str | None = None
    account_trade_mode: int | None = None
    correlation_id: str | None = None

    @property
    def account_scope_is_legacy(self) -> bool:
        """Whether this row predates account binding (all scope fields NULL)."""
        return (
            self.account_login is None
            and self.account_server is None
            and self.account_trade_mode is None
        )

    @property
    def account_scoped(self) -> bool:
        """Whether this row has a complete durable account identity."""
        return not self.account_scope_is_legacy


@dataclass(frozen=True)
class OrderAttemptReservation:
    """Result of an atomic reservation attempt.

    Only the process that inserted the row receives an owner token suitable
    for recording this attempt's result. Conflicts receive no capability.
    """

    record: OrderStateRecord
    acquired: bool
    owner_token: str | None = None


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
        self._identity_path = self._db_path.with_name(self._db_path.name + ".identity")
        self._identity_lock_path = self._db_path.with_name(self._db_path.name + ".identity.lock")
        self._require_directory_sync_platform()
        self._reject_symlinked_directory_ancestry(self._db_path.parent)
        if not self._identity_path.exists():
            self._preflight_directory_sync(self._db_path.parent)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self._store_uuid: str | None = None
        self._initializing_identity = False
        try:
            self._initialize_store_identity()
            # In-memory cache: keyed on (symbol, closed_bar_timestamp)
            self._order_states: dict[tuple[str, int], OrderStateRecord] = {}
            self._daily_state: Optional[DailyRiskState] = None
            self._load_from_db()
        finally:
            self.close()

    @contextmanager
    def _identity_guard(self) -> Iterator[None]:
        """Serialize one-time identity bootstrap across independent processes."""
        with self._identity_lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"0")
                    lock_file.flush()
                while True:
                    lock_file.seek(0)
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as error:
                        if error.errno != errno.EACCES:
                            raise
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _sqlite_uri(self, mode: str) -> str:
        """Return a URI-escaped absolute path that never creates a DB."""
        if mode != "rw":
            raise ValueError("unsupported SQLite open mode")
        raw_path = os.fspath(self._db_path)
        drive, _ = ntpath.splitdrive(raw_path)
        if drive.startswith("\\\\"):
            raise RuntimeError("UNC order-state database paths are unsupported; refusing to open")
        uri = self._db_path.resolve(strict=False).as_uri()
        # pathlib can represent a UNC path as a file URI with an authority;
        # SQLite URI authority handling is not portable, so reject it explicitly.
        if uri.startswith("file://") and not uri.startswith("file:///"):
            raise RuntimeError("SQLite URI authorities are unsupported; refusing to open")
        return uri + "?mode=rw"

    def _create_new_database_exclusive(self) -> None:
        """Create only a truly absent DB path, without SQLite create semantics."""
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
        try:
            descriptor = os.open(str(self._db_path), flags, 0o600)
        except FileExistsError as error:
            raise RuntimeError(
                "Order-state database appeared during new-store bootstrap; refusing to adopt it"
            ) from error
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _require_directory_sync_platform() -> None:
        """Refuse platforms without the verified Linux directory-fsync path."""
        if os.name != "posix" or sys.platform != "linux" or not hasattr(os, "O_DIRECTORY"):
            raise RuntimeError(
                "Durable order-state identity requires verified Linux directory fsync; refusing to initialize"
            )

    @staticmethod
    def _reject_symlinked_directory_ancestry(directory: Path) -> None:
        """Refuse lexical state paths whose existing ancestry resolves elsewhere.

        realpath also resolves symlinked ancestors when the remaining suffix does
        not exist yet, so this runs before mkdir or any state initialization.
        This is a startup path check, not protection against later namespace races.
        """
        lexical = os.path.abspath(os.fspath(directory))
        resolved = os.path.realpath(lexical)
        if resolved != lexical:
            raise RuntimeError(
                "Symlinked order-state directory ancestry is unsupported; refusing to initialize"
            )

    @classmethod
    def _sync_directory_chain(cls, directory: Path) -> None:
        """Fsync a directory and each ancestor through the filesystem root."""
        cls._require_directory_sync_platform()
        current = Path(os.path.abspath(directory))
        while True:
            descriptor = os.open(str(current), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            parent = current.parent
            if parent == current:
                break
            current = parent

    @classmethod
    def _preflight_directory_sync(cls, directory: Path) -> None:
        """Check local directory-fsync support before creating any store state."""
        cls._require_directory_sync_platform()
        current = Path(os.path.abspath(directory))
        while not current.is_dir():
            if os.path.lexists(current):
                raise RuntimeError(
                    "Order-state parent is not a directory; refusing to initialize"
                )
            parent = current.parent
            if parent == current:
                raise RuntimeError(
                    "No existing directory is available for order-state durability preflight"
                )
            current = parent
        cls._sync_directory_chain(current)

    @staticmethod
    def _sync_file(path: Path) -> None:
        """Fsync a marker file and always close its descriptor, surfacing errors."""
        descriptor = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _revalidate_identity_marker(self, expected: dict) -> None:
        try:
            actual = json.loads(self._identity_path.read_text(encoding="utf-8"))
        except Exception as error:
            raise RuntimeError(
                "Order-state identity marker is unavailable after durability sync; refusing to trade"
            ) from error
        if actual != expected:
            raise RuntimeError(
                "Order-state identity marker changed during durability sync; refusing to trade"
            )
        self._assert_path_identity(marker=actual)

    def _initialize_store_identity(self) -> None:
        """Validate or atomically bootstrap the database's durable identity.

        An existing identity marker is authoritative. A missing marker is only
        bootstrapped for a genuinely new path or a recognizable pre-identity
        legacy database; a DB that already contains an identity row without its
        marker is an interrupted bootstrap and fails closed.
        """
        with self._identity_guard():
            if self._identity_path.exists():
                try:
                    marker = json.loads(self._identity_path.read_text(encoding="utf-8"))
                    if marker.get("version") != 1 or not isinstance(marker.get("store_uuid"), str):
                        raise ValueError("unsupported or malformed identity marker")
                    self._store_uuid = marker["store_uuid"]
                    self._assert_path_identity(marker=marker)
                except Exception as error:
                    raise RuntimeError("Order-state identity marker is invalid; refusing to trade") from error
                self._sync_file(self._identity_path)
                self._sync_directory_chain(self._identity_path.parent)
                self._revalidate_identity_marker(marker)
                self._init_schema()
                return

            if self._db_path.exists():
                try:
                    conn = sqlite3.connect(
                        self._sqlite_uri("rw"), timeout=5.0, uri=True
                    )
                    try:
                        tables = {r[0] for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )}
                    finally:
                        conn.close()
                except sqlite3.Error as error:
                    raise RuntimeError("Unidentified order-state database; refusing to initialize it") from error
                if "store_identity" in tables:
                    raise RuntimeError("Order-state identity marker is missing; refusing to reset state")
                if "order_state" not in tables:
                    raise RuntimeError("Unidentified order-state database; refusing to initialize it")
            else:
                # Never delegate database creation to SQLite. Claim only a
                # genuinely absent path atomically, then open it with mode=rw.
                self._create_new_database_exclusive()

            self._store_uuid = uuid.uuid4().hex
            self._initializing_identity = True
            try:
                self._init_schema()
            finally:
                self._initializing_identity = False
            self._publish_identity_marker()

    def _publish_identity_marker(self) -> None:
        stat = self._db_path.stat()
        marker = {
            "version": 1,
            "store_uuid": self._store_uuid,
            "st_dev": stat.st_dev,
            "st_ino": stat.st_ino,
        }
        # Verify the UUID in the database before publishing its anchor. If the
        # path moved during bootstrap, leave it unanchored and fail closed.
        self._assert_path_identity(marker=marker)
        temporary = self._identity_path.with_name(
            self._identity_path.name + ".tmp-" + uuid.uuid4().hex
        )
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                json.dump(marker, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # link() creates the final name atomically without replacing an
                # identity marker that races publication. Both paths are in
                # this directory, so publication remains on one filesystem.
                os.link(temporary, self._identity_path)
            except FileExistsError as error:
                raise RuntimeError(
                    "Order-state identity marker appeared before publication; refusing to replace it"
                ) from error
            temporary.unlink()
            self._sync_directory_chain(self._identity_path.parent)
            self._revalidate_identity_marker(marker)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    def _assert_path_identity(self, *, marker: dict | None = None,
                              connection: sqlite3.Connection | None = None) -> None:
        if self._initializing_identity:
            return
        if marker is None:
            try:
                marker = json.loads(self._identity_path.read_text(encoding="utf-8"))
            except Exception as error:
                raise RuntimeError("Order-state identity marker is unavailable; refusing to trade") from error
        try:
            stat = self._db_path.stat()
            if stat.st_dev != marker["st_dev"] or stat.st_ino != marker["st_ino"]:
                raise RuntimeError("Order-state database path was replaced; refusing to trade")
            conn = connection or sqlite3.connect(
                self._sqlite_uri("rw"), timeout=5.0, uri=True
            )
            try:
                row = conn.execute(
                    "SELECT store_uuid FROM store_identity WHERE id=1"
                ).fetchone()
            finally:
                if connection is None:
                    conn.close()
            if row is None or row[0] != marker["store_uuid"] or row[0] != self._store_uuid:
                raise RuntimeError("Order-state database identity changed; refusing to trade")
            stat_after = self._db_path.stat()
            if (stat_after.st_dev, stat_after.st_ino) != (marker["st_dev"], marker["st_ino"]):
                raise RuntimeError("Order-state database path changed during validation; refusing to trade")
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError("Order-state database identity cannot be verified; refusing to trade") from error

    def _verify_live_identity(self) -> None:
        self._assert_path_identity()

    def verify_live_identity(self) -> None:
        """Recheck the anchored database path immediately before an external action.

        This closes the detectable gap between a committed reservation and the
        runtime's broker call. Filesystem replacement by an actor that ignores
        our locks cannot be made atomic with that external call, so callers
        still treat any failed verification as a hard stop.
        """
        self._verify_live_identity()

    def _open_connection(self) -> None:
        """Open a short-lived SQLite handle and reject path replacement."""
        if self._conn is None:
            if not self._initializing_identity:
                self._verify_live_identity()
            # Even during bootstrap, SQLite never gets create semantics.
            # A genuinely new path was claimed above with O_EXCL; legacy and
            # existing databases must already exist here or this open fails.
            self._conn = sqlite3.connect(
                self._sqlite_uri("rw"), timeout=30.0, uri=True
            )
            try:
                if not self._initializing_identity:
                    self._assert_path_identity(connection=self._conn)
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=FULL")
                if not self._initializing_identity:
                    self._assert_path_identity(connection=self._conn)
            except Exception:
                self.close()
                raise

    def _init_schema(self) -> None:
        self._open_connection()
        try:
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
                    reservation_token TEXT,
                    deal_ticket INTEGER,
                    executed_volume REAL,
                    deal_tickets TEXT NOT NULL DEFAULT '[]',
                    account_login INTEGER,
                    account_server TEXT,
                    account_trade_mode INTEGER,
                    correlation_id TEXT,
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
                CREATE TABLE IF NOT EXISTS store_identity (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    store_uuid TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS symbol_lock_identity (
                    lock_key TEXT PRIMARY KEY,
                    st_dev TEXT NOT NULL,
                    st_ino TEXT NOT NULL
                );
                """
            )
            if self._initializing_identity:
                self._conn.execute(
                    "INSERT INTO store_identity (id, store_uuid) VALUES (1, ?)",
                    (self._store_uuid,),
                )
            # Finish the initial schema/identity bootstrap before the explicit
            # migration transaction below (new-store identity may still be pending).
            self._conn.commit()
            # Additive, nullable migrations preserve every existing row and leave
            # legacy account scope explicitly unknown. Take the SQLite write lock
            # before inspecting columns so concurrent initializers cannot race an
            # ALTER TABLE against the same older database.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                columns = {
                    row[1] for row in self._conn.execute("PRAGMA table_info(order_state)").fetchall()
                }
                migrations = (
                    ("reservation_token", "TEXT"),
                    ("deal_ticket", "INTEGER"),
                    ("executed_volume", "REAL"),
                    ("deal_tickets", "TEXT NOT NULL DEFAULT '[]'"),
                    ("account_login", "INTEGER"),
                    ("account_server", "TEXT"),
                    ("account_trade_mode", "INTEGER"),
                    ("correlation_id", "TEXT"),
                )
                for name, declaration in migrations:
                    if name not in columns:
                        self._conn.execute(
                            f"ALTER TABLE order_state ADD COLUMN {name} {declaration}"
                        )
                        columns.add(name)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        finally:
            self.close()

    def _load_from_db(self) -> None:
        self._open_connection()
        rows = self._conn.execute(
            "SELECT symbol, side, closed_bar_timestamp, order_attempted_at, "
            "order_type, volume, stop_loss, take_profit, broker_ticket, "
            "magic_number, comment, state, updated_at, deal_ticket, executed_volume, deal_tickets, "
            "account_login, account_server, account_trade_mode, correlation_id FROM order_state"
        ).fetchall()
        for row in rows:
            record = self._order_record_from_row(row)
            self._order_states[(record.symbol, record.closed_bar_timestamp)] = record

        rows = self._conn.execute(
            "SELECT trade_date, consecutive_losses, equity_high_water_mark, "
            "daily_realized_loss, equity_including_floating_low, updated_at "
            "FROM daily_risk_state ORDER BY trade_date DESC"
        ).fetchall()
        # Validate every stored row before choosing the newest one. A malformed
        # older row must not be silently carried forward as if the DB were sound.
        states = [self._daily_risk_state_from_row(row) for row in rows]
        if states:
            # Canonical YYYY-MM-DD strings sort chronologically.
            self._daily_state = max(states, key=lambda state: state.trade_date)

    @staticmethod
    def _daily_risk_state_from_row(row: tuple) -> DailyRiskState:
        trade_date = row[0]
        try:
            parsed_date = date.fromisoformat(trade_date) if type(trade_date) is str else None
        except ValueError:
            parsed_date = None
        if parsed_date is None or parsed_date.isoformat() != trade_date:
            raise RuntimeError("Persisted daily-risk state has an invalid trade date")

        consecutive_losses = row[1]
        if type(consecutive_losses) is not int or consecutive_losses < 0:
            raise RuntimeError("Persisted daily-risk state has an invalid loss count")

        for field_name, value in (
            ("equity high-water mark", row[2]),
            ("daily realized loss", row[3]),
            ("floating-equity low", row[4]),
        ):
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value)
            ):
                raise RuntimeError(
                    f"Persisted daily-risk state has an invalid {field_name}"
                )

        updated_at = row[5]
        if updated_at is not None and (type(updated_at) is not int or updated_at < 0):
            raise RuntimeError("Persisted daily-risk state has an invalid update time")

        return DailyRiskState(
            trade_date=trade_date,
            consecutive_losses=consecutive_losses,
            equity_high_water_mark=row[2],
            daily_realized_loss=row[3],
            equity_including_floating_low=row[4],
            updated_at=updated_at,
        )

    @staticmethod
    def _order_record_from_row(row: tuple) -> OrderStateRecord:
        account_login = row[16] if len(row) > 16 else None
        account_server = row[17] if len(row) > 17 else None
        account_trade_mode = row[18] if len(row) > 18 else None
        scope = (account_login, account_server, account_trade_mode)
        if not all(value is None for value in scope) and any(value is None for value in scope):
            raise RuntimeError("Persisted order attempt has incomplete account binding")
        return OrderStateRecord(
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
            deal_ticket=row[13] if len(row) > 13 else None,
            executed_volume=row[14] if len(row) > 14 else None,
            deal_tickets=tuple(json.loads(row[15] or "[]")) if len(row) > 15 else (),
            account_login=account_login,
            account_server=account_server,
            account_trade_mode=account_trade_mode,
            correlation_id=row[19] if len(row) > 19 else None,
        )

    @staticmethod
    def _validated_account_scope(
        account_login: int | None,
        account_server: str | None,
        account_trade_mode: int | None,
    ) -> tuple[int | None, str | None, int | None]:
        values = (account_login, account_server, account_trade_mode)
        if all(value is None for value in values):
            return None, None, None
        if any(value is None for value in values):
            raise ValueError("Account binding must provide login, server, and trade mode together")
        if type(account_login) is not int or account_login <= 0:
            raise ValueError("Account login must be an exact positive integer")
        if not isinstance(account_server, str) or not account_server.strip():
            raise ValueError("Account server must be a nonempty string")
        if type(account_trade_mode) is not int:
            raise ValueError("Account trade mode must be an exact integer")
        return account_login, account_server.strip(), account_trade_mode

    def _refresh_order_states(self) -> None:
        """Refresh the cache from SQLite, including writes by other processes."""
        self._open_connection()
        try:
            rows = self._conn.execute(
                "SELECT symbol, side, closed_bar_timestamp, order_attempted_at, "
                "order_type, volume, stop_loss, take_profit, broker_ticket, "
                "magic_number, comment, state, updated_at, deal_ticket, executed_volume, deal_tickets, "
                "account_login, account_server, account_trade_mode, correlation_id FROM order_state"
            ).fetchall()
        finally:
            self.close()
        self._order_states = {
            (record.symbol, record.closed_bar_timestamp): record
            for record in (self._order_record_from_row(row) for row in rows)
        }

    def reserve_order_attempt(
        self,
        *,
        symbol: str,
        side: str,
        closed_bar_timestamp: int,
        volume: float,
        stop_loss: float | None,
        take_profit: float | None,
        order_type: str = "BUY",
        account_login: int | None = None,
        account_server: str | None = None,
        account_trade_mode: int | None = None,
    ) -> OrderAttemptReservation:
        """Atomically reserve a bar and return whether this caller won.

        Account scope is optional for legacy callers, but when provided the
        complete broker identity is persisted with the pre-submit row. The
        correlation ID is local durable metadata only; no broker-side support
        or reconciliation authority is implied.
        """
        account_login, account_server, account_trade_mode = self._validated_account_scope(
            account_login, account_server, account_trade_mode
        )
        now = int(time.time())
        token = uuid.uuid4().hex
        correlation_id = uuid.uuid4().hex
        self._open_connection()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            self._assert_path_identity(connection=self._conn)
            cursor = self._conn.execute(
                """
                INSERT INTO order_state
                    (symbol, side, closed_bar_timestamp, order_attempted_at,
                     order_type, volume, stop_loss, take_profit, state, updated_at,
                     reservation_token, account_login, account_server,
                     account_trade_mode, correlation_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, closed_bar_timestamp) DO NOTHING
                """,
                (symbol, side, closed_bar_timestamp, now, order_type, volume,
                 stop_loss, take_profit, now, token, account_login, account_server,
                 account_trade_mode, correlation_id),
            )
            acquired = cursor.rowcount == 1
            row = self._conn.execute(
                """
                SELECT symbol, side, closed_bar_timestamp, order_attempted_at,
                       order_type, volume, stop_loss, take_profit, broker_ticket,
                       magic_number, comment, state, updated_at, deal_ticket,
                       executed_volume, deal_tickets, account_login, account_server,
                       account_trade_mode, correlation_id
                FROM order_state WHERE symbol=? AND closed_bar_timestamp=?
                """,
                (symbol, closed_bar_timestamp),
            ).fetchone()
            if row is None:
                raise RuntimeError("Order reservation insert/read returned no row")
            self._assert_path_identity(connection=self._conn)
            self._conn.commit()
            # A path swap during the transaction can leave this connection
            # committed to a displaced inode. Never return submission authority
            # until the committed reservation is still at the anchored path.
            self._assert_path_identity(connection=self._conn)
        except Exception:
            if self._conn is not None:
                self._conn.rollback()
            raise
        finally:
            self.close()
        # Closing the SQLite handle is another filesystem interleaving point;
        # recheck after it too, before exposing the owner capability.
        self._verify_live_identity()
        record = self._order_record_from_row(row)
        self._order_states[(record.symbol, record.closed_bar_timestamp)] = record
        return OrderAttemptReservation(record, acquired, token if acquired else None)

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
        """Compatibility API: reserve/read state; not authorization to send.

        Execution paths must use :meth:`reserve_order_attempt` and submit only
        when its ``acquired`` flag is true.
        """
        return self.reserve_order_attempt(
            symbol=symbol, side=side, closed_bar_timestamp=closed_bar_timestamp,
            volume=volume, stop_loss=stop_loss, take_profit=take_profit,
            order_type=order_type,
        ).record

    def _transition_order(
        self, *, symbol: str, closed_bar_timestamp: int, state: str,
        token: str | None, broker_ticket: int | None = None,
        magic_number: int | None = None, comment: str | None = None,
        reconciliation: bool = False, deal_ticket: int | None = None,
        executed_volume: float | None = None, deal_tickets: tuple[int, ...] = (),
    ) -> bool:
        if state not in {"not_sent", "filled", "rejected", "unknown", "partial"}:
            raise ValueError("Unsupported order-state transition")
        self._open_connection()
        try:
            now = int(time.time())
            allowed = "('submitted','unknown','partial')" if reconciliation else "('submitted')"
            sql = f"""UPDATE order_state SET state=?, broker_ticket=COALESCE(?, broker_ticket),
                magic_number=COALESCE(?, magic_number), comment=COALESCE(?, comment), updated_at=?,
                deal_ticket=COALESCE(?, deal_ticket), executed_volume=COALESCE(?, executed_volume),
                deal_tickets=CASE WHEN ? THEN ? ELSE deal_tickets END
                WHERE symbol=? AND closed_bar_timestamp=? AND state IN {allowed}"""
            tickets = tuple(sorted({int(t) for t in deal_tickets if int(t) > 0}))
            params: tuple = (state, broker_ticket, magic_number, comment, now, deal_ticket,
                             executed_volume, bool(tickets), json.dumps(tickets), symbol, closed_bar_timestamp)
            if not reconciliation:
                if token is None:
                    # No owner token means no authority to mutate a reserved or legacy attempt.
                    return False
                sql += " AND reservation_token=?"
                params += (token,)
            self._assert_path_identity(connection=self._conn)
            cursor = self._conn.execute(sql, params)
            self._assert_path_identity(connection=self._conn)
            self._conn.commit()
            self._assert_path_identity(connection=self._conn)
            changed = cursor.rowcount == 1
        finally:
            self.close()
        if changed:
            self._refresh_order_states()
        return changed

    def mark_order_filled(self, *, symbol: str, closed_bar_timestamp: int,
                          broker_ticket: int, reservation_token: str | None = None,
                          magic_number: int | None = None, comment: str | None = None,
                          deal_ticket: int | None = None, executed_volume: float | None = None,
                          deal_tickets: tuple[int, ...] = ()) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="filled", token=reservation_token, broker_ticket=broker_ticket,
            magic_number=magic_number, comment=comment, deal_ticket=deal_ticket,
            executed_volume=executed_volume, deal_tickets=deal_tickets)

    def mark_order_rejected(self, *, symbol: str, closed_bar_timestamp: int,
                            reason: str | None = None, reservation_token: str | None = None) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="rejected", token=reservation_token, comment=reason)

    def mark_order_not_sent(self, *, symbol: str, closed_bar_timestamp: int,
                            reason: str | None = None, reservation_token: str | None = None) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="not_sent", token=reservation_token, comment=reason)

    def mark_order_unknown(self, *, symbol: str, closed_bar_timestamp: int,
                           reason: str | None = None, reservation_token: str | None = None,
                           broker_ticket: int | None = None, deal_ticket: int | None = None,
                           executed_volume: float | None = None,
                           deal_tickets: tuple[int, ...] = ()) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="unknown", token=reservation_token, comment=reason, broker_ticket=broker_ticket,
            deal_ticket=deal_ticket, executed_volume=executed_volume, deal_tickets=deal_tickets)

    def mark_order_partial(self, *, symbol: str, closed_bar_timestamp: int, reason: str,
                           broker_ticket: int | None, deal_ticket: int | None,
                           executed_volume: float | None, deal_tickets: tuple[int, ...] = (),
                           reservation_token: str | None = None) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="partial", token=reservation_token, comment=reason, broker_ticket=broker_ticket,
            deal_ticket=deal_ticket, executed_volume=executed_volume, deal_tickets=deal_tickets)

    def reconcile_order_filled_if_ticket_unique(
        self, *, symbol: str, closed_bar_timestamp: int, broker_ticket: int,
        account_login: int, account_server: str, account_trade_mode: int,
        deal_ticket: int | None = None, executed_volume: float | None = None,
        deal_tickets: tuple[int, ...] = (), magic_number: int | None = None,
        comment: str | None = None,
    ) -> bool:
        """Atomically resolve only if no other durable row claims these tickets.

        SQLite's write transaction serializes this scan/update across processes.
        Legacy or malformed-scope rows that claim a candidate ticket are treated
        as collisions because their account namespace cannot be proven.
        """
        identity = self._validated_account_scope(
            account_login, account_server, account_trade_mode
        )
        if identity[0] is None or type(broker_ticket) is not int or broker_ticket <= 0:
            return False
        tickets = {broker_ticket}
        if deal_ticket is not None:
            if type(deal_ticket) is not int or deal_ticket <= 0:
                return False
            tickets.add(deal_ticket)
        if any(type(ticket) is not int or ticket <= 0 for ticket in deal_tickets):
            return False
        tickets.update(deal_tickets)

        self._open_connection()
        changed = False
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            self._assert_path_identity(connection=self._conn)
            rows = self._conn.execute(
                "SELECT symbol, side, closed_bar_timestamp, order_attempted_at, "
                "order_type, volume, stop_loss, take_profit, broker_ticket, "
                "magic_number, comment, state, updated_at, deal_ticket, executed_volume, "
                "deal_tickets, account_login, account_server, account_trade_mode, correlation_id "
                "FROM order_state"
            ).fetchall()
            for row in rows:
                other = self._order_record_from_row(row)
                if (other.symbol, other.closed_bar_timestamp) == (symbol, closed_bar_timestamp):
                    continue
                other_tickets: set[int] = set()
                malformed = False
                for value in (other.broker_ticket, other.deal_ticket, *other.deal_tickets):
                    if value is None:
                        continue
                    if type(value) is not int or value <= 0:
                        malformed = True
                        break
                    other_tickets.add(value)
                if not malformed and not (tickets & other_tickets):
                    continue
                other_scope = (other.account_login, other.account_server, other.account_trade_mode)
                if all(value is None for value in other_scope):
                    # An unscoped legacy row may belong to this account.
                    if malformed or tickets & other_tickets:
                        self._conn.rollback()
                        return False
                    continue
                try:
                    validated_other = self._validated_account_scope(*other_scope)
                except ValueError:
                    self._conn.rollback()
                    return False
                if validated_other == identity and (malformed or tickets & other_tickets):
                    self._conn.rollback()
                    return False
            now = int(time.time())
            cursor = self._conn.execute(
                "UPDATE order_state SET state='filled', broker_ticket=?, magic_number=COALESCE(?, magic_number), "
                "comment=COALESCE(?, comment), updated_at=?, deal_ticket=COALESCE(?, deal_ticket), "
                "executed_volume=COALESCE(?, executed_volume), deal_tickets=? "
                "WHERE symbol=? AND closed_bar_timestamp=? AND state IN ('submitted','unknown','partial') "
                "AND account_login=? AND account_server=? AND account_trade_mode=?",
                (broker_ticket, magic_number, comment, now, deal_ticket, executed_volume,
                 json.dumps(sorted(set(deal_tickets))), symbol, closed_bar_timestamp, *identity),
            )
            changed = cursor.rowcount == 1
            if changed:
                self._assert_path_identity(connection=self._conn)
                self._conn.commit()
            else:
                self._conn.rollback()
        except Exception:
            if self._conn is not None:
                self._conn.rollback()
            raise
        finally:
            self.close()
        if changed:
            self._refresh_order_states()
        return changed

    def reconcile_order_filled(self, *, symbol: str, closed_bar_timestamp: int,
                               broker_ticket: int, magic_number: int | None = None,
                               comment: str | None = None, deal_ticket: int | None = None,
                               executed_volume: float | None = None,
                               deal_tickets: tuple[int, ...] = ()) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="filled", token=None, broker_ticket=broker_ticket, magic_number=magic_number,
            comment=comment, reconciliation=True, deal_ticket=deal_ticket,
            executed_volume=executed_volume, deal_tickets=deal_tickets)

    def reconcile_order_partial(self, *, symbol: str, closed_bar_timestamp: int,
                                reason: str, broker_ticket: int | None,
                                deal_ticket: int | None, executed_volume: float | None,
                                deal_tickets: tuple[int, ...] = ()) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="partial", token=None, comment=reason, broker_ticket=broker_ticket,
            reconciliation=True, deal_ticket=deal_ticket, executed_volume=executed_volume,
            deal_tickets=deal_tickets)

    def reconcile_order_unknown(self, *, symbol: str, closed_bar_timestamp: int,
                                reason: str | None = None, broker_ticket: int | None = None,
                                deal_ticket: int | None = None, executed_volume: float | None = None,
                                deal_tickets: tuple[int, ...] = ()) -> bool:
        return self._transition_order(symbol=symbol, closed_bar_timestamp=closed_bar_timestamp,
            state="unknown", token=None, comment=reason, reconciliation=True,
            broker_ticket=broker_ticket, deal_ticket=deal_ticket,
            executed_volume=executed_volume, deal_tickets=deal_tickets)

    def unresolved_order_attempts(self) -> tuple[OrderStateRecord, ...]:
        """Return current submitted/unknown records, including other processes' writes."""
        self._refresh_order_states()
        return tuple(
            record for record in self._order_states.values()
            if record.state in {"submitted", "unknown", "partial"}
        )

    def get_order_state(
        self, symbol: str, closed_bar_timestamp: int
    ) -> Optional[OrderStateRecord]:
        """Return current persisted state for a symbol/bar, or None."""
        self._open_connection()
        try:
            row = self._conn.execute(
                "SELECT symbol, side, closed_bar_timestamp, order_attempted_at, "
                "order_type, volume, stop_loss, take_profit, broker_ticket, "
                "magic_number, comment, state, updated_at, deal_ticket, executed_volume, deal_tickets, "
                "account_login, account_server, account_trade_mode, correlation_id FROM order_state "
                "WHERE symbol=? AND closed_bar_timestamp=?",
                (symbol, closed_bar_timestamp),
            ).fetchone()
        finally:
            self.close()
        key = (symbol, closed_bar_timestamp)
        if row is None:
            self._order_states.pop(key, None)
            return None
        record = self._order_record_from_row(row)
        self._order_states[key] = record
        return record

    def has_order_attempt(self, symbol: str, closed_bar_timestamp: int) -> bool:
        """True if SQLite has an order reservation for this closed bar."""
        return self.get_order_state(symbol, closed_bar_timestamp) is not None

    def update_daily_risk(
        self,
        *,
        trade_date: str,
        consecutive_losses: int,
        equity_high_water_mark: float | None,
        daily_realized_loss: float,
        equity_including_floating_low: float | None,
    ) -> None:
        """Persist daily risk state after validating its durable identity."""
        if type(trade_date) is not str:
            raise ValueError("Daily-risk trade date must be canonical YYYY-MM-DD")
        try:
            parsed_trade_date = date.fromisoformat(trade_date)
        except ValueError as exc:
            raise ValueError(
                "Daily-risk trade date must be canonical YYYY-MM-DD"
            ) from exc
        if parsed_trade_date.isoformat() != trade_date:
            raise ValueError("Daily-risk trade date must be canonical YYYY-MM-DD")
        if type(consecutive_losses) is not int or consecutive_losses < 0:
            raise ValueError("Daily-risk loss count must be a nonnegative integer")
        for field_name, value in (
            ("equity high-water mark", equity_high_water_mark),
            ("daily realized loss", daily_realized_loss),
            ("floating-equity low", equity_including_floating_low),
        ):
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value)
            ):
                raise ValueError(f"Daily-risk {field_name} must be finite")
        self._open_connection()
        now = int(time.time())
        state = DailyRiskState(
            trade_date=trade_date,
            consecutive_losses=consecutive_losses,
            equity_high_water_mark=equity_high_water_mark,
            daily_realized_loss=daily_realized_loss,
            equity_including_floating_low=equity_including_floating_low,
            updated_at=now,
        )
        try:
            self._assert_path_identity(connection=self._conn)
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
            self._assert_path_identity(connection=self._conn)
            self._conn.commit()
            self._assert_path_identity(connection=self._conn)
        finally:
            self.close()
        self._daily_state = state

    def get_daily_risk_state(self) -> Optional[DailyRiskState]:
        return self._daily_state

    def close(self) -> None:
        """Release the SQLite handle; safe to call more than once."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _symbol_lock_paths(self, symbol: str) -> tuple[Path, Path]:
        lock_key = hashlib.sha256(symbol.casefold().encode("utf-8")).hexdigest()
        lock_dir = self._db_path.parent / f"{self._db_path.name}.locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f"{lock_key}.lock"
        # A permanent hard-link anchor preserves the inode identity even if
        # the public lock pathname is replaced while another process holds it.
        anchor_path = lock_dir / f"{lock_key}.anchor"
        return lock_path, anchor_path

    def _ensure_symbol_lock_files(self, lock_path: Path, anchor_path: Path) -> tuple[int, int]:
        """Create/validate lock names against an inode binding in SQLite.

        The database binding survives replacement of both filesystem names.
        A SQLite write transaction serializes bootstrap, so no separate lock
        file or recursive identity guard is needed here. An old anchored pair
        is adopted once; an old unanchored lock is ambiguous and fails closed.
        """
        lock_key = lock_path.stem
        self._open_connection()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT st_dev, st_ino FROM symbol_lock_identity WHERE lock_key=?",
                (lock_key,),
            ).fetchone()
            expected = (int(row[0]), int(row[1])) if row is not None else None

            anchor_exists = anchor_path.exists()
            lock_exists = lock_path.exists()
            if expected is None:
                if lock_exists and not anchor_exists:
                    raise RuntimeError(
                        "Unanchored order reservation lock exists; refusing to trade"
                    )
                if not anchor_exists and not lock_exists:
                    fd = os.open(str(anchor_path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                    os.close(fd)
                    anchor_exists = True
                if anchor_exists and not lock_exists:
                    try:
                        os.link(anchor_path, lock_path)
                    except FileExistsError:
                        pass
                anchor_stat = anchor_path.stat()
                lock_stat = lock_path.stat()
                anchor_id = (anchor_stat.st_dev, anchor_stat.st_ino)
                lock_id = (lock_stat.st_dev, lock_stat.st_ino)
                if anchor_id != lock_id:
                    raise RuntimeError(
                        "Order reservation lock path was replaced; refusing to trade"
                    )
                expected = anchor_id
                self._conn.execute(
                    "INSERT INTO symbol_lock_identity (lock_key, st_dev, st_ino) VALUES (?, ?, ?)",
                    (lock_key, str(expected[0]), str(expected[1])),
                )
            else:
                # Repair a single missing hard link only when the surviving name
                # is still exactly the database-bound inode. Never adopt a new
                # inode after both names disappear or disagree with the binding.
                if not anchor_path.exists() and not lock_path.exists():
                    raise RuntimeError(
                        "Order reservation lock identity is unavailable; refusing to trade"
                    )
                for present_path in (anchor_path, lock_path):
                    if present_path.exists():
                        stat = present_path.stat()
                        if (stat.st_dev, stat.st_ino) != expected:
                            raise RuntimeError(
                                "Order reservation lock path was replaced; refusing to trade"
                            )
                if not anchor_path.exists():
                    try:
                        os.link(lock_path, anchor_path)
                    except FileExistsError:
                        pass
                if not lock_path.exists():
                    try:
                        os.link(anchor_path, lock_path)
                    except FileExistsError:
                        pass
                anchor_stat = anchor_path.stat()
                lock_stat = lock_path.stat()
                if ((anchor_stat.st_dev, anchor_stat.st_ino) != expected
                        or (lock_stat.st_dev, lock_stat.st_ino) != expected):
                    raise RuntimeError(
                        "Order reservation lock path was replaced; refusing to trade"
                    )
            self._conn.commit()
            return expected
        except Exception:
            if self._conn is not None:
                self._conn.rollback()
            raise
        finally:
            self.close()

    @staticmethod
    def _verify_symbol_lock_file(
        lock_file, lock_path: Path, anchor_path: Path, expected_id: tuple[int, int]
    ) -> None:
        """Require descriptor and both names to match SQLite's durable inode binding."""
        try:
            opened = os.fstat(lock_file.fileno())
            named = lock_path.stat()
            anchor = anchor_path.stat()
        except OSError as error:
            raise RuntimeError(
                "Order reservation lock identity changed; refusing to trade"
            ) from error
        opened_id = (opened.st_dev, opened.st_ino)
        if (opened_id != expected_id or (named.st_dev, named.st_ino) != expected_id
                or (anchor.st_dev, anchor.st_ino) != expected_id):
            raise RuntimeError(
                "Order reservation lock path was replaced; refusing to trade"
            )

    @contextmanager
    def reservation_lock(
        self, symbol: str, closed_bar_timestamp: int
    ) -> Iterator[None]:
        """Serialize submission/reconciliation for a symbol and fail closed on path swaps.

        The per-symbol lock is an OS lock (released on process death) on a
        retained file inode. A hard-link anchor lets every process detect a
        replacement pathname before entering the critical section and again
        before releasing it; a contender therefore cannot silently lock a new
        inode while the original holder is still active. SQLite's independent
        database-identity marker checks remain in force. Windows uses an
        msvcrt byte-range lock; POSIX uses flock.
        """
        del closed_bar_timestamp  # all bars for a symbol share the same lock
        lock_path, anchor_path = self._symbol_lock_paths(symbol)
        expected_id = self._ensure_symbol_lock_files(lock_path, anchor_path)
        with lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"0")
                    lock_file.flush()
                while True:
                    lock_file.seek(0)
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as error:
                        if error.errno != errno.EACCES:
                            raise
                        time.sleep(0.05)
                try:
                    self._verify_symbol_lock_file(lock_file, lock_path, anchor_path, expected_id)
                    self._verify_live_identity()
                    yield
                finally:
                    try:
                        try:
                            self._verify_symbol_lock_file(lock_file, lock_path, anchor_path, expected_id)
                        finally:
                            self._verify_live_identity()
                    finally:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    self._verify_symbol_lock_file(lock_file, lock_path, anchor_path, expected_id)
                    self._verify_live_identity()
                    yield
                finally:
                    try:
                        try:
                            self._verify_symbol_lock_file(lock_file, lock_path, anchor_path, expected_id)
                        finally:
                            self._verify_live_identity()
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
