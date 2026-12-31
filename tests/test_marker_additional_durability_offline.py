"""Additional offline edge regressions for identity-marker durability."""
from __future__ import annotations

import errno
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import desk_order_state
from desk_order_state import DemoOrderStateStore


class MarkerAdditionalDurabilityOffline(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="marker-extra-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "new" / "nested" / "state"
        self.journal = self.root / "journal.json"
        self.marker = self.root / "desk_order_state.sqlite3.identity"

    def test_symlinked_parent_with_missing_child_is_refused_before_creation(self) -> None:
        target = Path(self.temporary.name) / "real-target"
        target.mkdir()
        symlink_parent = Path(self.temporary.name) / "linked-parent"
        symlink_parent.symlink_to(target, target_is_directory=True)
        state_dir = symlink_parent / "not-created" / "state"
        journal = state_dir / "journal.json"

        with self.assertRaisesRegex(RuntimeError, "Symlinked order-state directory ancestry"):
            DemoOrderStateStore(journal)

        self.assertFalse((target / "not-created").exists())
        self.assertFalse((state_dir / "desk_order_state.sqlite3").exists())
        self.assertFalse((state_dir / "desk_order_state.sqlite3.identity").exists())

    def test_normal_nested_path_initializes(self) -> None:
        DemoOrderStateStore(self.journal)
        self.assertTrue(self.root.is_dir())
        self.assertTrue((self.root / "desk_order_state.sqlite3").is_file())
        self.assertTrue(self.marker.is_file())

    def test_restart_ancestor_directory_open_error_closes_prior_fds(self) -> None:
        DemoOrderStateStore(self.journal)
        failing_ancestor = self.root.parent.resolve()
        real_open = os.open
        real_close = os.close
        opened: list[int] = []
        closed: list[int] = []

        def tracked_open(path, flags, *args, **kwargs):
            resolved = Path(path).resolve()
            if resolved == failing_ancestor:
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
            descriptor = real_open(path, flags, *args, **kwargs)
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                opened.append(descriptor)
            return descriptor

        def tracked_close(descriptor: int) -> None:
            if descriptor in opened:
                closed.append(descriptor)
            real_close(descriptor)

        with mock.patch.object(desk_order_state.os, "open", side_effect=tracked_open), \
             mock.patch.object(desk_order_state.os, "close", side_effect=tracked_close):
            with self.assertRaises(OSError) as raised:
                DemoOrderStateStore(self.journal)

        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertTrue(opened, "the leaf directory should open before its ancestor fails")
        self.assertEqual(closed, opened, "all earlier directory descriptors must close")
        for descriptor in closed:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_publication_directory_fsync_error_leaves_restartable_marker(self) -> None:
        real_open = os.open
        real_fsync = os.fsync
        real_close = os.close
        opened: list[int] = []
        closed: list[int] = []
        failed = False

        def tracked_open(path, flags, *args, **kwargs):
            descriptor = real_open(path, flags, *args, **kwargs)
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                opened.append(descriptor)
            return descriptor

        def fail_leaf_fsync_once(descriptor: int) -> None:
            nonlocal failed
            if descriptor in opened and Path(os.readlink(f"/proc/self/fd/{descriptor}")).resolve() == self.root.resolve() and not failed:
                failed = True
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            real_fsync(descriptor)

        def tracked_close(descriptor: int) -> None:
            if descriptor in opened:
                closed.append(descriptor)
            real_close(descriptor)

        with mock.patch.object(desk_order_state.os, "open", side_effect=tracked_open), \
             mock.patch.object(desk_order_state.os, "fsync", side_effect=fail_leaf_fsync_once), \
             mock.patch.object(desk_order_state.os, "close", side_effect=tracked_close):
            with self.assertRaises(OSError) as raised:
                DemoOrderStateStore(self.journal)

        self.assertTrue(failed, "failure must hit the post-replace leaf directory sync")
        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertTrue(self.marker.is_file(), "rename precedes the failed directory fsync")
        self.assertEqual(closed, opened)
        for descriptor in closed:
            with self.assertRaises(OSError):
                os.fstat(descriptor)
        DemoOrderStateStore(self.journal)

    def test_marker_temp_fsync_failure_really_closes_temp_fd(self) -> None:
        real_path_open = Path.open
        real_fsync = os.fsync
        temporary_fd: int | None = None

        def track_temp_open(path: Path, *args, **kwargs):
            nonlocal temporary_fd
            handle = real_path_open(path, *args, **kwargs)
            if path.parent == self.root and ".identity.tmp-" in path.name:
                temporary_fd = handle.fileno()
            return handle

        def fail_temp_fsync(descriptor: int) -> None:
            if temporary_fd is not None and descriptor == temporary_fd:
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            real_fsync(descriptor)

        with mock.patch.object(Path, "open", track_temp_open), \
             mock.patch.object(desk_order_state.os, "fsync", side_effect=fail_temp_fsync):
            with self.assertRaises(OSError) as raised:
                DemoOrderStateStore(self.journal)

        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertIsNotNone(temporary_fd)
        with self.assertRaises(OSError):
            os.fstat(temporary_fd)
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
