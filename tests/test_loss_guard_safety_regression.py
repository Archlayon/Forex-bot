"""Fail-closed account and baseline identity regressions for DailyLossGuard.

All state and equity values in these tests are synthetic; no broker is used.
"""

import json
import multiprocessing
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from desk_runtime import DailyLossGuard


def _evaluate_in_process(path, account_id, server, barrier, output):
    guard = DailyLossGuard(Path(path))
    original_read = guard._read

    def delayed_read():
        time.sleep(0.15)
        return original_read()

    guard._read = delayed_read
    try:
        barrier.wait(timeout=5)
        result = guard.evaluate(10_000.0, 5.0, 10.0, account_id, server, 0)
        output.put((account_id, result.allowed, result.account_mismatch))
    except BaseException as error:
        output.put((account_id, False, False, type(error).__name__))


class DailyLossGuardSafetyRegressionTests(unittest.TestCase):
    TODAY = "2026-10-30"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "risk.json"
        self.today = mock.patch.object(
            DailyLossGuard, "_trading_date", return_value=self.TODAY
        )
        self.today.start()
        self.addCleanup(self.today.stop)

    def evaluate(self, guard, account_id=77, equity=10_000.0):
        return guard.evaluate(equity, 5.0, 10.0, account_id)

    @staticmethod
    def saved_state(account_id=77):
        return {
            "date": DailyLossGuardSafetyRegressionTests.TODAY,
            "starting_equity": 10_000.0,
            "overall_starting_equity": 12_000.0,
            "daily_stopped": False,
            "overall_stopped": False,
            "account_id": account_id,
        }

    def test_absent_file_is_fresh_and_initializes_for_verified_account(self):
        guard = DailyLossGuard(self.path)
        self.assertFalse(self.path.exists())

        result = self.evaluate(guard, 77, 10_000.0)

        self.assertTrue(result.allowed)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["account_id"], 77)
        self.assertEqual(saved["starting_equity"], 10_000.0)
        self.assertEqual(saved["overall_starting_equity"], 10_000.0)
        restarted = DailyLossGuard(self.path)
        self.assertTrue(self.evaluate(restarted, 77, 10_000.0).allowed)

    def test_persisted_empty_object_is_not_treated_as_fresh(self):
        self.path.write_text("{}", encoding="utf-8")
        guard = DailyLossGuard(self.path)

        for candidate in (guard, DailyLossGuard(self.path)):
            result = self.evaluate(candidate, 77, 10_000.0)
            self.assertFalse(result.allowed)
            self.assertTrue(result.account_mismatch)
            self.assertIn("missing or invalid MT5 account identity", result.message)
            self.assertEqual(self.path.read_text(encoding="utf-8"), "{}")

    def test_persisted_missing_or_invalid_identity_never_binds_legacy_baseline(self):
        cases = (
            ("missing", None, False),
            ("none", None, True),
            ("zero", 0, True),
            ("string", "77", True),
            ("bool", True, True),
            ("float", 77.0, True),
        )
        for name, stored_id, include_identity in cases:
            with self.subTest(identity=name):
                state = self.saved_state()
                if include_identity:
                    state["account_id"] = stored_id
                else:
                    state.pop("account_id")
                self.path.write_text(json.dumps(state), encoding="utf-8")
                before = self.path.read_text(encoding="utf-8")
                guard = DailyLossGuard(self.path)

                for candidate in (guard, DailyLossGuard(self.path)):
                    result = self.evaluate(candidate, 88, 8_500.0)
                    self.assertFalse(result.allowed)
                    self.assertTrue(result.account_mismatch)
                    self.assertIn("missing or invalid MT5 account identity", result.message)
                    self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_missing_or_invalid_current_identity_cannot_initialize_or_mutate_state(self):
        for current_id in (None, 0, "77", 77.0, True):
            with self.subTest(current_id=repr(current_id)):
                if self.path.exists():
                    self.path.unlink()
                guard = DailyLossGuard(self.path)
                result = self.evaluate(guard, current_id, 10_000.0)
                self.assertFalse(result.allowed)
                self.assertTrue(result.account_mismatch)
                self.assertFalse(self.path.exists())

    def test_known_account_switch_fails_closed_and_preserves_baseline(self):
        self.path.write_text(json.dumps(self.saved_state(77)), encoding="utf-8")
        before = self.path.read_text(encoding="utf-8")

        for candidate in (DailyLossGuard(self.path), DailyLossGuard(self.path)):
            result = self.evaluate(candidate, 88, 8_500.0)
            self.assertFalse(result.allowed)
            self.assertTrue(result.account_mismatch)
            self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_concurrent_first_use_binds_only_one_login(self):
        guards = (DailyLossGuard(self.path), DailyLossGuard(self.path))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda pair: self.evaluate(pair[0], pair[1], 10_000.0),
                zip(guards, (77, 88)),
            ))

        self.assertEqual(sum(result.allowed for result in results), 1)
        saved_id = json.loads(self.path.read_text(encoding="utf-8"))["account_id"]
        self.assertIn(saved_id, (77, 88))
        accepted_id = (77, 88)[next(i for i, result in enumerate(results) if result.allowed)]
        self.assertEqual(saved_id, accepted_id)

    def test_full_identity_persists_across_restart_and_rejects_server_or_mode_changes(self):
        guard = DailyLossGuard(self.path)
        first = guard.evaluate(10_000.0, 5.0, 10.0, 77, "Practice-A", 0)
        self.assertTrue(first.allowed)

        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["account_identity"],
            {"login": 77, "server": "Practice-A", "trade_mode": 0},
        )
        self.assertTrue(
            DailyLossGuard(self.path)
            .evaluate(10_000.0, 5.0, 10.0, 77, "Practice-A", 0)
            .allowed
        )
        before = self.path.read_text(encoding="utf-8")

        for server, mode in (("Practice-B", 0), ("Practice-A", 1)):
            with self.subTest(server=server, mode=mode):
                result = DailyLossGuard(self.path).evaluate(
                    10_000.0, 5.0, 10.0, 77, server, mode
                )
                self.assertFalse(result.allowed)
                self.assertTrue(result.account_mismatch)
                self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_legacy_login_only_state_requires_explicit_full_identity_reset(self):
        self.path.write_text(json.dumps(self.saved_state()), encoding="utf-8")
        guard = DailyLossGuard(self.path)

        result = guard.evaluate(10_000.0, 5.0, 10.0, 77, "Practice-A", 0)
        self.assertFalse(result.allowed)
        self.assertTrue(result.account_mismatch)
        self.assertNotIn("account_identity", json.loads(self.path.read_text(encoding="utf-8")))

        guard.reset_overall_baseline(10_000.0, 77, "Practice-A", 0)
        rebound = guard.evaluate(10_000.0, 5.0, 10.0, 77, "Practice-A", 0)
        self.assertTrue(rebound.allowed)
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8"))["account_identity"],
            {"login": 77, "server": "Practice-A", "trade_mode": 0},
        )

    def test_cross_process_first_use_serializes_full_identity(self):
        if "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("requires a native fork-capable process runtime")
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(2)
        output = context.Queue()
        processes = [
            context.Process(
                target=_evaluate_in_process,
                args=(self.path, account_id, server, barrier, output),
            )
            for account_id, server in ((77, "Practice-A"), (88, "Practice-B"))
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=10)
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=2)

        self.assertTrue(all(process.exitcode == 0 for process in processes))
        results = [output.get(timeout=3) for _ in processes]
        self.assertEqual(sum(result[1] for result in results), 1)
        accepted_id = next(result[0] for result in results if result[1])
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["account_id"], accepted_id)
        self.assertEqual(saved["account_identity"]["login"], accepted_id)

    def test_lock_and_state_write_failures_raise_instead_of_allowing_entries(self):
        guard = DailyLossGuard(self.path)
        with mock.patch("pathlib.Path.open", side_effect=OSError("synthetic lock failure")):
            with self.assertRaisesRegex(RuntimeError, "Could not lock daily risk state"):
                guard.evaluate(10_000.0, 5.0, 10.0, 77, "Practice-A", 0)
        self.assertFalse(self.path.exists())

        with mock.patch("desk_runtime.os.fsync", side_effect=OSError("synthetic sync failure")):
            with self.assertRaisesRegex(RuntimeError, "Could not persist daily risk state"):
                guard.evaluate(10_000.0, 5.0, 10.0, 77, "Practice-A", 0)
        self.assertFalse(self.path.exists())

    def test_persisted_missing_or_invalid_baseline_is_not_guessed(self):
        for field, bad_value in (
            ("starting_equity", None),
            ("starting_equity", True),
            ("starting_equity", float("nan")),
            ("starting_equity", float("inf")),
            ("starting_equity", float("-inf")),
            ("overall_starting_equity", None),
            ("overall_starting_equity", False),
            ("overall_starting_equity", float("nan")),
            ("overall_starting_equity", float("inf")),
            ("overall_starting_equity", float("-inf")),
            ("date", None),
            ("date", "not-a-date"),
            ("date", 20261030),
            ("date", True),
        ):
            with self.subTest(field=field, bad_value=repr(bad_value)):
                state = self.saved_state(77)
                state[field] = bad_value
                self.path.write_text(json.dumps(state), encoding="utf-8")
                before = self.path.read_text(encoding="utf-8")
                result = self.evaluate(DailyLossGuard(self.path), 77, 10_000.0)
                self.assertFalse(result.allowed)
                self.assertFalse(result.account_mismatch)
                self.assertIn("refusing to guess", result.message)
                self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_missing_or_malformed_stop_flags_block_without_rewriting_or_clearing(self):
        for field, bad_value, include_field in (
            ("daily_stopped", None, False),
            ("daily_stopped", None, True),
            ("daily_stopped", 0, True),
            ("daily_stopped", "false", True),
            ("daily_stopped", 1, True),
            ("overall_stopped", None, False),
            ("overall_stopped", None, True),
            ("overall_stopped", 0, True),
            ("overall_stopped", "false", True),
            ("overall_stopped", 1, True),
        ):
            with self.subTest(field=field, bad_value=repr(bad_value), include=include_field):
                state = self.saved_state(77)
                state["daily_stopped"] = True
                state["overall_stopped"] = True
                if include_field:
                    state[field] = bad_value
                else:
                    state.pop(field)
                self.path.write_text(json.dumps(state), encoding="utf-8")
                before = self.path.read_text(encoding="utf-8")

                result = self.evaluate(DailyLossGuard(self.path), 77, 10_000.0)

                self.assertFalse(result.allowed)
                self.assertTrue(result.daily_stopped)
                self.assertTrue(result.overall_stopped)
                self.assertIn("refusing to guess or clear a stop", result.message)
                self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_future_date_never_clears_a_stop(self):
        state = self.saved_state()
        state["date"] = "2099-01-01"
        state["daily_stopped"] = True
        self.path.write_text(json.dumps(state), encoding="utf-8")
        before = self.path.read_text(encoding="utf-8")
        result = self.evaluate(DailyLossGuard(self.path))
        self.assertFalse(result.allowed)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_invalid_numeric_inputs_cannot_initialize_or_reset(self):
        guard = DailyLossGuard(self.path)
        for bad in (True, False, float("nan"), float("inf"), float("-inf"), 0):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    guard.evaluate(bad, 5.0, 10.0, 77)
                with self.assertRaises(ValueError):
                    guard.reset_overall_baseline(bad, 77)
                self.assertFalse(self.path.exists())
        for args in ((10000, True, 10), (10000, 5, True)):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    guard.evaluate(*args, 77)
                self.assertFalse(self.path.exists())

    def test_explicit_reset_rebinds_legacy_identity_and_resets_daily_baseline(self):
        state = self.saved_state()
        state.pop("account_id")
        self.path.write_text(json.dumps(state), encoding="utf-8")
        guard = DailyLossGuard(self.path)
        self.assertFalse(self.evaluate(guard, 88, 8_500.0).allowed)

        guard.reset_overall_baseline(8_500.0, 88)
        result = self.evaluate(guard, 88, 8_500.0)

        self.assertTrue(result.allowed)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["account_id"], 88)
        self.assertEqual(saved["starting_equity"], 8_500.0)
        self.assertEqual(saved["overall_starting_equity"], 8_500.0)

    def test_explicit_reset_requires_verified_account_login(self):
        guard = DailyLossGuard(self.path)
        for invalid_id in (None, 0, True, 77.0, "77"):
            with self.subTest(account_id=repr(invalid_id)):
                with self.assertRaisesRegex(ValueError, "verified positive MT5 account login"):
                    guard.reset_overall_baseline(10_000.0, invalid_id)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
