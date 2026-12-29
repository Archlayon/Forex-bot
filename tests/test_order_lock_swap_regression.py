"""Cross-process regression for per-symbol lock-path replacement."""

from __future__ import annotations

import hashlib
import multiprocessing
import os
import queue
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import desk_order_state
from desk_order_state import DemoOrderStateStore


BAR = 1_735_689_600
SYMBOL = "EURUSD"


def _store(directory: str) -> DemoOrderStateStore:
    return DemoOrderStateStore(Path(directory) / "journal.sqlite3")


def _hold_symbol_lock(directory: str, ready, release, results) -> None:
    store = _store(directory)
    try:
        with store.reservation_lock(SYMBOL, BAR):
            ready.set()
            if not release.wait(15):
                results.put(("holder_timeout", "lock release was not signaled"))
                return
        results.put(("holder_exit", "ok"))
    except Exception as error:
        results.put(("holder_error", f"{type(error).__name__}: {error}"))
        ready.set()


def _open_then_contend(directory: str, ready, start, lock_opened, entered, results) -> None:
    store = _store(directory)
    lock_dir_name = "desk_order_state.sqlite3.locks"
    original_open = Path.open

    def observe_symbol_lock(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if path.parent.name == lock_dir_name and path.name.endswith(".lock"):
            lock_opened.set()
        return handle

    # Signal after this process has opened the exact lock pathname, but before
    # it can finish acquiring the OS lock held by the first process.
    Path.open = observe_symbol_lock
    ready.set()
    try:
        if not start.wait(15):
            raise TimeoutError("contender start gate timed out")
        with store.reservation_lock(SYMBOL, BAR):
            entered.set()
            results.put(("contender_entered", "entered"))
    except Exception as error:
        results.put(("contender_error", f"{type(error).__name__}: {error}"))


def test_windows_byte_range_branch_uses_matching_lock_and_unlock_calls(tmp_path, monkeypatch):
    """Exercise the Windows API branch with a mocked msvcrt on non-Windows CI."""
    store = _store(str(tmp_path))
    calls = []
    fake_msvcrt = SimpleNamespace(
        LK_NBLCK=1,
        LK_UNLCK=2,
        locking=lambda fd, mode, count: calls.append((fd, mode, count)),
    )
    with monkeypatch.context() as patcher:
        patcher.setitem(sys.modules, "msvcrt", fake_msvcrt)
        patcher.setattr(desk_order_state.os, "name", "nt")
        with store.reservation_lock(SYMBOL, BAR):
            pass
    acquisitions = [(fd, count) for fd, mode, count in calls if mode == fake_msvcrt.LK_NBLCK]
    releases = [(fd, count) for fd, mode, count in calls if mode == fake_msvcrt.LK_UNLCK]
    assert len(acquisitions) == 1  # the live per-symbol byte-range lock
    assert sorted(acquisitions) == sorted(releases)


def _assert_windows_sharing_violation(error: OSError, operation: str) -> str:
    """Only classify the documented Win32 in-use/share-denial errors as safe."""
    detail = f"{type(error).__name__}, winerror={getattr(error, 'winerror', None)}: {error}"
    assert os.name == "nt", f"{operation} unexpectedly failed on this platform: {detail}"
    assert isinstance(error, PermissionError) and getattr(error, "winerror", None) in (5, 32), (
        f"{operation} failed for an unexpected reason: {detail}"
    )
    return detail


def test_replacing_held_symbol_lock_fails_closed_before_entry_and_after_restart(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    directory = str(tmp_path)
    _store(directory)  # initialize the independent SQLite identity marker
    lock_key = hashlib.sha256(SYMBOL.casefold().encode("utf-8")).hexdigest()
    lock_path = tmp_path / "desk_order_state.sqlite3.locks" / f"{lock_key}.lock"

    ready_a, release_a = ctx.Event(), ctx.Event()
    ready_b, start_b, lock_opened_b, entered_b = (ctx.Event() for _ in range(4))
    results = ctx.Queue()
    holder = ctx.Process(target=_hold_symbol_lock,
                         args=(directory, ready_a, release_a, results))
    contender = ctx.Process(target=_open_then_contend,
                            args=(directory, ready_b, start_b, lock_opened_b,
                                  entered_b, results))
    holder.start()
    try:
        assert ready_a.wait(10), "holder did not acquire the per-symbol lock"
        contender.start()
        assert ready_b.wait(10), "contender did not initialize its independent store"
        start_b.set()
        assert lock_opened_b.wait(10), "contender did not open the lock path"
        assert not entered_b.is_set(), "contender entered while the holder owned the lock"

        # Windows may deny rename/delete while either process has the lock file
        # open. That denial itself prevents the dangerous swap; retain its exact
        # diagnostic, then exercise durable identity rejection once quiescent.
        replacement = tmp_path / "substitute.lock"
        replacement.write_bytes(b"replacement inode")
        sharing_denial = None
        try:
            os.replace(replacement, lock_path)
        except OSError as error:
            sharing_denial = _assert_windows_sharing_violation(error, "replace held lock path")

        release_a.set()
        holder.join(15)
        contender.join(15)
        assert not holder.is_alive(), "holder failed to finish"
        assert not contender.is_alive(), "contender failed to finish"
        collected = []
        while True:
            try:
                collected.append(results.get_nowait())
            except queue.Empty:
                break

        if sharing_denial is None:
            assert not entered_b.is_set(), "contender entered on a replacement lock inode"
            assert any(name == "holder_error" and "lock path was replaced" in value.lower()
                       for name, value in collected), collected
            assert any(name == "contender_error" and "lock path was replaced" in value.lower()
                       for name, value in collected), collected
            assert not any(name == "contender_entered" for name, _ in collected), collected
        else:
            assert entered_b.is_set(), (
                f"Windows denied the swap ({sharing_denial}) but contender did not enter after release: "
                f"{collected}"
            )
            assert any(name == "holder_exit" for name, _ in collected), collected
            assert any(name == "contender_entered" for name, _ in collected), collected
            # The swap denied while in use is safe. Now replace it while no
            # process holds the handle and verify restart still fails closed.
            os.replace(replacement, lock_path)

        restarted = _store(directory)
        with pytest.raises(RuntimeError, match="lock path was replaced"):
            with restarted.reservation_lock(SYMBOL, BAR):
                pytest.fail("restarted store entered on a replaced lock path")
    finally:
        release_a.set()
        if holder.is_alive():
            holder.terminate()
            holder.join(5)
        if contender.is_alive():
            contender.terminate()
            contender.join(5)
        results.close()



def _attempt_symbol_lock(directory: str, attempted, entered, release, results) -> None:
    store = _store(directory)
    attempted.set()
    try:
        with store.reservation_lock(SYMBOL, BAR + 300):
            entered.set()
            release.wait(10)
        results.put(("attempt_exit", "ok"))
    except Exception as error:
        results.put(("attempt_error", f"{type(error).__name__}: {error}"))


def test_replacing_both_names_cannot_create_a_second_live_lock(tmp_path):
    """A DB-bound inode rejects a fresh substitute even if both names agree."""
    ctx = multiprocessing.get_context("spawn")
    directory = str(tmp_path)
    _store(directory)
    lock_key = hashlib.sha256(SYMBOL.casefold().encode("utf-8")).hexdigest()
    lock_dir = tmp_path / "desk_order_state.sqlite3.locks"
    lock_path = lock_dir / f"{lock_key}.lock"
    anchor_path = lock_dir / f"{lock_key}.anchor"

    holder_ready, release_holder = ctx.Event(), ctx.Event()
    attempt_started, entered, release_attempt = ctx.Event(), ctx.Event(), ctx.Event()
    results = ctx.Queue()
    holder = ctx.Process(target=_hold_symbol_lock,
                         args=(directory, holder_ready, release_holder, results))
    contender = ctx.Process(target=_attempt_symbol_lock,
                            args=(directory, attempt_started, entered, release_attempt, results))
    holder.start()
    try:
        assert holder_ready.wait(10), "holder did not acquire the per-symbol lock"

        # Try the dangerous live replacement first. Windows commonly denies
        # unlinking an open file; that specific sharing denial is safe. Any
        # other OS error remains a failure, not a skip.
        sharing_denial = None
        try:
            lock_path.unlink()
            anchor_path.unlink()
        except OSError as error:
            sharing_denial = _assert_windows_sharing_violation(error, "unlink held lock names")

        if sharing_denial is None:
            _install_replacement_lock_names(tmp_path, lock_path, anchor_path)
            contender.start()
            assert attempt_started.wait(10), "contender did not attempt the reservation lock"
            result = results.get(timeout=10)
            assert result[0] == "attempt_error", result
            assert "lock path was replaced" in result[1].lower(), result
            assert not entered.is_set(), "contender entered while the holder owned the original inode"
            assert holder.is_alive(), "holder unexpectedly left its critical section"

        release_holder.set()
        holder.join(10)
        assert not holder.is_alive(), "holder failed to finish"
        if contender.is_alive():
            contender.join(10)
        if contender.pid is not None:
            assert not contender.is_alive(), "contender failed to finish"

        if sharing_denial is not None:
            # No successful live unlink occurred (the first unlink is lock_path,
            # so this is the unchanged pair). Drain the holder's normal-exit
            # report before starting the validation contender.
            prior_results = []
            while True:
                try:
                    prior_results.append(results.get_nowait())
                except queue.Empty:
                    break
            assert ("holder_exit", "ok") in prior_results, (sharing_denial, prior_results)
            # Replace both names only once the Windows handle has closed, then
            # test the durable DB binding.
            _install_replacement_lock_names(tmp_path, lock_path, anchor_path)
            contender.start()
            assert attempt_started.wait(10), "contender did not attempt replacement validation"
            result = results.get(timeout=10)
            assert result[0] == "attempt_error", (sharing_denial, result)
            assert "lock path was replaced" in result[1].lower(), (sharing_denial, result)
            assert not entered.is_set(), "contender entered on the replacement inode"
            contender.join(10)
            assert not contender.is_alive(), "contender failed to finish"

        restarted = _store(directory)
        with pytest.raises(RuntimeError, match="lock path was replaced"):
            with restarted.reservation_lock(SYMBOL, BAR):
                pytest.fail("restarted store accepted replacement inode")
    finally:
        release_holder.set()
        release_attempt.set()
        if holder.is_alive():
            holder.terminate()
            holder.join(5)
        if contender.is_alive():
            contender.terminate()
            contender.join(5)
        results.close()


def _install_replacement_lock_names(tmp_path: Path, lock_path: Path, anchor_path: Path) -> None:
    """Install two hard links to one fresh inode after any live handles close."""
    for path in (lock_path, anchor_path):
        if path.exists():
            path.unlink()
    replacement = tmp_path / "substitute.lock"
    replacement.write_bytes(b"replacement inode")
    os.link(replacement, anchor_path)
    os.link(replacement, lock_path)
    replacement.unlink()


def test_two_process_contention_releases_normally_and_survives_restart(tmp_path):
    """Independent processes serialize on one lock; a fresh store can reacquire it."""
    ctx = multiprocessing.get_context("spawn")
    directory = str(tmp_path)
    _store(directory)
    holder_ready, release_holder = ctx.Event(), ctx.Event()
    contender_ready, start_contender, lock_opened, entered = (ctx.Event() for _ in range(4))
    results = ctx.Queue()
    holder = ctx.Process(target=_hold_symbol_lock,
                         args=(directory, holder_ready, release_holder, results))
    contender = ctx.Process(target=_open_then_contend,
                            args=(directory, contender_ready, start_contender,
                                  lock_opened, entered, results))
    holder.start()
    try:
        assert holder_ready.wait(10), "first process did not acquire the lock"
        contender.start()
        assert contender_ready.wait(10), "second process did not initialize its store"
        start_contender.set()
        assert lock_opened.wait(10), "second process did not open the lock file"
        assert not entered.wait(0.25), "second process entered while first process held the lock"

        release_holder.set()
        holder.join(15)
        contender.join(15)
        assert not holder.is_alive(), "first process failed to finish"
        assert not contender.is_alive(), "second process failed to finish"
        assert entered.is_set(), "second process never entered after release"

        collected = []
        while True:
            try:
                collected.append(results.get_nowait())
            except queue.Empty:
                break
        assert ("holder_exit", "ok") in collected, collected
        assert ("contender_entered", "entered") in collected, collected
        restarted = _store(directory)
        with restarted.reservation_lock(SYMBOL, BAR):
            pass
    finally:
        release_holder.set()
        if holder.is_alive():
            holder.terminate()
            holder.join(5)
        if contender.is_alive():
            contender.terminate()
            contender.join(5)
        results.close()


def test_process_crash_releases_lock_and_existing_inode_recovers(tmp_path):
    """A killed subprocess holds no multiprocessing synchronization primitive."""
    directory = str(tmp_path)
    ready_path = tmp_path / "subprocess-ready"
    release_path = tmp_path / "subprocess-release"
    script = r'''
import sys
import time
from pathlib import Path
from desk_order_state import DemoOrderStateStore

directory, ready_name, release_name = sys.argv[1:]
ready = Path(ready_name)
release = Path(release_name)
store = DemoOrderStateStore(Path(directory) / "journal.sqlite3")
with store.reservation_lock("EURUSD", 1735689600):
    ready.write_text("held", encoding="utf-8")
    deadline = time.monotonic() + 60
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
'''
    project_root = Path(__file__).resolve().parents[1]
    holder = subprocess.Popen(
        [sys.executable, "-c", script, directory, str(ready_path), str(release_path)],
        cwd=str(project_root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready_path.exists() and holder.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_path.exists(), (
            "subprocess did not acquire the per-symbol lock before timeout; "
            f"exit={holder.poll()}"
        )
        holder.terminate()
        try:
            stdout, stderr = holder.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            holder.kill()
            stdout, stderr = holder.communicate(timeout=5)
            pytest.fail(f"terminated lock holder did not exit; stdout={stdout!r}, stderr={stderr!r}")
        assert holder.returncode is not None, "terminated lock holder has no exit status"

        restarted = _store(directory)
        with restarted.reservation_lock(SYMBOL, BAR):
            pass
    finally:
        if holder.poll() is None:
            holder.terminate()
            try:
                holder.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.communicate(timeout=5)


def test_legacy_anchored_pair_is_adopted_but_unanchored_lock_fails_closed(tmp_path):
    """Upgrade accepts the previous anchored format and rejects ambiguous locks."""
    store = _store(str(tmp_path))
    lock_path, anchor_path = store._symbol_lock_paths(SYMBOL)
    anchor_path.write_bytes(b"")
    os.link(anchor_path, lock_path)

    with store.reservation_lock(SYMBOL, BAR):
        pass

    store._open_connection()
    try:
        row = store._conn.execute(
            "SELECT st_dev, st_ino FROM symbol_lock_identity WHERE lock_key=?",
            (lock_path.stem,),
        ).fetchone()
    finally:
        store.close()
    assert row == (str(anchor_path.stat().st_dev), str(anchor_path.stat().st_ino))

    other_dir = tmp_path / "unanchored"
    unanchored = _store(str(other_dir))
    old_lock_path, old_anchor_path = unanchored._symbol_lock_paths(SYMBOL)
    old_lock_path.write_bytes(b"")
    with pytest.raises(RuntimeError, match="Unanchored order reservation lock"):
        with unanchored.reservation_lock(SYMBOL, BAR):
            pytest.fail("ambiguous legacy lock was accepted")



def test_partial_bootstrap_after_crash_reuses_anchor(tmp_path):
    """A crash after anchor creation but before its link/DB row is recoverable."""
    store = _store(str(tmp_path))
    lock_path, anchor_path = store._symbol_lock_paths(SYMBOL)
    anchor_path.write_bytes(b"")

    with store.reservation_lock(SYMBOL, BAR):
        pass

    assert lock_path.exists()
    assert (lock_path.stat().st_dev, lock_path.stat().st_ino) == (
        anchor_path.stat().st_dev, anchor_path.stat().st_ino
    )
