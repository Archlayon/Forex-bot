"""Offline tests for the SQLite research authority; no live integration exists."""
from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from research_durable_authority import (
    AccountNotEnrolled,
    AuthorityCorrupt,
    AuthorityUnavailable,
    DuplicateIntent,
    DurableResearchAuthority,
    Intent,
    IntentConflict,
    MissingIntent,
    PendingIntent,
    initialize_authority,
    submit_fake_once,
)

ACCOUNT_A = "demo-account-A"
ACCOUNT_B = "demo-account-B"


def request_bytes(account: str = ACCOUNT_A, *, amount: str = "0.10", spacing: bool = False) -> bytes:
    body = {"account_id": account, "symbol": "EURUSD", "side": "BUY", "amount": amount}
    if spacing:
        return json.dumps(body, separators=(",", ": ")).encode("utf-8")
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def make_intent(
    account: str = ACCOUNT_A,
    key: str = "intent-001",
    *,
    amount: str = "0.10",
    raw: bytes | None = None,
) -> Intent:
    return Intent(account, key, request_bytes(account, amount=amount) if raw is None else raw)


def init_at(root: Path, accounts: tuple[str, ...] = (ACCOUNT_A, ACCOUNT_B)) -> tuple[Path, Path, DurableResearchAuthority]:
    client = root / "disposable-client"
    anchor_dir = root / "separate-authority"
    client.mkdir(parents=True, exist_ok=True)
    db = anchor_dir / "authority.sqlite3"
    initialize_authority(db, client_dir=client, enrolled_accounts=accounts)
    return db, client, DurableResearchAuthority(db, client_dir=client, expected_accounts=accounts)


def _claim_worker(db: str, client: str, q: object) -> None:
    authority = DurableResearchAuthority(db, client_dir=client, expected_accounts=(ACCOUNT_A,))
    intent = make_intent()

    def callback(_intent: Intent) -> str:
        q.put("callback")
        return "accepted"

    try:
        submit_fake_once(authority, intent, callback)
        q.put("won")
    except (DuplicateIntent, PendingIntent):
        q.put("blocked")


def _consume_worker(db: str, client: str, barrier: object, side_effect_db: str, worker_id: str, q: object) -> None:
    """Spawned racer waits at a barrier before consuming the same reserved row."""
    try:
        authority = DurableResearchAuthority(db, client_dir=client, expected_accounts=(ACCOUNT_A,))
        intent = make_intent()
        barrier.wait(timeout=15)

        def callback(_intent: Intent) -> str:
            conn = sqlite3.connect(side_effect_db, timeout=5.0)
            try:
                conn.execute("INSERT INTO callback_effects(worker_id) VALUES(?)", (worker_id,))
                conn.commit()
            finally:
                conn.close()
            return "accepted"

        authority.consume_and_invoke_fake(intent, callback)
        q.put(("consumed", worker_id))
    except DuplicateIntent:
        q.put(("blocked", worker_id))
    except BaseException as exc:
        q.put(("error", worker_id, type(exc).__name__, str(exc)))


def _crash_worker(db: str, client: str, mode: str, side_effect_path: str) -> None:
    authority = DurableResearchAuthority(db, client_dir=client, expected_accounts=(ACCOUNT_A,))
    intent = make_intent()
    authority.reserve(intent)

    def callback(_intent: Intent) -> str:
        if mode == "before-side-effect":
            os._exit(71)
        with open(side_effect_path, "ab", buffering=0) as stream:
            stream.write(b"fake-side-effect\n")
            os.fsync(stream.fileno())
        os._exit(72)  # Process death before the callback outcome is recorded.

    authority.consume_and_invoke_fake(intent, callback)


def _cleanup_processes(processes: list[multiprocessing.Process]) -> None:
    """Always reap spawned workers, including when a test assertion fails."""
    for process in processes:
        if process.pid is not None and process.is_alive():
            process.terminate()
    for process in processes:
        if process.pid is not None:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
        process.close()


def _close_queue(q: object) -> None:
    q.close()
    q.join_thread()


class DurableResearchAuthorityTests(unittest.TestCase):
    def test_explicit_enrollment_exact_bytes_and_callback_return_stay_pending(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db, _client, authority = init_at(Path(temp))
            raw = request_bytes(spacing=True)
            intent = make_intent(raw=raw)
            self.assertIsNone(authority.reserve(intent))
            self.assertEqual(authority.state_of(intent), "reserved")
            with self.assertRaises(PendingIntent):
                authority.reserve(make_intent(key="different-key"))

            callback_calls: list[Intent] = []
            # Existing reservation is consumed directly; no permit is returned or cached.
            result = authority.consume_and_invoke_fake(intent, lambda value: callback_calls.append(value) or "accepted")
            self.assertEqual(result, "accepted")
            self.assertEqual(callback_calls, [intent])
            self.assertEqual(authority.state_of(intent), "callback_returned")
            with self.assertRaises(DuplicateIntent):
                authority.reserve(intent)
            with self.assertRaises(PendingIntent):
                authority.reserve(make_intent(key="later-order"))

            conn = sqlite3.connect(db)
            try:
                stored = conn.execute(
                    "SELECT account_id,idempotency_key,request_bytes,state FROM intents"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(stored, (ACCOUNT_A, "intent-001", raw, "callback_returned"))

            with self.assertRaises(AccountNotEnrolled):
                authority.reserve(make_intent(account="not-enrolled", key="new"))

    def test_same_key_exact_mutation_and_account_content_mismatch_are_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db, client, authority = init_at(Path(temp))
            first = make_intent()
            authority.reserve(first)
            with self.assertRaises(DuplicateIntent):
                authority.reserve(first)
            with self.assertRaises(IntentConflict):
                authority.reserve(make_intent(amount="0.100"))
            # Refuse a request whose embedded account differs from its outer binding.
            with self.assertRaises(ValueError):
                Intent(ACCOUNT_A, "bad-bound", request_bytes(ACCOUNT_B))

            # A deliberately inconsistent durable row is detected before any claim.
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "UPDATE intents SET request_bytes=? WHERE account_id=? AND idempotency_key=?",
                    (sqlite3.Binary(request_bytes(ACCOUNT_B)), ACCOUNT_A, "intent-001"),
                )
                conn.commit()
            finally:
                conn.close()
            with self.assertRaises(AuthorityCorrupt):
                authority.reserve(make_intent(key="different-key"))

    def test_two_spawned_processes_have_one_claim_and_one_callback_consumption(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db, client, _authority = init_at(Path(temp), (ACCOUNT_A,))
            ctx = multiprocessing.get_context("spawn")
            q = ctx.Queue()
            workers: list[multiprocessing.Process] = []
            try:
                for _ in range(2):
                    worker = ctx.Process(target=_claim_worker, args=(str(db), str(client), q))
                    worker.start()
                    workers.append(worker)
                for worker in workers:
                    worker.join(15)
                self.assertTrue(all(not worker.is_alive() for worker in workers))
                self.assertEqual([worker.exitcode for worker in workers], [0, 0])
                messages = [q.get(timeout=3) for _ in range(3)]
                self.assertEqual(messages.count("won"), 1)
                self.assertEqual(messages.count("blocked"), 1)
                self.assertEqual(messages.count("callback"), 1)
            finally:
                _cleanup_processes(workers)
                _close_queue(q)

    def test_two_spawned_processes_racing_same_reserved_intent_consume_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db, client, authority = init_at(root, (ACCOUNT_A,))
            intent = make_intent()
            authority.reserve(intent)

            effect_db = root / "persisted-fake-effects.sqlite3"
            effect_conn = sqlite3.connect(effect_db)
            try:
                effect_conn.execute(
                    "CREATE TABLE callback_effects "
                    "(worker_id TEXT PRIMARY KEY NOT NULL) STRICT"
                )
                effect_conn.commit()
            finally:
                effect_conn.close()

            ctx = multiprocessing.get_context("spawn")
            barrier = ctx.Barrier(3)
            q = ctx.Queue()
            workers: list[multiprocessing.Process] = []
            try:
                for worker_id in ("consumer-A", "consumer-B"):
                    worker = ctx.Process(
                        target=_consume_worker,
                        args=(str(db), str(client), barrier, str(effect_db), worker_id, q),
                    )
                    worker.start()
                    workers.append(worker)

                # Three-party barrier: both children and parent release together.
                barrier.wait(timeout=15)
                for worker in workers:
                    worker.join(20)
                self.assertTrue(all(not worker.is_alive() for worker in workers))
                self.assertEqual([worker.exitcode for worker in workers], [0, 0])
                results = [q.get(timeout=3) for _ in workers]
                self.assertEqual(sum(result[0] == "consumed" for result in results), 1, results)
                self.assertEqual(sum(result[0] == "blocked" for result in results), 1, results)
                self.assertFalse(any(result[0] == "error" for result in results), results)

                effect_conn = sqlite3.connect(effect_db)
                try:
                    rows = effect_conn.execute(
                        "SELECT worker_id FROM callback_effects ORDER BY worker_id"
                    ).fetchall()
                finally:
                    effect_conn.close()
                self.assertEqual(len(rows), 1, rows)
            finally:
                _cleanup_processes(workers)
                barrier.abort()
                _close_queue(q)

    def test_crashes_before_and_after_fake_side_effect_never_retry(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        for mode, expected_code in (("before-side-effect", 71), ("after-side-effect", 72)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                db, client, authority = init_at(Path(temp), (ACCOUNT_A,))
                marker = Path(temp) / "side-effect.log"
                proc = ctx.Process(target=_crash_worker, args=(str(db), str(client), mode, str(marker)))
                try:
                    proc.start()
                    proc.join(15)
                    self.assertFalse(proc.is_alive())
                    self.assertEqual(proc.exitcode, expected_code)
                    intent = make_intent()
                    self.assertEqual(authority.state_of(intent), "consumed")
                    self.assertEqual(marker.exists(), mode == "after-side-effect")
                    with self.assertRaises(DuplicateIntent):
                        submit_fake_once(authority, intent, lambda _intent: self.fail("must not retry"))
                    self.assertEqual(marker.exists(), mode == "after-side-effect")
                finally:
                    _cleanup_processes([proc])

    def test_missing_uninitialized_corrupt_and_missing_records_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = root / "client"
            client.mkdir()
            missing = root / "not-created.sqlite3"
            with self.assertRaises(AuthorityUnavailable):
                DurableResearchAuthority(missing, client_dir=client, expected_accounts=(ACCOUNT_A,))

            empty = root / "empty.sqlite3"
            sqlite3.connect(empty).close()
            with self.assertRaises(AuthorityCorrupt):
                DurableResearchAuthority(empty, client_dir=client, expected_accounts=(ACCOUNT_A,))

            corrupt = root / "corrupt.sqlite3"
            corrupt.write_bytes(b"not a sqlite database")
            with self.assertRaises(AuthorityUnavailable):
                DurableResearchAuthority(corrupt, client_dir=client, expected_accounts=(ACCOUNT_A,))

            db, client, authority = init_at(root / "valid", (ACCOUNT_A,))
            intent = make_intent()
            with self.assertRaises(MissingIntent):
                authority.consume_and_invoke_fake(intent, lambda _intent: self.fail("missing record called"))
            authority.reserve(intent)
            conn = sqlite3.connect(db)
            try:
                conn.execute("DELETE FROM intents WHERE account_id=? AND idempotency_key=?", (ACCOUNT_A, intent.idempotency_key))
                conn.commit()
            finally:
                conn.close()
            with self.assertRaises(MissingIntent):
                authority.consume_and_invoke_fake(intent, lambda _intent: self.fail("deleted record called"))

    def test_missing_unique_schema_and_duplicate_intents_fail_before_callback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db, _client, authority = init_at(Path(temp), (ACCOUNT_A,))
            intent = make_intent()
            authority.reserve(intent)

            # Replace the expected table with the exact columns but no PK/unique/FK,
            # then write two conflicting rows for one account/key.
            conn = sqlite3.connect(db)
            try:
                conn.execute("DROP TABLE intents")
                conn.execute(
                    "CREATE TABLE intents ("
                    "account_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, "
                    "request_bytes BLOB NOT NULL, state TEXT NOT NULL)"
                )
                conn.executemany(
                    "INSERT INTO intents VALUES(?,?,?,?)",
                    (
                        (ACCOUNT_A, intent.idempotency_key, sqlite3.Binary(intent.request_bytes), "reserved"),
                        (ACCOUNT_A, intent.idempotency_key, sqlite3.Binary(intent.request_bytes), "consumed"),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            callback_calls: list[Intent] = []
            with self.assertRaises(AuthorityCorrupt):
                authority.consume_and_invoke_fake(
                    intent, lambda value: callback_calls.append(value) or "accepted"
                )
            self.assertEqual(callback_calls, [])
            conn = sqlite3.connect(db)
            try:
                rows = conn.execute(
                    "SELECT account_id,idempotency_key,request_bytes,state FROM intents "
                    "ORDER BY state"
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(
                rows,
                [
                    (ACCOUNT_A, intent.idempotency_key, intent.request_bytes, "consumed"),
                    (ACCOUNT_A, intent.idempotency_key, intent.request_bytes, "reserved"),
                ],
            )

    def test_added_trigger_or_view_is_rejected_before_state_change(self) -> None:
        for object_sql in (
            "CREATE TRIGGER injected_trigger BEFORE UPDATE ON intents "
            "BEGIN SELECT RAISE(ABORT,'unexpected trigger'); END",
            "CREATE VIEW injected_view AS SELECT * FROM intents",
        ):
            with self.subTest(object_sql=object_sql[:30]), tempfile.TemporaryDirectory() as temp:
                db, _client, authority = init_at(Path(temp), (ACCOUNT_A,))
                intent = make_intent()
                authority.reserve(intent)
                conn = sqlite3.connect(db)
                try:
                    conn.execute(object_sql)
                    conn.commit()
                finally:
                    conn.close()
                with self.assertRaises(AuthorityCorrupt):
                    authority.consume_and_invoke_fake(intent, lambda _value: self.fail("must not call"))
                conn = sqlite3.connect(db)
                try:
                    self.assertEqual(
                        conn.execute("SELECT state FROM intents").fetchall(), [("reserved",)]
                    )
                finally:
                    conn.close()

    def test_configured_account_scope_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db, client, _authority = init_at(Path(temp), (ACCOUNT_A, ACCOUNT_B))
            with self.assertRaises(AuthorityCorrupt):
                DurableResearchAuthority(
                    db,
                    client_dir=client,
                    expected_accounts=(ACCOUNT_A,),
                )

    def test_unsupported_metadata_and_malformed_schema_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            bad_metadata_db, bad_metadata_client, _authority = init_at(root / "bad-metadata", (ACCOUNT_A,))
            conn = sqlite3.connect(bad_metadata_db)
            try:
                conn.execute("ALTER TABLE authority_meta RENAME TO old_authority_meta")
                conn.execute(
                    "CREATE TABLE authority_meta ("
                    "singleton INTEGER PRIMARY KEY, schema_version INTEGER NOT NULL, "
                    "initialized INTEGER NOT NULL) STRICT"
                )
                conn.execute("INSERT INTO authority_meta VALUES(1,999,1)")
                conn.execute("DROP TABLE old_authority_meta")
                conn.commit()
            finally:
                conn.close()
            with self.assertRaises(AuthorityCorrupt):
                DurableResearchAuthority(
                    bad_metadata_db,
                    client_dir=bad_metadata_client,
                    expected_accounts=(ACCOUNT_A,),
                )

            bad_schema_db, _bad_schema_client, bad_schema_authority = init_at(
                root / "bad-schema", (ACCOUNT_A,)
            )
            conn = sqlite3.connect(bad_schema_db)
            try:
                conn.execute("DROP TABLE intents")
                conn.execute("CREATE TABLE intents (wrong_column TEXT) STRICT")
                conn.commit()
            finally:
                conn.close()
            with self.assertRaises(AuthorityCorrupt):
                bad_schema_authority.reserve(make_intent())

    def test_authority_path_with_uri_special_characters_opens_correct_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = root / "client dir"
            client.mkdir()
            db = root / "anchor % # ? folder" / "authority % # ? file.sqlite3"
            initialize_authority(db, client_dir=client, enrolled_accounts=(ACCOUNT_A,))
            authority = DurableResearchAuthority(db, client_dir=client, expected_accounts=(ACCOUNT_A,))
            intent = make_intent()
            authority.reserve(intent)
            result = authority.consume_and_invoke_fake(intent, lambda _value: "accepted")
            self.assertEqual(result, "accepted")
            self.assertEqual(authority.state_of(intent), "callback_returned")

    def test_callback_exception_remains_unresolved_and_cannot_be_retried(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            _db, _client, authority = init_at(Path(temp), (ACCOUNT_A,))
            intent = make_intent()
            calls: list[Intent] = []

            def ambiguous_callback(value: Intent) -> str:
                calls.append(value)
                raise RuntimeError("simulated ambiguous callback failure")

            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                submit_fake_once(authority, intent, ambiguous_callback)
            self.assertEqual(calls, [intent])
            self.assertEqual(authority.state_of(intent), "callback_raised")
            with self.assertRaises(DuplicateIntent):
                submit_fake_once(authority, intent, lambda value: calls.append(value) or "accepted")
            self.assertEqual(calls, [intent])

    def test_client_database_removal_or_stale_restore_does_not_enable_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db, client, authority = init_at(Path(temp), (ACCOUNT_A,))
            client_db = client / "local-state.sqlite3"
            client_db.write_bytes(b"old untrusted client snapshot")
            snapshot = client_db.read_bytes()
            intent = make_intent()
            calls: list[Intent] = []
            submit_fake_once(authority, intent, lambda value: calls.append(value) or "accepted")
            client_db.unlink()
            client_db.write_bytes(snapshot)
            with self.assertRaises(DuplicateIntent):
                submit_fake_once(authority, intent, lambda value: calls.append(value) or "accepted")
            self.assertEqual(calls, [intent])
            self.assertTrue(db.exists())

    def test_initialization_refuses_existing_file_and_database_inside_client(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = root / "client"
            client.mkdir()
            in_client = client / "authority.sqlite3"
            with self.assertRaises(ValueError):
                initialize_authority(in_client, client_dir=client, enrolled_accounts=(ACCOUNT_A,))
            db = root / "authority.sqlite3"
            initialize_authority(db, client_dir=client, enrolled_accounts=(ACCOUNT_A,))
            with self.assertRaises(AuthorityUnavailable):
                initialize_authority(db, client_dir=client, enrolled_accounts=(ACCOUNT_A,))

    @unittest.expectedFailure
    def test_adversarial_negative_control_filesystem_rollback_can_replay(self) -> None:
        """Expected failure: this local SQLite file is not an anti-rollback anchor."""
        with tempfile.TemporaryDirectory() as temp:
            db, client, authority = init_at(Path(temp), (ACCOUNT_A,))
            snapshot = Path(temp) / "authority-before-use.sqlite3"
            shutil.copyfile(db, snapshot)
            intent = make_intent()
            calls: list[Intent] = []
            submit_fake_once(authority, intent, lambda value: calls.append(value) or "accepted")
            # An attacker/writer can restore the earlier DB image; the prototype cannot know.
            shutil.copyfile(snapshot, db)
            submit_fake_once(authority, intent, lambda value: calls.append(value) or "accepted")
            self.assertEqual(len(calls), 1, "anti-rollback protection is intentionally absent")


if __name__ == "__main__":
    unittest.main()
