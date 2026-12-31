"""Offline restart regressions for identity-marker directory durability.

These tests use temporary stores and injected local filesystem failures only.
They make no power-loss or Windows claim and never submit orders or use a
broker/network.
"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import desk_order_state
from desk_order_state import DemoOrderStateStore


class MarkerRestartDurabilityOffline(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="marker-restart-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "new" / "nested" / "state"
        self.journal = self.root / "journal.json"
        self.database = self.root / "desk_order_state.sqlite3"
        self.marker = self.root / "desk_order_state.sqlite3.identity"

    def _make_published_store(self) -> None:
        DemoOrderStateStore(self.journal)
        self.assertTrue(self.database.exists())
        self.assertTrue(self.marker.exists())

    def _directory_chain(self) -> list[Path]:
        paths = [self.root.resolve()]
        paths.extend(path for path in paths[0].parents)
        return paths

    def _startup_with_directory_fsync_error(
        self, failing_directory: Path
    ) -> tuple[OSError | None, list[int], list[int]]:
        real_open = os.open
        real_fsync = os.fsync
        real_close = os.close
        target_stat = failing_directory.stat()
        directory_fds: dict[int, Path] = {}
        opened: list[int] = []
        closed: list[int] = []

        def tracked_open(path, flags, *args, **kwargs):
            descriptor = real_open(path, flags, *args, **kwargs)
            try:
                opened_stat = os.fstat(descriptor)
            except OSError:
                return descriptor
            if stat.S_ISDIR(opened_stat.st_mode):
                directory_fds[descriptor] = Path(path).resolve()
                opened.append(descriptor)
            return descriptor

        def injected_fsync(descriptor: int) -> None:
            if descriptor in directory_fds:
                opened_stat = os.fstat(descriptor)
                if (opened_stat.st_dev, opened_stat.st_ino) == (
                    target_stat.st_dev,
                    target_stat.st_ino,
                ):
                    raise OSError(errno.EIO, os.strerror(errno.EIO), str(failing_directory))
            real_fsync(descriptor)

        def tracked_close(descriptor: int) -> None:
            if directory_fds.pop(descriptor, None) is not None:
                closed.append(descriptor)
            real_close(descriptor)

        startup_error: OSError | None = None
        with mock.patch.object(desk_order_state.os, "open", side_effect=tracked_open), \
             mock.patch.object(desk_order_state.os, "fsync", side_effect=injected_fsync), \
             mock.patch.object(desk_order_state.os, "close", side_effect=tracked_close):
            try:
                DemoOrderStateStore(self.journal)
            except OSError as error:
                startup_error = error

        return startup_error, opened, closed

    def _startup_with_parent_open_eio(self) -> OSError | None:
        real_open = os.open

        def open_with_parent_eio(path, flags, *args, **kwargs):
            if Path(path).resolve() == self.root.resolve():
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(desk_order_state.os, "open", side_effect=open_with_parent_eio):
            try:
                DemoOrderStateStore(self.journal)
            except OSError as error:
                return error
        return None

    def test_intact_marker_restart_syncs_marker_leaf_and_all_ancestors(self) -> None:
        self._make_published_store()
        expected_dirs = self._directory_chain()
        expected_identities = {
            (path.stat().st_dev, path.stat().st_ino): path for path in expected_dirs
        }
        marker_stat = self.marker.stat()
        marker_identity = (marker_stat.st_dev, marker_stat.st_ino)
        real_fsync = os.fsync
        events: list[tuple[str, Path]] = []

        def record_fsync(descriptor: int) -> None:
            info = os.fstat(descriptor)
            identity = (info.st_dev, info.st_ino)
            if identity == marker_identity:
                events.append(("marker", self.marker.resolve()))
            elif identity in expected_identities and stat.S_ISDIR(info.st_mode):
                events.append(("directory", expected_identities[identity]))
            real_fsync(descriptor)

        with mock.patch.object(desk_order_state.os, "fsync", side_effect=record_fsync):
            DemoOrderStateStore(self.journal)

        marker_positions = [i for i, event in enumerate(events) if event[0] == "marker"]
        self.assertEqual(len(marker_positions), 1, "startup must sync the intact marker")
        directory_events = [path for kind, path in events if kind == "directory"]
        self.assertEqual(directory_events, expected_dirs, "sync leaf then every ancestor through root")
        self.assertLess(marker_positions[0], events.index(("directory", expected_dirs[0])))

    def test_new_nested_store_syncs_its_new_directory_chain(self) -> None:
        self.assertFalse(self.root.exists())
        real_fsync = os.fsync
        directory_events: list[Path] = []

        def record_directory_fsync(descriptor: int) -> None:
            info = os.fstat(descriptor)
            if stat.S_ISDIR(info.st_mode):
                directory_events.append(
                    Path(os.readlink(f"/proc/self/fd/{descriptor}")).resolve()
                )
            real_fsync(descriptor)

        with mock.patch.object(
            desk_order_state.os, "fsync", side_effect=record_directory_fsync
        ):
            DemoOrderStateStore(self.journal)

        expected_dirs = self._directory_chain()
        self.assertTrue(self.root.is_dir())
        self.assertTrue(self.marker.is_file())
        self.assertEqual(
            directory_events[-len(expected_dirs):],
            expected_dirs,
            "publication must sync the new leaf and each ancestor through root",
        )

    def test_unsupported_platform_guard_refuses_before_opening_anything(self) -> None:
        # Exercise the guard alone: changing os.name during constructor startup
        # would also alter pathlib/locking behavior, not safely simulate Windows.
        with mock.patch.object(desk_order_state.os, "name", "nt"):
            with mock.patch.object(desk_order_state.sys, "platform", "win32"):
                with mock.patch.object(desk_order_state.os, "open") as open_mock:
                    with self.assertRaisesRegex(
                        RuntimeError, "verified Linux directory fsync"
                    ):
                        DemoOrderStateStore._require_directory_sync_platform()
        open_mock.assert_not_called()

    def test_leaf_directory_fsync_eio_must_fail_restart_and_close_fd(self) -> None:
        self._make_published_store()
        error, opened, closed = self._startup_with_directory_fsync_error(self.root)
        self.assertIsNotNone(error, "startup accepted an unsynced marker directory")
        self.assertEqual(error.errno, errno.EIO)
        self.assertTrue(opened, "startup must open the marker's leaf directory")
        self.assertEqual(closed, opened, "all directory descriptors must close on failure")
        for descriptor in closed:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_ancestor_directory_fsync_eio_must_fail_restart_and_close_fd(self) -> None:
        self._make_published_store()
        ancestor = self.root.parent
        error, opened, closed = self._startup_with_directory_fsync_error(ancestor)
        self.assertIsNotNone(error, "startup accepted an unsynced marker ancestor")
        self.assertEqual(error.errno, errno.EIO)
        self.assertTrue(opened, "startup must open the marker's ancestor directory")
        self.assertEqual(closed, opened, "all directory descriptors must close on failure")
        for descriptor in closed:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_parent_directory_open_eio_must_fail_startup(self) -> None:
        self._make_published_store()
        startup_error = self._startup_with_parent_open_eio()
        self.assertIsInstance(startup_error, OSError)
        self.assertEqual(startup_error.errno, errno.EIO)

    def test_marker_appearing_after_precheck_is_not_overwritten(self) -> None:
        store = DemoOrderStateStore(self.journal)
        self.marker.unlink()
        marker_from_other_initializer = '{"version":1,"store_uuid":"other"}'
        real_link = os.link
        link_calls = 0

        def race_marker_into_place(source, destination, *args, **kwargs):
            nonlocal link_calls
            link_calls += 1
            Path(destination).write_text(marker_from_other_initializer, encoding="utf-8")
            return real_link(source, destination, *args, **kwargs)

        with mock.patch.object(desk_order_state.os, "link", side_effect=race_marker_into_place):
            with self.assertRaisesRegex(RuntimeError, "appeared before publication"):
                store._publish_identity_marker()

        self.assertEqual(link_calls, 1)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), marker_from_other_initializer)
        self.assertEqual(list(self.root.glob("*.identity.tmp-*")), [])

    def test_marker_temp_fsync_eio_propagates_and_missing_marker_restart_refuses(self) -> None:
        real_path_open = Path.open
        real_fsync = os.fsync
        marker_temp_fd: int | None = None
        marker_temp_path: Path | None = None

        def track_marker_temp_open(path: Path, *args, **kwargs):
            nonlocal marker_temp_fd, marker_temp_path
            handle = real_path_open(path, *args, **kwargs)
            if path.parent == self.root and ".identity.tmp-" in path.name:
                marker_temp_fd = handle.fileno()
                marker_temp_path = path
            return handle

        def fsync_marker_temp_with_eio(fd: int) -> None:
            if marker_temp_fd is not None and fd == marker_temp_fd:
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            real_fsync(fd)

        with mock.patch.object(Path, "open", track_marker_temp_open), mock.patch.object(
            desk_order_state.os, "fsync", side_effect=fsync_marker_temp_with_eio
        ):
            with self.assertRaises(OSError) as raised:
                DemoOrderStateStore(self.journal)

        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertIsNotNone(marker_temp_path, "the marker temp file should have been opened")
        self.assertIsNotNone(marker_temp_fd, "the injected failure should target that file")
        self.assertTrue(self.database.exists(), "DB identity initialization precedes marker publish")
        self.assertFalse(self.marker.exists(), "fsync failure is before os.replace")
        self.assertFalse(marker_temp_path.exists(), "failed temporary marker should be cleaned up")
        with self.assertRaisesRegex(RuntimeError, "identity marker is missing"):
            DemoOrderStateStore(self.journal)


if __name__ == "__main__":
    unittest.main()
