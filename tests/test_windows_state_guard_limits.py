"""Windows-only demonstrations of deliberate state-guard limits.

These tests are not runtime integrations or SQLite-connection tests. They use
only disposable temporary paths. Passing them means precisely that the main
file's no-delete lease does not protect omitted WAL/SHM names or file contents;
it does not establish a comprehensive Windows security boundary. This guard
must never be wired into runtime or used to remove existing hard stops.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import desk_windows_state_guard as guard

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="requires actual Windows filesystem semantics"
)


def _lease(state_dir: Path, database: Path):
    return guard.acquire_state_namespace(str(state_dir), [str(database)])


def test_main_db_lease_does_not_cover_omitted_wal_or_shm_names(tmp_path: Path):
    """No live SQLite connection: sidecars are simple disposable fake files."""
    state = tmp_path / "state"
    state.mkdir()
    database = state / "orders.sqlite3"
    wal = Path(str(database) + "-wal")
    shm = Path(str(database) + "-shm")
    database.write_bytes(b"database fixture")
    wal.write_bytes(b"fake WAL fixture")
    shm.write_bytes(b"fake SHM fixture")

    lease = _lease(state, database)
    try:
        captured_names = {path.casefold() for path, _ in lease.snapshot.entries}
        assert str(database).casefold() in captured_names
        assert str(wal).casefold() not in captured_names
        assert str(shm).casefold() not in captured_names

        replacement = state / "replacement-wal"
        replacement.write_bytes(b"replacement WAL fixture")
        # Replacing an omitted sidecar name succeeds while the main DB lease is
        # active. This is an observed scope limit, not a mock of Win32 semantics.
        os.replace(replacement, wal)
        assert wal.read_bytes() == b"replacement WAL fixture"
        assert database.read_bytes() == b"database fixture"
    finally:
        lease.close()


def test_no_delete_lease_does_not_make_file_contents_immutable(tmp_path: Path):
    """An alias or an already-open write handle can still mutate file bytes."""
    state = tmp_path / "state"
    state.mkdir()
    database = state / "orders.sqlite3"
    database.write_bytes(b"before")
    alias = state / "orders-hardlink.sqlite3"

    try:
        os.link(database, alias)
    except OSError as exc:
        pytest.skip(f"filesystem or policy does not support hard links: {exc}")

    lease = _lease(state, database)
    try:
        # Open a writable alias after the guard has its read-attributes handle.
        # The share mode deliberately permits writes; this is an intentional
        # negative-boundary demonstration, not a security test against ACLs.
        with alias.open("r+b") as handle:
            handle.seek(0)
            handle.write(b"mutate")
            handle.flush()
        assert database.read_bytes() == b"mutate"
    finally:
        lease.close()


def test_real_reparse_point_in_state_namespace_is_rejected_when_creatable(tmp_path: Path):
    """Create an actual directory symlink; skip only if Windows denies setup."""
    state = tmp_path / "state"
    state.mkdir()
    target = tmp_path / "real-target"
    target.mkdir()
    link = state / "redirect"
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Windows did not permit creating the reparse-point fixture: {exc}")

    database = link / "orders.sqlite3"
    # Do not create through the link: a reparse point anywhere in the guarded
    # component chain must be rejected before the missing file can be accepted.
    with pytest.raises(guard.NamespaceGuardError, match="reparse"):
        guard.acquire_state_namespace(str(state), [str(database)])
