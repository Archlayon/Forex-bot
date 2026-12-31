"""Offline regressions: normal state checks must not recreate a missing DB."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import desk_order_state
from desk_order_state import DemoOrderStateStore


SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _store(tmp_path: Path) -> DemoOrderStateStore:
    return DemoOrderStateStore(tmp_path / "journal.sqlite3")


def _assert_database_and_sidecars_absent(database: Path) -> None:
    assert not database.exists()
    for suffix in SIDECAR_SUFFIXES:
        assert not Path(str(database) + suffix).exists(), suffix


def test_normal_open_refuses_to_recreate_database_removed_after_identity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(tmp_path)
    database = store._db_path
    original_verify = store._verify_live_identity

    def verify_then_remove() -> None:
        original_verify()
        database.unlink()

    monkeypatch.setattr(store, "_verify_live_identity", verify_then_remove)
    try:
        with pytest.raises((sqlite3.Error, RuntimeError)):
            store._open_connection()
        _assert_database_and_sidecars_absent(database)
    finally:
        store.close()


def test_identity_recheck_refuses_to_recreate_database_disappearing_before_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(tmp_path)
    database = store._db_path
    original_connect = sqlite3.connect
    removed = False

    def remove_then_connect(database_arg, *args, **kwargs):
        nonlocal removed
        if not removed:
            database.unlink()
            removed = True
        return original_connect(database_arg, *args, **kwargs)

    monkeypatch.setattr(desk_order_state.sqlite3, "connect", remove_then_connect)
    try:
        with pytest.raises(RuntimeError, match="identity|verified"):
            store._assert_path_identity()
        assert removed
        _assert_database_and_sidecars_absent(database)
    finally:
        store.close()


def test_legacy_database_disappearing_before_schema_open_is_not_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recognized legacy DB must not enter the new-store create path."""
    database = tmp_path / "desk_order_state.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        """CREATE TABLE order_state (
            symbol TEXT NOT NULL, side TEXT NOT NULL,
            closed_bar_timestamp INTEGER NOT NULL, order_attempted_at INTEGER NOT NULL,
            order_type TEXT NOT NULL, volume REAL NOT NULL, stop_loss REAL,
            take_profit REAL, broker_ticket INTEGER, magic_number INTEGER,
            comment TEXT, state TEXT NOT NULL DEFAULT 'submitted', updated_at INTEGER,
            PRIMARY KEY (symbol, closed_bar_timestamp)
        )"""
    )
    connection.execute(
        "INSERT INTO order_state VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("EURUSD", "BUY", 123, 456, "BUY", 0.01, 1.0, 1.2, None, None,
         "legacy sentinel", "submitted", 456),
    )
    connection.commit()
    connection.close()

    original_connect = sqlite3.connect
    opens = 0

    def remove_before_schema_connect(database_arg, *args, **kwargs):
        nonlocal opens
        opens += 1
        # First open is the legacy-table probe; the second opens the schema
        # connection after legacy state was recognized.
        if opens == 2:
            database.unlink()
        return original_connect(database_arg, *args, **kwargs)

    monkeypatch.setattr(desk_order_state.sqlite3, "connect", remove_before_schema_connect)
    with pytest.raises((RuntimeError, sqlite3.Error), match="identity|verified|database|open"):
        DemoOrderStateStore(tmp_path / "journal.sqlite3")

    assert opens >= 2
    _assert_database_and_sidecars_absent(database)
    assert not Path(str(database) + ".identity").exists()


def test_new_store_bootstrap_refuses_path_claimed_before_exclusive_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / "racing bootstrap"
    database = directory / "desk_order_state.sqlite3"
    original_os_open = desk_order_state.os.open
    injected = False

    def create_competing_path(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal injected
        if Path(path) == database and not injected:
            injected = True
            database.parent.mkdir(parents=True, exist_ok=True)
            database.write_bytes(b"pre-existing competing data")
        if dir_fd is None:
            return original_os_open(path, flags, mode)
        return original_os_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(desk_order_state.os, "open", create_competing_path)
    with pytest.raises(RuntimeError, match="appeared|bootstrap"):
        DemoOrderStateStore(directory / "journal.sqlite3")
    assert injected
    assert database.read_bytes() == b"pre-existing competing data"
    assert not Path(str(database) + "-wal").exists()
    assert not Path(str(database) + "-shm").exists()
    assert not Path(str(database) + ".identity").exists()


def test_unc_sqlite_uri_path_is_explicitly_rejected() -> None:
    store = DemoOrderStateStore.__new__(DemoOrderStateStore)
    store._db_path = Path(r"\\server\share\state\desk_order_state.sqlite3")
    with pytest.raises(RuntimeError, match="UNC|authority"):
        store._sqlite_uri("rw")


def test_fresh_bootstrap_explicitly_creates_database_at_uri_escaped_path(tmp_path: Path) -> None:
    # Spaces, URI delimiters, percent and non-ASCII characters must remain path
    # data. UNC paths are intentionally rejected rather than URI-authority parsed.
    directory = tmp_path / "Mengo #? percent% café"
    store = DemoOrderStateStore(directory / "journal.sqlite3")
    try:
        assert store._db_path.exists()
        assert store.verify_live_identity() is None
    finally:
        store.close()

    # Restart must open the same path rather than a URI-decoded lookalike.
    restarted = DemoOrderStateStore(directory / "journal.sqlite3")
    try:
        assert restarted._db_path == directory / "desk_order_state.sqlite3"
        assert restarted.verify_live_identity() is None
    finally:
        restarted.close()
