"""Offline SQLite WAL/SHM lifecycle experiments for the candidate Windows guard.

Linux runs only the SQLite crash/recovery positive control. The two native
sharing experiments are skipped off Windows and use the exact
``desk_windows_state_guard_candidate.acquire_state_namespace`` API. They must
be run on the target Windows 11 filesystem; mocked/fake backend results are not
substitutes. These tests do not change runtime code or prove containment.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import desk_windows_state_guard_candidate as candidate


_CHILD_COMMIT_AND_CRASH = r"""
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=10.0)
conn.execute('PRAGMA journal_mode=WAL')
conn.execute('PRAGMA synchronous=FULL')
conn.execute('BEGIN IMMEDIATE')
conn.execute('INSERT INTO events(label) VALUES (?)', ('committed-before-crash',))
conn.commit()
# Deliberately bypass sqlite3.Connection.close()/destructors. This models an
# abrupt process exit after COMMIT, leaving SQLite to recover WAL on next open.
os._exit(0)
"""


def _initialize_database(path: Path) -> None:
    with sqlite3.connect(path, timeout=10.0) as conn:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        assert mode.lower() == "wal"
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("CREATE TABLE events (label TEXT NOT NULL)")
        conn.commit()


def _crash_child_after_commit(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD_COMMIT_AND_CRASH, str(path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _recover_and_checkpoint(path: Path) -> None:
    with sqlite3.connect(path, timeout=10.0) as conn:
        rows = conn.execute("SELECT label FROM events ORDER BY rowid").fetchall()
        assert rows == [("committed-before-crash",)]
        busy, log_frames, checkpointed_frames = conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        assert busy == 0
        assert log_frames >= checkpointed_frames >= 0


def test_sqlite_wal_crash_recovery_positive_control_without_native_guard():
    """Stdlib-only control: committed WAL data survives abrupt child exit."""
    with tempfile.TemporaryDirectory(prefix="research-sqlite-wal-control-") as tmp:
        db = Path(tmp) / "state.sqlite3"
        _initialize_database(db)

        child = _crash_child_after_commit(db)
        assert child.returncode == 0, (child.stdout, child.stderr)
        _recover_and_checkpoint(db)


@pytest.mark.skipif(sys.platform != "win32", reason="requires real Windows sharing semantics")
def test_candidate_handle_allows_wal_writes_and_checkpoint_but_blocks_db_rename():
    """Actual candidate handle: write is allowed, replacement is share-denied."""
    with tempfile.TemporaryDirectory(prefix="research-sqlite-guard-write-") as tmp:
        root = Path(tmp).resolve()
        db = root / "state.sqlite3"
        moved = root / "state-renamed.sqlite3"
        _initialize_database(db)

        version = sys.getwindowsversion()
        print(f"Windows {version.major}.{version.minor} build {version.build}; {root}")
        lease = candidate.acquire_state_namespace(str(root), [str(db)])
        try:
            # The candidate asks for FILE_SHARE_WRITE and holds a read-data
            # handle, so a real SQLite writer must be attempted while held.
            with sqlite3.connect(db, timeout=10.0) as conn:
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("INSERT INTO events(label) VALUES (?)", ("guard-held-write",))
                conn.commit()
                busy, log_frames, checkpointed_frames = conn.execute(
                    "PRAGMA wal_checkpoint(FULL)"
                ).fetchone()
                assert busy == 0
                assert log_frames >= checkpointed_frames >= 0
                rows = conn.execute("SELECT label FROM events ORDER BY rowid").fetchall()
                assert rows == [("guard-held-write",)]

            with pytest.raises(OSError) as denied:
                os.replace(db, moved)
            assert getattr(denied.value, "winerror", None) in (5, 32, 33), repr(denied.value)
        finally:
            lease.close()

        # Positive control: the same rename works once the candidate lease is
        # released. This distinguishes a real share-mode result from a bad path.
        os.replace(db, moved)
        os.replace(moved, db)
        with sqlite3.connect(db, timeout=10.0) as conn:
            assert conn.execute("SELECT label FROM events").fetchall() == [("guard-held-write",)]


@pytest.mark.skipif(sys.platform != "win32", reason="requires real Windows sharing semantics")
def test_candidate_db_lease_does_not_prevent_crash_wal_sidecar_rename_and_recovery():
    """A future WAL is not in required_files; moving it is observable and reversible."""
    with tempfile.TemporaryDirectory(prefix="research-sqlite-guard-sidecar-") as tmp:
        root = Path(tmp).resolve()
        db = root / "state.sqlite3"
        wal = Path(str(db) + "-wal")
        shm = Path(str(db) + "-shm")
        parked_wal = Path(str(db) + "-wal.research-parked")
        _initialize_database(db)

        lease = candidate.acquire_state_namespace(str(root), [str(db)])
        try:
            child = _crash_child_after_commit(db)
            assert child.returncode == 0, (child.stdout, child.stderr)

            # File presence is only a precondition for this manipulation, not
            # evidence of a committed/recovered state; recovery is checked below.
            assert wal.is_file(), "abrupt WAL writer exit did not leave its WAL sidecar"
            assert wal.stat().st_size > 32, "WAL sidecar lacks a complete WAL header"
            os.replace(wal, parked_wal)
            assert parked_wal.is_file()
            os.replace(parked_wal, wal)

            # The crash released SQLite's SHM mapping. Deleting this real SHM
            # sidecar should be possible even though the DB lease remains held;
            # SQLite must reconstruct it during recovery. Fail rather than
            # treating mere DB/-wal path presence as proof of safety.
            assert shm.is_file(), "abrupt WAL writer exit did not leave its SHM sidecar"
            shm.unlink()
            assert not shm.exists()

            # Reopen performs actual SQLite WAL recovery; then checkpoint while
            # the candidate's DB/directory lease is still held.
            _recover_and_checkpoint(db)
        finally:
            lease.close()

        assert not parked_wal.exists()
