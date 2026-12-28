"""Bounded AI strategy proposals from sanitized development metrics only.

This module never handles price bars, validation/holdout results, credentials,
orders, MT5, or broker APIs. It requests strict JSON strategy parameters from
an explicitly configured local JSON CLI adapter. It does NOT sandbox that
process: the executable retains the OS user's filesystem and network access.
Use only a trusted, user-installed executable and OS-level isolation if needed.
"""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Protocol


class ProposalError(RuntimeError):
    """A provider failed or returned unusable proposals; caller must fail closed."""


@dataclass(frozen=True)
class DevelopmentSummary:
    """Minimal numeric summary of a DEVELOPMENT run; no raw or held-out data."""

    bars_tested: int
    trade_count: int
    final_equity: float
    max_drawdown: float
    max_drawdown_fraction: float

    def __post_init__(self) -> None:
        for key in ("bars_tested", "trade_count"):
            value = getattr(self, key)
            if type(value) is not int or value < 0:
                raise ValueError(f"{key} must be a non-negative integer")
        for key in ("final_equity", "max_drawdown", "max_drawdown_fraction"):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{key} must be finite numeric data")
        if (
            self.bars_tested < 1
            or self.final_equity <= 0
            or self.max_drawdown < 0
            or not 0 <= self.max_drawdown_fraction <= 1
        ):
            raise ValueError("development metrics are outside supported bounds")


@dataclass(frozen=True)
class ProposalLimits:
    """Caller-owned resource and search bounds; there is no hidden spend budget."""

    max_proposals: int = 3
    min_fast_period: int = 1
    max_fast_period: int = 50
    min_slow_period: int = 2
    max_slow_period: int = 200
    timeout_seconds: float = 30.0
    max_stdout_bytes: int = 16_384

    def __post_init__(self) -> None:
        ints = (
            "max_proposals",
            "min_fast_period",
            "max_fast_period",
            "min_slow_period",
            "max_slow_period",
            "max_stdout_bytes",
        )
        if any(type(getattr(self, key)) is not int for key in ints):
            raise ValueError("proposal limits must use integer bounds")
        if not 1 <= self.max_proposals <= 20:
            raise ValueError("max_proposals must be between 1 and 20")
        if self.min_fast_period < 1 or self.max_fast_period < self.min_fast_period:
            raise ValueError("invalid fast-period bounds")
        if self.min_slow_period < 2 or self.max_slow_period < self.min_slow_period:
            raise ValueError("invalid slow-period bounds")
        if self.max_stdout_bytes < 2:
            raise ValueError("max_stdout_bytes must be at least 2")
        if (
            type(self.timeout_seconds) not in (int, float)
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be finite and positive")


class JSONProposalProvider(Protocol):
    def generate(
        self, request_json: bytes, *, timeout_seconds: float, max_stdout_bytes: int
    ) -> bytes:
        """Return JSON bytes or raise; must honor the passed resource limits."""


class JsonCLIProvider:
    """Invoke an explicitly configured local JSON-in/stdout-out executable.

    The executable path must be absolute. No shell is used, no CLI arguments
    are accepted, and the child receives an empty environment (not the caller's
    credentials/tokens). A wrapper for a model CLI must implement this JSON
    contract itself. Process-tree cleanup is supported on Linux and Windows;
    other OSes fail closed. This is not an OS sandbox: the provider can still
    access files or the network as the OS user permits.
    """

    def __init__(self, executable: str | os.PathLike[str]):
        path = os.fspath(executable)
        if not path or not os.path.isabs(path):
            raise ValueError("provider executable must be an absolute path")
        self.executable = path

    def generate(
        self, request_json: bytes, *, timeout_seconds: float, max_stdout_bytes: int
    ) -> bytes:
        if sys.platform.startswith("linux"):
            job = None
            spawn_options = {"start_new_session": True}
        elif sys.platform == "win32":
            try:
                job = _WindowsJob()
            except Exception as exc:
                raise ProposalError("could not create process-tree guard") from exc
            spawn_options = {"creationflags": subprocess.CREATE_SUSPENDED}
        else:
            raise ProposalError("process-tree timeouts are unsupported on this OS")

        deadline = time.monotonic() + timeout_seconds
        try:
            proc = subprocess.Popen(
                [self.executable],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                shell=False,
                close_fds=True,
                env={},
                **spawn_options,
            )
        except (OSError, ValueError) as exc:
            if job is not None:
                job.close()
            raise ProposalError("could not start configured provider") from exc

        if job is not None:
            try:
                job.assign_and_resume(proc)
            except Exception as exc:
                job.terminate()
                job.close()
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                raise ProposalError("could not contain configured provider") from exc

        output = bytearray()
        overflow = threading.Event()
        reader_done = threading.Event()
        writer_done = threading.Event()
        worker_errors = []

        def drain_stdout() -> None:
            try:
                assert proc.stdout is not None
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    remaining = max_stdout_bytes + 1 - len(output)
                    if remaining > 0:
                        output.extend(chunk[:remaining])
                    if len(output) > max_stdout_bytes:
                        overflow.set()
            except Exception as exc:
                worker_errors.append(("reader", exc))
            finally:
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                except OSError:
                    pass
                reader_done.set()

        def send_request() -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(request_json)
                proc.stdin.close()
            except Exception as exc:
                worker_errors.append(("writer", exc))
            finally:
                writer_done.set()

        reader = threading.Thread(target=drain_stdout, daemon=True)
        writer = threading.Thread(target=send_request, daemon=True)
        failure = None
        try:
            reader.start()
            writer.start()
            while True:
                if overflow.is_set():
                    failure = ProposalError("provider stdout exceeded configured limit")
                    break
                if worker_errors:
                    kind, exc = worker_errors[0]
                    message = (
                        "provider closed its input unexpectedly"
                        if kind == "writer" and isinstance(exc, BrokenPipeError)
                        else "provider I/O failed"
                    )
                    failure = ProposalError(message)
                    break
                if (
                    proc.poll() is not None
                    and reader_done.is_set()
                    and writer_done.is_set()
                ):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failure = ProposalError("provider timed out")
                    break
                # No blocking pipe operation or thread join runs in this thread.
                reader_done.wait(min(remaining, 0.01))

            if failure is None:
                if proc.returncode != 0:
                    failure = ProposalError("provider exited unsuccessfully")
                elif len(output) > max_stdout_bytes:
                    failure = ProposalError("provider stdout exceeded configured limit")
                elif worker_errors:
                    failure = ProposalError("provider stdout could not be read")
        finally:
            # Kill the whole process group/job even after success, so provider
            # descendants cannot outlive the request. Cleanup waits are bounded.
            try:
                if job is not None:
                    job.terminate()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                failure = failure or ProposalError(
                    "could not terminate provider process tree"
                )
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    failure = failure or ProposalError("provider could not be stopped")
            if job is not None:
                job.close()

        if failure is not None:
            if worker_errors:
                raise failure from worker_errors[0][1]
            raise failure
        return bytes(output)


class _WindowsJob:
    """Kill-on-close Job Object; process starts suspended until assigned."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class BasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IOCounters(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_ulonglong)
                for name in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimitInformation),
                ("IoInfo", IOCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        self._kernel32.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        self._kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self._kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if not self._kernel32.SetInformationJobObject(
            self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            error = ctypes.get_last_error()
            self.close()
            raise OSError(error, "SetInformationJobObject failed")

    def assign_and_resume(self, proc):
        import ctypes
        from ctypes import wintypes

        if not self._kernel32.AssignProcessToJobObject(
            self.handle, wintypes.HANDLE(int(proc._handle))
        ):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
        ntdll = ctypes.WinDLL("ntdll")
        resume = ntdll.NtResumeProcess
        resume.argtypes = [wintypes.HANDLE]
        resume.restype = ctypes.c_long
        status = resume(wintypes.HANDLE(int(proc._handle)))
        if status != 0:
            raise OSError(f"NtResumeProcess failed with NTSTATUS {status:#x}")

    def terminate(self):
        if self.handle:
            self._kernel32.TerminateJobObject(self.handle, 1)

    def close(self):
        if getattr(self, "handle", None):
            self._kernel32.CloseHandle(self.handle)
            self.handle = None


def _schema(limits: ProposalLimits) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["proposals"],
        "properties": {
            "proposals": {
                "type": "array",
                "minItems": 1,
                "maxItems": limits.max_proposals,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["fast_period", "slow_period", "allow_short"],
                    "properties": {
                        "fast_period": {
                            "type": "integer",
                            "minimum": limits.min_fast_period,
                            "maximum": limits.max_fast_period,
                        },
                        "slow_period": {
                            "type": "integer",
                            "minimum": limits.min_slow_period,
                            "maximum": limits.max_slow_period,
                        },
                        "allow_short": {"type": "boolean"},
                    },
                },
            }
        },
    }


def propose_strategies(
    summary: DevelopmentSummary,
    provider: JSONProposalProvider,
    limits: ProposalLimits = ProposalLimits(),
) -> tuple[dict[str, int | bool], ...]:
    """Ask a provider for bounded strategy parameter proposals, fail closed.

    Only the five numeric fields of ``DevelopmentSummary`` are serialized.
    Callers must construct it from DEVELOPMENT results, never heldout results.
    Returned dictionaries contain only the three allowlisted strategy fields.
    They are suggestions, not tested or executable code.
    """
    if not isinstance(summary, DevelopmentSummary):
        raise TypeError("summary must be a DevelopmentSummary")
    if not isinstance(limits, ProposalLimits):
        raise TypeError("limits must be ProposalLimits")
    request = {
        "protocol": "fx-strategy-proposals-v1",
        "task": "Suggest strategy parameters only. Return JSON matching output_schema. No code or commands.",
        "development_summary": {
            "bars_tested": summary.bars_tested,
            "trade_count": summary.trade_count,
            "final_equity": summary.final_equity,
            "max_drawdown": summary.max_drawdown,
            "max_drawdown_fraction": summary.max_drawdown_fraction,
        },
        "parameter_bounds": {
            "fast_period": [limits.min_fast_period, limits.max_fast_period],
            "slow_period": [limits.min_slow_period, limits.max_slow_period],
            "fast_period_must_be_less_than_slow_period": True,
            "allow_short": [False, True],
        },
        "max_proposals": limits.max_proposals,
        "output_schema": _schema(limits),
    }
    try:
        raw = provider.generate(
            json.dumps(request, allow_nan=False, separators=(",", ":")).encode("utf-8"),
            timeout_seconds=float(limits.timeout_seconds),
            max_stdout_bytes=limits.max_stdout_bytes,
        )
    except ProposalError:
        raise
    except Exception as exc:
        raise ProposalError("provider failed") from exc
    if not isinstance(raw, bytes):
        raise ProposalError("provider must return bytes")
    if len(raw) > limits.max_stdout_bytes:
        raise ProposalError("provider stdout exceeded configured limit")

    def no_duplicate_keys(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate JSON key")
            obj[key] = value
        return obj

    try:
        response = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=no_duplicate_keys,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError("invalid numeric constant")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ProposalError("provider returned malformed JSON") from exc
    if type(response) is not dict or set(response) != {"proposals"}:
        raise ProposalError("response must contain only proposals")
    proposals = response["proposals"]
    if type(proposals) is not list or not 1 <= len(proposals) <= limits.max_proposals:
        raise ProposalError("proposal count outside configured bounds")
    validated = []
    for item in proposals:
        if type(item) is not dict or set(item) != {
            "fast_period",
            "slow_period",
            "allow_short",
        }:
            raise ProposalError("proposal contains missing or extra fields")
        fast, slow, short = (
            item["fast_period"],
            item["slow_period"],
            item["allow_short"],
        )
        if type(fast) is not int or type(slow) is not int or type(short) is not bool:
            raise ProposalError("proposal fields have incorrect types")
        if not limits.min_fast_period <= fast <= limits.max_fast_period:
            raise ProposalError("fast_period outside configured bounds")
        if not limits.min_slow_period <= slow <= limits.max_slow_period or fast >= slow:
            raise ProposalError("slow_period outside configured bounds")
        validated.append(
            {"fast_period": fast, "slow_period": slow, "allow_short": short}
        )
    return tuple(validated)
