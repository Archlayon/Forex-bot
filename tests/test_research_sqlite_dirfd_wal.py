"""RESEARCH ONLY: probe SQLite WAL with a /proc dirfd path across rename exchange.

This test is deliberately not production code and makes no safety guarantee.
It uses only temporary local SQLite databases and Linux renameat2; it never
imports the trading runtime, MT5, or any network-capable application component.
"""
from __future__ import annotations

import ctypes
import errno
import os
import sqlite3
import sys
from pathlib import Path

import pytest


AT_FDCWD = -100
RENAME_EXCHANGE = 2
_UNSUPPORTED_EXCHANGE_ERRNOS = {
    errno.ENOSYS,
    errno.EINVAL,
    errno.EOPNOTSUPP,
    getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
}


def _exchange_directories(left: Path, right: Path) -> None:
    """Exchange two directory names atomically, or skip unsupported hosts/fs."""
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        pytest.skip("libc does not expose renameat2")
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    result = renameat2(
        AT_FDCWD,
        os.fsencode(left),
        AT_FDCWD,
        os.fsencode(right),
        RENAME_EXCHANGE,
    )
    if result == 0:
        return
    error_number = ctypes.get_errno()
    if error_number in _UNSUPPORTED_EXCHANGE_ERRNOS:
        pytest.skip(f"filesystem/kernel does not support RENAME_EXCHANGE (errno={error_number})")
    raise OSError(error_number, os.strerror(error_number))


def _make_wal_database(path: Path, initial_value: str) -> None:
    connection = sqlite3.connect(path, timeout=2.0)
    try:
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        assert mode.lower() == "wal"
        connection.execute("CREATE TABLE evidence (value TEXT NOT NULL)")
        connection.execute("INSERT INTO evidence VALUES (?)", (initial_value,))
        connection.commit()
    finally:
        connection.close()


def _entries(directory: Path) -> tuple[str, ...]:
    return tuple(sorted(entry.name for entry in directory.iterdir()))


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not os.path.isdir("/proc/self/fd"),
    reason="research probe requires Linux procfs /proc/self/fd",
)
def test_research_fd_path_can_leave_sqlite_wal_sidecars_at_old_name(
    tmp_path: Path, record_property,
) -> None:
    """Record whether a pre-opened SQLite handle leaves WAL sidecars after exchange.

    On the observed CPython/SQLite Linux setup, the existing handle commits via
    its pre-exchange canonical pathname. The directory now at that pathname is
    the replacement, so its DB name can be paired with the original DB's WAL
    sidecars; a fresh connection through the moved directory FD then reports
    disk I/O error. Other SQLite/VFS/filesystem versions may behave differently.
    """
    original_name = tmp_path / "original-dir"
    replacement_name = tmp_path / "replacement-dir"
    original_name.mkdir()
    replacement_name.mkdir()
    _make_wal_database(original_name / "db.sqlite3", "original")
    _make_wal_database(replacement_name / "db.sqlite3", "replacement")

    directory_fd = os.open(
        original_name,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    held: sqlite3.Connection | None = None
    fresh: sqlite3.Connection | None = None
    try:
        fd_database = f"/proc/self/fd/{directory_fd}/db.sqlite3"
        realpath_before = os.path.realpath(fd_database)
        assert realpath_before == str(original_name / "db.sqlite3")

        # The database was created and verified in WAL mode above. Keep this
        # handle open but deliberately do not issue a pre-exchange query: on
        # the observed build, touching it first changes the path-resolution
        # behavior and hides the stale-sidecar case this probe is documenting.
        held = sqlite3.connect(fd_database, timeout=2.0)

        _exchange_directories(original_name, replacement_name)
        realpath_after = os.path.realpath(fd_database)
        assert realpath_after == str(replacement_name / "db.sqlite3")
        assert realpath_after != realpath_before

        held_commit: tuple[str, str] = ("ok", "")
        try:
            held.execute("INSERT INTO evidence VALUES ('written-by-pre-exchange-handle')")
            held.commit()
        except sqlite3.Error as error:
            held_commit = (type(error).__name__, str(error))

        # original_name is now the replacement directory at SQLite's old
        # canonical pathname. Capture before closing held: close/checkpoint may
        # alter or remove sidecars left by the pre-exchange connection.
        old_path_entries = _entries(original_name)
        pinned_directory_entries = _entries(replacement_name)
        stale_sidecars_at_old_name = tuple(
            name for name in old_path_entries if name in {"db.sqlite3-wal", "db.sqlite3-shm"}
        )

        fresh_result: tuple[str, str] = ("ok", "")
        fresh_rows: list[tuple[str]] | None = None
        try:
            fresh = sqlite3.connect(fd_database, timeout=2.0)
            fresh_rows = fresh.execute("SELECT value FROM evidence ORDER BY rowid").fetchall()
        except sqlite3.Error as error:
            fresh_result = (type(error).__name__, str(error))

        observed = {
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "realpath_before": realpath_before,
            "realpath_after": realpath_after,
            "held_commit": held_commit,
            "old_path_entries_now_replacement_directory": old_path_entries,
            "pinned_directory_entries_at_new_path": pinned_directory_entries,
            "fresh_result": fresh_result,
            "fresh_rows": fresh_rows,
        }
        # pytest records this experimental result in JUnit-style reports.
        record_property("research_sqlite_dirfd_wal_observation", repr(observed))
        print(f"RESEARCH ONLY SQLite /proc-fd WAL observation: {observed!r}")

        if held_commit == ("ok", ""):
            assert fresh_result == ("ok", "") or (
                stale_sidecars_at_old_name
                and fresh_result[0] == "OperationalError"
                and "disk i/o error" in fresh_result[1].lower()
            ), f"unexpected post-exchange SQLite outcome: {observed!r}"
            if fresh_result == ("ok", ""):
                assert fresh_rows == [
                    ("original",),
                    ("written-by-pre-exchange-handle",),
                ], observed
        else:
            # A SQLite build/VFS that rejects the write is also a valid
            # fail-closed outcome; retain the exact behavior in the report.
            assert held_commit[0] in {"OperationalError", "DatabaseError"}, observed
    finally:
        if fresh is not None:
            fresh.close()
        if held is not None:
            held.close()
        os.close(directory_fd)
