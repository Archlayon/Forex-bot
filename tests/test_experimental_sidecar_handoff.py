"""Experimental real-SQLite WAL sidecar handoff probes.

No runtime wiring, broker adapter, network call, or order is used. The Windows
case holds the standalone candidate's real DB/directory lease while a child
SQLite process creates an actual committed WAL and exits abruptly. A simulated
handoff then tries to replace that WAL with a byte-identical copy and delete the
real SHM sidecar. Either a recognized sharing denial or a confirmed operation
is acceptable as an OS result; every successful operation must be proven from
file identity/presence and bytes, and SQLite must recover the complete committed
pre-handoff rows afterward. This is an experimental test, not containment proof.

Linux runs the SQLite crash/recovery positive control only. It makes no claim
about Win32 sharing semantics.
"""
from __future__ import annotations

import errno
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

# Keep direct ``python tests/test_experimental_sidecar_handoff.py`` execution
# self-contained without requiring pytest or an installed project package.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Intentional: this import follows the direct-run sys.path bootstrap above.
import desk_windows_state_guard_candidate as candidate  # noqa: E402

_CHILD_COMMIT_AND_CRASH = r"""
import os, sqlite3, sys
path = sys.argv[1]
conn = sqlite3.connect(path, timeout=15.0)
mode = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]
assert mode.lower() == 'wal', mode
conn.execute('PRAGMA synchronous=FULL')
conn.execute('BEGIN IMMEDIATE')
conn.execute('INSERT INTO events(label) VALUES (?)', ('committed-in-wal',))
conn.commit()
# Do not run SQLite close/destructors: leave real WAL/SHM artifacts for probing.
os._exit(0)
"""

_EXPECTED_ROWS = [("checkpointed-before-lease",), ("committed-in-wal",)]


def _initialize(path: Path) -> None:
    """Create a known durable pre-state and leave no active SQLite handle."""
    with closing(sqlite3.connect(path, timeout=15.0)) as conn:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode.lower() != "wal":
            raise AssertionError(f"SQLite refused WAL mode: {mode!r}")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("CREATE TABLE events (label TEXT NOT NULL)")
        conn.execute("INSERT INTO events(label) VALUES (?)", ("checkpointed-before-lease",))
        conn.commit()
        busy, _log_frames, _checkpointed_frames = conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        if busy != 0:
            raise AssertionError(f"initial WAL checkpoint was busy: {busy}")


def _crash_commit(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD_COMMIT_AND_CRASH, str(path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
    )


def _identity(path: Path) -> tuple[int, int]:
    info = path.stat()
    return int(info.st_dev), int(info.st_ino)


def _sharing_denial(error: OSError) -> bool:
    """Accept only ordinary Windows sharing/access denials, not arbitrary errors."""
    return (
        getattr(error, "winerror", None) in {5, 32, 33}
        or error.errno in {errno.EACCES, errno.EPERM, errno.EBUSY}
    )


def _make_real_wal_and_shm(db: Path) -> tuple[Path, Path, bytes, bytes]:
    child = _crash_commit(db)
    if child.returncode != 0:
        raise AssertionError(f"SQLite crash-writer failed: rc={child.returncode}; {child.stderr}")
    wal = Path(str(db) + "-wal")
    shm = Path(str(db) + "-shm")
    if not wal.is_file() or not shm.is_file():
        raise AssertionError(
            "real SQLite crash process did not leave both sidecars: "
            f"wal_exists={wal.exists()} shm_exists={shm.exists()}"
        )
    wal_bytes = wal.read_bytes()
    shm_bytes = shm.read_bytes()
    if len(wal_bytes) <= 32:
        raise AssertionError(f"WAL is not a populated real sidecar: {len(wal_bytes)} bytes")
    if not shm_bytes:
        raise AssertionError("SQLite-created SHM sidecar is empty")
    return wal, shm, wal_bytes, shm_bytes


class ExperimentalSidecarHandoffTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux SQLite positive control only")
    def test_linux_real_wal_crash_recovery_positive_control(self) -> None:
        """A real committed WAL transaction survives abrupt child exit/recovery."""
        with tempfile.TemporaryDirectory(prefix="experimental-wal-linux-") as temp:
            db = Path(temp) / "state.sqlite3"
            _initialize(db)
            wal, shm, wal_bytes, shm_bytes = _make_real_wal_and_shm(db)
            measured = (len(wal_bytes), len(shm_bytes))

            with closing(sqlite3.connect(db, timeout=15.0)) as conn:
                rows = conn.execute("SELECT label FROM events ORDER BY rowid").fetchall()
                self.assertEqual(rows, _EXPECTED_ROWS)
                busy, log_frames, checkpointed_frames = conn.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone()
                self.assertEqual(busy, 0)
                self.assertEqual(log_frames, checkpointed_frames)
                self.assertGreaterEqual(checkpointed_frames, 0)

            print(
                "LINUX SQLite-only control (no candidate/Win32 claim): "
                f"WAL bytes={measured[0]}, SHM bytes={measured[1]}, "
                "abrupt-commit recovery=PASS, truncate-checkpoint=PASS"
            )

    @unittest.skipUnless(sys.platform == "win32", "requires native Windows filesystem sharing")
    def test_windows_real_wal_sidecar_operations_during_simulated_handoff(self) -> None:
        """Probe real WAL/SHM paths while candidate pins DB and directories."""
        with tempfile.TemporaryDirectory(prefix="experimental-wal-win-") as temp:
            root = Path(temp).resolve()
            db = root / "state.sqlite3"
            _initialize(db)
            db_identity_before = _identity(db)
            db_size_before = db.stat().st_size
            lease = candidate.acquire_state_namespace(str(root), [str(db)])
            callback_count = 0
            observations: dict[str, str] = {}
            try:
                wal, shm, wal_bytes_before, shm_bytes_before = _make_real_wal_and_shm(db)
                wal_identity_before = _identity(wal)
                shm_identity_before = _identity(shm)
                replacement = root / "actual-wal-copy-for-replace"
                # The replacement content comes from SQLite's actual populated
                # WAL; this is not a fabricated sidecar or arbitrary payload.
                replacement.write_bytes(wal_bytes_before)
                replacement_identity = _identity(replacement)
                self.assertNotEqual(replacement_identity, wal_identity_before)
                self.assertEqual(replacement.stat().st_size, len(wal_bytes_before))

                def simulated_callback_handoff() -> None:
                    nonlocal callback_count
                    callback_count += 1

                    try:
                        os.replace(replacement, wal)
                    except OSError as error:
                        if not _sharing_denial(error):
                            raise AssertionError(
                                f"WAL replacement failed for an unrecognized reason: {error!r}"
                            ) from error
                        observations["wal_replace"] = f"blocked (winerror={getattr(error, 'winerror', None)}, errno={error.errno})"
                        self.assertTrue(replacement.exists(), "blocked replacement consumed its source")
                        self.assertEqual(_identity(wal), wal_identity_before)
                        self.assertEqual(wal.read_bytes(), wal_bytes_before)
                    else:
                        observations["wal_replace"] = "succeeded"
                        self.assertFalse(replacement.exists(), "successful replace retained source name")
                        self.assertEqual(_identity(wal), replacement_identity)
                        self.assertEqual(wal.read_bytes(), wal_bytes_before)
                        self.assertEqual(wal.stat().st_size, len(wal_bytes_before))

                    try:
                        shm.unlink()
                    except OSError as error:
                        if not _sharing_denial(error):
                            raise AssertionError(
                                f"SHM deletion failed for an unrecognized reason: {error!r}"
                            ) from error
                        observations["shm_delete"] = f"blocked (winerror={getattr(error, 'winerror', None)}, errno={error.errno})"
                        self.assertTrue(shm.exists(), "blocked deletion removed the SHM name")
                        self.assertEqual(_identity(shm), shm_identity_before)
                        self.assertEqual(shm.read_bytes(), shm_bytes_before)
                    else:
                        observations["shm_delete"] = "succeeded"
                        self.assertFalse(shm.exists(), "successful deletion left the SHM name")

                # This is only a local simulated callback boundary. It performs
                # no order operation, network request, or runtime submission.
                simulated_callback_handoff()
                self.assertEqual(callback_count, 1)
                self.assertEqual(_identity(db), db_identity_before)
                self.assertEqual(db.stat().st_size, db_size_before)

                # SQLite must recover the complete state that existed immediately
                # before the simulated handoff, even after any confirmed sidecar
                # mutation. A committed row disappearing is a hard test failure.
                with closing(sqlite3.connect(db, timeout=15.0)) as conn:
                    rows = conn.execute("SELECT label FROM events ORDER BY rowid").fetchall()
                    self.assertEqual(rows, _EXPECTED_ROWS)
                    busy, log_frames, checkpointed_frames = conn.execute(
                        "PRAGMA wal_checkpoint(TRUNCATE)"
                    ).fetchone()
                    self.assertEqual(busy, 0)
                    self.assertEqual(log_frames, checkpointed_frames)
                    self.assertGreaterEqual(checkpointed_frames, 0)

                version = sys.getwindowsversion()
                print(
                    f"WINDOWS {version.major}.{version.minor} build {version.build}; "
                    f"Python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}; "
                    f"pre-op WAL bytes={len(wal_bytes_before)}, SHM bytes={len(shm_bytes_before)}; "
                    f"WAL replace={observations['wal_replace']}, "
                    f"SHM delete={observations['shm_delete']}; "
                    "DB identity stable, committed rows recovered, checkpoint=PASS"
                )
            finally:
                lease.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
