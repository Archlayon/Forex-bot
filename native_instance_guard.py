"""Cooperative process-lifetime singleton guard for the native desktop entrypoint.

Windows uses a named mutex in the Local namespace (one Windows logon session).
POSIX uses a per-UID advisory lock file so the existing Unix launcher remains
usable and cooperating local launches get equivalent duplicate protection.
This is not a security boundary: other launchers that bypass native_desk.main,
or code that deliberately ignores this module, are not constrained.
"""
from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any


WINDOWS_MUTEX_NAME = r"Local\InstitutionalQuantDesk.NativeDesk.Singleton.v1"
ERROR_ALREADY_EXISTS = 183


class NativeInstanceError(RuntimeError):
    """The native desktop instance guard could not be acquired safely."""


class InstanceAlreadyRunning(NativeInstanceError):
    """A cooperating native desktop instance already owns this guard."""


class _WindowsGuard:
    def __init__(self, api: Any, handle: Any) -> None:
        self._api = api
        self._handle = handle

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            self._api.set_last_error(0)
            closed = self._api.close_handle(handle)
            error = self._api.get_last_error() if not closed else 0
        except Exception as exc:
            raise NativeInstanceError(f"Could not safely close singleton mutex handle: {exc}") from exc
        if not closed:
            raise NativeInstanceError(
                f"CloseHandle failed for singleton mutex (GetLastError={error})."
            )

    def __enter__(self) -> _WindowsGuard:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self.close()
        return False


_POSIX_GUARD_REGISTRY_LOCK = threading.RLock()
# Strong references matter: every open guard descriptor must be tracked at fork,
# even if a caller accidentally drops its Python reference without closing it.
_ACTIVE_POSIX_GUARDS: set["_PosixGuard"] = set()


class _PosixGuard:
    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd
        with _POSIX_GUARD_REGISTRY_LOCK:
            _ACTIVE_POSIX_GUARDS.add(self)

    def close(self) -> None:
        # Serialize descriptor close against fork callbacks so a reused FD can
        # never be mistaken for this guard's still-open inherited descriptor.
        with _POSIX_GUARD_REGISTRY_LOCK:
            fd, self._fd = self._fd, None
            _ACTIVE_POSIX_GUARDS.discard(self)
            if fd is not None:
                try:
                    os.close(fd)  # Closing releases flock; no separate unlock is needed.
                except OSError as exc:
                    raise NativeInstanceError(
                        f"Could not close singleton lock file: {exc}"
                    ) from exc

    def _close_inherited_after_fork(self) -> None:
        """Close only this child's inherited descriptor; never issue LOCK_UN."""
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                # The child must not retry later: the numeric FD could be reused.
                pass

    def __enter__(self) -> _PosixGuard:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self.close()
        return False


def _before_posix_fork() -> None:
    _POSIX_GUARD_REGISTRY_LOCK.acquire()


def _after_posix_fork_parent() -> None:
    _POSIX_GUARD_REGISTRY_LOCK.release()


def _after_posix_fork_child() -> None:
    global _POSIX_GUARD_REGISTRY_LOCK, _ACTIVE_POSIX_GUARDS
    # before_fork held the registry lock, so this snapshot is complete and no
    # close/acquire operation was half-finished. Closing a child's duplicate
    # descriptor only drops its reference to the shared open-file description;
    # the parent's descriptor continues holding the flock until its own close.
    for active_guard in tuple(_ACTIVE_POSIX_GUARDS):
        active_guard._close_inherited_after_fork()
    _ACTIVE_POSIX_GUARDS.clear()
    # Do not reuse an inherited threading lock whose owner/thread state belongs
    # to the parent process.
    _POSIX_GUARD_REGISTRY_LOCK = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_posix_fork,
        after_in_parent=_after_posix_fork_parent,
        after_in_child=_after_posix_fork_child,
    )


def _windows_api() -> Any:
    """Load explicitly typed Win32 calls with ctypes' per-thread last-error support."""
    if not hasattr(ctypes, "WinDLL"):
        raise NativeInstanceError("Win32 mutex APIs are unavailable on this platform.")
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    return type(
        "_Win32Api",
        (),
        {
            "create_mutex": staticmethod(create_mutex),
            "close_handle": staticmethod(close_handle),
            "get_last_error": staticmethod(ctypes.get_last_error),
            "set_last_error": staticmethod(ctypes.set_last_error),
        },
    )()


def _close_unaccepted_handle(api: Any, handle: Any) -> None:
    """Best-effort cleanup for a handle that must never be used by this process."""
    if not handle:
        return
    try:
        api.set_last_error(0)
        if not api.close_handle(handle):
            error = api.get_last_error()
            raise NativeInstanceError(
                f"CloseHandle failed while rejecting singleton handle (GetLastError={error})."
            )
    except NativeInstanceError:
        raise
    except Exception as exc:
        raise NativeInstanceError(f"Could not close rejected singleton handle: {exc}") from exc


def _acquire_windows(api: Any | None = None) -> _WindowsGuard:
    api = _windows_api() if api is None else api
    try:
        # Clear stale thread-local errors before CreateMutexW. It is not created
        # owned: this process never calls ReleaseMutex and only retains the handle.
        api.set_last_error(0)
        handle = api.create_mutex(None, False, WINDOWS_MUTEX_NAME)
    except Exception as exc:
        raise NativeInstanceError(f"CreateMutexW failed: {exc}") from exc

    try:
        error = api.get_last_error()
    except Exception as exc:
        _close_unaccepted_handle(api, handle)
        raise NativeInstanceError(f"Could not read CreateMutexW last error: {exc}") from exc

    if not handle:
        raise NativeInstanceError(f"CreateMutexW returned NULL (GetLastError={error}).")
    if error == ERROR_ALREADY_EXISTS:
        _close_unaccepted_handle(api, handle)
        raise InstanceAlreadyRunning(
            "Another native desktop is already running in this Windows logon session."
        )
    if error != 0:
        _close_unaccepted_handle(api, handle)
        raise NativeInstanceError(f"CreateMutexW reported an API error (GetLastError={error}).")
    return _WindowsGuard(api, handle)


def _acquire_posix() -> _PosixGuard:
    try:
        import fcntl
    except ImportError as exc:
        raise NativeInstanceError("No supported local singleton-lock API is available.") from exc

    # Serialize the complete open -> validate -> flock -> registration sequence
    # against the at-fork prepare callback. Otherwise a fork in the narrow gap
    # after os.open but before _PosixGuard registration could inherit an
    # untracked descriptor and prolong the lock after the parent exits.
    with _POSIX_GUARD_REGISTRY_LOCK:
        return _acquire_posix_locked(fcntl)


def _acquire_posix_locked(fcntl: Any) -> _PosixGuard:
    uid = os.getuid()
    lock_dir = Path(tempfile.gettempdir()) / f"native-desk-{uid}"
    lock: _PosixGuard | None = None
    flock_attempted = False
    try:
        lock_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
        directory_stat = lock_dir.lstat()
        if (
            not stat.S_ISDIR(directory_stat.st_mode)
            or directory_stat.st_uid != uid
            or directory_stat.st_mode & 0o077
        ):
            raise NativeInstanceError("POSIX singleton lock directory is not private to this user.")
        lock_path = lock_dir / "native-desk.lock"
        flags = os.O_CREAT | os.O_RDWR
        flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        # RLock allows this helper to register while the outer acquisition lock
        # is held; keeping registration under that lock makes the transition
        # from raw descriptor to tracked guard atomic with respect to fork.
        try:
            lock = _PosixGuard(fd)
        except BaseException:
            # Constructor/registry failures happen before we can retain a guard
            # object to own cleanup, so close the just-opened raw descriptor.
            os.close(fd)
            raise
        os.fchmod(fd, 0o600)
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_uid != uid or file_stat.st_mode & 0o077:
            raise NativeInstanceError("POSIX singleton lock file failed ownership checks.")
        flock_attempted = True
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except OSError as exc:
        if lock is not None:
            lock.close()
        if flock_attempted and exc.errno in (
            errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK,
        ):
            raise InstanceAlreadyRunning(
                "Another cooperating native desktop is already running for this Unix user."
            ) from exc
        raise NativeInstanceError(f"Could not acquire POSIX singleton lock: {exc}") from exc
    except NativeInstanceError:
        if lock is not None:
            lock.close()
        raise
    except Exception:
        if lock is not None:
            lock.close()
        raise


def acquire_native_instance_guard() -> _WindowsGuard | _PosixGuard:
    """Acquire the app-wide guard; call before constructing NativeDesk or risk state.

    On Windows the Local namespace scopes the mutex to this login session. On
    POSIX it is a per-UID local advisory lock. Both are cooperative: an alternate
    executable/launcher that does not enter through this guarded main() can bypass.
    """
    if sys.platform == "win32":
        return _acquire_windows()
    if os.name == "posix":
        return _acquire_posix()
    raise NativeInstanceError(f"No singleton guard is implemented for {sys.platform!r}.")
