#!/usr/bin/env python3
"""Offline functional mock for the Forex bot's proposed state-owning service.

This is deliberately NOT a Windows service, named-pipe ACL, service-SID, or
SQLite-VFS proof. It launches a disposable child process over inherited local
stdin/stdout pipes, uses synthetic SQLite state, and has no network/MT5/order
code. Native Windows isolation still requires the separate VM plan.

Run with Python 3.10+:
    python windows_fake_service_harness.py

Only Python's standard library is used. Evidence is preserved in a new temp
folder; the harness never deletes its run directory.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

MAX_REQUEST_BYTES = 4096
SCHEMA_VERSION = "1"
ALLOWED_LABELS = {"probe-one", "probe-two", "restart-check"}
ALLOWED_HOLD_REASONS = {"synthetic-test"}
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EOF_MARKER = object()
FAILPOINTS = {"none", "after_insert_before_commit", "after_commit_before_ack"}
CRASH_EXIT_CODES = {"after_insert_before_commit": 86, "after_commit_before_ack": 87}


class HarnessFailure(RuntimeError):
    pass


class FakeGateway:
    """Tripwire only; the service protocol has no operation that can call it."""

    def __init__(self) -> None:
        self.calls = 0

    def submit(self, *_args: Any, **_kwargs: Any) -> None:
        self.calls += 1
        raise AssertionError("FakeGateway.submit is forbidden in this harness")


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n")
    sys.stdout.flush()


def _validated_paths(root_arg: str, db_arg: str) -> tuple[Path, Path]:
    root_input = Path(root_arg)
    db_input = Path(db_arg)
    if root_input.is_symlink() or db_input.is_symlink():
        raise HarnessFailure("symlink path rejected by the mock")
    root = root_input.resolve(strict=True)
    db = db_input.resolve(strict=False)
    if not root.is_dir():
        raise HarnessFailure("scratch root is not a directory")
    if db.parent != root or db.name != "state.sqlite3":
        raise HarnessFailure("database path is outside the exact scratch root")
    return root, db


def _open_existing_store(root_arg: str, db_arg: str, expected_store_id: str) -> tuple[sqlite3.Connection, str, int]:
    root, db = _validated_paths(root_arg, db_arg)
    # SQLite URI mode=rw is important: a missing store must not be created on
    # restart. The parent harness creates the disposable store explicitly.
    uri = db.as_uri() + "?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=2000")
        conn.execute("PRAGMA synchronous=FULL")
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        synchronous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
        if journal_mode != "wal" or synchronous != 2:
            raise HarnessFailure("SQLite profile mismatch")
        row = conn.execute("SELECT value FROM meta WHERE key='store_id'").fetchone()
        schema = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] != expected_store_id:
            raise HarnessFailure("store identity mismatch")
        if schema is None or schema[0] != SCHEMA_VERSION:
            raise HarnessFailure("schema version mismatch")
        return conn, journal_mode, synchronous
    except Exception:
        conn.close()
        raise


def _status(conn: sqlite3.Connection, gateway: FakeGateway, journal_mode: str, synchronous: int) -> dict[str, Any]:
    count = int(conn.execute("SELECT count(*) FROM synthetic_ops").fetchone()[0])
    hold = conn.execute("SELECT reason FROM hold_latch WHERE id=1").fetchone()
    return {
        "ok": True,
        "hold_latched": hold is not None,
        "hold_reason": None if hold is None else str(hold[0]),
        "synthetic_count": count,
        "journal_mode": journal_mode,
        "synchronous": synchronous,
        "fake_gateway_calls": gateway.calls,
    }


def _error(code: str) -> dict[str, Any]:
    return {"ok": False, "error": code}


def _dispatch(
    conn: sqlite3.Connection,
    gateway: FakeGateway,
    journal_mode: str,
    synchronous: int,
    msg: Any,
    crash_point: str = "none",
) -> dict[str, Any]:
    if not isinstance(msg, dict) or not isinstance(msg.get("op"), str):
        return _error("invalid_message")

    op = msg["op"]
    if op == "status":
        if set(msg) != {"op"}:
            return _error("unexpected_fields")
        return _status(conn, gateway, journal_mode, synchronous)

    if op == "write_synthetic":
        if set(msg) != {"op", "request_id", "label"}:
            return _error("unexpected_fields")
        request_id, label = msg.get("request_id"), msg.get("label")
        if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
            return _error("invalid_request_id")
        if label not in ALLOWED_LABELS:
            return _error("invalid_synthetic_label")
        if conn.execute("SELECT 1 FROM hold_latch WHERE id=1").fetchone() is not None:
            return _error("hold_latched")
        try:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute("SELECT label FROM synthetic_ops WHERE request_id=?", (request_id,)).fetchone()
            if prior is not None:
                conn.execute("ROLLBACK")
                if prior[0] != label:
                    return _error("request_id_conflict")
                return {"ok": True, "inserted": False, "duplicate": True}
            conn.execute("INSERT INTO synthetic_ops(request_id,label) VALUES(?,?)", (request_id, label))
            if crash_point == "after_insert_before_commit":
                os._exit(CRASH_EXIT_CODES[crash_point])
            conn.execute("COMMIT")
            return {"ok": True, "inserted": True, "duplicate": False}
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            return _error("sqlite_write_failed")

    if op == "latch_hold":
        if set(msg) != {"op", "reason"}:
            return _error("unexpected_fields")
        reason = msg.get("reason")
        if reason not in ALLOWED_HOLD_REASONS:
            return _error("invalid_hold_reason")
        conn.execute("INSERT OR IGNORE INTO hold_latch(id,reason) VALUES(1,?)", (reason,))
        return {"ok": True, "hold_latched": True}

    # Intentionally no SQL, path, account-switch, reset-hold or order operation.
    return _error("operation_not_allowed")


def _read_request_line() -> str | object | None:
    line = sys.stdin.readline(MAX_REQUEST_BYTES + 1)
    if line == "":
        return None
    too_large = len(line.encode("utf-8", errors="replace")) > MAX_REQUEST_BYTES
    if not line.endswith("\n"):
        too_large = True
        while line and not line.endswith("\n"):
            line = sys.stdin.readline(MAX_REQUEST_BYTES + 1)
            if line == "":
                break
    if too_large:
        return EOF_MARKER
    return line


def _worker_main(root_arg: str, db_arg: str, expected_store_id: str, crash_point: str = "none") -> int:
    try:
        conn, journal_mode, synchronous = _open_existing_store(root_arg, db_arg, expected_store_id)
    except Exception as exc:
        # No raw paths or SQLite internals are returned over the local protocol.
        reason = str(exc)
        if "identity mismatch" in reason:
            code = "store_identity_mismatch"
        elif "schema version" in reason:
            code = "schema_mismatch"
        elif "profile mismatch" in reason:
            code = "sqlite_profile_mismatch"
        else:
            code = "store_open_or_validation_failed"
        _emit({"event": "fatal", "code": code})
        return 2

    gateway = FakeGateway()
    _emit({
        "event": "ready",
        "sqlite_version": sqlite3.sqlite_version,
        "journal_mode": journal_mode,
        "synchronous": synchronous,
    })
    try:
        while True:
            raw = _read_request_line()
            if raw is None:
                break
            if raw is EOF_MARKER:
                _emit(_error("request_too_large_or_unterminated"))
                continue
            try:
                payload = json.loads(raw)
            except (json.JSONDecodeError, UnicodeError):
                _emit(_error("invalid_json"))
                continue
            try:
                response = _dispatch(conn, gateway, journal_mode, synchronous, payload, crash_point)
            except Exception:
                response = _error("request_failed_closed")
            if (
                crash_point == "after_commit_before_ack"
                and isinstance(payload, dict)
                and payload.get("op") == "write_synthetic"
                and response.get("inserted") is True
            ):
                os._exit(CRASH_EXIT_CODES[crash_point])
            _emit(response)
    finally:
        conn.close()
    return 0


def _initialize_synthetic_store(db_path: Path, store_id: str) -> None:
    if db_path.exists():
        raise HarnessFailure("refusing to initialize an existing path")
    conn = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
    try:
        mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
        conn.execute("PRAGMA synchronous=FULL")
        if mode != "wal" or int(conn.execute("PRAGMA synchronous").fetchone()[0]) != 2:
            raise HarnessFailure("could not establish the synthetic SQLite profile")
        conn.executescript(
            "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE synthetic_ops(request_id TEXT PRIMARY KEY, label TEXT NOT NULL);"
            "CREATE TABLE hold_latch(id INTEGER PRIMARY KEY CHECK(id=1), reason TEXT NOT NULL);"
        )
        conn.execute("INSERT INTO meta(key,value) VALUES('store_id',?)", (store_id,))
        conn.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (SCHEMA_VERSION,))
    finally:
        conn.close()


class WorkerClient:
    def __init__(
        self,
        script: Path,
        root: Path,
        db_path: Path,
        store_id: str,
        log_path: Path,
        name: str,
        crash_point: str = "none",
    ) -> None:
        if crash_point not in FAILPOINTS:
            raise HarnessFailure("unknown synthetic crash point")
        self.script = script
        self.root = root
        self.db_path = db_path
        self.store_id = store_id
        self.log_path = log_path
        self.name = name
        self.crash_point = crash_point
        self.proc: subprocess.Popen[str] | None = None
        self.events: queue.Queue[str | None] = queue.Queue()
        self.reader: threading.Thread | None = None
        self.stderr_file: Any = None

    def start(self) -> dict[str, Any]:
        self.stderr_file = self.log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(self.script),
                "--worker",
                "--root",
                str(self.root),
                "--db",
                str(self.db_path),
                "--store-id",
                self.store_id,
                "--crash-point",
                self.crash_point,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr_file,
            text=True,
            encoding="utf-8",
            bufsize=1,
            shell=False,
        )
        assert self.proc.stdout is not None
        self.reader = threading.Thread(target=self._read_stdout, daemon=True)
        self.reader.start()
        event = self._next_event()
        if event.get("event") == "fatal":
            self._wait_after_fatal()
        elif event.get("event") != "ready":
            self.terminate()
            raise HarnessFailure("fake worker emitted an invalid startup event")
        return event

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.events.put(line)
        finally:
            self.events.put(None)

    def _next_event(self, timeout: float = 8.0) -> dict[str, Any]:
        try:
            line = self.events.get(timeout=timeout)
        except queue.Empty as exc:
            raise HarnessFailure(f"timeout waiting for fake worker ({self.name})") from exc
        if line is None:
            code = None if self.proc is None else self.proc.poll()
            raise HarnessFailure(f"fake worker closed its protocol stream ({self.name}, exit={code})")
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise HarnessFailure(f"fake worker returned invalid JSON ({self.name})") from exc
        if not isinstance(value, dict):
            raise HarnessFailure(f"fake worker returned a non-object response ({self.name})")
        return value

    def _wait_after_fatal(self) -> None:
        assert self.proc is not None
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            self.terminate()
            raise HarnessFailure("failed-start worker did not exit") from exc
        self._close_handles()

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_raw(json.dumps(payload, separators=(",", ":")))

    def request_raw(self, raw: str) -> dict[str, Any]:
        if self.proc is None or self.proc.poll() is not None or self.proc.stdin is None:
            raise HarnessFailure(f"fake worker is not running ({self.name})")
        self.proc.stdin.write(raw + "\n")
        self.proc.stdin.flush()
        return self._next_event()

    def stop_gracefully(self) -> None:
        if self.proc is None:
            self._close_handles()
            return
        if self.proc.poll() is None:
            assert self.proc.stdin is not None
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        exit_code = self.proc.poll()
        self._close_handles()
        if exit_code != 0:
            raise HarnessFailure(f"fake worker exited unexpectedly ({self.name}, exit={exit_code})")

    def terminate(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._close_handles()

    def _close_handles(self) -> None:
        if self.proc is not None:
            for handle in (self.proc.stdin, self.proc.stdout):
                if handle is not None and not handle.closed:
                    handle.close()
        if self.stderr_file is not None and not self.stderr_file.closed:
            self.stderr_file.close()


def _launch_failed_start(script: Path, root: Path, db_path: Path, store_id: str, run_root: Path, label: str) -> dict[str, Any]:
    client = WorkerClient(script, root, db_path, store_id, run_root / f"{label}.stderr.log", label)
    event = client.start()
    if event.get("event") == "ready":
        client.terminate()
        raise HarnessFailure(f"invalid store unexpectedly opened ({label})")
    return event


def _run_crash_recovery_probe(
    script: Path,
    run_root: Path,
    worker_logs: Path,
    label: str,
    crash_point: str,
    request_id: str,
) -> dict[str, Any]:
    """Exercise one synthetic SQLite process-death boundary and restart replay."""
    case_root = run_root / label
    case_root.mkdir()
    db_path = case_root / "state.sqlite3"
    store_id = uuid.uuid4().hex
    _initialize_synthetic_store(db_path, store_id)

    crashing = WorkerClient(
        script, case_root, db_path, store_id,
        worker_logs / f"{label}-crash.stderr.log", f"{label}-crash",
        crash_point=crash_point,
    )
    response_lost = False
    exit_code: int | None = None
    try:
        ready = crashing.start()
        if ready.get("event") != "ready":
            raise HarnessFailure(f"crash probe worker did not start ({label})")
        try:
            crashing.request({"op": "write_synthetic", "request_id": request_id, "label": "restart-check"})
        except HarnessFailure as exc:
            if "closed its protocol stream" not in str(exc):
                raise
            response_lost = True
        else:
            raise HarnessFailure(f"crash point did not interrupt the request ({label})")
        assert crashing.proc is not None
        exit_code = crashing.proc.wait(timeout=8)
    finally:
        crashing.terminate()

    if not response_lost or exit_code != CRASH_EXIT_CODES[crash_point]:
        raise HarnessFailure(f"unexpected crash result ({label}, exit={exit_code})")

    restarted = WorkerClient(
        script, case_root, db_path, store_id,
        worker_logs / f"{label}-restart.stderr.log", f"{label}-restart",
    )
    try:
        ready = restarted.start()
        before = restarted.request({"op": "status"})
        expected_count = 0 if crash_point == "after_insert_before_commit" else 1
        if before.get("synthetic_count") != expected_count:
            raise HarnessFailure(f"unexpected persisted row count before replay ({label})")
        replay = restarted.request({
            "op": "write_synthetic", "request_id": request_id, "label": "restart-check",
        })
        after = restarted.request({"op": "status"})
        expected_insert = expected_count == 0
        if (ready.get("event") != "ready"
                or replay.get("inserted") is not expected_insert
                or replay.get("duplicate") is expected_insert
                or after.get("synthetic_count") != 1
                or after.get("fake_gateway_calls") != 0):
            raise HarnessFailure(f"restart replay was not exactly-once locally ({label})")
        return {
            "crash_point": crash_point,
            "exit_code": exit_code,
            "response_lost": response_lost,
            "rows_before_replay": expected_count,
            "replay_inserted": replay.get("inserted"),
            "replay_duplicate": replay.get("duplicate"),
            "rows_after_replay": after.get("synthetic_count"),
            "fake_gateway_calls": after.get("fake_gateway_calls"),
        }
    finally:
        restarted.stop_gracefully()


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_harness() -> int:
    script = Path(__file__).resolve()
    run_root = Path(tempfile.mkdtemp(prefix="forex_fake_service_")).resolve()
    main_root = run_root / "main"
    main_root.mkdir()
    db_path = main_root / "state.sqlite3"
    store_id = uuid.uuid4().hex
    checks: list[dict[str, Any]] = []
    worker_logs = run_root / "worker-logs"
    worker_logs.mkdir()
    gateway_tripwire = FakeGateway()
    gateway_observations: list[Any] = []
    crash_probes: list[dict[str, Any]] = []
    worker: WorkerClient | None = None
    failure: str | None = None

    def check(name: str, condition: bool, detail: str) -> None:
        checks.append({"name": name, "result": "PASS" if condition else "FAIL", "detail": detail})
        if not condition:
            raise HarnessFailure(name + ": " + detail)

    try:
        _initialize_synthetic_store(db_path, store_id)
        worker = WorkerClient(script, main_root, db_path, store_id, worker_logs / "worker-1.stderr.log", "worker-1")
        ready = worker.start()
        check("worker_starts_with_pinned_profile", ready.get("journal_mode") == "wal" and ready.get("synchronous") == 2,
              "child opened existing store with WAL and synchronous=FULL")

        status = worker.request({"op": "status"})
        gateway_observations.append(status.get("fake_gateway_calls"))
        check("protocol_status", status.get("ok") is True and status.get("synthetic_count") == 0
              and status.get("fake_gateway_calls") == 0,
              "fixed status operation returns empty synthetic state and zero worker gateway calls")

        first = worker.request({"op": "write_synthetic", "request_id": "probe-1", "label": "probe-one"})
        duplicate = worker.request({"op": "write_synthetic", "request_id": "probe-1", "label": "probe-one"})
        conflict = worker.request({"op": "write_synthetic", "request_id": "probe-1", "label": "probe-two"})
        second = worker.request({"op": "write_synthetic", "request_id": "probe-2", "label": "probe-two"})
        check("synthetic_write_idempotency", first.get("inserted") is True and duplicate.get("duplicate") is True
              and conflict.get("error") == "request_id_conflict" and second.get("inserted") is True,
              "duplicate request is idempotent; conflicting reuse is rejected")

        wal_path = Path(str(db_path) + "-wal")
        shm_path = Path(str(db_path) + "-shm")
        check("wal_and_shm_visible_while_open", wal_path.is_file() and shm_path.is_file(),
              "main DB and live WAL/SHM are in the unique scratch root")

        bad_inputs = [
            ("malformed_json", "{"),
            ("order_like_operation", json.dumps({"op": "submit_order", "symbol": "EURUSD"})),
            ("sql_field", json.dumps({"op": "status", "sql": "DROP TABLE synthetic_ops"})),
            ("path_field", json.dumps({"op": "status", "database_path": str(db_path)})),
            ("account_field", json.dumps({"op": "status", "account_id": "demo"})),
            ("unknown_field", json.dumps({"op": "write_synthetic", "request_id": "probe-3", "label": "probe-one", "extra": True})),
            ("invalid_label", json.dumps({"op": "write_synthetic", "request_id": "probe-3", "label": "anything"})),
        ]
        rejected = True
        for _name, raw in bad_inputs:
            response = worker.request_raw(raw)
            rejected = rejected and response.get("ok") is False
        oversized = worker.request_raw("X" * (MAX_REQUEST_BYTES + 100))
        rejected = rejected and oversized.get("error") == "request_too_large_or_unterminated"
        after_bad = worker.request({"op": "status"})
        gateway_observations.append(after_bad.get("fake_gateway_calls"))
        check("invalid_and_order_like_requests_rejected", rejected and after_bad.get("synthetic_count") == 2
              and after_bad.get("fake_gateway_calls") == 0,
              "malformed, oversized, SQL/path/account fields and order-like operation do not mutate state")

        hold = worker.request({"op": "latch_hold", "reason": "synthetic-test"})
        held_write = worker.request({"op": "write_synthetic", "request_id": "probe-3", "label": "probe-one"})
        clear_attempt = worker.request({"op": "clear_hold"})
        held_status = worker.request({"op": "status"})
        gateway_observations.append(held_status.get("fake_gateway_calls"))
        check("hold_is_one_way_and_blocks_writes", hold.get("hold_latched") is True
              and held_write.get("error") == "hold_latched"
              and clear_attempt.get("error") == "operation_not_allowed"
              and held_status.get("hold_latched") is True
              and held_status.get("fake_gateway_calls") == 0,
              "test hold has no client clear operation and blocks synthetic writes")

        # Terminate only after acknowledged commits. This tests a process exit,
        # not an in-flight transaction, OS crash, power loss, or broker result.
        worker.terminate()
        worker = WorkerClient(script, main_root, db_path, store_id, worker_logs / "worker-2.stderr.log", "worker-2")
        ready2 = worker.start()
        after_restart = worker.request({"op": "status"})
        gateway_observations.append(after_restart.get("fake_gateway_calls"))
        check("committed_state_and_hold_survive_process_restart", ready2.get("event") == "ready"
              and after_restart.get("hold_latched") is True and after_restart.get("synthetic_count") == 2
              and after_restart.get("fake_gateway_calls") == 0,
              "reopened existing store retained acknowledged synthetic rows and latched hold")
        worker.stop_gracefully()
        worker = None

        precommit = _run_crash_recovery_probe(
            script, run_root, worker_logs, "crash-before-commit",
            "after_insert_before_commit", "crash-precommit-1",
        )
        crash_probes.append(precommit)
        check("crash_before_commit_rolls_back_and_replays_once",
              precommit["rows_before_replay"] == 0 and precommit["replay_inserted"] is True
              and precommit["rows_after_replay"] == 1,
              "uncommitted synthetic insert disappears after process death; same request ID inserts once after restart")

        postcommit = _run_crash_recovery_probe(
            script, run_root, worker_logs, "crash-after-commit-before-ack",
            "after_commit_before_ack", "crash-postcommit-1",
        )
        crash_probes.append(postcommit)
        check("crash_after_commit_before_ack_replays_idempotently",
              postcommit["rows_before_replay"] == 1 and postcommit["replay_duplicate"] is True
              and postcommit["rows_after_replay"] == 1,
              "committed synthetic row survives lost acknowledgement; same request ID returns existing row")

        conn = sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
        try:
            integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            saved_id = conn.execute("SELECT value FROM meta WHERE key='store_id'").fetchone()[0]
        finally:
            conn.close()
        check("sqlite_integrity_and_store_identity", integrity == "ok" and saved_id == store_id,
              "synthetic database passes integrity_check and retains expected store ID")

        # Missing store must fail via URI mode=rw and remain missing.
        missing_root = run_root / "missing-case"
        missing_root.mkdir()
        missing_db = missing_root / "state.sqlite3"
        missing_event = _launch_failed_start(script, missing_root, missing_db, store_id, worker_logs, "missing")
        check("missing_store_not_implicitly_created", missing_event.get("code") == "store_open_or_validation_failed"
              and not missing_db.exists(), "restart refuses a missing store without creating it")

        # Malformed bytes must remain untouched when startup validation fails.
        malformed_root = run_root / "malformed-case"
        malformed_root.mkdir()
        malformed_db = malformed_root / "state.sqlite3"
        malformed_bytes = b"not-an-sqlite-database\x00synthetic"
        malformed_db.write_bytes(malformed_bytes)
        malformed_event = _launch_failed_start(script, malformed_root, malformed_db, store_id, worker_logs, "malformed")
        check("malformed_store_not_recreated", malformed_event.get("event") == "fatal"
              and malformed_db.read_bytes() == malformed_bytes,
              "malformed store is rejected and its original bytes are preserved")

        # A copied test DB with a different store identity must fail closed.
        wrong_root = run_root / "wrong-identity-case"
        wrong_root.mkdir()
        wrong_db = wrong_root / "state.sqlite3"
        shutil.copy2(db_path, wrong_db)
        wrong_id = uuid.uuid4().hex
        conn = sqlite3.connect(wrong_db, isolation_level=None)
        try:
            conn.execute("UPDATE meta SET value=? WHERE key='store_id'", (wrong_id,))
        finally:
            conn.close()
        wrong_event = _launch_failed_start(script, wrong_root, wrong_db, store_id, worker_logs, "wrong-identity")
        check("wrong_store_identity_rejected", wrong_event.get("code") == "store_identity_mismatch",
              "copied store with a mismatched identity is rejected rather than adopted")

        gateway_zero = gateway_tripwire.calls == 0 and bool(gateway_observations) and all(value == 0 for value in gateway_observations)
        check("fake_gateway_never_called", gateway_zero,
              "parent tripwire and every worker-reported gateway counter remain zero")
    except Exception as exc:
        failure = f"{type(exc).__name__}: {exc}"
    finally:
        if worker is not None:
            try:
                worker.stop_gracefully()
            except Exception:
                worker.terminate()

    reported_gateway_calls = max(
        [gateway_tripwire.calls] + [value for value in gateway_observations if type(value) is int]
    )
    result = "PASS" if failure is None and checks and all(row["result"] == "PASS" for row in checks) else "FAIL"
    manifest = {
        "schema_version": 1,
        "run_id": run_root.name,
        "result": result,
        "failure": failure,
        "checks": checks,
        "host_platform": sys.platform,
        "python_version": sys.version.split()[0],
        "sqlite_version": sqlite3.sqlite_version,
        "transport": "private inherited stdin/stdout pipes to a child process",
        "synthetic_only": True,
        "network_calls_by_harness": 0,
        "mt5_initialized": False,
        "broker_connections": 0,
        "fake_gateway_calls": reported_gateway_calls,
        "worker_gateway_call_observations": gateway_observations,
        "process_crash_recovery_probes": crash_probes,
        "service_registered_with_scm": False,
        "service_sid_or_dacl_proof": False,
        "named_pipe_acl_proof": False,
        "sqlite_vfs_namespace_proof": False,
        "power_loss_proof": False,
        "evidence_directory": str(run_root),
        "note": "Functional mock only. A PASS is not a Windows security, durability, broker, or trading-readiness result.",
    }
    manifest_path = run_root / "summary.json"
    _write_json(manifest_path, manifest)
    print(f"HARNESS_RESULT={result}")
    print(f"SUMMARY={manifest_path}")
    if failure:
        print(f"FAILURE={failure}")
    print("WINDOWS_SERVICE_SID_DACL_NAMED_PIPE_TESTED=False")
    print("MT5_OR_BROKER_ACCESSED=False")
    return 0 if result == "PASS" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline synthetic fake-service harness; no broker/MT5 access")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--root", help=argparse.SUPPRESS)
    parser.add_argument("--db", help=argparse.SUPPRESS)
    parser.add_argument("--store-id", help=argparse.SUPPRESS)
    parser.add_argument("--crash-point", choices=sorted(FAILPOINTS), default="none", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        if not all((args.root, args.db, args.store_id)):
            _emit({"event": "fatal", "code": "missing_worker_arguments"})
            return 2
        return _worker_main(args.root, args.db, args.store_id, args.crash_point)
    if args.root or args.db or args.store_id or args.crash_point != "none":
        parser.error("internal worker arguments are not valid in runner mode")
    return run_harness()


if __name__ == "__main__":
    raise SystemExit(main())
