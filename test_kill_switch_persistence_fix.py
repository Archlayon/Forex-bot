import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from desk_kill_switch import PortfolioKillSwitch


class KillSwitchPersistenceFixTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "kill-switch.json"

    def _latched_switch(self):
        switch = PortfolioKillSwitch(self.path)
        switch.status.loss_stopped = True
        switch.status.consecutive_losses = 5
        switch.status.consecutive_wins = 2
        switch.save()
        return switch

    def test_failed_reset_write_preserves_latch_and_restart_state(self):
        switch = self._latched_switch()
        status_ref = switch.status
        temporary_path = self.path.with_suffix(".tmp")
        original_write_text = Path.write_text

        def fail_temp_write(path, *args, **kwargs):
            if path == temporary_path:
                raise OSError("simulated disk write failure")
            return original_write_text(path, *args, **kwargs)

        with mock.patch.object(Path, "write_text", new=fail_temp_write):
            with self.assertRaisesRegex(OSError, "simulated disk write failure"):
                switch.reset()

        self.assertIs(switch.status, status_ref)
        self.assertTrue(switch.status.loss_stopped)
        self.assertEqual(switch.status.consecutive_losses, 5)
        self.assertEqual(switch.status.consecutive_wins, 2)
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["loss_stopped"])
        self.assertTrue(PortfolioKillSwitch(self.path).is_stopped())

    def test_failed_reset_replace_preserves_latch_and_restart_state(self):
        switch = self._latched_switch()
        status_ref = switch.status
        temporary_path = self.path.with_suffix(".tmp")
        original_replace = Path.replace

        def fail_temp_replace(path, target):
            if path == temporary_path:
                raise OSError("simulated atomic replace failure")
            return original_replace(path, target)

        with mock.patch.object(Path, "replace", new=fail_temp_replace):
            with self.assertRaisesRegex(OSError, "simulated atomic replace failure"):
                switch.reset()

        self.assertIs(switch.status, status_ref)
        self.assertTrue(switch.status.loss_stopped)
        self.assertEqual(switch.status.consecutive_losses, 5)
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["loss_stopped"])
        self.assertTrue(PortfolioKillSwitch(self.path).is_stopped())

    def test_successful_reset_is_persisted_and_restartable(self):
        switch = self._latched_switch()
        status_ref = switch.status

        switch.reset()

        self.assertIs(switch.status, status_ref)
        self.assertFalse(switch.is_stopped())
        self.assertFalse(PortfolioKillSwitch(self.path).is_stopped())
        self.assertEqual(switch.status.consecutive_losses, 0)
        self.assertEqual(switch.status.consecutive_wins, 0)

    def test_journal_triggered_save_error_propagates_but_latch_stays_set(self):
        switch = PortfolioKillSwitch(self.path)
        journal = mock.MagicMock()
        journal.consecutive_losses.return_value = 5

        with mock.patch.object(
            switch,
            "save",
            side_effect=ValueError("simulated persistence serialization failure"),
        ):
            with self.assertRaisesRegex(ValueError, "simulated persistence serialization failure"):
                switch.is_stopped(journal, 77)

        self.assertTrue(switch.status.loss_stopped)
        self.assertEqual(switch.status.consecutive_losses, 5)


if __name__ == "__main__":
    unittest.main()
