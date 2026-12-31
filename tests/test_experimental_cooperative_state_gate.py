"""Offline tests for the explicitly experimental cooperative state gate."""
from __future__ import annotations

import multiprocessing as mp
import os
import select
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import experimental_cooperative_state_gate as gate
import native_instance_guard


class FakeWin32Api:
    """Typed fake for Win32 mutex creation/cleanup on non-Windows test hosts."""

    def __init__(self, *, handle: int | None = 123, error: int = 0, close_ok: bool = True) -> None:
        self.handle = handle
        self.create_error = error
        self.last_error = 0
        self.close_ok = close_ok
        self.calls: list[tuple[Any, ...]] = []

    def set_last_error(self, value: int) -> None:
        self.calls.append(("set_last_error", value))
        self.last_error = value

    def get_last_error(self) -> int:
        self.calls.append(("get_last_error",))
        return self.last_error

    def create_mutex(self, security: Any, initially_owned: bool, name: str) -> int | None:
        self.calls.append(("create_mutex", security, initially_owned, name))
        self.last_error = self.create_error
        return self.handle

    def close_handle(self, handle: int) -> bool:
        self.calls.append(("close_handle", handle))
        return self.close_ok


def _cooperating_maintenance_process(
    verified: Any,
    results: Any,
    bundle_path: str,
) -> None:
    """Simulate a maintenance writer that obeys the shared gate protocol."""
    if not verified.wait(10):
        results.put(("error", "verification was never reached"))
        return
    try:
        with gate.cooperative_state_gate():
            Path(bundle_path).write_text("maintenance replacement", encoding="utf-8")
        results.put(("acquired", "replacement written"))
    except gate.StateGateBusy:
        results.put(("busy", "replacement not written"))
    except Exception as exc:  # Report child exceptions instead of losing them to stderr.
        results.put(("error", f"{type(exc).__name__}: {exc}"))


class TestWindowsFakeApi:
    def test_success_holds_distinct_mutex_until_context_exit(self) -> None:
        api = FakeWin32Api()
        with gate._acquire_windows(api):
            assert ("close_handle", 123) not in api.calls
        assert api.calls.count(("close_handle", 123)) == 1
        assert ("create_mutex", None, False, gate.WINDOWS_MUTEX_NAME) in api.calls
        assert gate.WINDOWS_MUTEX_NAME != native_instance_guard.WINDOWS_MUTEX_NAME

    def test_existing_mutex_and_api_errors_fail_closed(self) -> None:
        already_exists = FakeWin32Api(error=gate.ERROR_ALREADY_EXISTS)
        with pytest.raises(gate.StateGateBusy):
            gate._acquire_windows(already_exists)
        assert already_exists.calls.count(("close_handle", 123)) == 1

        for fake in (FakeWin32Api(handle=None, error=5), FakeWin32Api(error=5)):
            with pytest.raises(gate.StateGateError):
                gate._acquire_windows(fake)
            if fake.handle is not None:
                assert fake.calls.count(("close_handle", fake.handle)) == 1

    def test_platform_api_load_failure_is_normalized_and_fails_closed(self) -> None:
        with mock.patch.object(gate, "_windows_api", side_effect=OSError("Win32 unavailable")):
            with pytest.raises(gate.StateGateError):
                gate._acquire_windows()

    def test_create_last_error_and_close_failures_fail_closed(self) -> None:
        api = FakeWin32Api()
        api.create_mutex = mock.Mock(side_effect=OSError("create failed"))
        with pytest.raises(gate.StateGateError):
            gate._acquire_windows(api)

        api = FakeWin32Api()
        api.get_last_error = mock.Mock(side_effect=OSError("last error failed"))
        with pytest.raises(gate.StateGateError):
            gate._acquire_windows(api)
        assert api.calls.count(("close_handle", 123)) == 1

        api = FakeWin32Api(close_ok=False)
        with pytest.raises(gate.StateGateError):
            with gate._acquire_windows(api):
                pass


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX flock")
def test_posix_process_holds_verification_to_fake_submit_against_cooperating_maintenance(
    tmp_path: Path,
) -> None:
    """A second process cannot enter the protocol during fake authority's critical section."""
    context = mp.get_context("spawn")
    verified = context.Event()
    results = context.Queue()
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text("verified original", encoding="utf-8")
    worker = context.Process(
        target=_cooperating_maintenance_process,
        args=(verified, results, str(bundle_path)),
    )
    worker.start()
    fake_submissions: list[str] = []
    try:
        with gate.cooperative_state_gate():
            # Fake-authority verification has succeeded; maintenance wakes and
            # attempts to enter before this fake submit callback is reached.
            assert bundle_path.read_text(encoding="utf-8") == "verified original"
            verified.set()
            result = results.get(timeout=10)
            assert result == ("busy", "replacement not written")
            fake_submissions.append(bundle_path.read_text(encoding="utf-8"))

        worker.join(timeout=10)
        assert not worker.is_alive(), "cooperating maintenance process did not exit"
        assert worker.exitcode == 0
        assert fake_submissions == ["verified original"]
        assert bundle_path.read_text(encoding="utf-8") == "verified original"
    finally:
        verified.set()
        if worker.is_alive():
            worker.terminate()
            worker.join(timeout=5)
        results.close()
        results.join_thread()


def test_bypassing_protocol_still_replaces_bundle_between_verify_and_fake_submit(
    tmp_path: Path,
) -> None:
    """Direct namespace replacement ignores the advisory gate and demonstrates its limit."""
    active = tmp_path / "state-bundle.json"
    staged = tmp_path / "replacement-bundle.json"
    active.write_text("verified version", encoding="utf-8")
    staged.write_text("uncooperative replacement", encoding="utf-8")

    # This intentionally bypasses cooperative_state_gate, just as an
    # uncooperative same-user actor can. It proves the protocol is not a boundary.
    assert active.read_text(encoding="utf-8") == "verified version"
    os.replace(staged, active)
    fake_submit_observation = active.read_text(encoding="utf-8")

    assert fake_submit_observation == "uncooperative replacement"
    assert not staged.exists()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX UID lock paths")
def test_posix_path_is_fixed_per_uid_and_independent_of_tmpdir(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    expected = gate.POSIX_LOCK_ROOT / f"archlayon-forex-state-gate-{os.getuid()}" / "bundle.lock"
    native_startup_path = (
        Path(tempfile.gettempdir()) / f"native-desk-{os.getuid()}" / "native-desk.lock"
    )
    assert gate._posix_lock_path() == expected
    assert gate._posix_lock_path() != native_startup_path


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX lock-file identity")
def test_path_replacement_is_detected_on_context_exit(monkeypatch, tmp_path: Path) -> None:
    lock_path = tmp_path / "private-gate" / "bundle.lock"
    monkeypatch.setattr(gate, "_posix_lock_path", lambda: lock_path)
    lock_path.parent.mkdir(mode=0o700)
    staged = tmp_path / "replacement.lock"
    staged.write_text("not the gate inode", encoding="utf-8")

    with pytest.raises(gate.StateGateError, match="replaced or changed"):
        with gate.cooperative_state_gate():
            os.replace(staged, lock_path)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX flock")
@pytest.mark.xfail(
    strict=True,
    reason="known limit: same-user replacement of the gate pathname creates a second lock inode",
)
def test_same_user_gate_path_replacement_cannot_split_the_gate(
    monkeypatch, tmp_path: Path,
) -> None:
    """Expected failure documents same-user path-swap bypass before exit detection."""
    lock_path = tmp_path / "private-gate" / "bundle.lock"
    monkeypatch.setattr(gate, "_posix_lock_path", lambda: lock_path)
    lock_path.parent.mkdir(mode=0o700)
    staged = tmp_path / "replacement.lock"
    staged.write_text("replacement inode", encoding="utf-8")

    original = gate._acquire_posix()
    try:
        os.replace(staged, lock_path)
        # A lock attempt can now succeed on the replacement inode even while the
        # first process still owns the original inode. Exit identity checks only
        # report the replacement later; they cannot undo an operation already run.
        try:
            contender = gate._acquire_posix()
        except gate.StateGateBusy:
            return
        contender.close()
        pytest.xfail("same-user pathname replacement split the cooperative gate")
    finally:
        original.close()


@pytest.mark.skipif(
    not (os.name == "posix" and hasattr(os, "fork") and hasattr(os, "register_at_fork")),
    reason="requires POSIX fork callbacks",
)
def test_real_fork_child_does_not_prolong_parent_lock(monkeypatch, tmp_path: Path) -> None:
    """The child closes its inherited FD, then acquires after parent releases."""
    lock_path = tmp_path / "private-gate" / "bundle.lock"
    monkeypatch.setattr(gate, "_posix_lock_path", lambda: lock_path)
    lock_path.parent.mkdir(mode=0o700)
    held = gate._acquire_posix()
    child_report_r, child_report_w = os.pipe()
    parent_release_r, parent_release_w = os.pipe()
    child_pid = None
    try:
        child_pid = os.fork()
        if child_pid == 0:
            try:
                os.close(child_report_r)
                os.close(parent_release_w)
                try:
                    try:
                        gate._acquire_posix()
                    except gate.StateGateBusy:
                        os.write(child_report_w, b"busy")
                    else:
                        os.write(child_report_w, b"unexpected-acquire")
                        os._exit(2)
                    if os.read(parent_release_r, 1) != b"x":
                        os._exit(3)
                    child_lock = gate._acquire_posix()
                    child_lock.close()
                    os.write(child_report_w, b"acquired")
                    os._exit(0)
                except BaseException as exc:
                    os.write(child_report_w, f"error:{type(exc).__name__}:{exc}".encode())
                    os._exit(4)
            finally:
                os._exit(5)

        os.close(child_report_w)
        child_report_w = -1
        os.close(parent_release_r)
        parent_release_r = -1
        readable, _, _ = select.select([child_report_r], [], [], 10)
        assert readable, "fork child did not report its initial busy result"
        assert os.read(child_report_r, 64) == b"busy"

        held.close()
        os.write(parent_release_w, b"x")
        readable, _, _ = select.select([child_report_r], [], [], 10)
        assert readable, "fork child remained blocked by an inherited lock FD"
        assert os.read(child_report_r, 64) == b"acquired"
        _, status = os.waitpid(child_pid, 0)
        child_pid = None
        assert os.waitstatus_to_exitcode(status) == 0
    finally:
        held.close()
        if child_pid is not None:
            try:
                os.kill(child_pid, 9)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(child_pid, 0)
            except ChildProcessError:
                pass
        for descriptor in (child_report_r, child_report_w, parent_release_r, parent_release_w):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
