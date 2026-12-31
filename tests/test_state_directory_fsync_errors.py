"""Fail-closed regressions for marker parent-directory fsync errors.

The injected failures are deterministic and offline. They do not claim power-loss
or Windows behavior. Each test checks error propagation and descriptor cleanup.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import desk_order_state
from desk_order_state import DemoOrderStateStore


class StateDirectoryFsyncErrorDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="state-dir-fsync-")
        self.addCleanup(self.temporary.cleanup)
        self.store = DemoOrderStateStore(Path(self.temporary.name) / "journal.json")

    def _publish_with_injected_directory_fsync_error(self, error_number: int) -> None:
        parent = self.store._identity_path.parent.resolve()
        self.store._identity_path.unlink()
        real_open = os.open
        real_fsync = os.fsync
        real_close = os.close
        opened: dict[int, Path] = {}
        closed: list[int] = []
        calls: list[tuple[str, int | None]] = []

        def tracked_open(path, flags, *args, **kwargs):
            descriptor = real_open(path, flags, *args, **kwargs)
            if Path(path).resolve() == parent:
                opened[descriptor] = parent
                calls.append(("open-directory", None))
            return descriptor

        def injected_fsync(descriptor: int) -> None:
            if descriptor in opened:
                calls.append(("fsync-directory", error_number))
                raise OSError(error_number, os.strerror(error_number))
            real_fsync(descriptor)

        def tracked_close(descriptor: int) -> None:
            if descriptor in opened:
                closed.append(descriptor)
                calls.append(("close-directory", None))
            real_close(descriptor)

        with mock.patch.object(desk_order_state.os, "open", side_effect=tracked_open), \
             mock.patch.object(desk_order_state.os, "fsync", side_effect=injected_fsync), \
             mock.patch.object(desk_order_state.os, "close", side_effect=tracked_close):
            with self.assertRaises(OSError) as raised:
                self.store._publish_identity_marker()

        self.assertEqual(raised.exception.errno, error_number)
        self.assertEqual(len(opened), 1, "the marker parent directory should be opened once")
        self.assertEqual(closed, list(opened), "the directory descriptor must close on fsync failure")
        self.assertEqual(
            calls,
            [("open-directory", None), ("fsync-directory", error_number), ("close-directory", None)],
        )
        for descriptor in closed:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_io_error_must_propagate_and_close_directory_fd(self) -> None:
        self._publish_with_injected_directory_fsync_error(errno.EIO)

    def test_no_space_error_must_propagate_and_close_directory_fd(self) -> None:
        self._publish_with_injected_directory_fsync_error(errno.ENOSPC)

    def test_bad_descriptor_error_must_propagate_and_close_directory_fd(self) -> None:
        self._publish_with_injected_directory_fsync_error(errno.EBADF)


if __name__ == "__main__":
    unittest.main()
