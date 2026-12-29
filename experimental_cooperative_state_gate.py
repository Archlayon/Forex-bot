"""EXPERIMENTAL, OFFLINE-ONLY cooperative state-bundle gate.

This module is deliberately not wired into production/runtime code. It provides
only an advisory cross-process lock that cooperating maintenance and fake
authority code may share. It is NOT a security boundary: a same-user process can
bypass the protocol, replace this lock file, or exploit the check/use interval.
A stable per-UID lock path and fork-safe descriptor cleanup reduce accidental
split-gate cases; they do not stop a same-user adversary. POSIX path replacement
is checked at acquisition and context exit, but not continuously during the
critical section. No atomic transaction spans local state and a broker.

Windows uses a `Local\\` named mutex and is scoped to one Windows logon
session, not machine-wide. There is no restore/delete, MT5, broker, networking,
or automatic re-enable behavior here. Do not adopt this module into production
without a separate security review and runtime-safety decision.
"""
from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

WINDOWS_MUTEX_NAME = r"Local\ArchlayonForex.Experimental.StateBundleGate.v1"
ERROR_ALREADY_EXISTS = 183
POSIX_LOCK_ROOT = Path("/var/tmp")


class StateGateError(RuntimeError):
    """The experimental cooperative state gate could not be acquired safely."""


class StateGateBusy(StateGateError):
    """Another cooperating process currently owns the state gate."""


class _WindowsLock:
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
            raise StateGateError(f"Could not close experimental state mutex: {exc}") from exc
        if not closed:
            raise StateGateError(f"CloseHandle failed for experimental state mutex (error={error}).")

    def __enter__(self) -> _WindowsLock:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self.close()
        return False


_POSIX_GUARD_REGISTRY_LOCK = threading.RLock()
# Strong references ensure every open FD is known to the at-fork child handler.
_ACTIVE_POSIX_GUARDS: set["_PosixLock"] = set()


class _PosixLock:
    def __init__(self, fd: int, path: Path, uid: int) -> None:
        self._fd: int | None = fd
        self._path = path
        self._uid = uid
        file_stat = os.fstat(fd)
        self._identity = (file_stat.st_dev, file_stat.st_ino)
        with _POSIX_GUARD_REGISTRY_LOCK:
            _ACTIVE_POSIX_GUARDS.add(self)

    def verify_path_identity(self) -> None:
        """Fail closed if the pathname no longer identifies this locked inode."""
        fd = self._fd
        if fd is None:
            raise StateGateError("Experimental POSIX state gate is no longer held.")
        try:
            opened = os.fstat(fd)
            named = self._path.lstat()
        except OSError as exc:
            raise StateGateError(f"Could not verify experimental lock-file identity: {exc}") from exc
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(named.st_mode)
            or opened.st_uid != self._uid
            or named.st_uid != self._uid
            or opened.st_mode & 0o077
            or named.st_mode & 0o077
            or opened.st_nlink != 1
            or named.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != self._identity
            or (named.st_dev, named.st_ino) != self._identity
        ):
            raise StateGateError("Experimental POSIX lock file was replaced or changed.")

    def close(self) -> None:
        # Serialize close against fork callbacks so a reused FD cannot be
        # mistaken for this still-open guard.
        with _POSIX_GUARD_REGISTRY_LOCK:
            fd, self._fd = self._fd, None
            _ACTIVE_POSIX_GUARDS.discard(self)
            if fd is not None:
                try:
                    os.close(fd)  # Closing releases flock; no separate LOCK_UN.
                except OSError as exc:
                    raise StateGateError(f"Could not close experimental state lock file: {exc}") from exc

    def _close_inherited_after_fork(self) -> None:
        """Close only the child's duplicate; never issue LOCK_UN."""
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                # Never retry: this descriptor number may already be reused.
                pass

    def __enter__(self) -> _PosixLock:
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
    for active_guard in tuple(_ACTIVE_POSIX_GUARDS):
        active_guard._close_inherited_after_fork()
    _ACTIVE_POSIX_GUARDS.clear()
    # A threading lock inherited from another thread is unsafe to reuse.
    _POSIX_GUARD_REGISTRY_LOCK = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_posix_fork,
        after_in_parent=_after_posix_fork_parent,
        after_in_child=_after_posix_fork_child,
    )


def _windows_api() -> Any:
    """Load explicitly typed Win32 calls; use_last_error isolates thread errors."""
    if not hasattr(ctypes, "WinDLL"):
        raise StateGateError("Win32 mutex APIs are unavailable on this platform.")
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    return type(
        "_StateGateWin32Api",
        (),
        {
            "create_mutex": staticmethod(create_mutex),
            "close_handle": staticmethod(close_handle),
            "get_last_error": staticmethod(ctypes.get_last_error),
            "set_last_error": staticmethod(ctypes.set_last_error),
        },
    )()


def _close_rejected_windows_handle(api: Any, handle: Any) -> None:
    if not handle:
        return
    try:
        api.set_last_error(0)
        if not api.close_handle(handle):
            raise StateGateError(
                "CloseHandle failed while rejecting experimental state mutex "
                f"(error={api.get_last_error()})."
            )
    except StateGateError:
        raise
    except Exception as exc:
        raise StateGateError(f"Could not close rejected experimental state mutex: {exc}") from exc


def _acquire_windows(api: Any | None = None) -> _WindowsLock:
    try:
        api = _windows_api() if api is None else api
    except StateGateError:
        raise
    except Exception as exc:
        raise StateGateError(f"Could not initialize Win32 state gate: {exc}") from exc
    handle: Any = None
    try:
        api.set_last_error(0)
        # A newly created named object is held open throughout the critical
        # section. Existing object means another cooperating holder; never join.
        handle = api.create_mutex(None, False, WINDOWS_MUTEX_NAME)
        error = api.get_last_error()
    except Exception as exc:
        if handle:
            try:
                _close_rejected_windows_handle(api, handle)
            except StateGateError as cleanup_exc:
                raise StateGateError(
                    f"Could not check experimental state mutex; cleanup also failed: {cleanup_exc}"
                ) from exc
        raise StateGateError(f"Could not create/check experimental state mutex: {exc}") from exc
    if not handle:
        raise StateGateError(f"CreateMutexW returned NULL (error={error}).")
    if error == ERROR_ALREADY_EXISTS:
        _close_rejected_windows_handle(api, handle)
        raise StateGateBusy("Another cooperating process owns the experimental state gate.")
    if error != 0:
        _close_rejected_windows_handle(api, handle)
        raise StateGateError(f"CreateMutexW reported an API error (error={error}).")
    return _WindowsLock(api, handle)


def _posix_lock_path() -> Path:
    """Return the fixed per-UID lock path; independent of TMPDIR and state dir."""
    return POSIX_LOCK_ROOT / f"archlayon-forex-state-gate-{os.getuid()}" / "bundle.lock"


def _check_posix_lock_directory(lock_dir: Path, uid: int) -> None:
    base_stat = POSIX_LOCK_ROOT.lstat()
    if not stat.S_ISDIR(base_stat.st_mode) or base_stat.st_uid != 0 or not base_stat.st_mode & stat.S_ISVTX:
        raise StateGateError("The fixed POSIX lock root is not a root-owned sticky directory.")
    lock_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
    directory_stat = lock_dir.lstat()
    if (
        not stat.S_ISDIR(directory_stat.st_mode)
        or directory_stat.st_uid != uid
        or directory_stat.st_mode & 0o077
    ):
        raise StateGateError("Experimental POSIX lock directory is not private to this UID.")


def _acquire_posix() -> _PosixLock:
    try:
        import fcntl
    except ImportError as exc:
        raise StateGateError("No supported POSIX advisory-lock API is available.") from exc

    uid = os.getuid()
    lock_path = _posix_lock_path()
    lock: _PosixLock | None = None
    flock_attempted = False
    # Serialize open -> validation -> flock -> registration against fork.
    with _POSIX_GUARD_REGISTRY_LOCK:
        try:
            _check_posix_lock_directory(lock_path.parent, uid)
            flags = os.O_CREAT | os.O_RDWR
            flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            try:
                lock = _PosixLock(fd, lock_path, uid)
            except BaseException:
                os.close(fd)
                raise
            os.fchmod(fd, 0o600)
            file_stat = os.fstat(fd)
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_uid != uid
                or file_stat.st_mode & 0o077
                or file_stat.st_nlink != 1
            ):
                raise StateGateError("Experimental POSIX lock file failed ownership checks.")
            flock_attempted = True
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.verify_path_identity()
            return lock
        except OSError as exc:
            if lock is not None:
                lock.close()
            if flock_attempted and exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise StateGateBusy("Another cooperating process owns the experimental state gate.") from exc
            raise StateGateError(f"Could not acquire experimental POSIX state gate: {exc}") from exc
        except StateGateError:
            if lock is not None:
                lock.close()
            raise
        except Exception as exc:
            if lock is not None:
                lock.close()
            raise StateGateError(f"Could not acquire experimental POSIX state gate: {exc}") from exc


def _acquire_lock() -> _WindowsLock | _PosixLock:
    if os.name == "nt":
        return _acquire_windows()
    if os.name == "posix":
        return _acquire_posix()
    raise StateGateError(f"Unsupported operating system for state gate: {sys.platform}.")


@contextmanager
def cooperative_state_gate() -> Iterator[None]:
    """Hold the experimental lock across cooperating verify/use or maintenance.

    POSIX lock-path identity is checked before yielding and again on exit. A
    same-user actor can still replace it during the yielded interval, allowing a
    second cooperating process to lock a new inode before exit detects the swap.
    Callers must keep all work inside; bypassing this protocol remains possible.
    """
    lock = _acquire_lock()
    try:
        if isinstance(lock, _PosixLock):
            lock.verify_path_identity()
        yield
    finally:
        try:
            if isinstance(lock, _PosixLock):
                lock.verify_path_identity()
        finally:
            lock.close()
