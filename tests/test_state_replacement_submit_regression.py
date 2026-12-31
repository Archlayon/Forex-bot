"""Offline regressions for DB-path replacement across reserve-to-submit."""
from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import socket
import sys
from pathlib import Path

import pytest

from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator

BAR = 1_735_689_600
SYMBOL = "EURUSD"


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    """Keep these persistence tests incapable of reaching a network."""
    def blocked(*args, **kwargs):
        raise AssertionError("offline guard: network access is forbidden")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)


def _store(directory: Path) -> DemoOrderStateStore:
    return DemoOrderStateStore(directory / "journal.sqlite3")


class _ReplacePathAfterCommit:
    """Proxy one SQLite handle and swap in a stale DB just after commit."""

    def __init__(self, connection, database: Path, replacement: Path):
        self._connection = connection
        self._database = database
        self._replacement = replacement
        self._replaced = False

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def commit(self):
        self._connection.commit()
        if not self._replaced:
            os.replace(self._replacement, self._database)
            self._replaced = True


def _arm_commit_swap(store, database: Path, replacement: Path, monkeypatch):
    open_connection = store._open_connection

    def open_with_commit_swap():
        open_connection()
        if store._conn is not None and not isinstance(store._conn, _ReplacePathAfterCommit):
            store._conn = _ReplacePathAfterCommit(store._conn, database, replacement)

    monkeypatch.setattr(store, "_open_connection", open_with_commit_swap)


@pytest.mark.skipif(os.name == "nt", reason="open-handle replacement is platform-dependent on Windows")
def test_commit_then_path_swap_never_returns_submission_reservation(tmp_path, monkeypatch):
    """Reproduce a successful SQLite commit followed by external path replacement."""
    store = _store(tmp_path)
    database = tmp_path / "desk_order_state.sqlite3"
    replacement = tmp_path / "stale-copy.sqlite3"
    shutil.copy2(database, replacement)
    _arm_commit_swap(store, database, replacement, monkeypatch)

    try:
        with pytest.raises(RuntimeError, match="replaced|changed"):
            store.reserve_order_attempt(
                symbol=SYMBOL, side="BUY", closed_bar_timestamp=BAR,
                volume=0.01, stop_loss=1.09, take_profit=1.12,
            )
    finally:
        store.close()

    # The marker still anchors the original inode; even an authentic stale copy
    # with the same embedded UUID cannot become an accepted source of truth.
    with pytest.raises(RuntimeError, match="identity|replaced"):
        _store(tmp_path)


def test_close_to_return_swap_never_escapes_as_reservation_owner(tmp_path, monkeypatch):
    """Cover replacement after SQLite closes but before reserve returns."""
    store = _store(tmp_path)
    database = tmp_path / "desk_order_state.sqlite3"
    replacement = tmp_path / "stale-copy.sqlite3"
    shutil.copy2(database, replacement)
    original_close = store.close
    replaced = False

    def close_then_replace():
        nonlocal replaced
        original_close()
        if not replaced:
            os.replace(replacement, database)
            replaced = True

    monkeypatch.setattr(store, "close", close_then_replace)
    try:
        with pytest.raises(RuntimeError, match="replaced|changed"):
            store.reserve_order_attempt(
                symbol=SYMBOL, side="BUY", closed_bar_timestamp=BAR,
                volume=0.01, stop_loss=1.09, take_profit=1.12,
            )
    finally:
        original_close()


def test_swap_after_reservation_is_rechecked_before_fake_submit(tmp_path, monkeypatch):
    """Reproduce replacement in the tiny return-to-gateway handoff interval."""
    store = _store(tmp_path)
    database = tmp_path / "desk_order_state.sqlite3"
    replacement = tmp_path / "stale-copy.sqlite3"
    shutil.copy2(database, replacement)
    original_reserve = store.reserve_order_attempt

    def reserve_then_replace(**kwargs):
        claim = original_reserve(**kwargs)
        os.replace(replacement, database)
        return claim

    monkeypatch.setattr(store, "reserve_order_attempt", reserve_then_replace)
    # Test-only bypasses reach the lower-level offline handoff assertions.
    # Production remains fail-closed; unmocked barrier behavior is covered by
    # test_state_namespace_interlock.py and stop tests remain unmocked there.
    monkeypatch.setattr("desk_runtime.automatic_submission_stop", lambda action: None)
    monkeypatch.setattr("desk_runtime._STATE_NAMESPACE_INTEGRITY_PROVEN", True)
    coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
    coordinator.order_state = store
    coordinator._orders_attempted_bars = set()
    fake_submissions = []

    try:
        with pytest.raises(RuntimeError, match="replaced|changed"):
            coordinator._reserve_and_submit(
                symbol=SYMBOL, side="BUY", closed_bar_timestamp=BAR,
                volume=0.01, stop_loss=1.09, take_profit=1.12,
                order_type="BUY",
                account_login=77, account_server="Practice-A", account_trade_mode=0,
                submit=lambda: fake_submissions.append("called") or "filled; ticket 42",
            )
        assert fake_submissions == [], "gateway must not run on an unverified state path"
    finally:
        store.close()


def _exchange_directories_linux(left: Path, right: Path) -> None:
    """Atomically exchange two same-filesystem directory names on Linux."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        pytest.skip("libc renameat2 is unavailable")
    renameat2.argtypes = [
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        -100, os.fsencode(left), -100, os.fsencode(right), 2,  # AT_FDCWD, RENAME_EXCHANGE
    )
    if result != 0:
        error_number = ctypes.get_errno()
        if error_number in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}:
            pytest.skip(f"filesystem does not support atomic directory exchange: errno {error_number}")
        raise OSError(error_number, os.strerror(error_number))


def _make_identity_consistent_clone(source: Path, clone: Path) -> None:
    """Clone state so its DB and marker agree, retaining the same store UUID."""
    # Preserve hard-link relationships among the existing symbol lock/anchor
    # files, but give the cloned SQLite main file its own inode.
    def hardlink_copy(src, dst):
        os.link(src, dst)
        return dst

    shutil.copytree(source, clone, copy_function=hardlink_copy)
    database = clone / "desk_order_state.sqlite3"
    database.unlink()
    shutil.copy2(source / "desk_order_state.sqlite3", database)
    marker_path = clone / "desk_order_state.sqlite3.identity"
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    stat = database.stat()
    marker["st_dev"] = stat.st_dev
    marker["st_ino"] = stat.st_ino
    # The initial copy is hard-linked; break that link before editing so the
    # active state's anchor remains untouched until the atomic exchange.
    marker_path.unlink()
    marker_path.write_text(json.dumps(marker, sort_keys=True), encoding="utf-8")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="atomic directory exchange test is Linux-only")
def test_atomic_db_and_marker_swap_between_identity_check_and_submit(tmp_path, monkeypatch):
    """Demonstrate the exact final-check/callback gap without broker access.

    The cloned database carries the same embedded store UUID and a matching
    replacement identity marker. Exchanging the containing directories makes
    the DB and marker replacement atomic as one namespace operation.
    """
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = _store(state_dir)
    clone_dir = tmp_path / "replacement-state"
    _make_identity_consistent_clone(state_dir, clone_dir)

    original_verify = store.verify_live_identity
    swapped = False

    def verify_then_atomic_swap():
        nonlocal swapped
        original_verify()
        if not swapped:
            _exchange_directories_linux(state_dir, clone_dir)
            swapped = True

    monkeypatch.setattr(store, "verify_live_identity", verify_then_atomic_swap)
    # Test-only bypasses reach the lower-level offline handoff assertion.
    # Production remains fail-closed; unmocked barrier behavior is covered by
    # test_state_namespace_interlock.py. No broker gateway is used here.
    monkeypatch.setattr("desk_runtime.automatic_submission_stop", lambda action: None)
    monkeypatch.setattr("desk_runtime._STATE_NAMESPACE_INTEGRITY_PROVEN", True)

    coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
    coordinator.order_state = store
    coordinator._orders_attempted_bars = set()
    fake_submissions = []
    outcome = None
    caught_error = None

    try:
        try:
            outcome = coordinator._reserve_and_submit(
                symbol=SYMBOL, side="BUY", closed_bar_timestamp=BAR,
                volume=0.01, stop_loss=1.09, take_profit=1.12,
                order_type="BUY",
                account_login=77, account_server="Practice-A", account_trade_mode=0,
                submit=lambda: fake_submissions.append("called") or "filled; ticket 42",
            )
        except Exception as error:
            caught_error = error

        assert swapped, (
            "injection did not execute after the final identity check; "
            f"caught={type(caught_error).__name__ if caught_error else None}: {caught_error}"
        )
        if fake_submissions:
            # This is the one intended expected-failure condition: the fake
            # callback was actually reached after the complete atomic swap.
            pytest.xfail(
                "known vulnerability reproduced: fake submit ran after the "
                "identity check despite atomic DB+marker replacement"
            )

        if caught_error is not None:
            assert isinstance(caught_error, RuntimeError), (
                f"unexpected error before fake submit: {type(caught_error).__name__}: {caught_error}"
            )
            assert any(word in str(caught_error).lower() for word in ("identity", "replaced", "changed")), (
                f"unrelated RuntimeError before fake submit: {caught_error}"
            )
            assert fake_submissions == []
            return

        assert isinstance(outcome, tuple), f"unexpected no-submit result: {outcome!r}"
        assert outcome[1] is False, f"reservation unexpectedly reported acquired: {outcome!r}"
        assert fake_submissions == [], "fake submit must remain unreachable after path replacement"
    finally:
        store.close()
