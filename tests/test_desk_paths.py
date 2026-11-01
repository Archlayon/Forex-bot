import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import desk_paths


class UserDataMigrationTests(unittest.TestCase):
    def test_migrates_risk_state_without_removing_legacy_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "legacy" / "native_desk_state.json"
            destination = root / "user-data" / "native_desk_state.json"
            source.parent.mkdir()
            source.write_text(json.dumps({"overall_stopped": True}), encoding="utf-8")
            with mock.patch.object(desk_paths, "PROJECT_DIRECTORY", source.parent):
                desk_paths.migrate_legacy_state(destination)

            self.assertEqual(json.loads(destination.read_text(encoding="utf-8")), {
                "overall_stopped": True,
            })
            self.assertTrue(source.exists())

    def test_migrates_sqlite_journal_with_backup_api(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "legacy" / "demo_trade_journal.sqlite3"
            destination = root / "user-data" / "demo_trade_journal.sqlite3"
            source.parent.mkdir()
            connection = sqlite3.connect(source)
            try:
                connection.execute("CREATE TABLE events (value TEXT)")
                connection.execute("INSERT INTO events VALUES ('retained')")
                connection.commit()
            finally:
                connection.close()
            with mock.patch.object(desk_paths, "PROJECT_DIRECTORY", source.parent):
                desk_paths.migrate_legacy_journal(destination)

            connection = sqlite3.connect(destination)
            try:
                row = connection.execute("SELECT value FROM events").fetchone()
            finally:
                connection.close()
            self.assertEqual(row, ("retained",))
            self.assertTrue(source.exists())

    def test_does_not_replace_existing_user_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "legacy" / "native_desk_state.json"
            destination = root / "user-data" / "native_desk_state.json"
            source.parent.mkdir()
            destination.parent.mkdir()
            source.write_text('{"value": "legacy"}', encoding="utf-8")
            destination.write_text('{"value": "new"}', encoding="utf-8")
            with mock.patch.object(desk_paths, "PROJECT_DIRECTORY", source.parent):
                desk_paths.migrate_legacy_state(destination)

            self.assertEqual(
                json.loads(destination.read_text(encoding="utf-8")),
                {"value": "new"},
            )


if __name__ == "__main__":
    unittest.main()
