import sqlite3
import tempfile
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
            self.assertTrue(switch.is_stopped(journal, 77))
            self.assertTrue(switch.status.loss_stopped)

    def test_journal_consecutive_losses_below_threshold_allows(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = self._make_journal(consecutive_losses=2, account_login=77)
            self.assertFalse(switch.is_stopped(journal, 77))

    def test_unreadable_journal_blocks_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = mock.MagicMock()
            journal.consecutive_losses.side_effect = sqlite3.Error("disk I/O error")
            self.assertTrue(switch.is_stopped(journal, 77))

    def test_invalid_account_login_blocks_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = mock.MagicMock()
            journal.consecutive_losses.side_effect = ValueError(
                "A valid MT5 account login is required."
            )
            self.assertTrue(switch.is_stopped(journal, 0))

    def test_no_journal_or_login_uses_persisted_latch_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            self.assertFalse(switch.is_stopped())
            self.assertFalse(switch.is_stopped(None, None))


class KillSwitchResetTests(unittest.TestCase):
    def test_reset_clears_latch_and_allows_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            switch.status.loss_stopped = True
            switch.save()
            self.assertTrue(switch.is_stopped())
            switch.reset()
            self.assertFalse(switch.is_stopped())

    def test_reset_persists_to_disk(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            switch.status.loss_stopped = True
            switch.save()
            # New instance reads from disk
            switch2 = PortfolioKillSwitch(path)
            self.assertTrue(switch2.is_stopped())
            switch2.reset()
            # New instance after reset
            switch3 = PortfolioKillSwitch(path)
            self.assertFalse(switch3.is_stopped())


if __name__ == "__main__":
    unittest.main()
