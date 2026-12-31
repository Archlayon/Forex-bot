"""Portable tests for the synthetic-only named-pipe protocol scaffold.

These tests import pure Python helpers only; they do not instantiate Win32,
open a pipe, launch MT5, connect to a broker, or touch runtime state.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ARTIFACTS = Path(__file__).resolve().parents[1] / "review-artifacts"
if str(ARTIFACTS) not in sys.path:
    sys.path.insert(0, str(ARTIFACTS))

import windows_named_pipe_ipc_scaffold as ipc  # noqa: E402


def _request(op: str, request_id: str = "test-1", **fields):
    return {"version": ipc.PROTOCOL_VERSION, "request_id": request_id, "op": op, **fields}


def _bytes(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _state():
    return {"hold_latched": False, "records": {}}


def test_allowlist_is_closed_and_synthetic_only():
    assert set(ipc.REQUEST_SCHEMAS) == {"ping", "status", "write_synthetic", "latch_hold", "close"}
    for operation in ipc.REQUEST_SCHEMAS:
        keys = ipc.REQUEST_SCHEMAS[operation]
        assert "path" not in keys
        assert "sql" not in keys
        assert "account_login" not in keys


@pytest.mark.parametrize(
    "envelope",
    [
        _request("ping"),
        _request("status", "status-1"),
        _request("write_synthetic", "write-1", label="probe_one"),
        _request("latch_hold", "hold-1", reason="synthetic-test"),
        _request("close", "close-1"),
    ],
)
def test_valid_versioned_requests_parse(envelope):
    assert ipc.parse_request(_bytes(envelope)) == envelope


@pytest.mark.parametrize(
    "raw",
    [
        b'{"version":1,"version":1,"request_id":"dup","op":"ping"}',
        b'{"version":1,"request_id":"nan","op":"ping","x":NaN}',
        b'{"version":true,"request_id":"bool","op":"ping"}',
        _bytes({"version": 2, "request_id": "future", "op": "ping"}),
        _bytes({"version": 1, "request_id": "extra", "op": "status", "path": "C:\\private"}),
        _bytes({"version": 1, "request_id": "bad id", "op": "ping"}),
        _bytes({"version": 1, "request_id": "bad-label", "op": "write_synthetic", "label": "contains space"}),
        _bytes({"version": 1, "request_id": "bad-hold", "op": "latch_hold", "reason": "clear"}),
        _bytes({"version": 1, "request_id": "unknown", "op": "future_operation"}),
    ],
)
def test_malformed_or_out_of_schema_requests_are_rejected(raw):
    with pytest.raises(ipc.ProtocolError):
        ipc.parse_request(raw)


def test_response_schema_is_exact_and_request_id_is_validated():
    success = {"version": 1, "request_id": "resp-1", "ok": True, "result": {"ready": True}}
    error = {"version": 1, "request_id": None, "ok": False, "error": "invalid_request"}
    assert ipc.parse_response(_bytes(success)) == success
    assert ipc.parse_response(_bytes(error)) == error

    invalid = [
        {**success, "extra": 1},
        {"version": True, "request_id": "resp-1", "ok": True, "result": {}},
        {"version": 1, "request_id": "resp-1", "ok": 1, "result": {}},
        {"version": 1, "request_id": None, "ok": True, "result": {}},
        {"version": 1, "request_id": "resp-1", "ok": False, "error": "Bad code"},
    ]
    for value in invalid:
        with pytest.raises(ipc.ProtocolError):
            ipc.parse_response(_bytes(value))


def test_synthetic_write_is_idempotent_and_conflicts_fail_closed():
    state = _state()
    first = ipc.dispatch(_request("write_synthetic", "write-1", label="probe"), state)
    duplicate = ipc.dispatch(_request("write_synthetic", "write-1", label="probe"), state)
    conflict = ipc.dispatch(_request("write_synthetic", "write-1", label="other"), state)

    assert first["ok"] is True and first["result"]["duplicate"] is False
    assert duplicate["ok"] is True and duplicate["result"]["duplicate"] is True
    assert conflict["ok"] is False and conflict["error"] == "request_id_conflict"
    assert state["records"] == {"write-1": "probe"}


def test_hold_is_one_way_and_blocks_only_synthetic_writes():
    state = _state()
    hold = ipc.dispatch(_request("latch_hold", "hold-1", reason="synthetic-test"), state)
    blocked = ipc.dispatch(_request("write_synthetic", "write-2", label="probe"), state)
    unsupported = ipc.dispatch(_request("future_operation", "future-1"), state)

    assert hold["ok"] is True and hold["result"]["hold_latched"] is True
    assert blocked["error"] == "hold_latched"
    assert unsupported["error"] == "unsupported_operation"
    assert state == {"hold_latched": True, "records": {}}


def test_invalid_internal_state_is_not_repaired_or_implicitly_created():
    state = {"hold_latched": 0, "records": {}}
    before = dict(state)
    response = ipc.dispatch(_request("status", "state-1"), state)
    assert response["ok"] is False and response["error"] == "invalid_state"
    assert state == before


def test_success_response_echoes_request_id_and_tripwires_remain_zero():
    response = ipc.dispatch(_request("ping", "ping-1"), _state())
    assert response["request_id"] == "ping-1"
    assert response["ok"] is True
    assert response["result"]["fake_gateway_calls"] == 0
    assert response["result"]["broker_connections"] == 0
    assert ipc.parse_response(_bytes(response)) == response


class _FakeKernel32:
    def __init__(self):
        self.disconnected = False
        self.closed = False

    def DisconnectNamedPipe(self, _pipe):
        self.disconnected = True
        return 1

    def CloseHandle(self, _pipe):
        self.closed = True
        return 1


class _FakeWin32Api:
    """Message-only seam; never calls Windows APIs or creates a pipe."""

    def __init__(self, requests):
        self.requests = list(requests)
        self.responses = []
        self.kernel32 = _FakeKernel32()
        self.events = []
        self.pipe = object()

    def require_process_sid(self, sid):
        self.events.append(("process_sid", sid))

    def create_pipe(self, token, server_sid, client_sid):
        self.events.append(("create_pipe", token, server_sid, client_sid))
        return self.pipe

    def connect_pipe(self, pipe):
        assert pipe is self.pipe
        self.events.append(("connect",))

    def read_message(self, pipe):
        assert pipe is self.pipe
        return self.requests.pop(0)

    def require_pipe_client_sid(self, pipe, client_sid, server_sid):
        assert pipe is self.pipe
        self.events.append(("client_sid", client_sid, server_sid))

    def write_message(self, pipe, payload):
        assert pipe is self.pipe
        self.responses.append(ipc.parse_response(payload))


def _fake_server_args():
    from types import SimpleNamespace

    return SimpleNamespace(
        server_sid="S-1-5-21-100-200-300-4001",
        client_sid="S-1-5-21-100-200-300-4002",
        pipe_token="synthetic-test",
    )


def test_fake_api_handshake_echoes_ids_and_closes_cleanly(monkeypatch, capsys):
    api = _FakeWin32Api(
        [
            _bytes(_request("status", "status-1")),
            _bytes(_request("close", "close-1")),
        ]
    )
    monkeypatch.setattr(ipc, "Win32", lambda: api)

    assert ipc.run_server(_fake_server_args()) == 0
    capsys.readouterr()
    assert [response["request_id"] for response in api.responses] == ["status-1", "close-1"]
    assert api.responses[0]["ok"] is True
    assert api.responses[1]["result"]["closing"] is True
    assert api.kernel32.disconnected is True
    assert api.kernel32.closed is True


def test_fake_api_malformed_request_gets_error_then_disconnects(monkeypatch, capsys):
    api = _FakeWin32Api([_bytes(_request("future_operation", "unknown-1"))])
    monkeypatch.setattr(ipc, "Win32", lambda: api)

    assert ipc.run_server(_fake_server_args()) == 0
    capsys.readouterr()
    assert api.responses == [
        {"version": 1, "request_id": None, "ok": False, "error": "invalid_request"}
    ]
    assert api.kernel32.disconnected is True
    assert api.kernel32.closed is True
