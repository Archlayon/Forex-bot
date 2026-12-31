"""Focused resource-lifetime regressions for the SQLite state store."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from desk_order_state import DemoOrderStateStore


class _FailingSchemaConnection:
    def __init__(self) -> None:
        self.closed = False

    def executescript(self, _script: str) -> None:
        raise sqlite3.OperationalError("injected schema failure")

    def close(self) -> None:
        self.closed = True


class _FailingIdentityProbeConnection:
    def __init__(self) -> None:
        self.closed = False

    def execute(self, _sql: str):
        raise sqlite3.OperationalError("injected identity probe failure")

    def close(self) -> None:
        self.closed = True


class StateConnectionCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="state-connection-cleanup-")
        self.state_dir = Path(self.temporary.name)
        self.store = DemoOrderStateStore(self.state_dir / "journal.sqlite3")

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def test_missing_owner_token_denies_transition_and_closes_connection(self) -> None:
        reservation = self.store.reserve_order_attempt(
            symbol="EURUSD",
            side="BUY",
            closed_bar_timestamp=1_735_689_600,
            volume=0.01,
            stop_loss=1.09,
            take_profit=1.12,
        )
        self.assertTrue(reservation.acquired)
        self.assertIsNotNone(reservation.owner_token)
        self.assertIsNone(self.store._conn)

        with (
            mock.patch.object(
                self.store, "_open_connection", wraps=self.store._open_connection
            ) as open_spy,
            mock.patch.object(self.store, "close", wraps=self.store.close) as close_spy,
        ):
            changed = self.store.mark_order_filled(
                symbol="EURUSD",
                closed_bar_timestamp=1_735_689_600,
                broker_ticket=42_424,
                reservation_token=None,
            )

        self.assertEqual(open_spy.call_count, 1)
        self.assertEqual(close_spy.call_count, 1)
        self.assertFalse(changed)
        self.assertIsNone(self.store._conn)
        record = self.store.get_order_state("EURUSD", 1_735_689_600)
        self.assertIsNotNone(record)
        self.assertEqual(record.state, "submitted")
        self.assertIsNone(self.store._conn)

    def test_open_connection_closes_if_post_open_identity_check_fails(self) -> None:
        original_check = self.store._assert_path_identity

        def fail_only_for_open_connection(*, marker=None, connection=None) -> None:
            if connection is not None:
                raise RuntimeError("injected post-open identity failure")
            original_check(marker=marker, connection=connection)

        with mock.patch.object(
            self.store, "_assert_path_identity", side_effect=fail_only_for_open_connection
        ):
            with self.assertRaisesRegex(RuntimeError, "injected post-open"):
                self.store._open_connection()

        self.assertIsNone(self.store._conn)

    def test_init_schema_closes_connection_if_schema_creation_fails(self) -> None:
        failing_connection = _FailingSchemaConnection()

        def open_failing_connection() -> None:
            self.store._conn = failing_connection  # type: ignore[assignment]

        with mock.patch.object(self.store, "_open_connection", side_effect=open_failing_connection):
            with self.assertRaisesRegex(sqlite3.OperationalError, "injected schema failure"):
                self.store._init_schema()

        self.assertTrue(failing_connection.closed)
        self.assertIsNone(self.store._conn)

    def test_identity_probe_closes_connection_if_table_read_fails(self) -> None:
        probe_dir = self.state_dir / "identity-probe"
        probe_dir.mkdir()
        db_path = probe_dir / "desk_order_state.sqlite3"
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("CREATE TABLE order_state (symbol TEXT)")
        finally:
            connection.close()

        failing_connection = _FailingIdentityProbeConnection()
        with mock.patch("desk_order_state.sqlite3.connect", return_value=failing_connection):
            with self.assertRaisesRegex(RuntimeError, "Unidentified order-state database"):
                DemoOrderStateStore(probe_dir / "journal.sqlite3")

        self.assertTrue(failing_connection.closed)

    def test_constructor_closes_connection_if_load_fails(self) -> None:
        instances: list[DemoOrderStateStore] = []

        def fail_during_load(instance: DemoOrderStateStore) -> None:
            instances.append(instance)
            instance._open_connection()
            raise RuntimeError("injected load failure")

        with mock.patch.object(DemoOrderStateStore, "_load_from_db", fail_during_load):
            with self.assertRaisesRegex(RuntimeError, "injected load failure"):
                DemoOrderStateStore(self.state_dir / "constructor-failure.sqlite3")

        self.assertEqual(len(instances), 1)
        self.assertIsNone(instances[0]._conn)


if __name__ == "__main__":
    unittest.main()
