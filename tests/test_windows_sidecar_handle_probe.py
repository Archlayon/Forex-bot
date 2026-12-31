"""Offline, non-mutating probes of Windows SQLite sidecar DELETE access.

This is an isolated experiment; it does not import the application runtime,
connect to a broker/network, submit orders, or change existing source/tests.
Only disposable temporary SQLite databases are used. On Windows it compares
DELETE-access opens of real ``-wal`` and ``-shm`` files while a reader pins a
WAL snapshot: without the candidate lease, with the candidate lease, and after
lease release with the *same* SQLite reader still open. A separate child-process
crash fixture supplies a no-live-SQLite-handle baseline.

The probe calls CreateFileW with DELETE access and share READ|WRITE|DELETE,
OPEN_EXISTING, and immediately closes a successful handle. It never calls a
rename, delete, or file-disposition API. Therefore an allowed open is evidence
only that this particular DELETE-access open was compatible with the currently
held handles; it does not itself alter the path or contents. Win32 sharing
violations (32/33) are distinguished from access denied (5), which remains
inconclusive. No expected allow/deny result is asserted.

Windows kernel/filesystem behavior is unverified until this test is run on a
supported native Windows machine. Linux runs only a real-SQLite fixture control
and skips the Win32 comparison.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_EXPECTED_LABELS = ("before-writer-commit", "committed-by-writer")

_CHILD_COMMIT_AND_CRASH = r"""
import os, sqlite3, sys
path = sys.argv[1]
conn = sqlite3.connect(path, timeout=15.0)
mode = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]
assert mode.lower() == 'wal', mode
conn.execute('PRAGMA synchronous=FULL')
conn.execute('BEGIN IMMEDIATE')
conn.execute('INSERT INTO events(label) VALUES (?)', ('committed-by-crash-child',))
conn.commit()
# Deliberately leave genuine sidecars behind; process exit closes OS handles.
os._exit(0)
"""


def _initialize_database(path: Path) -> None:
    """Make a known SQLite DB and checkpoint its initial row before probing."""
    with closing(sqlite3.connect(path, timeout=15.0)) as connection:
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise AssertionError(f"SQLite refused WAL mode: {mode!r}")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("CREATE TABLE events (label TEXT NOT NULL)")
        connection.execute("INSERT INTO events(label) VALUES (?)", ("before-writer-commit",))
        connection.commit()
        busy, _logged, _checkpointed = connection.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        if busy != 0:
            raise AssertionError(f"initial checkpoint was busy: {busy}")


def _sidecars(database: Path) -> tuple[Path, Path]:
    return Path(str(database) + "-wal"), Path(str(database) + "-shm")


def _assert_real_wal_and_shm(database: Path) -> tuple[Path, Path, int]:
    """Require nonempty SQLite sidecars and at least one complete WAL frame."""
    wal, shm = _sidecars(database)
    if not wal.is_file() or not shm.is_file():
        raise AssertionError(
            "SQLite did not leave both actual sidecars: "
            f"wal_exists={wal.exists()} shm_exists={shm.exists()}"
        )
    wal_bytes = wal.read_bytes()
    shm_size = shm.stat().st_size
    if len(wal_bytes) <= 32 or shm_size <= 0:
        raise AssertionError(f"empty/unpopulated sidecar: WAL={len(wal_bytes)} SHM={shm_size}")
    magic = int.from_bytes(wal_bytes[0:4], "big")
    if magic not in (0x377F0682, 0x377F0683):
        raise AssertionError(f"unexpected SQLite WAL magic: 0x{magic:08x}")
    page_size = int.from_bytes(wal_bytes[8:12], "big")
    if page_size == 1:
        page_size = 65_536
    if page_size < 512 or page_size > 65_536 or page_size & (page_size - 1):
        raise AssertionError(f"invalid SQLite WAL page size: {page_size}")
    frame_size = 24 + page_size
    if len(wal_bytes) < 32 + frame_size or (len(wal_bytes) - 32) % frame_size:
        raise AssertionError(f"WAL is not a whole number of frames: {len(wal_bytes)} bytes")
    return wal, shm, (len(wal_bytes) - 32) // frame_size


def _start_live_reader_and_writer(database: Path) -> tuple[sqlite3.Connection, tuple[Path, Path, int]]:
    """Hold a reader snapshot before a distinct writer commits a real WAL row."""
    keepalive = sqlite3.connect(database, timeout=15.0, isolation_level=None)
    try:
        mode = keepalive.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            raise AssertionError(f"fixture is not in WAL mode: {mode!r}")
        keepalive.execute("BEGIN")
        before = keepalive.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        if before != 1:
            raise AssertionError(f"unexpected pre-write snapshot row count: {before}")

        with closing(sqlite3.connect(database, timeout=15.0, isolation_level=None)) as writer:
            writer.execute("PRAGMA synchronous=FULL")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO events(label) VALUES (?)", ("committed-by-writer",))
            writer.commit()

        sidecars = _assert_real_wal_and_shm(database)
        # The keepalive is still on its pre-write snapshot; an independent
        # short-lived reader proves the committed row is visible via SQLite.
        with closing(sqlite3.connect(database, timeout=15.0)) as verifier:
            rows = verifier.execute("SELECT label FROM events ORDER BY rowid").fetchall()
        if tuple(row[0] for row in rows) != _EXPECTED_LABELS:
            raise AssertionError(f"SQLite did not expose expected committed rows: {rows!r}")
        return keepalive, sidecars
    except BaseException:
        try:
            keepalive.rollback()
        finally:
            keepalive.close()
        raise


def _file_facts(path: Path) -> dict[str, object]:
    """Capture stable-name, filesystem identity, size, and content fingerprint."""
    info = path.stat()
    return {
        "name": path.name,
        "device": int(info.st_dev),
        "file_id": int(info.st_ino),
        "size": int(info.st_size),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _load_win32_api():
    """Load correctly typed Win32 file-open/close functions for this probe."""
    if sys.platform != "win32":
        raise RuntimeError("Win32 probe requested outside Windows")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,  # lpFileName
        wintypes.DWORD,    # dwDesiredAccess
        wintypes.DWORD,    # dwShareMode
        wintypes.LPVOID,   # lpSecurityAttributes
        wintypes.DWORD,    # dwCreationDisposition
        wintypes.DWORD,    # dwFlagsAndAttributes
        wintypes.HANDLE,   # hTemplateFile
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    invalid_handle_value = ctypes.c_void_p(-1).value  # INVALID_HANDLE_VALUE
    return ctypes, wintypes, kernel, invalid_handle_value


def _probe_delete_access(path: Path) -> dict[str, object]:
    """Open existing file for DELETE access only; never request disposition."""
    ctypes, wintypes, kernel, invalid = _load_win32_api()
    DELETE = 0x00010000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    OPEN_EXISTING = 3

    handle = kernel.CreateFileW(
        str(path),
        DELETE,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == invalid:
        code = int(ctypes.get_last_error())
        if code in (32, 33):
            outcome = "SHARING_DENIAL"
        elif code == 5:
            outcome = "ACCESS_DENIED_INCONCLUSIVE"
        else:
            outcome = "OTHER_WINERROR_INCONCLUSIVE"
        return {
            "outcome": outcome,
            "winerror": code,
            "requested_access": "DELETE (0x00010000)",
            "share_mode": "READ|WRITE|DELETE",
            "disposition": "OPEN_EXISTING",
            "changed_by_probe": False,
        }

    # Merely opening with DELETE access is not a delete/rename: no disposition
    # is set. Always close immediately; report close failure as a test error.
    if not kernel.CloseHandle(handle):
        code = int(ctypes.get_last_error())
        raise OSError(code, f"CloseHandle failed for DELETE-access probe on {path.name}")
    return {
        "outcome": "OPENED_AND_CLOSED",
        "winerror": None,
        "requested_access": "DELETE (0x00010000)",
        "share_mode": "READ|WRITE|DELETE",
        "disposition": "OPEN_EXISTING",
        "changed_by_probe": False,
    }


def _emit_observation(observation: dict[str, object]) -> None:
    print("SIDECAR_HANDLE_PROBE " + json.dumps(observation, sort_keys=True))


def _observe_live_sidecar(scenario: str, path: Path) -> dict[str, object]:
    before = _file_facts(path)
    access = _probe_delete_access(path)
    after = _file_facts(path)
    unchanged = before == after
    observation = {
        "scenario": scenario,
        "sidecar": path.name,
        "before": before,
        "delete_access_probe": access,
        "after": after,
        "identity_size_and_bytes_unchanged": unchanged,
    }
    if not unchanged:
        raise AssertionError(f"non-mutating probe fixture changed during {scenario}: {path.name}")
    return observation


def _child_crash_fixture(database: Path) -> tuple[Path, Path, int]:
    """Leave real committed WAL/SHM files with no live SQLite process/handle."""
    _initialize_database(database)
    completed = subprocess.run(
        [sys.executable, "-c", _CHILD_COMMIT_AND_CRASH, str(database)],
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"SQLite crash child failed: rc={completed.returncode}; stderr={completed.stderr!r}"
        )
    return _assert_real_wal_and_shm(database)


class WindowsSidecarHandleProbeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux real-SQLite fixture control only")
    def test_linux_real_sqlite_fixture_control(self) -> None:
        """Exercise actual WAL snapshot/write/recovery facts without Win32 claims."""
        with tempfile.TemporaryDirectory(prefix="sidecar-handle-linux-") as temporary:
            database = Path(temporary) / "state.sqlite3"
            _initialize_database(database)
            keepalive, (wal, shm, frame_count) = _start_live_reader_and_writer(database)
            try:
                self.assertGreater(frame_count, 0)
                self.assertTrue(wal.is_file())
                self.assertTrue(shm.is_file())
                # Prove the keepalive really retains its older reader snapshot.
                self.assertEqual(keepalive.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
                _emit_observation({
                    "scenario": "linux_sqlite_fixture_control_not_win32_probe",
                    "journal_mode": "wal",
                    "live_reader_snapshot_rows": 1,
                    "committed_writer_row_visible_to_fresh_reader": True,
                    "wal_frames": frame_count,
                    "wal_bytes": wal.stat().st_size,
                    "shm_bytes": shm.stat().st_size,
                    "network_or_broker": False,
                })
            finally:
                try:
                    keepalive.rollback()
                finally:
                    keepalive.close()

    @unittest.skipUnless(sys.platform == "win32", "requires native Windows filesystem semantics")
    def test_windows_delete_access_comparison(self) -> None:
        """Collect observational results without assuming any allow/deny outcome."""
        import desk_windows_state_guard_candidate as candidate

        with tempfile.TemporaryDirectory(prefix="sidecar-handle-win-live-") as temporary:
            root = Path(temporary).resolve()
            database = root / "live.sqlite3"
            _initialize_database(database)
            keepalive, (wal, shm, frame_count) = _start_live_reader_and_writer(database)
            lease = None
            try:
                _emit_observation({
                    "scenario": "live_sqlite_keepalive_no_candidate_lease",
                    "fixture": "real WAL with active pre-write reader and committed writer frame",
                    "wal_frames": frame_count,
                    "results": [
                        _observe_live_sidecar("no_candidate_lease", sidecar)
                        for sidecar in (wal, shm)
                    ],
                })
                self.assertEqual(
                    keepalive.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1,
                    "keepalive no longer holds its pre-writer reader snapshot",
                )

                try:
                    lease = candidate.acquire_state_namespace(
                        str(root), [str(database), str(wal), str(shm)]
                    )
                except Exception as error:
                    _emit_observation({
                        "scenario": "candidate_lease_acquisition",
                        "outcome": "FAILED; leased comparison unavailable; test fails closed",
                        "error_type": type(error).__name__,
                        "error": str(error),
                    })
                    raise AssertionError(
                        "candidate lease acquisition failed; comparison incomplete"
                    ) from error

                try:
                    _emit_observation({
                        "scenario": "live_sqlite_keepalive_with_candidate_lease",
                        "fixture": "same open reader and same real sidecar names",
                        "interpretation": "observational only; no expected access outcome",
                        "results": [
                            _observe_live_sidecar("candidate_lease_held", sidecar)
                            for sidecar in (wal, shm)
                        ],
                    })
                finally:
                    lease.close()
                    lease = None
                _emit_observation({
                    "scenario": "live_sqlite_keepalive_after_candidate_lease_release",
                    "fixture": "same reader connection and transaction remain open",
                    "interpretation": "observational only; no expected access outcome",
                    "results": [
                        _observe_live_sidecar("candidate_lease_released_keepalive_open", sidecar)
                        for sidecar in (wal, shm)
                    ],
                })

            finally:
                try:
                    if lease is not None:
                        lease.close()
                finally:
                    try:
                        keepalive.rollback()
                    finally:
                        keepalive.close()

        # Separate fresh fixture: child has committed to WAL and exited abruptly;
        # the parent never opens SQLite, so no SQLite process/connection is live.
        with tempfile.TemporaryDirectory(prefix="sidecar-handle-win-crash-") as temporary:
            root = Path(temporary).resolve()
            database = root / "crash-left.sqlite3"
            wal, shm, frame_count = _child_crash_fixture(database)
            _emit_observation({
                "scenario": "child_crash_left_sidecars_no_live_sqlite_handle",
                "fixture": "child committed with synchronous=FULL and exited via os._exit",
                "wal_frames": frame_count,
                "results": [
                    _observe_live_sidecar("no_live_sqlite_process_or_connection", sidecar)
                    for sidecar in (wal, shm)
                ],
            })


if __name__ == "__main__":
    unittest.main(verbosity=2)
