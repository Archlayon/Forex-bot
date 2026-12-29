"""Strictly offline research prototype for a durable order-authority state machine.

This is NOT a security mechanism. The SQLite file is merely an independently
located simulation of an authority anchor: it is NOT protected against file
rollback, deletion, replacement, or a writer with filesystem access. Never use
this module to authorize real orders or connect it to MT5, a broker, or a live
runtime. There is deliberately no reconciliation/reset API.

The only callback surface is named for research and is used with fake callables
in tests. A callback return (even "accepted") is not proof of a known final
external result. Every claimed intent remains unresolved and blocks that
account until an out-of-scope, independently authenticated reconciliation
system exists.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from typing import Callable, Iterable, TypeVar


_SCHEMA_VERSION = 1
_STATES = frozenset({"reserved", "consumed", "callback_returned", "callback_raised"})
_DDL = {
    "authority_meta": "CREATE TABLE authority_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema_version INTEGER NOT NULL CHECK(schema_version=1), initialized INTEGER NOT NULL CHECK(initialized=1)) STRICT",
    "enrolled_accounts": "CREATE TABLE enrolled_accounts (account_id TEXT NOT NULL COLLATE BINARY PRIMARY KEY CHECK(length(account_id)>0)) STRICT, WITHOUT ROWID",
    "intents": "CREATE TABLE intents (account_id TEXT NOT NULL COLLATE BINARY, idempotency_key TEXT NOT NULL COLLATE BINARY, request_bytes BLOB NOT NULL, state TEXT NOT NULL CHECK(state IN ('reserved','consumed','callback_returned','callback_raised')), PRIMARY KEY(account_id,idempotency_key), FOREIGN KEY(account_id) REFERENCES enrolled_accounts(account_id)) STRICT, WITHOUT ROWID",
}
T = TypeVar("T")


class AuthorityError(RuntimeError):
    """Base type for fail-closed authority errors."""


class AuthorityUnavailable(AuthorityError):
    """The authority database is missing or cannot be safely opened."""


class AuthorityCorrupt(AuthorityError):
    """The database is uninitialized, malformed, or internally inconsistent."""


class AccountNotEnrolled(AuthorityError):
    """The requested account was not explicitly enrolled at initialization."""


class DuplicateIntent(AuthorityError):
    """The exact account/key intent has already been recorded."""


class IntentConflict(AuthorityError):
    """An existing account/key was presented with different exact bytes."""


class PendingIntent(AuthorityError):
    """An unresolved intent already blocks this enrolled account."""


class MissingIntent(AuthorityError):
    """A required durable authority record is absent; no action is permitted."""


class Intent:
    """Exact immutable request bytes explicitly bound to an enrolled account."""

    __slots__ = ("account_id", "idempotency_key", "request_bytes", "_sealed")

    def __init__(self, account_id: str, idempotency_key: str, request_bytes: bytes) -> None:
        if type(account_id) is not str or not account_id.strip():
            raise ValueError("account_id must be a non-empty exact string")
        if type(idempotency_key) is not str or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty exact string")
        if type(request_bytes) is not bytes:
            raise ValueError("request_bytes must be immutable bytes")
        _validate_request_binding(account_id, request_bytes)
        object.__setattr__(self, "account_id", account_id)
        object.__setattr__(self, "idempotency_key", idempotency_key)
        object.__setattr__(self, "request_bytes", request_bytes)
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Intent is immutable")
        object.__setattr__(self, name, value)


def _reject_float(_value: str) -> None:
    raise ValueError("JSON floating-point values are forbidden; encode exact values as strings")


def _reject_constant(_value: str) -> None:
    raise ValueError("non-standard JSON numeric constants are forbidden")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _validate_request_binding(account_id: str, request_bytes: bytes) -> None:
    """Reject ambiguous JSON, floats, and bytes bound to a different account."""
    try:
        value = json.loads(
            request_bytes.decode("utf-8"),
            parse_float=_reject_float,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ValueError("request_bytes must be unambiguous UTF-8 JSON without floats") from exc
    if type(value) is not dict or type(value.get("account_id")) is not str:
        raise ValueError("request JSON must contain an exact string account_id")
    if value["account_id"] != account_id:
        raise ValueError("request content account_id does not match the bound account")


def _validated_account_list(accounts: Iterable[str]) -> tuple[str, ...]:
    if isinstance(accounts, (str, bytes)):
        raise ValueError("accounts must be an explicit iterable of account identities")
    result = tuple(accounts)
    if not result or any(type(a) is not str or not a.strip() for a in result):
        raise ValueError("at least one non-empty exact account identity is required")
    if len(set(result)) != len(result):
        raise ValueError("duplicate account identity")
    return result


def _paths(db_path: str | os.PathLike[str], client_dir: str | os.PathLike[str]) -> tuple[Path, Path]:
    db = Path(db_path).expanduser().resolve()
    client = Path(client_dir).expanduser().resolve()
    try:
        db.relative_to(client)
    except ValueError:
        return db, client
    raise ValueError("authority database must be outside the disposable client directory")


def initialize_authority(
    db_path: str | os.PathLike[str],
    *,
    client_dir: str | os.PathLike[str],
    enrolled_accounts: Iterable[str],
) -> None:
    """Intentionally provision a new authority DB and explicit account scope.

    This is the only create path. It refuses an existing path rather than
    silently recreating, replacing, or resetting authority state.
    """
    db, _client = _paths(db_path, client_dir)
    accounts = _validated_account_list(enrolled_accounts)
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Exclusive creation prevents accidental overwrite by this initializer.
        with db.open("xb"):
            pass
    except FileExistsError:
        raise AuthorityUnavailable("refusing to initialize over an existing authority path") from None
    try:
        conn = sqlite3.connect(db, timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            for table_name in ("authority_meta", "enrolled_accounts", "intents"):
                conn.execute(_DDL[table_name])
            conn.execute(
                "INSERT INTO authority_meta(singleton,schema_version,initialized) VALUES(1,?,1)",
                (_SCHEMA_VERSION,),
            )
            conn.executemany(
                "INSERT INTO enrolled_accounts(account_id) VALUES(?)",
                ((account,) for account in accounts),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        raise AuthorityUnavailable("could not provision authority database") from exc


class DurableResearchAuthority:
    """Per-operation SQLite authority with no process-local permit or cache."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        client_dir: str | os.PathLike[str],
        expected_accounts: Iterable[str],
    ):
        self._db, self._client = _paths(db_path, client_dir)
        self._expected_accounts = frozenset(_validated_account_list(expected_accounts))
        # Fail at construction too; every later operation revalidates in-transaction.
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._validate_authority(conn)
            conn.execute("COMMIT")
        except AuthorityError:
            self._rollback(conn)
            raise
        except sqlite3.Error as exc:
            self._rollback(conn)
            raise AuthorityUnavailable("authority database failed its transactional validation") from exc
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        if not self._db.is_file():
            raise AuthorityUnavailable("authority database is missing; explicit provisioning required")
        uri = self._db.as_uri() + "?mode=rw"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA foreign_keys").fetchone() != (1,):
                conn.close()
                raise AuthorityCorrupt("SQLite foreign-key enforcement could not be enabled")
            return conn
        except AuthorityCorrupt:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise AuthorityUnavailable("authority database cannot be safely opened") from exc

    @staticmethod
    def _normalized_sql(sql: object) -> str:
        if type(sql) is not str:
            return ""
        # Preserve quoted literals exactly; only harmless whitespace is normalized.
        return " ".join(sql.split())

    @staticmethod
    def _assert_primary_key_index(conn: sqlite3.Connection, table: str, expected_columns: tuple[str, ...]) -> None:
        indexes = conn.execute(f'PRAGMA index_list("{table}")').fetchall()
        if len(indexes) != 1:
            raise AuthorityCorrupt(f"{table} must have exactly one primary-key index and no extra indexes")
        _seq, name, unique, origin, partial = indexes[0]
        if unique != 1 or origin != "pk" or partial != 0:
            raise AuthorityCorrupt(f"{table} primary key/unique index definition is invalid")
        columns = tuple(
            row[2] for row in conn.execute(f'PRAGMA index_info("{name}")').fetchall()
        )
        if columns != expected_columns:
            raise AuthorityCorrupt(f"{table} primary-key columns are invalid")

    def _validate_schema(self, conn: sqlite3.Connection) -> None:
        """Require the one exact supported schema, not self-asserted constraints."""
        objects = [
            row
            for row in conn.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
            ).fetchall()
            if not (type(row[1]) is str and row[1].startswith("sqlite_"))
        ]
        expected = {
            ("table", name, name, self._normalized_sql(ddl)) for name, ddl in _DDL.items()
        }
        actual = {
            (kind, name, table_name, self._normalized_sql(sql))
            for kind, name, table_name, sql in objects
        }
        if actual != expected:
            raise AuthorityCorrupt("authority schema has unexpected, missing, or altered objects")

        table_rows = {
            row[1]: (row[4], row[5])
            for row in conn.execute("PRAGMA table_list").fetchall()
            if row[1] in _DDL
        }
        if table_rows != {
            "authority_meta": (0, 1),
            "enrolled_accounts": (1, 1),
            "intents": (1, 1),
        }:
            raise AuthorityCorrupt("authority tables must have the exact strict/without-rowid modes")

        expected_columns = {
            "authority_meta": (("singleton", "INTEGER", 0, 1), ("schema_version", "INTEGER", 1, 0), ("initialized", "INTEGER", 1, 0)),
            "enrolled_accounts": (("account_id", "TEXT", 1, 1),),
            "intents": (("account_id", "TEXT", 1, 1), ("idempotency_key", "TEXT", 1, 2), ("request_bytes", "BLOB", 1, 0), ("state", "TEXT", 1, 0)),
        }
        for table, expected_defs in expected_columns.items():
            cols = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            got = tuple((row[1], row[2].upper(), row[3], row[5]) for row in cols)
            if got != expected_defs:
                raise AuthorityCorrupt(f"{table} has unexpected columns or primary-key ordering")

        if conn.execute('PRAGMA index_list("authority_meta")').fetchall():
            raise AuthorityCorrupt("authority_meta has unexpected indexes")
        # singleton is an INTEGER PRIMARY KEY, enforced by SQLite's rowid itself.
        self._assert_primary_key_index(conn, "enrolled_accounts", ("account_id",))
        self._assert_primary_key_index(conn, "intents", ("account_id", "idempotency_key"))
        foreign_keys = conn.execute('PRAGMA foreign_key_list("intents")').fetchall()
        if len(foreign_keys) != 1:
            raise AuthorityCorrupt("intents must have exactly one account foreign key")
        fk = foreign_keys[0]
        if (fk[2], fk[3], fk[4], fk[5], fk[6]) != (
            "enrolled_accounts", "account_id", "account_id", "NO ACTION", "NO ACTION"
        ):
            raise AuthorityCorrupt("intents account foreign key differs from the supported schema")

    def _validate_authority(self, conn: sqlite3.Connection) -> None:
        """Full schema, scope, and data audit; caller holds BEGIN IMMEDIATE."""
        self._validate_schema(conn)
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise AuthorityCorrupt("authority SQLite integrity check failed")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise AuthorityCorrupt("authority has a foreign-key violation")

        metadata = conn.execute(
            "SELECT singleton,schema_version,initialized FROM authority_meta"
        ).fetchall()
        if metadata != [(1, _SCHEMA_VERSION, 1)]:
            raise AuthorityCorrupt("authority metadata is missing, duplicated, or unsupported")

        enrolled_rows = conn.execute(
            "SELECT account_id FROM enrolled_accounts ORDER BY account_id COLLATE BINARY"
        ).fetchall()
        enrolled = [row[0] for row in enrolled_rows]
        if any(type(account) is not str or not account.strip() for account in enrolled):
            raise AuthorityCorrupt("enrolled account identities are malformed")
        if len(enrolled) != len(set(enrolled)) or frozenset(enrolled) != self._expected_accounts:
            raise AuthorityCorrupt("durable enrolled-account scope differs from configured expectations")

        seen_keys: set[tuple[str, str]] = set()
        per_account: dict[str, int] = {}
        for account, key, request, state in conn.execute(
            "SELECT account_id,idempotency_key,request_bytes,state FROM intents"
        ).fetchall():
            if (
                type(account) is not str
                or account not in self._expected_accounts
                or type(key) is not str
                or not key.strip()
                or type(request) is not bytes
                or type(state) is not str
                or state not in _STATES
            ):
                raise AuthorityCorrupt("authority intent row has invalid types, identity, or state")
            pair = (account, key)
            if pair in seen_keys:
                raise AuthorityCorrupt("duplicate account/key intent rows")
            seen_keys.add(pair)
            per_account[account] = per_account.get(account, 0) + 1
            if per_account[account] > 1:
                raise AuthorityCorrupt("multiple unresolved intent rows for one enrolled account")
            try:
                _validate_request_binding(account, request)
            except ValueError as exc:
                raise AuthorityCorrupt("durable request bytes are not bound to their account") from exc

    @staticmethod
    def _rollback(conn: sqlite3.Connection) -> None:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass

    def _assert_account_and_records(self, conn: sqlite3.Connection, account_id: str) -> list[tuple[str, bytes, str]]:
        """Audit the entire configured authority state before returning account rows."""
        try:
            self._validate_authority(conn)
            if account_id not in self._expected_accounts:
                raise AccountNotEnrolled("account is not in the configured enrollment scope")
            enrolled = conn.execute(
                "SELECT 1 FROM enrolled_accounts WHERE account_id=? COLLATE BINARY",
                (account_id,),
            ).fetchone()
            if enrolled is None:
                raise AuthorityCorrupt("configured account is missing from durable enrollment")
            return conn.execute(
                "SELECT idempotency_key, request_bytes, state FROM intents "
                "WHERE account_id=? COLLATE BINARY ORDER BY idempotency_key COLLATE BINARY",
                (account_id,),
            ).fetchall()
        except AuthorityError:
            raise
        except sqlite3.Error as exc:
            raise AuthorityCorrupt("authority account or intent records cannot be read") from exc

    def reserve(self, intent: Intent) -> None:
        """Durably reserve exact bytes before any fake callback can run."""
        if type(intent) is not Intent:
            raise TypeError("intent must be an immutable Intent")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = self._assert_account_and_records(conn, intent.account_id)
            same_key = next((row for row in rows if row[0] == intent.idempotency_key), None)
            if same_key is not None:
                if same_key[1] != intent.request_bytes:
                    raise IntentConflict("account/key already exists with different exact request bytes")
                raise DuplicateIntent("exact account/key intent was already reserved")
            if rows:
                raise PendingIntent("an unresolved intent blocks this account")
            conn.execute(
                "INSERT INTO intents(account_id,idempotency_key,request_bytes,state) "
                "VALUES(?,?,?,'reserved')",
                (intent.account_id, intent.idempotency_key, sqlite3.Binary(intent.request_bytes)),
            )
            conn.execute("COMMIT")
        except AuthorityError:
            self._rollback(conn)
            raise
        except sqlite3.Error as exc:
            self._rollback(conn)
            raise AuthorityUnavailable("authority reservation transaction failed") from exc
        finally:
            conn.close()

    def consume_and_invoke_fake(self, intent: Intent, fake_callback: Callable[[Intent], T]) -> T:
        """Durably consume once, then invoke a fake callable; never retries.

        The consume commit happens before entering the callback. Any callback
        result or exception leaves the account unresolved; a returned value is
        only callback acceptance/return, not a known final external result.
        """
        if type(intent) is not Intent:
            raise TypeError("intent must be an immutable Intent")
        if not callable(fake_callback):
            raise TypeError("research callback must be callable")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = self._assert_account_and_records(conn, intent.account_id)
            row = next((item for item in rows if item[0] == intent.idempotency_key), None)
            if row is None:
                raise MissingIntent("cannot consume without a durable reserved record")
            if row[1] != intent.request_bytes:
                raise IntentConflict("consume request does not match exact durable bytes")
            if row[2] != "reserved":
                raise DuplicateIntent("durable intent was already consumed or callback-attempted")
            cursor = conn.execute(
                "UPDATE intents SET state='consumed' WHERE account_id=? COLLATE BINARY "
                "AND idempotency_key=? COLLATE BINARY AND state='reserved' AND request_bytes=?",
                (intent.account_id, intent.idempotency_key, sqlite3.Binary(intent.request_bytes)),
            )
            if cursor.rowcount != 1:
                raise AuthorityCorrupt("atomic consume transition did not update exactly one record")
            conn.execute("COMMIT")
        except AuthorityError:
            self._rollback(conn)
            raise
        except sqlite3.Error as exc:
            self._rollback(conn)
            raise AuthorityUnavailable("authority consume transaction failed") from exc
        finally:
            conn.close()

        try:
            result = fake_callback(intent)
        except BaseException:
            self._record_callback_state(intent, "callback_raised")
            raise
        self._record_callback_state(intent, "callback_returned")
        return result

    def _record_callback_state(self, intent: Intent, state: str) -> None:
        """Record callback control-flow only; this never resolves the intent."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = self._assert_account_and_records(conn, intent.account_id)
            row = next((item for item in rows if item[0] == intent.idempotency_key), None)
            if row is None or row[1] != intent.request_bytes or row[2] != "consumed":
                raise AuthorityCorrupt("consumed intent disappeared or changed before callback outcome record")
            cursor = conn.execute(
                "UPDATE intents SET state=? WHERE account_id=? COLLATE BINARY "
                "AND idempotency_key=? COLLATE BINARY AND state='consumed' AND request_bytes=?",
                (state, intent.account_id, intent.idempotency_key, sqlite3.Binary(intent.request_bytes)),
            )
            if cursor.rowcount != 1:
                raise AuthorityCorrupt("callback outcome bookkeeping did not update exactly one record")
            conn.execute("COMMIT")
        except AuthorityError:
            self._rollback(conn)
            raise
        except sqlite3.Error as exc:
            self._rollback(conn)
            raise AuthorityUnavailable("callback outcome bookkeeping failed closed") from exc
        finally:
            conn.close()

    def state_of(self, intent: Intent) -> str:
        """Read one exact intent state, refusing missing/mismatched records."""
        if type(intent) is not Intent:
            raise TypeError("intent must be an immutable Intent")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = self._assert_account_and_records(conn, intent.account_id)
            row = next((item for item in rows if item[0] == intent.idempotency_key), None)
            if row is None:
                raise MissingIntent("no durable record exists for this intent")
            if row[1] != intent.request_bytes:
                raise IntentConflict("read request does not match exact durable bytes")
            conn.execute("COMMIT")
            return row[2]
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()


def submit_fake_once(authority: DurableResearchAuthority, intent: Intent, callback: Callable[[Intent], T]) -> T:
    """Convenience orchestration: reserve, commit consume, then call fake only."""
    if type(authority) is not DurableResearchAuthority:
        raise AuthorityUnavailable("durable research authority is missing or invalid")
    authority.reserve(intent)
    return authority.consume_and_invoke_fake(intent, callback)
