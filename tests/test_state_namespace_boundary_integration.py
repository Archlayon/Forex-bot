"""Fail-closed integration acceptance for unproven order-state namespace integrity.

These tests use only temporary SQLite state and a fake submit callback. A passing
result proves the runtime refuses the handoff while namespace protection is
unavailable; it does not prove the underlying filesystem race has been solved.
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import socket
import sys
from pathlib import Path
from unittest import mock

import pytest

import desk_runtime
from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator

BAR = 1_735_689_600
SYMBOL = "EURUSD"


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    """Keep the integration tests offline even if a test regresses."""
    def blocked(*args, **kwargs):
        raise AssertionError("offline guard: network access is forbidden")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)


def _coordinator(order_state) -> DeskAgentCoordinator:
    coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
    coordinator.order_state = order_state
    coordinator._orders_attempted_bars = set()
    return coordinator


def _submit_inputs(submit):
    """Use a complete, valid demo identity so identity validation cannot mask the barrier."""
    return dict(
        symbol=SYMBOL,
        side="BUY",
        closed_bar_timestamp=BAR,
        volume=0.01,
        stop_loss=1.09,
        take_profit=1.12,
        order_type="BUY",
        account_login=77,
        account_server="Practice-A",
        account_trade_mode=0,
        submit=submit,
    )


def _assert_namespace_block(coordinator, submit):
    try:
        outcome = coordinator._reserve_and_submit(**_submit_inputs(submit))
    except RuntimeError as error:
        detail = str(error).casefold()
        assert any(word in detail for word in ("namespace", "integrity", "submission disabled")), str(error)
    else:
        assert isinstance(outcome, tuple) and len(outcome) == 2, outcome
        message, acquired = outcome
        assert acquired is False, outcome
        assert "namespace" in str(message).casefold() or "integrity" in str(message).casefold(), outcome
    submit.assert_not_called()


def _atomic_exchange_linux(left: Path, right: Path) -> None:
    """Atomically swap two same-filesystem directory names (Linux only)."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        pytest.skip("libc renameat2 is unavailable; no atomic directory exchange")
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
    """Create a stale-content clone whose DB and identity marker agree."""
    shutil.copytree(source, clone)
    database = clone / "desk_order_state.sqlite3"
    marker_path = clone / "desk_order_state.sqlite3.identity"
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    stat = database.stat()
    marker["st_dev"] = stat.st_dev
    marker["st_ino"] = stat.st_ino
    marker_path.write_text(json.dumps(marker, sort_keys=True), encoding="utf-8")


def _make_fake_broker_submit():
    """A callback that would visibly connect/send if the runtime reached it."""
    broker = mock.Mock()

    def fake_submit():
        broker.initialize()
        broker.order_send(object())
        return "filled; ticket 42"

    return broker, mock.Mock(side_effect=fake_submit)


def test_unavailable_namespace_protection_blocks_with_stop_bypassed_and_identity_complete(monkeypatch):
    """Unavailable protection is an independent pre-reservation submission stop."""
    # Introspected runtime contract: this is a source-level false-by-default
    # proof bit, not an OS containment claim or user-configurable switch.
    assert hasattr(desk_runtime, "_STATE_NAMESPACE_INTEGRITY_PROVEN")
    monkeypatch.setattr(desk_runtime, "_STATE_NAMESPACE_INTEGRITY_PROVEN", False)
    monkeypatch.setattr(desk_runtime, "automatic_submission_stop", lambda action: None)

    state = mock.Mock()
    coordinator = _coordinator(state)
    broker, submit = _make_fake_broker_submit()

    _assert_namespace_block(coordinator, submit)

    state.reservation_lock.assert_not_called()
    state.reserve_order_attempt.assert_not_called()
    state.verify_live_identity.assert_not_called()
    broker.initialize.assert_not_called()
    broker.order_send.assert_not_called()
    assert coordinator._orders_attempted_bars == set()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="atomic directory exchange requires Linux renameat2")
def test_atomic_db_marker_directory_exchange_is_blocked_without_losing_prior_state(monkeypatch, tmp_path):
    """A DB+matching-marker exchange cannot reach fake submit while protection is unavailable.

    This is a synthetic namespace replacement, not a claim that the filesystem
    race is fixed. Existing race-injection diagnostics remain useful separately.
    """
    monkeypatch.setattr(desk_runtime, "_STATE_NAMESPACE_INTEGRITY_PROVEN", False)
    monkeypatch.setattr(desk_runtime, "automatic_submission_stop", lambda action: None)

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = DemoOrderStateStore(state_dir / "journal.sqlite3")
    initial = store.reserve_order_attempt(
        symbol=SYMBOL,
        side="BUY",
        closed_bar_timestamp=BAR - 300,
        volume=0.01,
        stop_loss=1.09,
        take_profit=1.12,
        account_login=77,
        account_server="Practice-A",
        account_trade_mode=0,
    )
    assert initial.acquired is True

    clone_dir = tmp_path / "replacement-state"
    _make_identity_consistent_clone(state_dir, clone_dir)
    exchanged = False
    broker, submit = _make_fake_broker_submit()
    reservation_lock = mock.Mock(wraps=store.reservation_lock)
    reserve = mock.Mock(wraps=store.reserve_order_attempt)
    verify = mock.Mock(wraps=store.verify_live_identity)
    store.reservation_lock = reservation_lock
    store.reserve_order_attempt = reserve
    store.verify_live_identity = verify

    try:
        _atomic_exchange_linux(state_dir, clone_dir)
        exchanged = True
        coordinator = _coordinator(store)
        _assert_namespace_block(coordinator, submit)

        # The barrier must run before the state store's reservation path; the
        # replacement clone is intentionally identity-consistent, so identity
        # checks alone would not establish containment.
        reservation_lock.assert_not_called()
        reserve.assert_not_called()
        verify.assert_not_called()
        broker.initialize.assert_not_called()
        broker.order_send.assert_not_called()
        assert coordinator._orders_attempted_bars == set()
    finally:
        if exchanged:
            _atomic_exchange_linux(state_dir, clone_dir)
        store.close()

    # Returning the namespace to its original directory must reveal the durable
    # pre-existing reservation unchanged and no new attempted-bar row.
    reopened = DemoOrderStateStore(state_dir / "journal.sqlite3")
    try:
        prior = reopened.get_order_state(SYMBOL, BAR - 300)
        assert prior is not None
        assert prior.account_login == 77
        assert prior.account_server == "Practice-A"
        assert prior.account_trade_mode == 0
        assert reopened.get_order_state(SYMBOL, BAR) is None
    finally:
        reopened.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="atomic directory exchange requires Linux renameat2")
def test_atomic_handoff_race_remains_a_separate_xfail_diagnostic(monkeypatch, tmp_path):
    """Test-only bypass exposes the residual race; this is not an acceptance pass.

    The production barrier remains false. This diagnostic opts into the
    otherwise-blocked handoff only to show that an atomic DB+marker exchange
    after identity verification can still precede the fake callback. No broker
    gateway or network operation is used.
    """
    monkeypatch.setattr(desk_runtime, "_STATE_NAMESPACE_INTEGRITY_PROVEN", True)
    monkeypatch.setattr(desk_runtime, "automatic_submission_stop", lambda action: None)

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = DemoOrderStateStore(state_dir / "journal.sqlite3")
    clone_dir = tmp_path / "replacement-state"
    _make_identity_consistent_clone(state_dir, clone_dir)

    original_verify = store.verify_live_identity
    swapped = False

    def verify_then_exchange():
        nonlocal swapped
        original_verify()
        if not swapped:
            _atomic_exchange_linux(state_dir, clone_dir)
            swapped = True

    store.verify_live_identity = verify_then_exchange
    coordinator = _coordinator(store)
    submit = mock.Mock(return_value="filled; ticket 42")
    try:
        outcome = None
        caught_error = None
        try:
            outcome = coordinator._reserve_and_submit(**_submit_inputs(submit))
        except RuntimeError as error:
            caught_error = error

        if not swapped:
            # If a future change blocks before this injection point, that is a
            # real no-callback result, not a reason to require reaching the race.
            submit.assert_not_called()
            if caught_error is not None:
                assert any(word in str(caught_error).casefold() for word in
                           ("namespace", "integrity", "replaced", "changed")), str(caught_error)
            else:
                assert isinstance(outcome, tuple) and outcome[1] is False, outcome
            return

        if submit.called:
            pytest.xfail(
                "known namespace handoff race reproduced with the test-only barrier bypass; "
                "atomic DB+marker exchange still reached fake submit"
            )

        assert caught_error is not None or (isinstance(outcome, tuple) and outcome[1] is False), outcome
        submit.assert_not_called()
    finally:
        if swapped:
            _atomic_exchange_linux(state_dir, clone_dir)
        store.close()
