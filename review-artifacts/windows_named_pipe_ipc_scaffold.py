#!/usr/bin/env python3
"""Windows-only named-pipe IPC scaffold for synthetic offline testing.

This is NOT a Windows service and does not touch the Forex bot's state, MT5,
brokers, network, or order paths. It creates one local byte-mode named pipe
with 4-byte length-prefixed frames, a protected DACL, and a tiny synthetic
in-memory protocol.

Portable checks:
    python windows_named_pipe_ipc_scaffold.py --mode preflight

Windows-only, separate terminals:
    python windows_named_pipe_ipc_scaffold.py --mode show-sids
    python windows_named_pipe_ipc_scaffold.py --mode server --pipe-token demo01 \\
        --server-sid S-1-... --client-sid S-1-...
    python windows_named_pipe_ipc_scaffold.py --mode client --pipe-token demo01 --demo

The server verifies that its token contains the configured server SID. Its
DACL grants only the server SID and client SID narrow pipe access masks; the
server impersonates each client after a frame arrives and checks its SID before
dispatch. Its one-client synchronous I/O has no deadline, so a client can block
the test process by withholding a frame. Native behavior must still be tested
on a disposable Windows host.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import struct
import sys
from ctypes import wintypes
from typing import Any

MAX_MESSAGE_BYTES = 4096
MAX_RECORDS = 16
PROTOCOL_VERSION = 1
PIPE_PREFIX = r"\\.\pipe\toqi_forex_native_"
SID_PATTERN = re.compile(r"S-1-\d+(?:-\d+){1,15}\Z", re.IGNORECASE)
PIPE_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,48}\Z")
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
LABEL_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
ERROR_CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
BASE_REQUEST_KEYS = frozenset({"version", "request_id", "op"})
REQUEST_SCHEMAS = {
    "ping": BASE_REQUEST_KEYS,
    "status": BASE_REQUEST_KEYS,
    "write_synthetic": BASE_REQUEST_KEYS | {"label"},
    "latch_hold": BASE_REQUEST_KEYS | {"reason"},
    "close": BASE_REQUEST_KEYS,
}
RESPONSE_SUCCESS_KEYS = frozenset({"version", "request_id", "ok", "result"})
RESPONSE_ERROR_KEYS = frozenset({"version", "request_id", "ok", "error"})

# Named-pipe access bits. PIPE_ACCESS_DUPLEX requires the server ACE to cover
# FILE_GENERIC_READ | FILE_GENERIC_WRITE | SYNCHRONIZE. For named pipes that
# maps to 0x0012019F, including FILE_CREATE_PIPE_INSTANCE (the append-data bit).
# Only the server SID gets this; the client gets data I/O and SYNCHRONIZE only.
FILE_READ_DATA = 0x00000001
FILE_WRITE_DATA = 0x00000002
FILE_CREATE_PIPE_INSTANCE = 0x00000004
FILE_READ_EA = 0x00000008
FILE_WRITE_EA = 0x00000010
FILE_READ_ATTRIBUTES = 0x00000080
FILE_WRITE_ATTRIBUTES = 0x00000100
SYNCHRONIZE = 0x00100000
READ_CONTROL = 0x00020000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
SERVER_PIPE_MASK = (
    SYNCHRONIZE | READ_CONTROL | FILE_READ_DATA | FILE_WRITE_DATA
    | FILE_CREATE_PIPE_INSTANCE | FILE_READ_EA | FILE_WRITE_EA
    | FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES
)
CLIENT_PIPE_MASK = SYNCHRONIZE | FILE_READ_DATA | FILE_WRITE_DATA
CLIENT_OPEN_MASK = CLIENT_PIPE_MASK

# CreateNamedPipeW flags. Byte mode uses explicit length-prefixed framing.
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008

# Win32 constants.
ERROR_PIPE_CONNECTED = 535
OPEN_EXISTING = 3
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
TOKEN_GROUPS_CLASS = 2
SE_GROUP_ENABLED = 0x00000004
SDDL_REVISION_1 = 1
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class ProtocolError(ValueError):
    """A bounded IPC message failed validation."""


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", SID_AND_ATTRIBUTES)]


class TOKEN_GROUPS_HEADER(ctypes.Structure):
    # The real TOKEN_GROUPS has a variable-length Groups array. This one-entry
    # header supplies the correct offset; entries are read from the full buffer.
    _fields_ = [("GroupCount", wintypes.DWORD), ("Groups", SID_AND_ATTRIBUTES * 1)]


def validate_sid(value: str) -> str:
    if not isinstance(value, str) or not SID_PATTERN.fullmatch(value):
        raise ValueError("SID must use canonical S-1-... numeric form")
    parts = value.split("-")
    authority = int(parts[2])
    subauthorities = [int(part) for part in parts[3:]]
    if authority > 0xFFFFFFFFFFFF or any(part > 0xFFFFFFFF for part in subauthorities):
        raise ValueError("SID authority or subauthority is out of range")
    return "S-1-" + "-".join(str(part) for part in [authority, *subauthorities])


def pipe_path(token: str) -> str:
    if not isinstance(token, str) or not PIPE_TOKEN_PATTERN.fullmatch(token):
        raise ValueError("pipe token must be 1-48 letters, digits, '_' or '-'")
    return PIPE_PREFIX + token


BROAD_SCOPE_SIDS = frozenset({
    "S-1-1-0",       # Everyone
    "S-1-5-7",       # Anonymous
    "S-1-5-11",      # Authenticated Users
    "S-1-5-32-544",  # Builtin Administrators
    "S-1-5-32-545",  # Builtin Users
    "S-1-5-32-546",  # Builtin Guests
})


def validate_identity_sids(server_sid: str, client_sid: str) -> tuple[str, str]:
    server_sid = validate_sid(server_sid)
    client_sid = validate_sid(client_sid)
    if server_sid == client_sid:
        raise ValueError("server and client SIDs must be distinct")
    if server_sid in BROAD_SCOPE_SIDS or client_sid in BROAD_SCOPE_SIDS:
        raise ValueError("broad well-known group SIDs are not allowed")
    return server_sid, client_sid


def build_sddl(server_sid: str, client_sid: str) -> str:
    server_sid, client_sid = validate_identity_sids(server_sid, client_sid)
    # D:P blocks inherited grants. OWNER RIGHTS prevents the object owner from
    # inheriting implicit WRITE_DAC/WRITE_OWNER; explicit pipe ACEs stay narrow.
    return (
        f"D:P(D;;WDWO;;;S-1-3-4)"
        f"(A;;0x{SERVER_PIPE_MASK:08X};;;{server_sid})"
        f"(A;;0x{CLIENT_PIPE_MASK:08X};;;{client_sid})"
    )


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ProtocolError("duplicate_json_key")
        value[key] = item
    return value


def _reject_json_constant(token: str) -> None:
    raise ProtocolError("non_finite_json_number")


def _parse_json_object(raw: bytes) -> dict[str, Any]:
    if type(raw) is not bytes or not raw or len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("invalid_message_size")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except ProtocolError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ProtocolError("malformed_json") from exc
    if type(value) is not dict:
        raise ProtocolError("message_must_be_object")
    return value


def validate_request(value: dict[str, Any]) -> dict[str, Any]:
    if type(value) is not dict:
        raise ProtocolError("request_must_be_object")
    op = value.get("op")
    if type(op) is not str:
        raise ProtocolError("request_must_have_op")
    expected = REQUEST_SCHEMAS.get(op)
    if expected is None:
        raise ProtocolError("unsupported_operation")
    if set(value) != expected:
        raise ProtocolError("invalid_fields")
    if type(value.get("version")) is not int or value["version"] != PROTOCOL_VERSION:
        raise ProtocolError("unsupported_protocol_version")
    request_id = value.get("request_id")
    if type(request_id) is not str or not REQUEST_ID_PATTERN.fullmatch(request_id):
        raise ProtocolError("invalid_request_id")
    if op == "write_synthetic":
        label = value.get("label")
        if type(label) is not str or not LABEL_PATTERN.fullmatch(label):
            raise ProtocolError("invalid_label")
    elif op == "latch_hold" and value.get("reason") != "synthetic-test":
        raise ProtocolError("invalid_reason")
    return value


def parse_request(raw: bytes) -> dict[str, Any]:
    return validate_request(_parse_json_object(raw))


def parse_response(raw: bytes) -> dict[str, Any]:
    value = _parse_json_object(raw)
    if type(value.get("version")) is not int or value["version"] != PROTOCOL_VERSION:
        raise ProtocolError("unsupported_protocol_version")
    request_id = value.get("request_id")
    if request_id is not None and (
        type(request_id) is not str or not REQUEST_ID_PATTERN.fullmatch(request_id)
    ):
        raise ProtocolError("invalid_response_request_id")
    if type(value.get("ok")) is not bool:
        raise ProtocolError("response_must_have_boolean_ok")
    if value["ok"] is True:
        if set(value) != RESPONSE_SUCCESS_KEYS or request_id is None or type(value.get("result")) is not dict:
            raise ProtocolError("invalid_success_response")
    else:
        error = value.get("error")
        if set(value) != RESPONSE_ERROR_KEYS or type(error) is not str or not ERROR_CODE_PATTERN.fullmatch(error):
            raise ProtocolError("invalid_error_response")
    return value


def encode_frame(payload: bytes) -> bytes:
    if type(payload) is not bytes or not 1 <= len(payload) <= MAX_MESSAGE_BYTES:
        raise ProtocolError("outgoing_message_size_invalid")
    return struct.pack("!I", len(payload)) + payload


def _has_exact_keys(request: dict[str, Any], expected: frozenset[str] | set[str]) -> bool:
    return type(request) is dict and set(request) == expected


def _success_response(request_id: str, result: dict[str, Any]) -> dict[str, Any]:
    return {"version": PROTOCOL_VERSION, "request_id": request_id, "ok": True, "result": result}


def _error_response(request_id: str | None, error: str) -> dict[str, Any]:
    if not ERROR_CODE_PATTERN.fullmatch(error):
        error = "invalid_request"
    return {"version": PROTOCOL_VERSION, "request_id": request_id, "ok": False, "error": error}


def dispatch(request: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Handle the synthetic protocol only; no broker, SQLite, or persistence."""
    try:
        validate_request(request)
    except ProtocolError as exc:
        request_id = None
        if type(request) is dict:
            candidate = request.get("request_id")
            if type(candidate) is str and REQUEST_ID_PATTERN.fullmatch(candidate):
                request_id = candidate
        return _error_response(request_id, str(exc))

    request_id = request["request_id"]
    if (
        type(state) is not dict
        or set(state) != {"hold_latched", "records"}
        or type(state.get("hold_latched")) is not bool
        or type(state.get("records")) is not dict
        or len(state["records"]) > MAX_RECORDS
        or any(
            type(key) is not str
            or not REQUEST_ID_PATTERN.fullmatch(key)
            or type(label) is not str
            or not LABEL_PATTERN.fullmatch(label)
            for key, label in state["records"].items()
        )
    ):
        return _error_response(request_id, "invalid_state")

    op = request["op"]
    records = state["records"]
    if op == "ping":
        return _success_response(request_id, {
            "service": "synthetic-ipc-scaffold",
            "mt5_initialized": False,
            "broker_connections": 0,
            "fake_gateway_calls": 0,
        })
    if op == "status":
        return _success_response(request_id, {
            "hold_latched": state["hold_latched"],
            "synthetic_count": len(records),
            "fake_gateway_calls": 0,
        })
    if op == "write_synthetic":
        label = request["label"]
        if state["hold_latched"]:
            return _error_response(request_id, "hold_latched")
        previous = records.get(request_id)
        if previous is not None:
            if previous != label:
                return _error_response(request_id, "request_id_conflict")
            return _success_response(request_id, {
                "duplicate": True,
                "synthetic_count": len(records),
            })
        if len(records) >= MAX_RECORDS:
            return _error_response(request_id, "synthetic_capacity_reached")
        records[request_id] = label
        return _success_response(request_id, {
            "duplicate": False,
            "synthetic_count": len(records),
        })
    if op == "latch_hold":
        state["hold_latched"] = True
        return _success_response(request_id, {"hold_latched": True})
    if op == "close":
        return _success_response(request_id, {"closing": True})
    return _error_response(request_id, "unsupported_operation")


def run_preflight() -> int:
    checks: list[tuple[str, bool]] = []

    def check(name: str, condition: bool) -> None:
        checks.append((name, bool(condition)))

    check("valid_sid", validate_sid("S-1-5-18") == "S-1-5-18")
    invalid_sid_rejected = True
    for candidate in ("S-2-5-18", "S-1-5-4294967296", "S-1-5-18)(A;;GA;;;WD"):
        try:
            validate_sid(candidate)
            invalid_sid_rejected = False
        except ValueError:
            pass
    check("sid_revision_bounds_and_injection_rejected", invalid_sid_rejected)
    check("pipe_token_is_local_component", pipe_path("demo_01") == PIPE_PREFIX + "demo_01")
    try:
        pipe_path("../remote")
        invalid_pipe_rejected = False
    except ValueError:
        invalid_pipe_rejected = True
    check("pipe_path_traversal_rejected", invalid_pipe_rejected)

    safe_server_sid = "S-1-5-18"
    safe_client_sid = "S-1-5-21-1-2-3-1001"
    check(
        "distinct_narrow_sids_accepted",
        validate_identity_sids(safe_server_sid, safe_client_sid) == (safe_server_sid, safe_client_sid),
    )
    blocked_pairs = (
        ("S-1-5-18", "S-1-5-18"),
        ("S-1-5-18", "S-1-5-32-545"),
        ("S-1-5-32-545", "S-1-5-21-1-2-3-1001"),
    )
    blocked_pair_rejected = True
    for server_candidate, client_candidate in blocked_pairs:
        try:
            validate_identity_sids(server_candidate, client_candidate)
            blocked_pair_rejected = False
        except ValueError:
            pass
    check("shared_or_broad_identity_sids_rejected", blocked_pair_rejected)

    sddl = build_sddl(safe_server_sid, safe_client_sid)
    check(
        "sddl_locks_owner_and_names_allowed_sids",
        sddl == "D:P(D;;WDWO;;;S-1-3-4)(A;;0x0012019F;;;S-1-5-18)(A;;0x00100003;;;S-1-5-21-1-2-3-1001)",
    )
    check("server_has_duplex_access_without_dacl_owner_edit", SERVER_PIPE_MASK == 0x0012019F and not (SERVER_PIPE_MASK & (WRITE_DAC | WRITE_OWNER)))
    check("client_cannot_create_pipe_instance", not (CLIENT_PIPE_MASK & FILE_CREATE_PIPE_INSTANCE))
    check("remote_rejection_flag_is_defined", PIPE_REJECT_REMOTE_CLIENTS == 0x8)
    sample = _json_bytes({"version": PROTOCOL_VERSION, "request_id": "preflight-ping", "op": "ping"})
    frame = encode_frame(sample)
    check(
        "versioned_length_prefix_framing",
        frame == struct.pack("!I", len(sample)) + sample
        and parse_request(sample)["request_id"] == "preflight-ping",
    )
    duplicate_key_rejected = False
    try:
        parse_request(b'{"version":1,"version":1,"request_id":"dup","op":"ping"}')
    except ProtocolError as exc:
        duplicate_key_rejected = str(exc) == "duplicate_json_key"
    check("duplicate_json_keys_rejected", duplicate_key_rejected)
    non_finite_rejected = False
    try:
        parse_request(b'{"version":1,"request_id":"nan","op":"ping","unused":NaN}')
    except ProtocolError:
        non_finite_rejected = True
    check("non_finite_json_rejected", non_finite_rejected)
    extra_fields_rejected = False
    try:
        parse_request(_json_bytes({"version": 1, "request_id": "path", "op": "status", "path": "C:\\secret"}))
    except ProtocolError as exc:
        extra_fields_rejected = str(exc) == "invalid_fields"
    check("unexpected_fields_rejected", extra_fields_rejected)
    try:
        encode_frame(b"x" * (MAX_MESSAGE_BYTES + 1))
        oversized_frame_rejected = False
    except ProtocolError:
        oversized_frame_rejected = True
    check("oversized_frame_rejected", oversized_frame_rejected)
    valid_response = _success_response("response-1", {"ready": True})
    check("strict_response_schema_accepted", parse_response(_json_bytes(valid_response)) == valid_response)

    def request(op: str, request_id: str, **fields: Any) -> dict[str, Any]:
        return {"version": PROTOCOL_VERSION, "request_id": request_id, "op": op, **fields}

    state = {"hold_latched": False, "records": {}}
    first = dispatch(request("write_synthetic", "probe-1", label="probe-one"), state)
    duplicate = dispatch(request("write_synthetic", "probe-1", label="probe-one"), state)
    conflict = dispatch(request("write_synthetic", "probe-1", label="changed"), state)
    check(
        "synthetic_write_idempotency_and_conflict",
        first.get("ok") is True
        and first["result"].get("duplicate") is False
        and duplicate.get("ok") is True
        and duplicate["result"].get("duplicate") is True
        and conflict.get("error") == "request_id_conflict"
        and len(state["records"]) == 1,
    )
    hold = dispatch(request("latch_hold", "probe-hold", reason="synthetic-test"), state)
    blocked = dispatch(request("write_synthetic", "probe-2", label="probe-two"), state)
    unsupported = dispatch(request("future_operation", "future-1"), state)
    check(
        "one_way_hold_and_unknown_operation_rejected",
        hold.get("ok") is True
        and hold["result"].get("hold_latched") is True
        and blocked.get("error") == "hold_latched"
        and unsupported.get("error") == "unsupported_operation"
        and state["hold_latched"] is True
        and len(state["records"]) == 1,
    )
    extra = dispatch(request("status", "path-1", path="C:\\secret"), state)
    check("extra_path_fields_rejected", extra.get("error") == "invalid_fields")
    valid_close = dispatch(request("close", "close-1"), state)
    invalid_close = dispatch({**request("close", "close-2"), "extra": True}, state)
    check(
        "close_ack_requires_exact_fields",
        valid_close.get("ok") is True
        and valid_close["result"].get("closing") is True
        and invalid_close.get("error") == "invalid_fields",
    )
    ping = dispatch(request("ping", "ping-1"), state)
    check(
        "tripwire_stays_zero",
        ping.get("ok") is True
        and ping["result"].get("fake_gateway_calls") == 0
        and ping["result"].get("broker_connections") == 0,
    )

    for name, passed in checks:
        print(f"{'PASS' if passed else 'FAIL'}: {name}")
    print(f"PREFLIGHT_RESULT={'PASS' if all(p for _, p in checks) else 'FAIL'}")
    print("WINDOWS_NATIVE_TESTED=False")
    return 0 if checks and all(passed for _, passed in checks) else 1


class Win32:
    """Minimal Win32 named-pipe and token API bindings; instantiated on Windows only."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError("native named-pipe modes require Windows")
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._bind()

    def _bind(self) -> None:
        k, a = self.kernel32, self.advapi32
        k.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            ctypes.POINTER(SECURITY_ATTRIBUTES),
        ]
        k.CreateNamedPipeW.restype = wintypes.HANDLE
        k.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k.ConnectNamedPipe.restype = wintypes.BOOL
        k.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        k.DisconnectNamedPipe.restype = wintypes.BOOL
        k.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k.CreateFileW.restype = wintypes.HANDLE
        k.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        k.WaitNamedPipeW.restype = wintypes.BOOL
        k.ReadFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        k.ReadFile.restype = wintypes.BOOL
        k.WriteFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        k.WriteFile.restype = wintypes.BOOL
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.GetCurrentThread.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.LocalFree.argtypes = [ctypes.c_void_p]
        k.LocalFree.restype = ctypes.c_void_p
        k.ImpersonateNamedPipeClient.argtypes = [wintypes.HANDLE]
        k.ImpersonateNamedPipeClient.restype = wintypes.BOOL
        a.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        a.OpenProcessToken.restype = wintypes.BOOL
        a.OpenThreadToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.POINTER(wintypes.HANDLE)]
        a.OpenThreadToken.restype = wintypes.BOOL
        a.GetTokenInformation.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        a.GetTokenInformation.restype = wintypes.BOOL
        a.CheckTokenMembership.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL)]
        a.CheckTokenMembership.restype = wintypes.BOOL
        a.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        a.ConvertStringSidToSidW.restype = wintypes.BOOL
        a.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        a.ConvertSidToStringSidW.restype = wintypes.BOOL
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        a.RevertToSelf.restype = wintypes.BOOL

    @staticmethod
    def _raise_last_error(action: str) -> None:
        code = ctypes.get_last_error()
        raise OSError(code, f"{action} failed", None, code)

    def _token_information(self, token: wintypes.HANDLE, info_class: int) -> ctypes.Array[Any]:
        needed = wintypes.DWORD(0)
        self.advapi32.GetTokenInformation(token, info_class, None, 0, ctypes.byref(needed))
        if not needed.value:
            self._raise_last_error("GetTokenInformation(size)")
        buffer = ctypes.create_string_buffer(needed.value)
        if not self.advapi32.GetTokenInformation(
            token, info_class, buffer, needed.value, ctypes.byref(needed)
        ):
            self._raise_last_error("GetTokenInformation")
        return buffer

    def sid_to_string(self, sid_pointer: ctypes.c_void_p) -> str:
        output = ctypes.c_void_p()
        if not self.advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(output)):
            self._raise_last_error("ConvertSidToStringSidW")
        try:
            return ctypes.wstring_at(output.value)
        finally:
            self.kernel32.LocalFree(output)

    def _token_user_sid(self, token: wintypes.HANDLE) -> str:
        buffer = self._token_information(token, TOKEN_USER_CLASS)
        user = ctypes.cast(buffer, ctypes.POINTER(TOKEN_USER)).contents
        return self.sid_to_string(user.User.Sid)

    def _token_has_sid(self, token: wintypes.HANDLE, expected_sid: str) -> bool:
        expected_sid = validate_sid(expected_sid)
        if self._token_user_sid(token).upper() == expected_sid:
            return True
        sid_pointer = ctypes.c_void_p()
        if not self.advapi32.ConvertStringSidToSidW(expected_sid, ctypes.byref(sid_pointer)):
            self._raise_last_error("ConvertStringSidToSidW")
        try:
            member = wintypes.BOOL(False)
            if not self.advapi32.CheckTokenMembership(token, sid_pointer, ctypes.byref(member)):
                self._raise_last_error("CheckTokenMembership")
            return bool(member.value)
        finally:
            self.kernel32.LocalFree(sid_pointer)

    def _process_token(self) -> wintypes.HANDLE:
        token = wintypes.HANDLE()
        if not self.advapi32.OpenProcessToken(self.kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            self._raise_last_error("OpenProcessToken")
        return token

    def process_sids(self) -> tuple[str, list[str]]:
        token = self._process_token()
        try:
            user_sid = self._token_user_sid(token)
            buffer = self._token_information(token, TOKEN_GROUPS_CLASS)
            header = ctypes.cast(buffer, ctypes.POINTER(TOKEN_GROUPS_HEADER)).contents
            offset = TOKEN_GROUPS_HEADER.Groups.offset
            enabled: list[str] = []
            base = ctypes.addressof(buffer)
            for index in range(header.GroupCount):
                entry = SID_AND_ATTRIBUTES.from_address(
                    base + offset + index * ctypes.sizeof(SID_AND_ATTRIBUTES)
                )
                if entry.Attributes & SE_GROUP_ENABLED:
                    enabled.append(self.sid_to_string(entry.Sid))
            return user_sid, sorted(set(enabled), key=str.upper)
        finally:
            self.kernel32.CloseHandle(token)

    def require_process_sid(self, expected_sid: str) -> None:
        token = self._process_token()
        try:
            if not self._token_has_sid(token, expected_sid):
                raise PermissionError("server token does not contain the configured server SID")
        finally:
            self.kernel32.CloseHandle(token)

    def require_pipe_client_sid(
        self, pipe_handle: wintypes.HANDLE, expected_sid: str, forbidden_sid: str
    ) -> None:
        if not self.kernel32.ImpersonateNamedPipeClient(pipe_handle):
            self._raise_last_error("ImpersonateNamedPipeClient")
        token = wintypes.HANDLE()
        try:
            if not self.advapi32.OpenThreadToken(
                self.kernel32.GetCurrentThread(), TOKEN_QUERY, True, ctypes.byref(token)
            ):
                self._raise_last_error("OpenThreadToken(client)")
            if not self._token_has_sid(token, expected_sid):
                raise PermissionError("connected client token does not contain the configured client SID")
            if self._token_has_sid(token, forbidden_sid):
                raise PermissionError("client token also contains the server SID")
        finally:
            if token:
                self.kernel32.CloseHandle(token)
            if not self.advapi32.RevertToSelf():
                self._raise_last_error("RevertToSelf")

    def create_security_descriptor(self, sddl: str) -> ctypes.c_void_p:
        descriptor = ctypes.c_void_p()
        if not self.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(descriptor), None
        ):
            self._raise_last_error("ConvertStringSecurityDescriptorToSecurityDescriptorW")
        return descriptor

    def create_pipe(self, token: str, server_sid: str, client_sid: str) -> wintypes.HANDLE:
        path = pipe_path(token)
        descriptor = self.create_security_descriptor(build_sddl(server_sid, client_sid))
        try:
            attributes = SECURITY_ATTRIBUTES(
                ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor.value, False
            )
            handle = self.kernel32.CreateNamedPipeW(
                path,
                PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1,
                MAX_MESSAGE_BYTES + 4,
                MAX_MESSAGE_BYTES + 4,
                0,
                ctypes.byref(attributes),
            )
            if handle is None or handle == INVALID_HANDLE_VALUE:
                self._raise_last_error("CreateNamedPipeW")
            return handle
        finally:
            self.kernel32.LocalFree(descriptor)

    def connect_pipe(self, handle: wintypes.HANDLE) -> None:
        if self.kernel32.ConnectNamedPipe(handle, None):
            return
        if ctypes.get_last_error() != ERROR_PIPE_CONNECTED:
            self._raise_last_error("ConnectNamedPipe")

    def open_client_pipe(self, token: str) -> wintypes.HANDLE:
        path = pipe_path(token)
        if not self.kernel32.WaitNamedPipeW(path, 5000):
            self._raise_last_error("WaitNamedPipeW")
        handle = self.kernel32.CreateFileW(
            path, CLIENT_OPEN_MASK, 0, None, OPEN_EXISTING, 0, None
        )
        if handle is None or handle == INVALID_HANDLE_VALUE:
            self._raise_last_error("CreateFileW(named pipe)")
        return handle

    def _write_all(self, handle: wintypes.HANDLE, payload: bytes) -> None:
        offset = 0
        while offset < len(payload):
            remaining = payload[offset:]
            buffer = ctypes.create_string_buffer(remaining, len(remaining))
            written = wintypes.DWORD(0)
            if not self.kernel32.WriteFile(
                handle, buffer, len(remaining), ctypes.byref(written), None
            ):
                self._raise_last_error("WriteFile")
            if written.value == 0:
                raise OSError("zero-length named-pipe write")
            offset += written.value

    def _read_exact(self, handle: wintypes.HANDLE, length: int) -> bytes:
        chunks: list[bytes] = []
        remaining = length
        while remaining:
            buffer = ctypes.create_string_buffer(remaining)
            received = wintypes.DWORD(0)
            if not self.kernel32.ReadFile(
                handle, buffer, remaining, ctypes.byref(received), None
            ):
                self._raise_last_error("ReadFile")
            if received.value == 0:
                raise ProtocolError("unexpected_end_of_stream")
            chunks.append(buffer.raw[: received.value])
            remaining -= received.value
        return b"".join(chunks)

    def write_message(self, handle: wintypes.HANDLE, payload: bytes) -> None:
        if not payload or len(payload) > MAX_MESSAGE_BYTES:
            raise ProtocolError("outgoing_message_size_invalid")
        self._write_all(handle, encode_frame(payload))

    def read_message(self, handle: wintypes.HANDLE) -> bytes:
        length = struct.unpack("!I", self._read_exact(handle, 4))[0]
        if not 1 <= length <= MAX_MESSAGE_BYTES:
            raise ProtocolError("invalid_message_size")
        return self._read_exact(handle, length)


def _json_bytes(value: dict[str, Any]) -> bytes:
    if type(value) is not dict:
        raise ProtocolError("outgoing_message_must_be_object")
    try:
        raw = json.dumps(
            value, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError("outgoing_json_invalid") from exc
    if not raw or len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("outgoing_message_size_invalid")
    return raw


def run_server(args: argparse.Namespace) -> int:
    server_sid, client_sid = validate_identity_sids(args.server_sid, args.client_sid)
    path = pipe_path(args.pipe_token)
    api = Win32()
    api.require_process_sid(server_sid)
    pipe = api.create_pipe(args.pipe_token, server_sid, client_sid)
    connected = False
    state: dict[str, Any] = {"hold_latched": False, "records": {}}
    print(json.dumps({"event": "ready", "pipe": path, "server_sid": server_sid, "client_sid": client_sid}), flush=True)
    try:
        api.connect_pipe(pipe)
        connected = True
        while True:
            raw = api.read_message(pipe)
            # Impersonate after each client write, so this check is bound to
            # the message just received and precedes parsing or dispatch.
            api.require_pipe_client_sid(pipe, client_sid, server_sid)
            try:
                request = parse_request(raw)
                response = dispatch(request, state)
            except ProtocolError:
                response = _error_response(None, "invalid_request")
                api.write_message(pipe, _json_bytes(response))
                break
            api.write_message(pipe, _json_bytes(response))
            result = response.get("result") if response.get("ok") is True else None
            if type(result) is dict and result.get("closing") is True:
                break
    finally:
        if connected:
            api.kernel32.DisconnectNamedPipe(pipe)
        api.kernel32.CloseHandle(pipe)
    print(json.dumps({"event": "stopped", "fake_gateway_calls": 0, "mt5_initialized": False, "broker_connections": 0}), flush=True)
    return 0


def _demo_requests() -> list[dict[str, Any]]:
    return [
        {"version": PROTOCOL_VERSION, "request_id": "demo-ping", "op": "ping"},
        {"version": PROTOCOL_VERSION, "request_id": "demo-status", "op": "status"},
        {"version": PROTOCOL_VERSION, "request_id": "demo-write-1", "op": "write_synthetic", "label": "probe-one"},
        {"version": PROTOCOL_VERSION, "request_id": "demo-write-1", "op": "write_synthetic", "label": "probe-one"},
        {"version": PROTOCOL_VERSION, "request_id": "demo-hold", "op": "latch_hold", "reason": "synthetic-test"},
        {"version": PROTOCOL_VERSION, "request_id": "demo-write-2", "op": "write_synthetic", "label": "probe-two"},
        {"version": PROTOCOL_VERSION, "request_id": "demo-status-2", "op": "status"},
    ]


def run_client(args: argparse.Namespace) -> int:
    requests = _demo_requests() if args.demo else [parse_request(args.request_json.encode("utf-8"))]
    api = Win32()
    pipe = api.open_client_pipe(args.pipe_token)
    try:
        server_closing = False
        for request in requests:
            api.write_message(pipe, _json_bytes(request))
            response = parse_response(api.read_message(pipe))
            if response["request_id"] not in (request["request_id"], None):
                raise ProtocolError("response_request_id_mismatch")
            if response["ok"] is True and response["request_id"] != request["request_id"]:
                raise ProtocolError("response_request_id_mismatch")
            print(json.dumps(response, sort_keys=True))
            result = response.get("result") if response.get("ok") is True else None
            if type(result) is dict and result.get("closing") is True:
                server_closing = True
                break
        if not server_closing:
            close_request = {
                "version": PROTOCOL_VERSION,
                "request_id": "client-close",
                "op": "close",
            }
            api.write_message(pipe, _json_bytes(close_request))
            closing = parse_response(api.read_message(pipe))
            if closing["request_id"] != close_request["request_id"]:
                raise ProtocolError("response_request_id_mismatch")
            print(json.dumps(closing, sort_keys=True))
    finally:
        api.kernel32.CloseHandle(pipe)
    return 0


def run_show_sids() -> int:
    api = Win32()
    user_sid, groups = api.process_sids()
    print(json.dumps({"user_sid": user_sid, "enabled_group_sids": groups}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Offline Windows named-pipe IPC scaffold")
    parser.add_argument("--mode", choices=("preflight", "show-sids", "server", "client"), required=True)
    parser.add_argument("--pipe-token", help="local name suffix; not a path")
    parser.add_argument("--server-sid", help="expected server user or enabled service-group SID")
    parser.add_argument("--client-sid", help="only this client SID is granted pipe access")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--demo", action="store_true", help="send the fixed synthetic test sequence")
    group.add_argument("--request-json", help="send one bounded JSON request; default is status")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mode == "preflight":
        return run_preflight()
    if os.name != "nt":
        print("NATIVE_TEST=UNSUPPORTED (requires Windows)", file=sys.stderr)
        return 2
    if args.mode == "show-sids":
        return run_show_sids()
    if not args.pipe_token:
        raise SystemExit("--pipe-token is required for server/client mode")
    pipe_path(args.pipe_token)
    if args.mode == "server":
        if not args.server_sid or not args.client_sid:
            raise SystemExit("server mode requires --server-sid and --client-sid")
        return run_server(args)
    if args.request_json is None and not args.demo:
        args.request_json = '{"version":1,"request_id":"cli-status","op":"status"}'
    if args.mode == "client":
        return run_client(args)
    raise SystemExit("unsupported mode")


if __name__ == "__main__":
    raise SystemExit(main())
