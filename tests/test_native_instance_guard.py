"""Offline tests for cooperative native desktop singleton startup protection."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import native_instance_guard as guard


class FakeWin32Api:
    def __init__(self, *, handle=123, last_error=0, close_result=True):
        self.handle = handle
        self.create_error = last_error
        self.last_error = 0
        self.close_result = close_result
        self.calls = []

    def set_last_error(self, value):
        self.calls.append(("set_last_error", value))
        self.last_error = value

    def get_last_error(self):
        self.calls.append(("get_last_error",))
        return self.last_error

    def create_mutex(self, security, initially_owned, name):
        self.calls.append(("create_mutex", security, initially_owned, name))
        self.last_error = self.create_error
        return self.handle

    def close_handle(self, handle):
        self.calls.append(("close_handle", handle))
        return self.close_result


class WindowsGuardTests(unittest.TestCase):
    def test_success_keeps_unowned_handle_until_context_exit(self):
        api = FakeWin32Api()
        held = guard._acquire_windows(api)
        self.assertNotIn(("close_handle", 123), api.calls)
        self.assertIn(
            ("create_mutex", None, False, guard.WINDOWS_MUTEX_NAME), api.calls
        )
        self.assertTrue(guard.WINDOWS_MUTEX_NAME.startswith("Local\\"))

        with held:
            self.assertNotIn(("close_handle", 123), api.calls)
        self.assertEqual(api.calls.count(("close_handle", 123)), 1)
        held.close()  # Idempotent cleanup.
        self.assertEqual(api.calls.count(("close_handle", 123)), 1)
        self.assertFalse(any("release_mutex" in str(call).lower() for call in api.calls))

    def test_error_already_exists_closes_returned_handle_and_fails_closed(self):
        api = FakeWin32Api(last_error=guard.ERROR_ALREADY_EXISTS)
        with self.assertRaises(guard.InstanceAlreadyRunning):
            guard._acquire_windows(api)
        self.assertEqual(api.calls.count(("close_handle", 123)), 1)
        self.assertEqual(api.calls[0], ("set_last_error", 0))
        self.assertIn(("get_last_error",), api.calls)

    def test_null_handle_and_other_win32_api_error_fail_closed(self):
        for handle, error in ((None, 5), (123, 5)):
            with self.subTest(handle=handle, error=error):
                api = FakeWin32Api(handle=handle, last_error=error)
                with self.assertRaises(guard.NativeInstanceError):
                    guard._acquire_windows(api)
                if handle:
                    self.assertEqual(api.calls.count(("close_handle", handle)), 1)

    def test_create_or_last_error_api_exceptions_fail_closed(self):
        api = FakeWin32Api()
        api.create_mutex = mock.Mock(side_effect=OSError("CreateMutexW fault"))
        with self.assertRaises(guard.NativeInstanceError):
            guard._acquire_windows(api)

        api = FakeWin32Api()
        api.get_last_error = mock.Mock(side_effect=OSError("last-error fault"))
        with self.assertRaises(guard.NativeInstanceError):
            guard._acquire_windows(api)
        self.assertEqual(api.calls.count(("close_handle", 123)), 1)

    def test_handle_closes_even_when_application_raises(self):
        api = FakeWin32Api()
        with self.assertRaisesRegex(ValueError, "app failure"):
            with guard._acquire_windows(api):
                raise ValueError("app failure")
        self.assertEqual(api.calls.count(("close_handle", 123)), 1)

    def test_native_main_acquires_before_ui_and_runtime_initialization(self):
        source = Path(__file__).resolve().parents[1] / "native_desk.py"
        text = source.read_text(encoding="utf-8")
        start = text.index("def main() -> None:")
        end = text.index("\n\nif __name__", start)
        main = text[start:end]
        self.assertLess(main.index("with acquire_native_instance_guard()"), main.index("_configure_runtime_logging()"))
        self.assertLess(main.index("with acquire_native_instance_guard()"), main.index("tk.Tk()"))
        self.assertLess(main.index("with acquire_native_instance_guard()"), main.index("NativeDesk(root)"))


@unittest.skipUnless(os.name == "posix", "requires local POSIX flock support")
class PosixProcessGuardTests(unittest.TestCase):
    def test_ewouldblock_is_reported_as_an_existing_instance(self):
        import fcntl

        with mock.patch.object(
            fcntl, "flock", side_effect=OSError(errno.EWOULDBLOCK, "would block")
        ):
            with self.assertRaises(guard.InstanceAlreadyRunning):
                guard.acquire_native_instance_guard()

    @unittest.skipUnless(sys.platform.startswith("linux"), "deterministic fork regression requires Linux")
    def test_fork_waits_out_open_to_registration_gap(self):
        original_registry_lock = guard._POSIX_GUARD_REGISTRY_LOCK
        real_open = os.open
        fork_attempting = threading.Event()
        opened_wait = threading.Event()
        allow_open_return = threading.Event()
        fork_returned = threading.Event()
        acquire_done = threading.Event()
        acquired = []
        acquire_errors = []
        fork_pid = []
        opened_fd = []
        child_read, child_write = os.pipe()
        parent_read, parent_write = os.pipe()

        class ObservableRLock:
            def __init__(self):
                self.inner = threading.RLock()

            def acquire(self, *args, **kwargs):
                if threading.current_thread().name == "fork-during-open":
                    fork_attempting.set()
                return self.inner.acquire(*args, **kwargs)

            def release(self):
                return self.inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, exc_type, exc, traceback):
                self.release()
                return False

        observable_lock = ObservableRLock()
        guard._POSIX_GUARD_REGISTRY_LOCK = observable_lock

        def pause_after_open(path, flags, mode=0o777, *, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            opened_wait.set()
            opened_fd.append(fd)
            if not allow_open_return.wait(5):
                os.close(fd)
                raise TimeoutError("test did not release acquisition open")
            return fd

        def acquire_worker():
            try:
                acquired.append(guard.acquire_native_instance_guard())
            except BaseException as exc:
                acquire_errors.append(exc)
            finally:
                acquire_done.set()

        def fork_worker():
            try:
                pid = os.fork()
                if pid == 0:
                    try:
                        os.close(child_read)
                        os.close(parent_write)
                        # The fork waits on the registry lock until acquisition
                        # has both flocked and registered this descriptor.
                        descriptor = opened_fd[0] if opened_fd else None
                        try:
                            os.fstat(descriptor)
                            closed = False
                        except (OSError, TypeError):
                            closed = descriptor is not None
                        os.write(child_write, b"closed" if closed else b"leaked")
                        os.read(parent_read, 1)
                    finally:
                        os._exit(0)
                fork_pid.append(pid)
            finally:
                fork_returned.set()

        acquisition_thread = threading.Thread(target=acquire_worker, name="guard-acquirer")
        fork_thread = threading.Thread(target=fork_worker, name="fork-during-open")
        successor = None
        child_pid = None
        try:
            with mock.patch.object(guard.os, "open", side_effect=pause_after_open):
                acquisition_thread.start()
                self.assertTrue(opened_wait.wait(5), "acquisition never reached os.open")
                fork_thread.start()
                self.assertTrue(fork_attempting.wait(5), "fork callback did not contend for registry lock")
                # The child cannot fork until the acquisition has registered.
                self.assertFalse(fork_returned.wait(0.1))
                allow_open_return.set()
                self.assertTrue(acquire_done.wait(5), "acquisition did not finish")
                self.assertFalse(acquire_errors, acquire_errors)
                self.assertTrue(fork_returned.wait(5), "fork did not complete")
                acquisition_thread.join(5)
                fork_thread.join(5)
                self.assertFalse(acquisition_thread.is_alive())
                self.assertFalse(fork_thread.is_alive())

            child_pid = fork_pid[0]
            os.close(child_write)
            child_write = -1
            os.close(parent_read)
            parent_read = -1
            self.assertEqual(os.read(child_read, 16), b"closed")
            lock = acquired[0]
            with self.assertRaises(guard.InstanceAlreadyRunning):
                guard.acquire_native_instance_guard()
            lock.close()
            successor = guard.acquire_native_instance_guard()
            self.assertEqual(os.waitpid(child_pid, os.WNOHANG), (0, 0))
            successor.close()
            successor = None
            os.write(parent_write, b"x")
            _, status = os.waitpid(child_pid, 0)
            child_pid = None
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            allow_open_return.set()
            acquisition_thread.join(5)
            fork_thread.join(5)
            for lock in acquired:
                lock.close()
            if successor is not None:
                successor.close()
            guard._POSIX_GUARD_REGISTRY_LOCK = original_registry_lock
            if child_pid is None and fork_pid:
                child_pid = fork_pid[0]
            if child_pid is not None:
                try:
                    os.kill(child_pid, 9)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(child_pid, 0)
                except ChildProcessError:
                    pass
            for fd in (child_read, child_write, parent_read, parent_write):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    @unittest.skipUnless(sys.platform.startswith("linux"), "fork lifecycle regression requires Linux")
    def test_fork_child_closes_duplicate_but_parent_controls_lock_lifetime(self):
        lock = guard.acquire_native_instance_guard()
        inherited_fd = lock._fd
        self.assertIsNotNone(inherited_fd)
        child_read, child_write = os.pipe()
        parent_read, parent_write = os.pipe()
        child_pid = None
        successor = None
        try:
            child_pid = os.fork()
            if child_pid == 0:
                try:
                    os.close(child_read)
                    os.close(parent_write)
                    # The registered after-in-child callback must clear the
                    # child's guard object and close only its inherited fd.
                    try:
                        os.fstat(inherited_fd)
                        descriptor_closed = False
                    except OSError as error:
                        descriptor_closed = error.errno == errno.EBADF
                    report = b"closed" if lock._fd is None and descriptor_closed else b"leaked"
                    os.write(child_write, report)
                    # Stay alive while parent closes its own guard; if our fd
                    # still referenced the flock open-file-description, the
                    # parent's successor acquisition below would remain blocked.
                    os.read(parent_read, 1)
                finally:
                    os._exit(0)

            os.close(child_write)
            child_write = -1
            os.close(parent_read)
            parent_read = -1
            self.assertEqual(os.read(child_read, 16), b"closed")
            self.assertEqual(lock._fd, inherited_fd, "fork must not mutate parent guard")
            with self.assertRaises(guard.InstanceAlreadyRunning):
                guard.acquire_native_instance_guard()

            lock.close()
            successor = guard.acquire_native_instance_guard()
            # Child is deliberately still alive: its inherited descriptor was
            # closed, so it cannot extend the parent's lock lifetime.
            self.assertEqual(os.waitpid(child_pid, os.WNOHANG), (0, 0))
            successor.close()
            successor = None
            os.write(parent_write, b"x")
            _, status = os.waitpid(child_pid, 0)
            child_pid = None
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            if successor is not None:
                successor.close()
            lock.close()
            if child_pid is not None:
                try:
                    os.kill(child_pid, 9)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(child_pid, 0)
                except ChildProcessError:
                    pass
            for fd in (child_read, child_write, parent_read, parent_write):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def test_two_local_processes_contend_and_lock_releases_after_exit(self):
        project_root = Path(__file__).resolve().parents[1]
        child = r'''
import sys, time
from native_instance_guard import acquire_native_instance_guard, InstanceAlreadyRunning
try:
    lock = acquire_native_instance_guard()
except InstanceAlreadyRunning:
    print("busy", flush=True)
    raise SystemExit(23)
print("held", flush=True)
time.sleep(1.25)
lock.close()
'''
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(project_root) + os.pathsep + environment.get("PYTHONPATH", "")
        first = subprocess.Popen(
            [sys.executable, "-c", child], cwd=project_root, env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(first.stdout.readline().strip(), "held")
            second = subprocess.run(
                [sys.executable, "-c", child], cwd=project_root, env=environment,
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(second.returncode, 23, second.stderr)
            self.assertIn("busy", second.stdout)
            self.assertEqual(first.wait(timeout=5), 0, first.stderr.read())

            # Once the owning process exits, another cooperating launch succeeds.
            later = guard.acquire_native_instance_guard()
            later.close()
        finally:
            if first.poll() is None:
                first.terminate()
                first.wait(timeout=5)
            if first.stdout:
                first.stdout.close()
            if first.stderr:
                first.stderr.close()


if __name__ == "__main__":
    unittest.main()
