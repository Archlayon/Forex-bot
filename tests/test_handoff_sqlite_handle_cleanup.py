"""Cross-platform regression coverage for the real-handoff SQLite helper."""
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

if __package__:
    from . import test_experimental_real_handoff as _handoff
else:
    import test_experimental_real_handoff as _handoff

_assert_database_integrity = _handoff._assert_database_integrity


class HandoffSQLiteHandleCleanupTests(unittest.TestCase):
    def test_integrity_check_closes_connection_after_success(self) -> None:
        connection = mock.Mock()
        connection.execute.return_value.fetchone.return_value = ("ok",)

        with mock.patch.object(
            _handoff.sqlite3, "connect", return_value=connection
        ) as connect:
            _assert_database_integrity(Path("unused-test-database.sqlite3"))

        connect.assert_called_once_with(Path("unused-test-database.sqlite3"))
        connection.execute.assert_called_once_with("PRAGMA integrity_check")
        connection.close.assert_called_once_with()

    def test_integrity_check_closes_connection_when_check_raises(self) -> None:
        connection = mock.Mock()
        connection.execute.side_effect = sqlite3.DatabaseError("test failure")

        with mock.patch.object(_handoff.sqlite3, "connect", return_value=connection):
            with self.assertRaisesRegex(sqlite3.DatabaseError, "test failure"):
                _assert_database_integrity(Path("unused-test-database.sqlite3"))

        connection.close.assert_called_once_with()

    def test_integrity_mismatch_closes_connection(self) -> None:
        connection = mock.Mock()
        connection.execute.return_value.fetchone.return_value = ("not ok",)

        with mock.patch.object(_handoff.sqlite3, "connect", return_value=connection):
            with self.assertRaisesRegex(AssertionError, "integrity_check failed"):
                _assert_database_integrity(Path("unused-test-database.sqlite3"))

        connection.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
