"""Experimental standalone candidate; not a production SQLite guard.

This module does not alter runtime configuration or enable trading. It is an
experimental candidate and has not been validated on Windows. It does not
provide complete SQLite protection: WAL/SHM sidecars and in-place writes are
outside its scope, and the second-open check still has a pre-acquisition race.
Privileged attackers, 8.3 aliases, SUBST drives and other Win32 path aliases are
not fully resolved/canonicalized; SUBST mappings in particular remain
unresolved. Filesystem and OS-version behavior can vary. The raw directory
FILE_READ_DATA behavior has not been tested. Mocked native calls and offline
fake backends do not establish Windows kernel behavior. Do not treat this as
containment proof or remove any execution-safety barrier based on this module.
"""
from __future__ import annotations

import ntpath
import re
import threading
from dataclasses import dataclass
from typing import Iterable, Optional, Protocol, Tuple


class NamespaceGuardError(RuntimeError):
    """Fail-closed error: namespace safety could not be established."""


class UnsupportedPlatformError(NamespaceGuardError):
    """No supported native Windows backend is available."""


class NamespaceCleanupError(NamespaceGuardError):
    """Cleanup failed; ``original_error`` retains any triggering failure."""

    def __init__(self, message: str, original_error: Optional[BaseException] = None):
        super().__init__(message)
        self.original_error = original_error


@dataclass(frozen=True)
class FileIdentity:
    """Handle-derived volume serial and file ID."""

    volume_serial: int
    file_id: bytes


@dataclass(frozen=True)
class HandleFacts:
    """Metadata obtained from an already-open handle; size is EOF bytes if known."""

    attributes: int
    reparse_tag: int
    identity: FileIdentity
    size: Optional[int] = None

    @property
    def is_directory(self) -> bool:
        return bool(self.attributes & 0x10)  # FILE_ATTRIBUTE_DIRECTORY

    @property
    def is_reparse_point(self) -> bool:
        return bool(self.attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


@dataclass(frozen=True)
class NamespaceSnapshot:
    """Expected component identities; useful for explicit snapshot comparisons."""

    entries: Tuple[Tuple[str, FileIdentity], ...]


class NamespaceBackend(Protocol):
    """Small injectable seam used by native Windows code and offline tests."""

    def is_fixed_local(self, drive_root: str) -> bool: ...
    def open_existing(self, path: str): ...
    def inspect(self, handle) -> HandleFacts: ...
    def close(self, handle) -> None: ...


@dataclass(frozen=True)
class _Target:
    path: str
    is_directory: bool


def _canonical_absolute(path: str) -> str:
    """Accept only plain drive-rooted DOS paths, without lexical ambiguity."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise NamespaceGuardError("path must be a non-empty Windows absolute path")
    if "/" in path or path.startswith("\\\\") or path.startswith("\\\\?\\"):
        raise NamespaceGuardError("UNC, device, and slash-normalized paths are not accepted")
    drive, tail = ntpath.splitdrive(path)
    if not re.fullmatch(r"[A-Za-z]:", drive) or not tail.startswith("\\"):
        raise NamespaceGuardError("only drive-rooted local paths are accepted")
    if tail != "\\" and (tail.endswith("\\") or "\\\\" in tail):
        raise NamespaceGuardError("empty or trailing path components are not accepted")
    parts = [] if tail == "\\" else tail[1:].split("\\")
    invalid = set('<>:"|?*')
    reserved = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)
    for part in parts:
        if (not part or part in {".", ".."} or part[-1] in {".", " "}
                or any(ch in invalid or ord(ch) < 32 for ch in part)
                or reserved.fullmatch(part)):
            raise NamespaceGuardError("path contains an ambiguous or invalid Windows component")
    return drive.upper() + tail


def _component_paths(path: str) -> Tuple[str, ...]:
    drive, tail = ntpath.splitdrive(path)
    result = [drive.upper() + "\\"]
    if tail != "\\":
        current = drive.upper() + "\\"
        for part in tail[1:].split("\\"):
            current = ntpath.join(current, part)
            result.append(current)
    return tuple(result)


def _below(root: str, candidate: str) -> bool:
    # Exact component spelling is intentional: case-sensitive NTFS directories
    # must not be conflated with their differently-cased neighbors.
    root_parts = _component_paths(root)
    candidate_parts = _component_paths(candidate)
    return len(candidate_parts) > len(root_parts) and candidate_parts[:len(root_parts)] == root_parts


def _snapshot_map(snapshot: NamespaceSnapshot) -> dict[str, FileIdentity]:
    result: dict[str, FileIdentity] = {}
    folded_paths: dict[str, str] = {}
    for path, identity in snapshot.entries:
        folded = path.casefold()
        prior_spelling = folded_paths.get(folded)
        if prior_spelling is not None and prior_spelling != path:
            raise NamespaceGuardError("expected snapshot has case-fold-equivalent path aliases")
        if path in result:
            raise NamespaceGuardError("expected snapshot has duplicate paths")
        folded_paths[folded] = path
        result[path] = identity
    return result


class NamespaceLease:
    """Retains handles until explicit close or one exclusive context scope."""

    def __init__(self, backend: NamespaceBackend, handles, snapshot: NamespaceSnapshot):
        self._backend = backend
        self._handles = list(handles)
        self.snapshot = snapshot
        self._closed = False
        self._closing = False
        self._entered = False
        self._owner_thread = None
        self._lock = threading.Lock()

    def _close_handles(self) -> Optional[BaseException]:
        first_error = None
        for handle in reversed(self._handles):
            try:
                self._backend.close(handle)
            except Exception as exc:  # attempt every handle
                if first_error is None:
                    first_error = exc
        self._handles.clear()
        with self._lock:
            self._closed = True
            self._closing = False
        return first_error

    def _finish_close(self, original_error: Optional[BaseException] = None) -> None:
        cleanup_error = self._close_handles()
        if cleanup_error is not None:
            raise NamespaceCleanupError(
                "one or more namespace handles could not be closed", original_error
            ) from cleanup_error

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._entered:
                raise NamespaceGuardError("cannot close a namespace lease during its active context")
            if self._closing:
                raise NamespaceGuardError("namespace lease close is already in progress")
            self._closing = True
        self._finish_close()

    def __enter__(self) -> "NamespaceLease":
        with self._lock:
            if self._closed or self._closing:
                raise NamespaceGuardError("namespace lease is closed or closing")
            if self._entered:
                raise NamespaceGuardError("nested or overlapping namespace lease entry is forbidden")
            self._entered = True
            self._owner_thread = threading.current_thread()
            return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        with self._lock:
            if not self._entered:
                raise NamespaceGuardError("namespace lease context was not entered")
            if self._owner_thread is not threading.current_thread():
                raise NamespaceGuardError("namespace lease context must exit on the owning thread")
            self._entered = False
            self._owner_thread = None
            if self._closed or self._closing:
                raise NamespaceGuardError("namespace lease close is already in progress")
            self._closing = True
        self._finish_close(original_error=exc)
        return False


def acquire_state_namespace(
    state_dir: str,
    required_files: Iterable[str] = (),
    *,
    expected: Optional[NamespaceSnapshot] = None,
    backend: Optional[NamespaceBackend] = None,
) -> NamespaceLease:
    """Acquire a conservative namespace lease for an existing state directory.

    ``required_files`` must name at least one specific existing DB/marker file,
    using absolute paths inside ``state_dir``; an empty list fails closed. Every
    directory component and each required file is opened with delete sharing
    denied; a second independent open pass compares handle identities before
    the lease is returned. If ``expected`` is supplied, the captured component
    identities must also match.

    The native backend is Windows-only. On other platforms, inject a narrow
    fake backend for offline validation tests; no POSIX fallback is attempted.
    """
    if backend is None:
        if __import__("sys").platform != "win32":
            raise UnsupportedPlatformError("native state namespace guard is Windows-only")
        backend = WindowsNamespaceBackend()

    root = _canonical_absolute(state_dir)
    try:
        files = tuple(_canonical_absolute(raw) for raw in required_files)
    except NamespaceGuardError:
        raise
    except Exception as exc:
        raise NamespaceGuardError("required_files must be an iterable of valid paths") from exc
    if not files:
        raise NamespaceGuardError("at least one specific existing required file is mandatory")
    for file_path in files:
        if not _below(root, file_path):
            raise NamespaceGuardError("required files must be below the exact state directory path")

    # Reject differently-cased spellings rather than normalizing them. This
    # includes intermediate components, where case-sensitive directories may
    # contain distinct paths that ordinary Windows lookups conflate.
    targets: dict[str, _Target] = {}
    folded_spellings: dict[str, str] = {}
    for input_path in (root, *files):
        components = _component_paths(input_path)
        for component in components:
            folded = component.casefold()
            old_spelling = folded_spellings.get(folded)
            if old_spelling is not None and old_spelling != component:
                raise NamespaceGuardError("case-fold-equivalent differently-cased path inputs are rejected")
            folded_spellings[folded] = component
            is_directory = input_path == root or component != input_path
            previous = targets.get(component)
            proposed = _Target(component, is_directory)
            if previous is not None and previous.is_directory != proposed.is_directory:
                raise NamespaceGuardError("required file paths overlap ambiguously")
            targets.setdefault(component, proposed)

    drive_root = ntpath.splitdrive(root)[0].upper() + "\\"
    try:
        fixed = backend.is_fixed_local(drive_root)
    except Exception as exc:
        raise NamespaceGuardError("could not verify a fixed local drive") from exc
    if not fixed:
        raise NamespaceGuardError("state namespace must be on a fixed local drive")

    ordered = tuple(targets.values())
    held = []
    snapshot_entries = []
    snapshot_sizes = []
    try:
        # First pass: retain all path-component handles, denying delete sharing.
        for target in ordered:
            handle = backend.open_existing(target.path)
            held.append(handle)
            facts = backend.inspect(handle)
            if facts.is_reparse_point:
                raise NamespaceGuardError("reparse points are not accepted in the state namespace")
            if facts.is_directory != target.is_directory:
                raise NamespaceGuardError("state namespace component has the wrong file type")
            if (not isinstance(facts.identity.file_id, bytes)
                    or not facts.identity.file_id or not any(facts.identity.file_id)):
                raise NamespaceGuardError(
                    "filesystem returned no usable file identity (empty or all-zero)"
                )
            if not target.is_directory and facts.size is not None and facts.size <= 0:
                raise NamespaceGuardError("required state file is empty")
            snapshot_entries.append((target.path, facts.identity))
            snapshot_sizes.append(facts.size)

        snapshot = NamespaceSnapshot(tuple(snapshot_entries))
        if expected is not None:
            expected_map = _snapshot_map(expected)
            actual_map = _snapshot_map(snapshot)
            if expected_map != actual_map:
                raise NamespaceGuardError("state namespace differs from the expected identity snapshot")

        # Second pass: independently reopen every name and compare file IDs.
        probes = []
        probe_error = None
        try:
            for target, (_, prior_identity), prior_size in zip(
                ordered, snapshot.entries, snapshot_sizes
            ):
                handle = backend.open_existing(target.path)
                probes.append(handle)
                facts = backend.inspect(handle)
                size_changed = not target.is_directory and facts.size != prior_size
                if (facts.is_reparse_point or facts.is_directory != target.is_directory
                        or facts.identity != prior_identity or size_changed):
                    raise NamespaceGuardError("state namespace identity changed during acquisition")
        except Exception as exc:
            probe_error = exc
        probe_cleanup_error = None
        for handle in reversed(probes):
            try:
                backend.close(handle)
            except Exception as exc:
                if probe_cleanup_error is None:
                    probe_cleanup_error = exc
        if probe_cleanup_error is not None:
            raise NamespaceCleanupError(
                "identity-probe handles could not be closed", probe_error
            ) from probe_cleanup_error
        if probe_error is not None:
            raise probe_error
        return NamespaceLease(backend, held, snapshot)
    except Exception as exc:
        cleanup_error = None
        for handle in reversed(held):
            try:
                backend.close(handle)
            except Exception as close_exc:
                if cleanup_error is None:
                    cleanup_error = close_exc
        if cleanup_error is not None:
            raise NamespaceCleanupError(
                "namespace acquisition failed and cleanup was incomplete", exc
            ) from cleanup_error
        if isinstance(exc, NamespaceGuardError):
            raise
        raise NamespaceGuardError("state namespace acquisition failed") from exc


class WindowsNamespaceBackend:
    """ctypes Win32 backend: OPEN_EXISTING, OPEN_REPARSE_POINT, no delete share."""

    DRIVE_FIXED = 3
    # FILE_READ_DATA (0x1) | FILE_READ_ATTRIBUTES (0x80); on directories,
    # FILE_READ_DATA is the same bit as FILE_LIST_DIRECTORY.
    FILE_READ_DATA_OR_LIST_DIRECTORY = 0x1
    FILE_READ_ATTRIBUTES = 0x80
    STATE_HANDLE_ACCESS = FILE_READ_DATA_OR_LIST_DIRECTORY | FILE_READ_ATTRIBUTES
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_ATTRIBUTE_TAG_INFO_CLASS = 9
    FILE_ID_INFO_CLASS = 18

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        if __import__("sys").platform != "win32":
            raise UnsupportedPlatformError("Win32 APIs are unavailable on this platform")
        self._ctypes = ctypes
        self._wintypes = wintypes
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        self._kernel.CreateFileW.restype = wintypes.HANDLE
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel.CloseHandle.restype = wintypes.BOOL
        self._kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        self._kernel.GetDriveTypeW.restype = wintypes.UINT
        self._kernel.GetFileInformationByHandleEx.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        self._kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
        self._kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        self._kernel.GetFileInformationByHandle.restype = wintypes.BOOL

    def _winerror(self, action: str) -> NamespaceGuardError:
        error = self._ctypes.get_last_error()
        return NamespaceGuardError(f"Win32 {action} failed (error {error})")

    def is_fixed_local(self, drive_root: str) -> bool:
        return self._kernel.GetDriveTypeW(drive_root) == self.DRIVE_FIXED

    def open_existing(self, path: str):
        handle = self._kernel.CreateFileW(
            path,
            self.STATE_HANDLE_ACCESS,
            self.FILE_SHARE_READ | self.FILE_SHARE_WRITE,  # deliberately no FILE_SHARE_DELETE
            None,
            self.OPEN_EXISTING,
            self.FILE_FLAG_BACKUP_SEMANTICS | self.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        invalid = self._wintypes.HANDLE(-1).value
        if handle == invalid:
            raise self._winerror("CreateFileW")
        return handle

    def inspect(self, handle) -> HandleFacts:
        ctypes = self._ctypes
        class FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
            _fields_ = [("FileAttributes", self._wintypes.DWORD), ("ReparseTag", self._wintypes.DWORD)]
        tag_info = FILE_ATTRIBUTE_TAG_INFO()
        if not self._kernel.GetFileInformationByHandleEx(
            handle, self.FILE_ATTRIBUTE_TAG_INFO_CLASS, ctypes.byref(tag_info), ctypes.sizeof(tag_info)
        ):
            raise self._winerror("GetFileInformationByHandleEx(FileAttributeTagInfo)")

        class FILE_ID_128(ctypes.Structure):
            _fields_ = [("Identifier", ctypes.c_ubyte * 16)]
        class FILE_ID_INFO(ctypes.Structure):
            _fields_ = [("VolumeSerialNumber", ctypes.c_ulonglong), ("FileId", FILE_ID_128)]
        file_id_info = FILE_ID_INFO()
        if self._kernel.GetFileInformationByHandleEx(
            handle, self.FILE_ID_INFO_CLASS, ctypes.byref(file_id_info), ctypes.sizeof(file_id_info)
        ):
            identity = FileIdentity(
                int(file_id_info.VolumeSerialNumber), bytes(file_id_info.FileId.Identifier)
            )
        else:
            # Older/filesystem-specific fallback: legacy 64-bit file index + volume serial.
            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", self._wintypes.DWORD), ("dwHighDateTime", self._wintypes.DWORD)]
            class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("dwFileAttributes", self._wintypes.DWORD),
                    ("ftCreationTime", FILETIME), ("ftLastAccessTime", FILETIME),
                    ("ftLastWriteTime", FILETIME), ("dwVolumeSerialNumber", self._wintypes.DWORD),
                    ("nFileSizeHigh", self._wintypes.DWORD), ("nFileSizeLow", self._wintypes.DWORD),
                    ("nNumberOfLinks", self._wintypes.DWORD), ("nFileIndexHigh", self._wintypes.DWORD),
                    ("nFileIndexLow", self._wintypes.DWORD),
                ]
            legacy = BY_HANDLE_FILE_INFORMATION()
            if not self._kernel.GetFileInformationByHandle(handle, ctypes.byref(legacy)):
                raise self._winerror("GetFileInformationByHandle(identity fallback)")
            index = (int(legacy.nFileIndexHigh) << 32) | int(legacy.nFileIndexLow)
            identity = FileIdentity(int(legacy.dwVolumeSerialNumber), index.to_bytes(8, "big"))

        class FILE_STANDARD_INFO(ctypes.Structure):
            _fields_ = [
                ("AllocationSize", ctypes.c_longlong),
                ("EndOfFile", ctypes.c_longlong),
                ("NumberOfLinks", self._wintypes.DWORD),
                ("DeletePending", ctypes.c_ubyte),
                ("Directory", ctypes.c_ubyte),
            ]
        standard_info = FILE_STANDARD_INFO()
        if not self._kernel.GetFileInformationByHandleEx(
            handle, 1, ctypes.byref(standard_info), ctypes.sizeof(standard_info)
        ):
            raise self._winerror("GetFileInformationByHandleEx(FileStandardInfo)")
        if standard_info.DeletePending:
            raise NamespaceGuardError("namespace component is pending deletion")
        if bool(standard_info.Directory) != bool(tag_info.FileAttributes & 0x10):
            raise NamespaceGuardError("inconsistent namespace component type")

        return HandleFacts(
            int(tag_info.FileAttributes), int(tag_info.ReparseTag), identity,
            size=int(standard_info.EndOfFile),
        )

    def close(self, handle) -> None:
        if not self._kernel.CloseHandle(handle):
            raise self._winerror("CloseHandle")


__all__ = [
    "FileIdentity", "HandleFacts", "NamespaceCleanupError", "NamespaceGuardError",
    "NamespaceLease", "NamespaceSnapshot", "UnsupportedPlatformError",
    "WindowsNamespaceBackend", "acquire_state_namespace",
]
