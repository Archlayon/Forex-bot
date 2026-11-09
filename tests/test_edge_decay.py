"""Offline tests for the realized edge-decay monitor and its human-gated CLI.

No MT5, no network, no Tkinter, no real user-data directory: every state
file lives in a TemporaryDirectory.
"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import run_edge_decay
from desk_edge_decay import (
    ENFORCE_MODE,
    REVIEW_MODE,
    STATUS_DECAYED,
    STATUS_HEALTHY,
    STATUS_INSUFFICIENT,
    STATUS_WATCH,
    EdgeDecayMonitor,
    EdgeThresholds,
    TradeOutcome,
    assess_edge,
    edge_outcomes,
    format_edge_report,
    normalize_mode,
)


def _row(pnl: float, net_r: float | None = None, *, closed_at: int = 100):
    return SimpleNamespace(
        net_pnl=pnl,
        actual_net_r=net_r,
        closed_at=closed_at,
        symbol="EURUSD",
    )


def _healthy(count: int = 15) -> tuple[TradeOutcome, ...]:
    # 2 wins per loss; expectancy +1R, net PnL positive.
    return tuple(
        TradeOutcome(net_pnl=2.0 if i % 3 else -1.0,
                     net_r=2.0 if i % 3 else -1.0)
        for i in range(count)
    )


def _decayed(count: int = 15) -> tuple[TradeOutcome, ...]:
    return tuple(TradeOutcome(net_pnl=-1.0, net_r=-1.0) for _ in range(count))


def _watch(count: int = 12) -> tuple[TradeOutcome, ...]:
    # Positive but thin expectancy: below the watch level, above zero.
    return tuple(TradeOutcome(net_pnl=0.1, net_r=0.1) for _ in range(count))


class ThresholdAndModeTests(unittest.TestCase):
    def test_normalize_mode_defaults_and_fail_closed_typos(self):
        self.assertEqual(normalize_mode("review"), REVIEW_MODE)
        self.assertEqual(normalize_mode(" REVIEW "), REVIEW_MODE)
        self.assertEqual(normalize_mode("off"), REVIEW_MODE)
        self.assertEqual(normalize_mode(None), ENFORCE_MODE)
        self.assertEqual(normalize_mode(""), ENFORCE_MODE)
        self.assertEqual(normalize_mode("enforce"), ENFORCE_MODE)
        # A typo must not silently downgrade a protection the operator asked for.
        self.assertEqual(normalize_mode("enforc"), ENFORCE_MODE)
        self.assertEqual(normalize_mode("nonsense"), ENFORCE_MODE)

    def test_threshold_validation_rejects_nonsense(self):
        with self.assertRaises(ValueError):
            EdgeThresholds(min_sample=1)
        with self.assertRaises(ValueError):
            EdgeThresholds(recent_window=200, baseline_window=100)
        with self.assertRaises(ValueError):
            EdgeThresholds(decay_win_rate=0.9, watch_win_rate=0.4)
        with self.assertRaises(ValueError):
            EdgeThresholds(consecutive_loss_limit=1)


class OutcomeNormalizationTests(unittest.TestCase):
    def test_edge_outcomes_preserves_scored_r_and_pnl(self):
        outcomes = edge_outcomes(
            [_row(2.0, 1.5, closed_at=42), _row(-1.0, None)]
        )
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[0].net_r, 1.5)
        self.assertEqual(outcomes[0].closed_at, 42)
        self.assertEqual(outcomes[0].symbol, "EURUSD")
        self.assertIsNone(outcomes[1].net_r)

    def test_edge_outcomes_discards_non_finite_and_bad_rows(self):
        outcomes = edge_outcomes(
            [
                _row(float("nan"), 0.2),
                _row(float("inf")),
                _row(1.0, float("nan")),
                _row("not-a-number"),
                _row(1.0, None),
            ]
        )
        self.assertEqual(len(outcomes), 2)
        # A non-finite R falls back to "unscored", it is never fabricated.
        self.assertIsNone(outcomes[0].net_r)
        self.assertIsNone(outcomes[1].net_r)

    def test_edge_outcomes_honours_limit(self):
        rows = [_row(1.0, 1.0) for _ in range(10)]
        self.assertEqual(len(edge_outcomes(rows, limit=3)), 3)
        self.assertEqual(len(edge_outcomes(rows, limit=0)), 0)


class AssessmentTests(unittest.TestCase):
    def test_thin_evidence_never_demotes(self):
        assessment = assess_edge(_decayed(5))
        self.assertEqual(assessment.status, STATUS_INSUFFICIENT)
        self.assertEqual(assessment.triggers, ())
        self.assertFalse(assessment.blocking)
        self.assertFalse(assessment.demoted)

    def test_healthy_edge_is_not_demoted(self):
        assessment = assess_edge(_healthy())
        self.assertEqual(assessment.status, STATUS_HEALTHY)
        self.assertGreater(assessment.recent.expectancy_r, 0)
        self.assertEqual(assessment.triggers, ())

    def test_negative_rolling_expectancy_demotes(self):
        assessment = assess_edge(_decayed())
        self.assertEqual(assessment.status, STATUS_DECAYED)
        self.assertTrue(any("expectancy" in t for t in assessment.triggers))
        self.assertTrue(any("win rate" in t for t in assessment.triggers))
        self.assertTrue(any("consecutive" in t for t in assessment.triggers))

    def test_baseline_drift_demotes_even_with_positive_recent_pnl(self):
        # 30 thin recent wins (+0.1R) after 70 strong older wins (+1R).
        outcomes = tuple(
            TradeOutcome(net_pnl=0.1, net_r=0.1) for _ in range(30)
        ) + tuple(
            TradeOutcome(net_pnl=1.0, net_r=1.0) for _ in range(70)
        )
        assessment = assess_edge(outcomes)
        self.assertEqual(assessment.status, STATUS_DECAYED)
        self.assertTrue(any("fell" in t for t in assessment.triggers))
        self.assertGreater(assessment.recent.net_pnl, 0)

    def test_losing_streak_demotes_with_otherwise_healthy_expectancy(self):
        newest = tuple(TradeOutcome(net_pnl=-0.5, net_r=-0.5) for _ in range(6))
        older = tuple(TradeOutcome(net_pnl=2.0, net_r=2.0) for _ in range(6))
        assessment = assess_edge(newest + older)
        self.assertEqual(assessment.status, STATUS_DECAYED)
        self.assertTrue(any("consecutive" in t for t in assessment.triggers))
        self.assertGreater(assessment.recent.expectancy_r, 0)

    def test_watch_status_is_informational_not_decayed(self):
        assessment = assess_edge(_watch())
        self.assertEqual(assessment.status, STATUS_WATCH)
        self.assertTrue(assessment.triggers)

    def test_pure_assessment_never_blocks_and_has_no_side_effects(self):
        assessment = assess_edge(_decayed())
        self.assertEqual(assessment.status, STATUS_DECAYED)
        self.assertFalse(assessment.blocking)
        self.assertFalse(assessment.blocks_new_entries)
        self.assertFalse(assessment.demoted)
        self.assertEqual(assessment.mode, REVIEW_MODE)

    def test_unscored_outcomes_still_drive_win_rate_evidence(self):
        outcomes = tuple(TradeOutcome(net_pnl=-1.0) for _ in range(15))
        assessment = assess_edge(outcomes)
        self.assertEqual(assessment.status, STATUS_DECAYED)
        self.assertIsNone(assessment.recent.expectancy_r)
        self.assertTrue(any("win rate" in t for t in assessment.triggers))

    def test_report_is_human_readable(self):
        text = format_edge_report(assess_edge(_decayed()))
        for token in ("EDGE-DECAY MONITOR", "Blocks entries", "Reason:", "--reset"):
            self.assertIn(token, text)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.path = self.root / "edge_decay_state.json"

    def test_review_mode_latches_but_never_blocks(self):
        monitor = EdgeDecayMonitor(self.path, mode=REVIEW_MODE)
        assessment = monitor.assess(_decayed())
        self.assertTrue(assessment.demoted)
        self.assertFalse(assessment.blocking)
        self.assertEqual(assessment.mode, REVIEW_MODE)
        self.assertIn("review-only", assessment.reason)
        self.assertTrue(monitor.state.demoted, "latch is recorded for visibility")

    def test_enforce_mode_blocks_on_decay(self):
        monitor = EdgeDecayMonitor(self.path, mode=ENFORCE_MODE)
        assessment = monitor.assess(_decayed())
        self.assertEqual(assessment.mode, ENFORCE_MODE)
        self.assertTrue(assessment.blocking)
        self.assertTrue(assessment.manual_reset_required)
        self.assertTrue(self.path.exists())

    def test_demotion_is_sticky_across_recovery_and_restarts(self):
        first = EdgeDecayMonitor(self.path, mode=ENFORCE_MODE)
        self.assertTrue(first.assess(_decayed()).blocking)
        # Simulate a restart, then feed genuinely healthy outcomes.
        restarted = EdgeDecayMonitor(self.path, mode=ENFORCE_MODE)
        recovered = restarted.assess(_healthy())
        self.assertEqual(recovered.status, STATUS_HEALTHY)
        self.assertTrue(recovered.demoted)
        self.assertTrue(recovered.blocking)
        self.assertIn("human reset", recovered.reason.lower())

    def test_human_reset_is_required_and_recorded(self):
        monitor = EdgeDecayMonitor(self.path, mode=ENFORCE_MODE)
        monitor.assess(_decayed())
        with self.assertRaises(ValueError):
            monitor.reset(acknowledged_by="")
        with self.assertRaises(ValueError):
            monitor.reset(acknowledged_by="  ")
        state = monitor.reset(acknowledged_by="Risk Owner", now=1234)
        self.assertFalse(state.demoted)
        self.assertEqual(state.reset_by, "Risk Owner")
        self.assertEqual(state.reset_at, 1234)
        after = EdgeDecayMonitor(self.path, mode=ENFORCE_MODE).assess(_healthy())
        self.assertFalse(after.blocking)
        self.assertFalse(after.demoted)

    def test_reset_does_not_mask_a_currently_decayed_edge(self):
        monitor = EdgeDecayMonitor(self.path, mode=ENFORCE_MODE)
        monitor.assess(_decayed())
        monitor.reset(acknowledged_by="Risk Owner")
        # A human cleared the latch, but the very next assessment sees the
        # same bad outcomes and re-latches. No one-shot "reset to trade".
        relatched = monitor.assess(_decayed())
        self.assertTrue(relatched.blocking)

    def test_corrupt_state_file_fails_closed_in_enforce(self):
        self.path.write_text("{not json", encoding="utf-8")
        monitor = EdgeDecayMonitor(self.path, mode=ENFORCE_MODE)
        assessment = monitor.assess(_healthy())
        self.assertEqual(assessment.status, STATUS_DECAYED)
        self.assertTrue(assessment.blocking)
        self.assertTrue(assessment.manual_reset_required)

    def test_corrupt_state_file_does_not_block_in_review(self):
        self.path.write_text("{not json", encoding="utf-8")
        assessment = EdgeDecayMonitor(
            self.path, mode=REVIEW_MODE
        ).assess(_healthy())
        self.assertFalse(assessment.blocking)

    def test_in_memory_monitor_has_no_disk_side_effects(self):
        monitor = EdgeDecayMonitor(None, mode=ENFORCE_MODE)
        self.assertTrue(monitor.assess(_decayed()).blocking)
        monitor.reset(acknowledged_by="Risk Owner")
        self.assertFalse(monitor.assess(_healthy()).blocking)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_persisted_state_shape(self):
        EdgeDecayMonitor(self.path, mode=ENFORCE_MODE).assess(_decayed())
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], 1)
        self.assertTrue(data["demoted"])
        self.assertIn("Realized edge decay", data["demotion_reason"])


class CLITests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.state = self.root / "state.json"
        self.outcomes = self.root / "outcomes.json"

    def _run(self, *args):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            code = run_edge_decay.main(
                ["--state-path", str(self.state), *args]
            )
        return code, buffer.getvalue()

    def test_status_on_fresh_state_is_read_only_and_clean(self):
        code, output = self._run("--status")
        self.assertEqual(code, run_edge_decay.EXIT_OK)
        self.assertIn('"demoted": false', output)
        self.assertFalse(self.state.exists())

    def test_assess_with_outcomes_file_is_read_only(self):
        self.outcomes.write_text(json.dumps([-1.0] * 15), encoding="utf-8")
        code, output = self._run("--assess", "--outcomes-file", str(self.outcomes))
        self.assertEqual(code, run_edge_decay.EXIT_DECAYED)
        self.assertIn("DECAYED", output)
        self.assertFalse(self.state.exists(), "--assess must not write the latch")

    def test_assess_healthy_returns_zero(self):
        values = [2.0 if i % 3 else -1.0 for i in range(15)]
        self.outcomes.write_text(json.dumps(values), encoding="utf-8")
        code, output = self._run("--assess", "--outcomes-file", str(self.outcomes))
        self.assertEqual(code, run_edge_decay.EXIT_OK)
        self.assertIn("HEALTHY", output)

    def test_assess_accepts_object_outcomes_with_unscored_r(self):
        rows = [{"net_pnl": -1.0} for _ in range(15)]
        self.outcomes.write_text(json.dumps(rows), encoding="utf-8")
        code, output = self._run("--assess", "--outcomes-file", str(self.outcomes))
        self.assertEqual(code, run_edge_decay.EXIT_DECAYED)
        self.assertIn("n/a", output)

    def test_reset_requires_explicit_acknowledgement_and_name(self):
        with self.assertRaises(SystemExit):
            self._run("--reset")
        # --by alone is not enough; --i-understand is mandatory.
        with self.assertRaises(SystemExit):
            self._run("--reset", "--by", "Risk Owner")
        self.assertFalse(self.state.exists())

    def test_reset_clears_a_latched_demotion_and_is_persisted(self):
        EdgeDecayMonitor(self.state, mode=ENFORCE_MODE).assess(_decayed())
        code, output = self._run(
            "--reset", "--i-understand", "--by", "Risk Owner"
        )
        self.assertEqual(code, run_edge_decay.EXIT_OK)
        self.assertIn("Risk Owner", output)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertFalse(state["demoted"])
        self.assertEqual(state["reset_by"], "Risk Owner")

    def test_status_reports_a_latched_demotion_with_alert_exit_code(self):
        EdgeDecayMonitor(self.state, mode=ENFORCE_MODE).assess(_decayed())
        code, output = self._run("--status")
        self.assertEqual(code, run_edge_decay.EXIT_DECAYED)
        self.assertIn('"demoted": true', output)

    def test_bad_outcomes_file_returns_error_not_a_crash(self):
        self.outcomes.write_text('{"not": "an array"}', encoding="utf-8")
        code, output = self._run("--assess", "--outcomes-file", str(self.outcomes))
        self.assertEqual(code, run_edge_decay.EXIT_ERROR)
        self.assertIn("failed", output.lower())


if __name__ == "__main__":
    unittest.main()
