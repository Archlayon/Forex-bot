"""Experimental real-store + namespace-lease handoff checks (offline only).

This file is deliberately isolated from desk_runtime and never changes the
production namespace proof bit. The handoff below is a test-only composition of
DemoOrderStateStore, the experimental candidate lease, and a fake callback; it
is not runtime wiring or a containment claim. The Windows DB/marker and DB/WAL/
SHM experiments are supplementary limited prototypes: they cover only specific
existing paths, do not prove protection against in-place writes, aliases,
sidecar creation/removal races, or all Windows/filesystem behaviors, and must
not be treated as a fix or reason to remove production stops. Native tests run
only on Windows because POSIX rename behavior is not evidence about Win32
sharing.
"""
from __future__ import annotations

import os
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, ContextManager
from unittest import mock

import desk_windows_state_guard_candidate as candidate
from desk_order_state import DemoOrderStateStore


SYMBOL = "EURUSD"
BAR = 1_735_689_600
ACCOUNT = {
    "account_login": 77_123,
    "account_server": "Offline-Practice-A",
    "account_trade_mode": 0,
}
TICKET = 42_424


def _new_store(state_dir: Path) -> DemoOrderStateStore:
    state_dir.mkdir(parents=True, exist_ok=True)
    return DemoOrderStateStore(state_dir / "journal.sqlite3")


def _journal_mode(store: DemoOrderStateStore) -> str:
    """Read SQLite's real persistent journal mode through the real store handle."""
    store._open_connection()
    try:
        row = store._conn.execute("PRAGMA journal_mode").fetchone()
        if row is None:
            raise AssertionError("SQLite did not return a journal mode")
        return str(row[0]).lower()
    finally:
        store.close()


def _assert_database_integrity(database: Path) -> None:
    """Check a database and explicitly release the raw SQLite handle."""
    connection = sqlite3.connect(database)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        if row is None or row[0] != "ok":
            raise AssertionError(f"SQLite integrity_check failed: {row!r}")
    finally:
        connection.close()


def _run_test_only_handoff(
    store: DemoOrderStateStore,
    lease_factory: Callable[[], ContextManager[object]],
    submit: Callable[[], str],
) -> tuple[str, bool]:
    """Compose real store operations under an explicit experimental lease.

    This intentionally does not call DeskAgentCoordinator: runtime integration
    and production barriers remain untouched. Lease lifetime includes identity
    checks, committed reservation, fake callback, and receipt write.
    """
    with lease_factory():
        store.verify_live_identity()
        with store.reservation_lock(SYMBOL, BAR):
            reservation = store.reserve_order_attempt(
                symbol=SYMBOL,
                side="BUY",
                closed_bar_timestamp=BAR,
                volume=0.01,
                stop_loss=1.09,
                take_profit=1.12,
                order_type="BUY",
                **ACCOUNT,
            )
            if not reservation.acquired or reservation.owner_token is None:
                raise AssertionError("test handoff did not acquire its durable reservation")

            # Keep this actual final check separate from the fake callback, just
            # as the existing runtime handoff does; the lease is the experiment.
            store.verify_live_identity()
            action = submit()
            if action != f"filled; ticket {TICKET}":
                raise AssertionError(f"unexpected fake callback receipt: {action!r}")
            changed = store.mark_order_filled(
                symbol=SYMBOL,
                closed_bar_timestamp=BAR,
                broker_ticket=TICKET,
                reservation_token=reservation.owner_token,
                comment=action,
            )
            if not changed:
                raise AssertionError("fake receipt was not durably recorded by the real store")
            store.verify_live_identity()
            return action, True


def _deny_network():
    def blocked(*args, **kwargs):
        raise AssertionError("offline test guard: network access is forbidden")

    return (
        mock.patch.object(socket.socket, "connect", side_effect=blocked),
        mock.patch.object(socket, "create_connection", side_effect=blocked),
    )


class ExperimentalRealHandoffTests(unittest.TestCase):
    def _run_threaded_handoff(self, store, lease_factory):
        callback_entered = threading.Event()
        release_callback = threading.Event()
        outcome: list[tuple[str, bool]] = []
        errors: list[BaseException] = []
        callback_calls: list[str] = []

        def fake_submit() -> str:
            callback_calls.append("called")
            callback_entered.set()
            if not release_callback.wait(10):
                raise TimeoutError("test callback release gate timed out")
            return f"filled; ticket {TICKET}"

        def worker() -> None:
            try:
                outcome.append(_run_test_only_handoff(store, lease_factory, fake_submit))
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=worker, name="experimental-real-handoff", daemon=True)
        thread.start()
        return thread, callback_entered, release_callback, outcome, errors, callback_calls

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux-only non-guard positive control")
    def test_linux_non_guard_real_store_fake_callback_positive_control(self) -> None:
        """Real SQLite/store and callback work offline when no namespace guard is used."""
        self.assertTrue(sys.platform.startswith("linux"), "this is the Linux non-guard control")
        with tempfile.TemporaryDirectory(prefix="experimental-real-handoff-linux-") as temporary:
            state_dir = Path(temporary) / "state"
            store = _new_store(state_dir)
            try:
                database = store._db_path
                marker = store._identity_path
                self.assertTrue(database.is_file())
                self.assertGreater(database.stat().st_size, 0)
                self.assertTrue(marker.is_file())
                self.assertGreater(marker.stat().st_size, 0)
                self.assertEqual(_journal_mode(store), "wal")

                guards = _deny_network()
                with guards[0], guards[1]:
                    (thread, entered, release, outcome, errors, calls) = self._run_threaded_handoff(
                        store, nullcontext
                    )
                    try:
                        self.assertTrue(entered.wait(10), "fake callback was never reached")
                        self.assertEqual(calls, ["called"])
                    finally:
                        release.set()
                        thread.join(15)
                    self.assertFalse(thread.is_alive(), "handoff worker did not terminate")
                    self.assertEqual(errors, [])
                    self.assertEqual(outcome, [(f"filled; ticket {TICKET}", True)])

                # Reopen and read through a fresh store to prove actual SQLite
                # persistence rather than trusting the in-memory state cache.
                store.close()
                reopened = _new_store(state_dir)
                try:
                    record = reopened.get_order_state(SYMBOL, BAR)
                    self.assertIsNotNone(record)
                    self.assertEqual(record.state, "filled")
                    self.assertEqual(record.broker_ticket, TICKET)
                    self.assertEqual(
                        (record.account_login, record.account_server, record.account_trade_mode),
                        (ACCOUNT["account_login"], ACCOUNT["account_server"], ACCOUNT["account_trade_mode"]),
                    )
                    self.assertEqual(_journal_mode(reopened), "wal")
                finally:
                    reopened.close()
            finally:
                store.close()

    @unittest.skipUnless(sys.platform == "win32", "requires native Windows file-sharing semantics")
    def test_windows_native_lease_holds_through_receipt_and_blocks_db_replace(self) -> None:
        """Native candidate lease blocks a real DB replacement during fake submit."""
        with tempfile.TemporaryDirectory(prefix="experimental-real-handoff-win-db-") as temporary:
            state_dir = Path(temporary) / "state"
            store = _new_store(state_dir)
            database = store._db_path
            marker = store._identity_path
            staged_replacement = Path(temporary) / "staged-replacement.sqlite3"
            try:
                self.assertTrue(database.is_file(), "real store DB missing")
                self.assertGreater(database.stat().st_size, 0)
                self.assertTrue(marker.is_file(), "real store identity marker missing")
                self.assertGreater(marker.stat().st_size, 0)
                self.assertEqual(_journal_mode(store), "wal")
                shutil.copy2(database, staged_replacement)
                self.assertTrue(staged_replacement.is_file())
                self.assertGreater(staged_replacement.stat().st_size, 0)

                def acquire_native_lease():
                    return candidate.acquire_state_namespace(
                        str(state_dir), [str(database), str(marker)]
                    )

                guards = _deny_network()
                with guards[0], guards[1]:
                    (thread, entered, release, outcome, errors, calls) = self._run_threaded_handoff(
                        store, acquire_native_lease
                    )
                    try:
                        self.assertTrue(entered.wait(15), "guarded fake callback was never reached")
                        self.assertEqual(calls, ["called"])
                        self.assertTrue(database.is_file())
                        self.assertTrue(staged_replacement.is_file())
                        with self.assertRaises(OSError) as denied:
                            os.replace(staged_replacement, database)
                        self.assertIn(
                            getattr(denied.exception, "winerror", None), (5, 32, 33),
                            f"replacement failed for an unexpected reason: {denied.exception!r}",
                        )
                        self.assertTrue(database.is_file(), "blocked replacement removed the DB")
                        self.assertTrue(staged_replacement.is_file(), "blocked replacement consumed source")
                    finally:
                        release.set()
                        thread.join(20)
                    self.assertFalse(thread.is_alive(), "guarded handoff worker did not terminate")
                    self.assertEqual(errors, [])
                    self.assertEqual(outcome, [(f"filled; ticket {TICKET}", True)])

                # A fresh real-store reopen proves the fake receipt committed
                # before the lease exited; this precedes the positive rename.
                store.close()
                reopened = _new_store(state_dir)
                try:
                    record = reopened.get_order_state(SYMBOL, BAR)
                    self.assertIsNotNone(record)
                    self.assertEqual(record.state, "filled")
                    self.assertEqual(record.broker_ticket, TICKET)
                    self.assertEqual(
                        (record.account_login, record.account_server, record.account_trade_mode),
                        (ACCOUNT["account_login"], ACCOUNT["account_server"], ACCOUNT["account_trade_mode"]),
                    )
                    self.assertEqual(_journal_mode(reopened), "wal")
                finally:
                    reopened.close()

                # Positive control: same operation/path succeeds after lease
                # release. The temporary state is then discarded with its temp dir.
                self.assertTrue(staged_replacement.is_file())
                os.replace(staged_replacement, database)
                self.assertTrue(database.is_file())
                self.assertFalse(staged_replacement.exists())
                _assert_database_integrity(database)
            finally:
                store.close()

    @unittest.skipUnless(sys.platform == "win32", "requires native Windows file-sharing semantics")
    def test_windows_native_lease_pins_real_db_wal_shm_through_fake_handoff(self) -> None:
        """Supplementary experiment: lease existing DB/WAL/SHM during real SQLite handoff.

        A separate real SQLite reader stays open and pins a WAL snapshot while
        the store reserves and records a fake fill. Native rename attempts are
        observed during the callback and repeated after lease release. A
        post-release sharing denial is explicitly inconclusive because SQLite
        itself may still hold an OS handle; it is never counted as guard proof.
        """
        with tempfile.TemporaryDirectory(prefix="experimental-real-handoff-win-wal-",) as temporary:
            state_dir = Path(temporary) / "state"
            store = _new_store(state_dir)
            database = store._db_path
            marker = store._identity_path
            wal = Path(str(database) + "-wal")
            shm = Path(str(database) + "-shm")
            parked = {
                wal: Path(temporary) / "parked-state-wal",
                shm: Path(temporary) / "parked-state-shm",
            }
            keepalive = None
            try:
                self.assertEqual(_journal_mode(store), "wal")
                self.assertTrue(database.is_file(), "real store DB missing")
                self.assertTrue(marker.is_file(), "real store identity marker missing")

                # Open the reader before committing the seed. Otherwise the
                # store's last-connection close may checkpoint and remove WAL.
                keepalive = sqlite3.connect(database, timeout=10.0, isolation_level=None)
                self.assertEqual(
                    str(keepalive.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal"
                )
                keepalive.execute("BEGIN")
                keepalive.execute("SELECT COUNT(*) FROM order_state").fetchone()
                # The active reader snapshot keeps the committed seed in WAL.
                seed = store.reserve_order_attempt(
                    symbol=SYMBOL,
                    side="BUY",
                    closed_bar_timestamp=BAR - 300,
                    volume=0.01,
                    stop_loss=1.09,
                    take_profit=1.12,
                    **ACCOUNT,
                )
                self.assertTrue(seed.acquired)
                self.assertTrue(wal.is_file(), "SQLite did not leave a real WAL sidecar")
                self.assertGreater(wal.stat().st_size, 32, "WAL has no complete frame")
                self.assertTrue(shm.is_file(), "SQLite did not create a real SHM sidecar")
                self.assertGreater(shm.stat().st_size, 0, "SHM sidecar is empty")

                def assert_real_wal_frame() -> None:
                    contents = wal.read_bytes()
                    self.assertGreater(len(contents), 32)
                    page_size = struct.unpack(">I", contents[8:12])[0]
                    if page_size == 1:
                        page_size = 65_536
                    self.assertGreater(page_size, 0, "invalid WAL page size")
                    frame_size = 24 + page_size
                    self.assertGreaterEqual(len(contents), 32 + frame_size, "WAL has no frame")
                    self.assertEqual(
                        (len(contents) - 32) % frame_size, 0,
                        "WAL length is not a whole number of SQLite frames",
                    )

                assert_real_wal_frame()
                required = (database, marker, wal, shm)
                for path in required:
                    self.assertTrue(path.is_file(), f"required real state file absent: {path.name}")
                    self.assertGreater(path.stat().st_size, 0, f"required file empty: {path.name}")

                def acquire_native_lease():
                    # Every required path is an existing, nonempty real file;
                    # no assumed-but-absent WAL/SHM names are passed.
                    return candidate.acquire_state_namespace(
                        str(state_dir), [str(path) for path in required]
                    )

                guards = _deny_network()
                with guards[0], guards[1]:
                    (thread, entered, release, outcome, errors, calls) = self._run_threaded_handoff(
                        store, acquire_native_lease
                    )
                    try:
                        self.assertTrue(entered.wait(15), "fake callback was never reached under lease")
                        self.assertEqual(calls, ["called"], "fake callback must run exactly once")
                        assert_real_wal_frame()
                        self.assertTrue(shm.is_file(), "SHM vanished during guarded handoff")

                        blocked_errors = {}
                        for path in (wal, shm):
                            destination = parked[path]
                            self.assertFalse(destination.exists(), "park target unexpectedly exists")
                            try:
                                os.replace(path, destination)
                            except OSError as error:
                                blocked_errors[path] = error
                                self.assertIn(
                                    getattr(error, "winerror", None), (5, 32, 33),
                                    f"{path.name} mutation failed for non-sharing reason: {error!r}",
                                )
                                print(
                                    f"BLOCKED DURING CANDIDATE LEASE: {path.name} "
                                    f"winerror={getattr(error, 'winerror', None)!r}: {error!r}"
                                )
                                self.assertTrue(path.is_file(), f"blocked mutation removed {path.name}")
                                self.assertFalse(destination.exists(), "blocked mutation created park target")
                            else:
                                # Restore immediately before failing so cleanup
                                # cannot leave SQLite pointed at a displaced path.
                                if destination.exists() and not path.exists():
                                    os.replace(destination, path)
                                self.fail(f"native lease allowed {path.name} rename during fake callback")
                        self.assertEqual(set(blocked_errors), {wal, shm})
                    finally:
                        release.set()
                        thread.join(20)
                    self.assertFalse(thread.is_alive(), "guarded handoff worker did not terminate")
                    self.assertEqual(errors, [])
                    self.assertEqual(outcome, [(f"filled; ticket {TICKET}", True)])

                # The real store must have completed both reservation and receipt
                # persistence while the lease and independent reader were open.
                store.close()
                reopened = _new_store(state_dir)
                try:
                    record = reopened.get_order_state(SYMBOL, BAR)
                    self.assertIsNotNone(record)
                    self.assertEqual(record.state, "filled")
                    self.assertEqual(record.broker_ticket, TICKET)
                    self.assertEqual(
                        (record.account_login, record.account_server, record.account_trade_mode),
                        (ACCOUNT["account_login"], ACCOUNT["account_server"], ACCOUNT["account_trade_mode"]),
                    )
                    self.assertEqual(_journal_mode(reopened), "wal")
                finally:
                    reopened.close()

                # Repeat each mutation with the candidate lease released but
                # SQLite's keepalive still open. If the OS still denies a move,
                # report it as SQLite/OS-inconclusive, not as successful proof.
                for path in (wal, shm):
                    destination = parked[path]
                    self.assertTrue(path.is_file(), f"{path.name} missing before post-release probe")
                    try:
                        os.replace(path, destination)
                    except OSError as error:
                        print(
                            f"POST-RELEASE PROBE: INCONCLUSIVE after lease release for {path.name}: "
                            f"SQLite/OS still denied rename (winerror="
                            f"{getattr(error, 'winerror', None)!r}; {error!r})"
                        )
                    else:
                        self.assertTrue(destination.is_file(), f"{path.name} was not actually moved")
                        self.assertFalse(path.exists(), f"{path.name} unexpectedly remains after move")
                        os.replace(destination, path)
                        self.assertTrue(path.is_file(), f"could not restore {path.name}")
                        self.assertFalse(destination.exists(), f"parked {path.name} was not cleaned")
            finally:
                # Ensure any successfully moved file is restored before closing
                # SQLite; all files live under this disposable temp directory.
                for path, destination in parked.items():
                    if destination.exists() and not path.exists():
                        try:
                            os.replace(destination, path)
                        except OSError:
                            pass
                if keepalive is not None:
                    try:
                        keepalive.rollback()
                    except sqlite3.Error:
                        pass
                    keepalive.close()
                store.close()

    @unittest.skipUnless(sys.platform == "win32", "requires native Windows file-sharing semantics")
    def test_windows_native_lease_blocks_state_directory_rename_until_release(self) -> None:
        """Directory rename is denied under the real lease and succeeds afterward."""
        with tempfile.TemporaryDirectory(prefix="experimental-real-handoff-win-dir-") as temporary:
            parent = Path(temporary)
            state_dir = parent / "state"
            moved_dir = parent / "state-moved"
            store = _new_store(state_dir)
            database = store._db_path
            marker = store._identity_path
            try:
                self.assertTrue(state_dir.is_dir())
                self.assertTrue(database.is_file())
                self.assertGreater(database.stat().st_size, 0)
                self.assertTrue(marker.is_file())
                self.assertGreater(marker.stat().st_size, 0)
                lease = candidate.acquire_state_namespace(
                    str(state_dir), [str(database), str(marker)]
                )
                with lease:
                    with self.assertRaises(OSError) as denied:
                        os.rename(state_dir, moved_dir)
                    self.assertIn(
                        getattr(denied.exception, "winerror", None), (5, 32, 33),
                        f"directory rename failed for an unexpected reason: {denied.exception!r}",
                    )
                    self.assertTrue(state_dir.is_dir(), "blocked rename removed the state directory")
                    self.assertFalse(moved_dir.exists(), "blocked rename created its destination")

                # Positive control on the exact same directory after every
                # native lease handle has been released.
                os.rename(state_dir, moved_dir)
                self.assertFalse(state_dir.exists())
                self.assertTrue(moved_dir.is_dir())
                os.rename(moved_dir, state_dir)
                self.assertTrue(state_dir.is_dir())
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
