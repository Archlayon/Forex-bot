import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from desk_kill_switch import PortfolioKillSwitch


class KillSwitchCorruptStateTests(unittest.TestCase):
    def test_corrupt_state_file_blocks_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            path.write_text("{ not valid json", encoding="utf-8")
            switch = PortfolioKillSwitch(path)
            self.assertTrue(switch.is_stopped())

    def test_missing_state_file_allows_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            self.assertFalse(switch.is_stopped())

    def test_truncated_state_file_blocks_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            path.write_text('{"loss_stopped":', encoding="utf-8")
            switch = PortfolioKillSwitch(path)
            self.assertTrue(switch.is_stopped())


class KillSwitchJournalBackedTests(unittest.TestCase):
    def _make_journal(self, consecutive_losses: int, account_login: int = 77):
        journal = mock.MagicMock()
        journal.consecutive_losses.return_value = consecutive_losses
        journal.account_login = account_login
        return journal

    def test_journal_consecutive_losses_at_threshold_blocks(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = self._make_journal(consecutive_losses=5, account_login=77)
            self.assertTrue(switch.is_stopped(journal, 77, "Broker-A"))
            self.assertTrue(switch.status.loss_stopped)

    def test_journal_consecutive_losses_below_threshold_allows(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = self._make_journal(consecutive_losses=2, account_login=77)
            self.assertFalse(switch.is_stopped(journal, 77, "Broker-A"))

    def test_unreadable_journal_blocks_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = mock.MagicMock()
            journal.consecutive_losses.side_effect = sqlite3.Error("disk I/O error")
            self.assertTrue(switch.is_stopped(journal, 77, "Broker-A"))

    def test_invalid_account_login_blocks_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = mock.MagicMock()
            journal.consecutive_losses.side_effect = ValueError(
                "A valid MT5 account login is required."
            )
            self.assertTrue(switch.is_stopped(journal, 0, "Broker-A"))

    def test_no_journal_or_login_uses_persisted_latch_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            self.assertFalse(switch.is_stopped())
            self.assertFalse(switch.is_stopped(None, None))


class KillSwitchResetTests(unittest.TestCase):
    def _reset_journal(self):
        journal = mock.MagicMock()
        journal.loss_streak_watermark.return_value = {
            "account_login": 77,
            "account_server": "Broker-A",
            "journal_id": "test-journal",
            "event_id": 0,
            "reset_at_msc": time.time_ns() // 1_000_000,
        }
        journal.consecutive_losses_after.return_value = 0
        return journal

    def test_reset_clears_latch_only_with_journal_fence(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            switch.status.loss_stopped = True
            switch.save()
            self.assertTrue(switch.is_stopped())
            journal = self._reset_journal()
            switch.reset(journal, 77, "Broker-A")
            self.assertFalse(switch.is_stopped(journal, 77, "Broker-A"))
            self.assertTrue(switch.is_stopped())

    def test_reset_without_journal_does_not_clear_latch(self):
        with tempfile.TemporaryDirectory() as temporary:
            switch = PortfolioKillSwitch(Path(temporary) / "kill-switch.json")
            switch.status.loss_stopped = True
            switch.save()
            with self.assertRaisesRegex(RuntimeError, "requires a verified journal"):
                switch.reset()
            self.assertTrue(switch.is_stopped())

    def test_reset_persists_to_disk(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            switch.status.loss_stopped = True
            switch.save()
            # New instance reads from disk
            switch2 = PortfolioKillSwitch(path)
            self.assertTrue(switch2.is_stopped())
            journal = self._reset_journal()
            switch2.reset(journal, 77, "Broker-A")
            # New instance after reset
            switch3 = PortfolioKillSwitch(path)
            self.assertTrue(switch3.is_stopped())
            self.assertFalse(switch3.is_stopped(journal, 77, "Broker-A"))


class KillSwitchWriteFailureTests(unittest.TestCase):
    def test_threshold_write_failure_keeps_in_memory_latch_and_raises(self):
        with tempfile.TemporaryDirectory() as temporary:
            switch = PortfolioKillSwitch(Path(temporary) / "kill-switch.json")
            journal = mock.MagicMock()
            journal.consecutive_losses.return_value = switch.status.loss_threshold
            with mock.patch.object(switch, "save", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    switch.is_stopped(journal, 77, "Broker-A")
            self.assertTrue(switch.status.loss_stopped)
            self.assertTrue(switch.is_stopped())

    def test_reset_write_failure_restores_previous_stop(self):
        with tempfile.TemporaryDirectory() as temporary:
            switch = PortfolioKillSwitch(Path(temporary) / "kill-switch.json")
            switch.status.loss_stopped = True
            switch.status.consecutive_losses = 5
            journal = mock.MagicMock()
            journal.loss_streak_watermark.return_value = {
                "account_login": 77,
                "account_server": "Broker-A",
                "journal_id": "test-journal",
                "event_id": 0,
                "reset_at_msc": time.time_ns() // 1_000_000,
            }
            with mock.patch.object(switch, "save", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    switch.reset(journal, 77, "Broker-A")
            self.assertTrue(switch.status.loss_stopped)
            self.assertEqual(switch.status.consecutive_losses, 5)
            self.assertIsNone(switch.status.reset_watermark)
            self.assertTrue(switch.is_stopped())

    def test_record_loss_write_failure_latches_entries_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            switch = PortfolioKillSwitch(Path(temporary) / "kill-switch.json")
            with mock.patch.object(switch, "save", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    switch.record_loss()
            self.assertTrue(switch.status.loss_stopped)
            self.assertTrue(switch.is_stopped())

    def test_record_win_write_failure_latches_entries_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            switch = PortfolioKillSwitch(Path(temporary) / "kill-switch.json")
            with mock.patch.object(switch, "save", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    switch.record_win()
            self.assertTrue(switch.status.loss_stopped)
            self.assertTrue(switch.is_stopped())


if __name__ == "__main__":
    unittest.main()
