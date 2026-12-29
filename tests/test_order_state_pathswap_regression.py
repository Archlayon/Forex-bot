"""Cross-process fail-closed regression for order-state DB path replacement."""

from __future__ import annotations

import multiprocessing
import os
import queue
import shutil
from pathlib import Path

import pytest

from desk_order_state import DemoOrderStateStore


BAR = 1_735_689_600


def _store(directory: str) -> DemoOrderStateStore:
    return DemoOrderStateStore(Path(directory) / "journal.sqlite3")


def _hold_original_reservation(directory: str, ready, release, results) -> None:
    store = _store(directory)
    try:
        with store.reservation_lock("EURUSD", BAR):
            claim = store.reserve_order_attempt(
                symbol="EURUSD", side="buy", closed_bar_timestamp=BAR,
                volume=0.01, stop_loss=1.0, take_profit=1.1,
            )
            results.put(("holder_claim", claim.acquired))
            ready.set()
            if not release.wait(10):
                results.put(("holder_timeout", False))
                return
        results.put(("holder_exit", "ok"))
    except Exception as error:  # test process reports failures to parent
        results.put(("holder_error", f"{type(error).__name__}: {error}"))
        ready.set()


def _wait_then_try_reservation(directory: str, ready, entered, results) -> None:
    # Instantiate before the replace to verify already-live independent stores
    # revalidate the database path after acquiring the OS lock.
    store = _store(directory)
    ready.set()
    try:
        with store.reservation_lock("EURUSD", BAR):
            entered.set()
            claim = store.reserve_order_attempt(
                symbol="EURUSD", side="buy", closed_bar_timestamp=BAR,
                volume=0.01, stop_loss=1.0, take_profit=1.1,
            )
            results.put(("second_claim", claim.acquired))
    except Exception as error:
        results.put(("second_error", f"{type(error).__name__}: {error}"))


def test_path_replacement_under_active_lock_blocks_other_process_and_restart(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready_a, release_a = ctx.Event(), ctx.Event()
    ready_b, entered_b = ctx.Event(), ctx.Event()
    results = ctx.Queue()
    directory = str(tmp_path)
    db_path = tmp_path / "desk_order_state.sqlite3"
    _store(directory)  # initialize an authentic database and its identity marker
    replacement = tmp_path / "replacement.sqlite3"
    shutil.copyfile(db_path, replacement)  # stale snapshot with the same embedded UUID

    holder = ctx.Process(
        target=_hold_original_reservation,
        args=(directory, ready_a, release_a, results),
    )
    holder.start()
    assert ready_a.wait(10), "holder did not establish its reservation lock"
    assert results.get(timeout=5) == ("holder_claim", True)

    contender = ctx.Process(
        target=_wait_then_try_reservation,
        args=(directory, ready_b, entered_b, results),
    )
    contender.start()
    assert ready_b.wait(10), "contender did not initialize its independent store"
    assert not entered_b.wait(0.3), "contender bypassed the held interprocess lock"

    os.replace(replacement, db_path)

    # The contender is blocked on the original per-symbol OS lock until the
    # first reservation scope exits; it must then reject the changed path.
    release_a.set()
    holder.join(15)
    contender.join(15)
    assert not holder.is_alive(), "holder failed to release its interprocess lock"
    assert not contender.is_alive(), "contender failed to finish after lock release"
    assert not entered_b.is_set(), "contender entered the reservation critical section"

    collected = []
    while True:
        try:
            collected.append(results.get_nowait())
        except queue.Empty:
            break
    assert any(name == "holder_error" and "replaced" in value.lower()
               for name, value in collected), collected
    assert any(name == "second_error" and "replaced" in value.lower()
               for name, value in collected), collected
    assert not any(name == "second_claim" and value is True
                   for name, value in collected), collected

    # A fresh process/store cannot accept the substituted file after restart.
    with pytest.raises(RuntimeError, match="identity|replaced|unidentified"):
        _store(directory)


def test_normal_claim_conflict_and_restart_remain_durable(tmp_path):
    store = _store(str(tmp_path))
    with store.reservation_lock("EURUSD", BAR):
        first = store.reserve_order_attempt(
            symbol="EURUSD", side="buy", closed_bar_timestamp=BAR,
            volume=0.01, stop_loss=1.0, take_profit=1.1,
        )
    assert first.acquired is True

    other_instance = _store(str(tmp_path))
    duplicate = other_instance.reserve_order_attempt(
        symbol="EURUSD", side="sell", closed_bar_timestamp=BAR,
        volume=0.01, stop_loss=1.1, take_profit=1.0,
    )
    assert duplicate.acquired is False

    restarted = _store(str(tmp_path))
    same_bar = restarted.reserve_order_attempt(
        symbol="EURUSD", side="buy", closed_bar_timestamp=BAR,
        volume=0.01, stop_loss=1.0, take_profit=1.1,
    )
    next_bar = restarted.reserve_order_attempt(
        symbol="EURUSD", side="buy", closed_bar_timestamp=BAR + 300,
        volume=0.01, stop_loss=1.0, take_profit=1.1,
    )
    assert same_bar.acquired is False
    assert next_bar.acquired is True


def test_missing_identity_marker_after_bootstrap_fails_closed(tmp_path):
    _store(str(tmp_path))
    (tmp_path / "desk_order_state.sqlite3.identity").unlink()
    with pytest.raises(RuntimeError, match="identity marker is missing"):
        _store(str(tmp_path))
