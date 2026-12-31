"""Focused offline tests for the standalone 0x81 candidate.

Mocked CreateFileW arguments and fake-backend control flow are not evidence of
actual Windows sharing semantics.
"""
from __future__ import annotations

from ctypes import wintypes
from types import SimpleNamespace
from unittest import mock

import pytest

import desk_windows_state_guard_candidate as candidate

ROOT = r"C:\state"
DB = ROOT + r"\orders.db"


def _mock_native_backend():
    backend = candidate.WindowsNamespaceBackend.__new__(candidate.WindowsNamespaceBackend)
    create_file = mock.Mock(return_value=123)
    backend._kernel = SimpleNamespace(CreateFileW=create_file)
    backend._wintypes = wintypes
    backend._ctypes = SimpleNamespace(get_last_error=lambda: 5)
    return backend, create_file


def test_mocked_native_opens_request_0x81_for_file_and_directory_on_both_passes():
    backend, create_file = _mock_native_backend()
    # These calls model the retained and independent-probe opens only at the
    # argument level; no real Windows filesystem operation occurs.
    for path in (ROOT, DB, ROOT, DB):
        assert backend.open_existing(path) == 123

    assert [call.args[0] for call in create_file.call_args_list] == [ROOT, DB, ROOT, DB]
    for call in create_file.call_args_list:
        args = call.args
        assert args[1] == 0x81  # file data or directory list + attributes
        assert args[2] == 0x3   # read/write sharing, deliberately no delete sharing
        assert args[2] & 0x4 == 0
        assert args[4] == backend.OPEN_EXISTING
        assert args[5] == backend.FILE_FLAG_BACKUP_SEMANTICS | backend.FILE_FLAG_OPEN_REPARSE_POINT


class _Handle:
    def __init__(self, path: str, serial: int):
        self.path = path
        self.serial = serial
        self.closed = False


class _FakeBackend:
    """Deterministic control-flow fixture; intentionally not an OS simulator."""

    def __init__(self, fail_inspect_serial: int | None = None):
        self.handles: list[_Handle] = []
        self.fail_inspect_serial = fail_inspect_serial

    def is_fixed_local(self, drive_root: str) -> bool:
        return drive_root == "C:\\"

    def open_existing(self, path: str) -> _Handle:
        handle = _Handle(path, len(self.handles) + 1)
        self.handles.append(handle)
        return handle

    def inspect(self, handle: _Handle) -> candidate.HandleFacts:
        if handle.serial == self.fail_inspect_serial:
            raise OSError("injected inspect failure")
        is_dir = handle.path != DB
        return candidate.HandleFacts(
            attributes=0x10 if is_dir else 0,
            reparse_tag=0,
            identity=candidate.FileIdentity(7, b"id-" + handle.path.encode("ascii")),
            size=None if is_dir else 4,
        )

    def close(self, handle: _Handle) -> None:
        assert not handle.closed
        handle.closed = True


def test_fake_backend_acquisition_and_release_keep_existing_two_pass_behavior():
    backend = _FakeBackend()
    lease = candidate.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.handles) == 6  # three components, retained plus probe
    assert all(not handle.closed for handle in backend.handles[:3])
    assert all(handle.closed for handle in backend.handles[3:])
    lease.close()
    assert all(handle.closed for handle in backend.handles)


def test_injected_inspection_failure_fails_closed_and_closes_every_handle():
    backend = _FakeBackend(fail_inspect_serial=2)
    with pytest.raises(candidate.NamespaceGuardError, match="acquisition failed"):
        candidate.acquire_state_namespace(ROOT, [DB], backend=backend)
    assert len(backend.handles) == 2
    assert all(handle.closed for handle in backend.handles)
