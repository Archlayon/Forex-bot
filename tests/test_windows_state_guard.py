"""Offline adversarial tests for the experimental Windows state namespace guard.

Fake backends and mocked Win32 calls validate control flow and requested flags;
they do not establish Windows kernel behavior. The separate integration test
runs only on Windows and exercises actual local filesystem sharing semantics.
"""
from __future__ import annotations

import sys
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import desk_windows_state_guard as guard

ROOT = r"C:\state"
DB = ROOT + r"\orders.sqlite3"


@dataclass
class _OpenHandle:
    path: str
    serial: int
    closed: bool = False


class FakeBackend:
    """Deterministic path/identity backend; intentionally not an OS simulator."""

    def __init__(self):
        self.opened: list[_OpenHandle] = []
        self.closed: list[_OpenHandle] = []
        self.open_counts: dict[str, int] = {}
        self.facts_overrides: dict[str, guard.HandleFacts] = {}
        self.fail_open_path: str | None = None
        self.fail_inspect_serial: int | None = None
        self.change_identity_on_reopen: str | None = None
        self.fixed = True
        self.close_error_serials: set[int] = set()

    @staticmethod
    def _key(path: str) -> str:
        return path.casefold()

    def is_fixed_local(self, drive_root: str) -> bool:
        assert drive_root == "C:\\"
        return self.fixed

    def open_existing(self, path: str) -> _OpenHandle:
        key = self._key(path)
        if key == self._key(self.fail_open_path or ""):
            raise FileNotFoundError(path)
        serial = self.open_counts.get(key, 0) + 1
        self.open_counts[key] = serial
        handle = _OpenHandle(path, len(self.opened) + 1)
        self.opened.append(handle)
        return handle

    def inspect(self, handle: _OpenHandle) -> guard.HandleFacts:
        if handle.serial == self.fail_inspect_serial:
            raise OSError("synthetic inspect failure")
        key = self._key(handle.path)
        if key in self.facts_overrides:
            return self.facts_overrides[key]
        identity_number = 1
        if self.change_identity_on_reopen and key == self._key(self.change_identity_on_reopen):
            identity_number = self.open_counts[key]
        is_directory = handle.path.casefold() != self._key(DB)
        return guard.HandleFacts(
            attributes=0x10 if is_directory else 0,
            reparse_tag=0,
            identity=guard.FileIdentity(7, identity_number.to_bytes(16, "big")),
        )

    def close(self, handle: _OpenHandle) -> None:
        assert not handle.closed, f"handle {handle.serial} closed twice"
        handle.closed = True
        self.closed.append(handle)
        if handle.serial in self.close_error_serials:
            raise OSError("synthetic close failure")


def _all_paths() -> tuple[str, ...]:
    return ("C:\\", ROOT, DB)


def test_benign_acquisition_holds_only_first_pass_handles_until_context_exit():
    backend = FakeBackend()
    with guard.acquire_state_namespace(ROOT, [DB], backend=backend) as lease:
        assert len(backend.opened) == 2 * len(_all_paths())
        held = backend.opened[: len(_all_paths())]
        probes = backend.opened[len(_all_paths()) :]
        assert all(not handle.closed for handle in held)
        assert all(handle.closed for handle in probes)
        assert len(lease.snapshot.entries) == len(_all_paths())
        assert {identity for _, identity in lease.snapshot.entries} == {
            guard.FileIdentity(7, (1).to_bytes(16, "big"))
        }
    assert all(handle.closed for handle in backend.opened)
    lease.close()  # Explicitly idempotent.
    assert len(backend.closed) == len(backend.opened)


def test_expected_identity_mismatch_fails_closed_and_closes_every_handle():
    backend = FakeBackend()
    expected = guard.NamespaceSnapshot((("C:\\", guard.FileIdentity(99, b"x")),))
    with pytest.raises(guard.NamespaceGuardError, match="expected identity snapshot"):
        guard.acquire_state_namespace(ROOT, [DB], expected=expected, backend=backend)
    assert backend.opened
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_reopen_detects_namespace_swap_and_cleans_held_and_probe_handles():
    backend = FakeBackend()
    backend.change_identity_on_reopen = DB
    with pytest.raises(guard.NamespaceGuardError, match="identity changed during acquisition"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.opened) == 2 * len(_all_paths())
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_reparse_point_is_rejected_and_all_acquired_handles_are_closed():
    backend = FakeBackend()
    backend.facts_overrides[ROOT.casefold()] = guard.HandleFacts(
        attributes=0x10 | 0x400, reparse_tag=0xA0000003,
        identity=guard.FileIdentity(7, b"directory-id"),
    )
    with pytest.raises(guard.NamespaceGuardError, match="reparse points"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_missing_required_file_fails_closed_and_releases_prior_handles():
    backend = FakeBackend()
    backend.fail_open_path = DB
    with pytest.raises(guard.NamespaceGuardError, match="acquisition failed"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert backend.opened
    assert len(backend.closed) == len(backend.opened)


def test_non_fixed_drive_fails_closed_before_opening_any_namespace_handle():
    backend = FakeBackend()
    backend.fixed = False
    with pytest.raises(guard.NamespaceGuardError, match="fixed local drive"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert backend.opened == []


@pytest.mark.parametrize(
    "state_dir,files",
    [
        ("relative\\state", []),
        (r"\\server\share\state", []),
        (r"C:/state", []),
        (r"C:\state\..\other", []),
        (r"C:\state.", []),
        ("C:\\\\state\\\\", []),
        (ROOT, [r"C:\elsewhere\orders.sqlite3"]),
        (ROOT, [r"C:\state\sub\..\orders.sqlite3"]),
        (ROOT, [r"C:\state\NUL.db"]),
    ],
)
def test_invalid_or_out_of_namespace_paths_rejected(state_dir, files):
    backend = FakeBackend()
    with pytest.raises(guard.NamespaceGuardError):
        guard.acquire_state_namespace(state_dir, files, backend=backend)
    assert backend.opened == []


def test_context_exception_closes_lease_and_preserves_original_exception():
    backend = FakeBackend()
    with pytest.raises(ValueError, match="caller failed"):
        with guard.acquire_state_namespace(ROOT, [DB], backend=backend):
            raise ValueError("caller failed")
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_partial_inspect_failure_closes_current_and_prior_handles():
    backend = FakeBackend()
    backend.fail_inspect_serial = 2
    with pytest.raises(guard.NamespaceGuardError, match="acquisition failed"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_probe_open_failure_closes_probes_already_open_and_retained_handles():
    backend = FakeBackend()
    # C:\ is opened twice, then fail on the state directory's probe.
    original_open = backend.open_existing

    def fail_on_probe(path: str):
        if path.casefold() == ROOT.casefold() and backend.open_counts.get(path.casefold(), 0) >= 1:
            raise OSError("synthetic second-pass failure")
        return original_open(path)

    backend.open_existing = fail_on_probe  # type: ignore[method-assign]
    with pytest.raises(guard.NamespaceGuardError, match="acquisition failed"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_identity_probe_close_failure_fails_closed_and_still_closes_all_handles():
    backend = FakeBackend()
    # First retained handles occupy serials 1..3; probe close errors on serial 4.
    backend.close_error_serials.add(4)
    with pytest.raises(guard.NamespaceGuardError, match="identity-probe handles"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_lease_close_attempts_all_handles_after_one_close_fails():
    backend = FakeBackend()
    lease = guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    backend.close_error_serials.add(1)
    with pytest.raises(guard.NamespaceGuardError, match="could not be closed"):
        lease.close()
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)
    lease.close()  # Failed close is not retried against a potentially reused handle.
    assert len(backend.closed) == len(backend.opened)


def test_native_backend_rejects_unsupported_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(guard.UnsupportedPlatformError):
        guard.WindowsNamespaceBackend()
    with pytest.raises(guard.UnsupportedPlatformError):
        guard.acquire_state_namespace(ROOT, [DB])


def _mock_windows_backend(create_result=123):
    backend = guard.WindowsNamespaceBackend.__new__(guard.WindowsNamespaceBackend)
    create_file = mock.Mock(return_value=create_result)
    backend._kernel = SimpleNamespace(CreateFileW=create_file)
    backend._wintypes = wintypes
    backend._ctypes = SimpleNamespace(get_last_error=lambda: 5)
    return backend, create_file


def test_mocked_createfile_requests_no_delete_sharing_and_opens_existing_reparse_safely():
    backend, create_file = _mock_windows_backend()
    assert backend.open_existing(r"C:\state\file.db") == 123
    args = create_file.call_args.args
    assert args == (
        r"C:\state\file.db",
        backend.FILE_READ_ATTRIBUTES,
        backend.FILE_SHARE_READ | backend.FILE_SHARE_WRITE,
        None,
        backend.OPEN_EXISTING,
        backend.FILE_FLAG_BACKUP_SEMANTICS | backend.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    assert args[2] == 0x3  # FILE_SHARE_DELETE (0x4) must not be present.
    assert args[2] & 0x4 == 0


def test_mocked_createfile_invalid_handle_sentinel_fails_closed():
    invalid_handle = wintypes.HANDLE(-1).value
    assert invalid_handle is not None
    backend, _ = _mock_windows_backend(invalid_handle)
    with pytest.raises(guard.NamespaceGuardError, match="CreateFileW failed"):
        backend.open_existing(r"C:\state\file.db")


@pytest.mark.skipif(sys.platform != "win32", reason="requires actual Windows filesystem sharing")
def test_windows_real_delete_and_rename_denied_until_lease_release(tmp_path: Path):
    """Real NT kernel integration; mocks above are not evidence for this test."""
    import os

    state = tmp_path / "state"
    state.mkdir()
    database = state / "orders.sqlite3"
    database.write_bytes(b"disposable guard integration fixture")

    lease = guard.acquire_state_namespace(str(state), [str(database)])
    try:
        with pytest.raises(OSError) as delete_error:
            os.unlink(database)
        assert getattr(delete_error.value, "winerror", None) in {5, 32}
        assert database.exists()

        renamed = tmp_path / "state-renamed"
        with pytest.raises(OSError) as rename_error:
            os.rename(state, renamed)
        print(
            "W04 direct held errors (delete, directory rename):",
            (
                getattr(delete_error.value, "winerror", None),
                getattr(rename_error.value, "winerror", None),
            ),
        )
        assert getattr(rename_error.value, "winerror", None) in {5, 32}
        assert state.is_dir()
        assert not renamed.exists()
    finally:
        lease.close()

    # Positive control: same operations work once every retained handle is closed.
    renamed = tmp_path / "state-renamed"
    os.rename(state, renamed)
    moved_database = renamed / "orders-moved.sqlite3"
    os.rename(renamed / "orders.sqlite3", moved_database)
    os.unlink(moved_database)
    renamed.rmdir()
    assert not renamed.exists()
    print("W04 direct positive controls after release: passed")


__all__ = ["FakeBackend"]


class EmptyFileBackend(FakeBackend):
    """Backend exposing zero-length metadata expected from handle inspection."""

    def inspect(self, handle: _OpenHandle) -> guard.HandleFacts:
        facts = super().inspect(handle)
        if handle.path.casefold() == self._key(DB):
            # The reviewed API should expose handle-derived file size. A plain
            # fake attribute keeps this test compatible with HandleFacts growth.
            try:
                return guard.HandleFacts(
                    attributes=facts.attributes,
                    reparse_tag=facts.reparse_tag,
                    identity=facts.identity,
                    size=0,
                )
            except TypeError:
                return SimpleNamespace(
                    attributes=facts.attributes,
                    reparse_tag=facts.reparse_tag,
                    identity=facts.identity,
                    size=0,
                    is_directory=facts.is_directory,
                    is_reparse_point=facts.is_reparse_point,
                )  # type: ignore[return-value]
        return facts


def test_all_zero_file_id_is_rejected_and_handles_are_cleaned():
    backend = FakeBackend()
    backend.facts_overrides[DB.casefold()] = guard.HandleFacts(
        attributes=0, reparse_tag=0,
        identity=guard.FileIdentity(7, bytes(16)),
    )
    with pytest.raises(guard.NamespaceGuardError, match="usable file identity"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_casefold_equivalent_distinct_paths_are_rejected_before_open():
    backend = FakeBackend()
    with pytest.raises(guard.NamespaceGuardError, match="case-fold-equivalent"):
        guard.acquire_state_namespace(
            ROOT,
            [DB, r"C:\state\ORDERS.SQLITE3"],
            backend=backend,
        )
    assert backend.opened == []


def test_empty_required_file_is_rejected_and_all_handles_are_cleaned():
    backend = EmptyFileBackend()
    with pytest.raises(guard.NamespaceGuardError, match="empty"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.closed) == len(backend.opened)
    assert all(handle.closed for handle in backend.opened)


def test_cleanup_failure_is_reported_even_when_acquisition_already_failed():
    backend = FakeBackend()
    backend.fail_inspect_serial = 1
    backend.close_error_serials.add(1)
    with pytest.raises(guard.NamespaceGuardError, match="cleanup"):
        guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.closed) == len(backend.opened)


def test_nested_enter_on_same_lease_is_rejected_without_leaking_handles():
    backend = FakeBackend()
    lease = guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    with pytest.raises(guard.NamespaceGuardError, match="nested|already entered|active"):
        with lease:
            with lease:
                pytest.fail("nested lease entry unexpectedly succeeded")
    assert len(backend.closed) == len(backend.opened)


def test_explicit_fake_backend_injection_is_used_on_non_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    backend = FakeBackend()
    lease = guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert backend.opened
    assert not any(handle.closed for handle in backend.opened[: len(_all_paths())])
    lease.close()
    assert all(handle.closed for handle in backend.opened)


def _windows_attempt_delete_and_parent_rename(
    state_path: str, file_path: str, queue, *, stop_on_success: bool = False
) -> None:
    """Spawn target: report actual Win32 errors, never infer from mocks."""
    import os

    outcomes = []
    for operation, path, target in (
        ("delete", file_path, None),
        ("rename_parent", state_path, state_path + "-renamed"),
    ):
        try:
            if operation == "delete":
                os.unlink(path)
            else:
                os.rename(path, target)
        except OSError as exc:
            outcomes.append((operation, "error", getattr(exc, "winerror", None)))
        else:
            outcomes.append((operation, "success", None))
            if stop_on_success:
                queue.put(outcomes)
                return
    queue.put(outcomes)


@pytest.mark.skipif(sys.platform != "win32", reason="requires actual Windows filesystem and subprocesses")
def test_windows_spawned_process_delete_and_parent_rename_blocked_until_release(tmp_path: Path):
    """Separate process tests real sharing; not a proof against all aliases/actors."""
    import multiprocessing as mp

    state = tmp_path / "state"
    state.mkdir()
    database = state / "orders.sqlite3"
    database.write_bytes(b"nonempty disposable fixture")
    lease = guard.acquire_state_namespace(str(state), [str(database)])
    context = None
    queue = None
    worker = None
    started = False
    try:
        context = mp.get_context("spawn")
        queue = context.Queue()
        worker = context.Process(
            target=_windows_attempt_delete_and_parent_rename,
            args=(str(state), str(database), queue),
            kwargs={"stop_on_success": True},
        )
        worker.start()
        started = True
        worker.join(timeout=20)
        assert not worker.is_alive(), "Windows contender process did not exit"
        assert worker.exitcode == 0
        outcomes = queue.get(timeout=5)
        print(
            "W04 spawned held errors (operation, winerror):",
            [(name, error) for name, _, error in outcomes],
        )
        assert [(name, result) for name, result, _ in outcomes] == [
            ("delete", "error"),
            ("rename_parent", "error"),
        ]
        assert all(error in {5, 32} for _, _, error in outcomes)
        assert database.exists()
        assert state.is_dir()
    finally:
        try:
            if worker is not None and started and worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        finally:
            try:
                lease.close()
            finally:
                if queue is not None:
                    try:
                        queue.close()
                    finally:
                        queue.join_thread()

    # Positive control from a second process after lease release: same named
    # operations now succeed. This is platform evidence only when actually run
    # on Windows; Linux skips the entire integration test above.
    positive_queue = None
    positive_worker = None
    positive_started = False
    try:
        positive_queue = context.Queue()
        positive_worker = context.Process(
            target=_windows_attempt_delete_and_parent_rename,
            args=(str(state), str(database), positive_queue),
        )
        positive_worker.start()
        positive_started = True
        positive_worker.join(timeout=20)
        assert not positive_worker.is_alive(), "Windows positive-control process did not exit"
        assert positive_worker.exitcode == 0
        outcomes = positive_queue.get(timeout=5)
        assert outcomes == [
            ("delete", "success", None),
            ("rename_parent", "success", None),
        ]
        assert not state.exists()
        assert (tmp_path / "state-renamed").is_dir()
        print("W04 spawned positive controls after release: passed")
    finally:
        try:
            if positive_worker is not None and positive_started and positive_worker.is_alive():
                positive_worker.terminate()
                positive_worker.join(timeout=5)
        finally:
            if positive_queue is not None:
                try:
                    positive_queue.close()
                finally:
                    positive_queue.join_thread()


def _windows_attempt_required_file_ops(paths, sources, labels, queue) -> None:
    """Spawn target: test delete/rename/replace without continuing after success."""
    import os

    outcomes = []
    for path, source, label in zip(paths, sources, labels):
        for operation in ("delete", "rename", "replace"):
            try:
                if operation == "delete":
                    os.unlink(path)
                elif operation == "rename":
                    os.rename(path, path + ".w04-renamed")
                else:
                    os.replace(source, path)
            except OSError as exc:
                outcomes.append((label, operation, "error", getattr(exc, "winerror", None)))
            else:
                # An unexpected success changes only the disposable fixture.
                # Stop immediately so the failure evidence is easy to inspect.
                outcomes.append((label, operation, "success", None))
                queue.put(outcomes)
                return
    queue.put(outcomes)


def test_mocked_w04_worker_reports_each_denial(monkeypatch):
    import os

    class QueueCapture:
        def __init__(self):
            self.items = None

        def put(self, items):
            self.items = list(items)

    def blocked(*_args):
        error = OSError("synthetic sharing violation")
        error.winerror = 32
        raise error

    monkeypatch.setattr(os, "unlink", blocked)
    monkeypatch.setattr(os, "rename", blocked)
    monkeypatch.setattr(os, "replace", blocked)
    labels = ("database", "marker", "lock")
    queue = QueueCapture()

    _windows_attempt_required_file_ops(
        ("db", "marker", "lock"), ("db-source", "marker-source", "lock-source"), labels, queue
    )

    assert queue.items == [
        (label, operation, "error", 32)
        for label in labels
        for operation in ("delete", "rename", "replace")
    ]


def test_mocked_w04_worker_stops_after_unexpected_success(monkeypatch):
    import os

    class QueueCapture:
        def __init__(self):
            self.items = None

        def put(self, items):
            self.items = list(items)

    monkeypatch.setattr(os, "unlink", lambda _path: None)

    def unexpected_followup(*_args):
        pytest.fail("worker continued after an unexpected success")

    monkeypatch.setattr(os, "rename", unexpected_followup)
    monkeypatch.setattr(os, "replace", unexpected_followup)
    queue = QueueCapture()

    _windows_attempt_required_file_ops(
        ("db", "marker", "lock"), ("db-source", "marker-source", "lock-source"),
        ("database", "marker", "lock"), queue
    )

    assert queue.items == [("database", "delete", "success", None)]

    parent_queue = QueueCapture()
    _windows_attempt_delete_and_parent_rename(
        "state", "database", parent_queue, stop_on_success=True
    )
    assert parent_queue.items == [("delete", "success", None)]


@pytest.mark.skipif(sys.platform != "win32", reason="requires actual Windows filesystem sharing and subprocesses")
def test_windows_marker_and_lock_delete_rename_replace_blocked_until_release(tmp_path: Path):
    """Markers and locks must be covered as actual required files, not assumed from DB coverage."""
    import hashlib
    import multiprocessing as mp
    import os

    state = tmp_path / "state-w04"
    state.mkdir()
    files = (
        state / "orders.sqlite3",
        state / "identity.marker",
        state / "owner.lock",
    )
    labels = ("database", "marker", "lock")
    payloads = (
        b"nonempty disposable database fixture",
        b"nonempty disposable identity marker",
        b"nonempty disposable lock fixture",
    )
    sources = tuple(tmp_path / f"replacement-{label}.tmp" for label in labels)
    replacement_payloads = tuple(f"replacement for {label}".encode() for label in labels)
    for path, payload in zip(files, payloads):
        path.write_bytes(payload)
    for source, payload in zip(sources, replacement_payloads):
        source.write_bytes(payload)
    baseline = {
        label: (len(path.read_bytes()), hashlib.sha256(path.read_bytes()).hexdigest())
        for label, path in zip(labels, files)
    }

    lease = guard.acquire_state_namespace(str(state), [str(path) for path in files])
    queue = None
    worker = None
    started = False
    try:
        identities = {path.casefold(): identity for path, identity in lease.snapshot.entries}
        expected_paths = (state, *files)
        assert all(str(path).casefold() in identities for path in expected_paths)
        def digest_tag(path: Path) -> str:
            identity = identities[str(path).casefold()]
            return hashlib.sha256(identity.file_id).hexdigest()[:16]

        id_tags = [("state-directory", digest_tag(state))]
        id_tags.extend((label, digest_tag(path)) for label, path in zip(labels, files))
        print(
            "W04 namespace entries and redacted file-ID digest tags (serial omitted):",
            len(lease.snapshot.entries),
            id_tags,
        )
        print(
            "W04 baseline (label, size, sha256):",
            [(label, *baseline[label]) for label in labels],
        )
        context = mp.get_context("spawn")
        queue = context.Queue()
        worker = context.Process(
            target=_windows_attempt_required_file_ops,
            args=(tuple(map(str, files)), tuple(map(str, sources)), labels, queue),
        )
        worker.start()
        started = True
        worker.join(timeout=30)
        assert not worker.is_alive(), "Windows W04 contender process did not exit"
        assert worker.exitcode == 0
        outcomes = queue.get(timeout=5)
        print(
            "W04 required-file attempts (label, operation, result, winerror):",
            outcomes,
        )
        expected = [
            (label, operation)
            for label in labels
            for operation in ("delete", "rename", "replace")
        ]
        assert [(label, operation) for label, operation, _, _ in outcomes] == expected, outcomes
        assert all(result == "error" for _, _, result, _ in outcomes), outcomes
        assert all(error in {32, 33} for _, _, _, error in outcomes), outcomes
        for label, path in zip(labels, files):
            data = path.read_bytes()
            assert (len(data), hashlib.sha256(data).hexdigest()) == baseline[label]
        assert all(source.exists() for source in sources)
        print("W04 held post-state: baseline file hashes and source files intact")
    finally:
        try:
            if worker is not None and started and worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        finally:
            try:
                lease.close()
            finally:
                if queue is not None:
                    try:
                        queue.close()
                    finally:
                        queue.join_thread()

    # Positive controls use the same disposable file paths after every lease
    # handle has closed. Restore the original bytes between operation types.
    for label, path, original, replacement in zip(labels, files, payloads, replacement_payloads):
        os.unlink(path)
        path.write_bytes(original)
        renamed = path.with_name(path.name + ".positive-control")
        os.rename(path, renamed)
        os.rename(renamed, path)
        source = tmp_path / f"released-{label}.tmp"
        source.write_bytes(replacement)
        os.replace(source, path)
        assert path.read_bytes() == replacement
        path.write_bytes(original)
    print("W04 marker/lock/database positive controls after release: passed")


def test_cross_thread_exit_does_not_close_active_lease():
    import threading

    backend = FakeBackend()
    lease = guard.acquire_state_namespace(ROOT, [DB], backend=backend)
    errors = []
    with lease:
        def exit_from_wrong_thread():
            try:
                lease.__exit__(None, None, None)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=exit_from_wrong_thread)
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], guard.NamespaceGuardError)
        assert any(not handle.closed for handle in backend.opened)
    assert all(handle.closed for handle in backend.opened)
