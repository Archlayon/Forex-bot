"""Offline safety tests for the bounded research worker.

Everything runs against a ``tempfile.TemporaryDirectory``; the worker never
touches real MT5 data, the live config, or the project source tree.
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from desk_research_worker import (
    SAFE_PARAMETER_BOUNDS,
    ResearchWorker,
    build_candidate_parameters,
    compute_proposal_id,
)


def good_outcomes():
    # 40 trades -> real analyze_evidence() yields verdict "supported" and
    # clears every statistical gate (n>=30, expectancy>0, CI low>0, p<0.05,
    # ruin probability 0.0).  Verified against desk_evidence directly.
    return [0.5 if i % 4 else -0.3 for i in range(40)]


class ResearchWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.proposals_dir = self.root / "proposals"
        self.config_path = self.root / "desk_config.json"
        self.worker = ResearchWorker(
            self.proposals_dir, config_path=self.config_path
        )
        # Injectable, monotonic clock -> deterministic, distinct created_at.
        self._tick = 0

        def clock():
            self._tick += 1
            return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(
                microseconds=self._tick
            )

        self.worker.clock = clock

    # -- helpers ------------------------------------------------------------ #

    def good_params(self):
        return {
            "fast_period": 8.0,
            "slow_period": 25.0,
            "atr_period": 14.0,
            "stop_atr_multiplier": 1.0,
            "reward_risk": 2.0,
            "risk_percent": 0.5,
        }

    def write_config(self, data):
        self.config_path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        return self.config_path.read_bytes()

    def propose(self, *, rationale="baseline tweak", params=None, worker=None):
        worker = worker or self.worker
        return worker.propose(
            strategy_id="mtf_sma_baseline",
            parameters=params if params is not None else self.good_params(),
            rationale=rationale,
        )

    def approved(self, *, worker=None):
        worker = worker or self.worker
        p = self.propose(rationale="approval path", worker=worker)
        worker.validate(p.proposal_id, good_outcomes())
        return worker.approve(p.proposal_id, approver="risk.owner")

    # -- sandbox boundary --------------------------------------------------- #

    def test_unknown_param_rejection(self):
        params = self.good_params()
        params["leverage"] = 100.0  # NOT whitelisted -> hard rejection
        with self.assertRaises(ValueError) as ctx:
            self.propose(params=params)
        self.assertIn("Unknown parameter", str(ctx.exception))
        self.assertEqual(self.worker.list_proposals(), ())

    def test_out_of_bounds_and_nonfinite_rejection(self):
        bad_cases = [
            {"fast_period": 3.0},          # below 4
            {"slow_period": 81.0},         # above 80
            {"stop_atr_multiplier": 3.5},  # above 3.0
            {"risk_percent": 0.0},         # below 0.05
            {"reward_risk": float("nan")},
            {"atr_period": float("inf")},
            {"atr_period": "14"},          # non-numeric
        ]
        for override in bad_cases:
            params = self.good_params()
            params.update(override)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    self.propose(params=params)
        self.assertEqual(self.worker.list_proposals(), ())

    def test_fast_ge_slow_rejection(self):
        params = self.good_params()
        params["fast_period"] = 20.0
        params["slow_period"] = 15.0
        with self.assertRaises(ValueError) as ctx:
            self.propose(params=params)
        self.assertIn("fast_period must be < slow_period", str(ctx.exception))

        # Relationship is checked against the EFFECTIVE config too: lowering
        # slow in the live config while omitting it from the proposal.
        self.write_config({"fast_period": 9, "slow_period": 15})
        with self.assertRaises(ValueError):
            self.worker.propose(
                strategy_id="mtf_sma_baseline",
                parameters={"fast_period": 18.0},  # effective slow = 15
                rationale="partial override",
            )

    # -- content addressing / config hash ----------------------------------- #

    def test_deterministic_content_addressed_id(self):
        args = (
            "strategy_x",
            {"fast_period": 8.0, "slow_period": 25.0},
            "why",
            "parent-hash",
            "2026-01-01T00:00:00+00:00",
        )
        a = compute_proposal_id(*args)
        b = compute_proposal_id(*args)
        self.assertEqual(a, b)
        self.assertEqual(len(a), 16)
        self.assertTrue(all(c in "0123456789abcdef" for c in a))
        changed = compute_proposal_id(
            args[0], args[1], "different rationale", args[3], args[4]
        )
        self.assertNotEqual(a, changed)

        p = self.propose()
        recomputed = compute_proposal_id(
            p.strategy_id,
            p.parameters,
            p.rationale,
            p.parent_config_hash,
            p.created_at,
        )
        self.assertEqual(p.proposal_id, recomputed)
        # created_at is timezone-aware UTC ISO-8601.
        parsed = datetime.fromisoformat(p.created_at)
        self.assertIsNotNone(parsed.tzinfo)
        self.assertEqual(parsed.utcoffset(), timedelta(0))

    def test_parent_hash_stability_no_config_mutation(self):
        original = self.write_config(
            {
                "fast_period": 9,
                "slow_period": 30,
                "atr_period": 14,
                "stop_atr_multiplier": 1.0,
                "reward_risk": 2.0,
                "risk_percent": 0.5,
            }
        )
        p1 = self.propose(rationale="first")
        p2 = self.propose(rationale="second")
        self.assertNotEqual(p1.proposal_id, p2.proposal_id)
        self.assertEqual(p1.parent_config_hash, p2.parent_config_hash)
        expected = hashlib.sha256(
            json.dumps(self.worker.current_config(), sort_keys=True).encode("utf-8")
        ).hexdigest()
        self.assertEqual(p1.parent_config_hash, expected)
        # Proposals never mutate the live config.
        self.assertEqual(self.config_path.read_bytes(), original)

    def test_current_config_merges_and_ignores_unknown_keys(self):
        self.write_config(
            {
                "fast_period": 9,          # valid override
                "slow_period": 200,        # out of bounds -> fallback
                "reward_risk": 3.0,        # valid override
                "unknown_key": "ignored",  # unknown -> ignored, no exception
                "evil": 1,
            }
        )
        config = self.worker.current_config()
        self.assertEqual(set(config), set(SAFE_PARAMETER_BOUNDS))
        self.assertNotIn("unknown_key", config)
        self.assertNotIn("evil", config)
        self.assertEqual(config["fast_period"], 9.0)
        self.assertEqual(config["reward_risk"], 3.0)
        self.assertEqual(config["slow_period"], 25.0)  # frozen default
        self.assertLess(config["fast_period"], config["slow_period"])

    # -- validation --------------------------------------------------------- #

    def test_validate_pass_real_evidence(self):
        p = self.propose()
        result = self.worker.validate(p.proposal_id, good_outcomes())
        self.assertTrue(result.passed)
        self.assertEqual(result.verdict, "validated")
        self.assertTrue(result.reasons)
        self.assertEqual(result.evidence.get("verdict"), "supported")

        stored = self.worker.list_proposals()[0]
        self.assertEqual(stored.status, "validated")
        self.assertIsInstance(stored.evidence, dict)
        self.assertIn("verdict", stored.evidence)

        # Validation is a one-shot transition from 'proposed'.
        with self.assertRaises(RuntimeError):
            self.worker.validate(p.proposal_id, good_outcomes())

    def test_validate_reject_real_evidence_insufficient(self):
        p = self.propose()
        result = self.worker.validate(p.proposal_id, [0.1, -0.1, 0.2, -0.2, 0.05])
        self.assertFalse(result.passed)
        self.assertEqual(result.verdict, "rejected")
        self.assertTrue(any("trades" in r for r in result.reasons))
        self.assertEqual(result.evidence.get("verdict"), "insufficient")
        stored = self.worker.list_proposals()[0]
        self.assertEqual(stored.status, "rejected")

    def test_injected_evidence_pass_and_reject(self):
        def passing(outcomes, *, trials):
            return {
                "trades": 40, "net_r": 12.0, "expectancy_r": 0.3,
                "win_rate": 75.0, "profit_factor": 5.0, "max_drawdown_r": 1.0,
                "sharpe": 0.9, "sortino": 1.2,
                "bootstrap_ci_low": 0.18, "bootstrap_ci_high": 0.42,
                "monte_carlo_ruin_probability": 0.0, "deflated_sharpe": 0.86,
                "p_value": 0.0001, "verdict": "edge",
                "reasons": ("ok",),
            }

        def failing(outcomes, *, trials):
            return {
                "trades": 10, "net_r": -1.0, "expectancy_r": -0.1,
                "win_rate": 40.0, "profit_factor": 0.5, "max_drawdown_r": 5.0,
                "sharpe": None, "sortino": None,
                "bootstrap_ci_low": -0.3, "bootstrap_ci_high": 0.1,
                "monte_carlo_ruin_probability": 0.5, "deflated_sharpe": None,
                "p_value": 0.9, "verdict": "reject",
                "reasons": ("bad",),
            }

        self.worker.evidence_fn = passing
        p_pass = self.propose(rationale="inject pass")
        r_pass = self.worker.validate(p_pass.proposal_id, [0.1])
        self.assertTrue(r_pass.passed)
        self.assertEqual(r_pass.verdict, "validated")

        self.worker.evidence_fn = failing
        p_fail = self.propose(rationale="inject fail")
        r_fail = self.worker.validate(p_fail.proposal_id, [0.1])
        self.assertFalse(r_fail.passed)
        self.assertEqual(r_fail.verdict, "rejected")
        # Every failing gate should be named explicitly.
        joined = " ".join(r_fail.reasons)
        for token in ("verdict", "expectancy_r", "trades", "bootstrap_ci_low",
                      "p_value", "monte_carlo_ruin_probability"):
            self.assertIn(token, joined)

    # -- approval ----------------------------------------------------------- #

    def test_approve_requires_validation(self):
        p = self.propose()
        with self.assertRaises(RuntimeError):
            self.worker.approve(p.proposal_id, approver="alice")
        with self.assertRaises(ValueError):
            self.worker.approve(p.proposal_id, approver="   ")

    def test_rejected_cannot_be_approved(self):
        p = self.propose()
        self.worker.validate(p.proposal_id, [0.1, -0.1, 0.2, -0.2, 0.05])
        with self.assertRaises(RuntimeError):
            self.worker.approve(p.proposal_id, approver="alice")
        self.assertEqual(self.worker.list_proposals()[0].status, "rejected")

    def test_approve_records_approval_no_config_write(self):
        original = self.write_config(
            {"fast_period": 9, "slow_period": 30, "unknown_key": 7}
        )
        p = self.propose(rationale="approval")
        self.worker.validate(p.proposal_id, good_outcomes())
        approved = self.worker.approve(p.proposal_id, approver="  alice  ")
        self.assertEqual(approved.status, "approved")
        self.assertEqual(approved.approved_by, "alice")
        self.assertIsNotNone(approved.approved_at)
        self.assertIsNotNone(datetime.fromisoformat(approved.approved_at).tzinfo)
        self.assertEqual(self.config_path.read_bytes(), original)

    # -- promotion manifest ------------------------------------------------- #

    def test_promotion_manifest_refuses_unapproved(self):
        p1 = self.propose(rationale="only proposed")
        with self.assertRaises(RuntimeError):
            self.worker.promotion_manifest(p1.proposal_id)

        p2 = self.propose(rationale="validated but not approved")
        self.worker.validate(p2.proposal_id, good_outcomes())
        with self.assertRaises(RuntimeError):
            self.worker.promotion_manifest(p2.proposal_id)

    def test_promotion_manifest_never_writes_config(self):
        original = self.write_config(
            {"fast_period": 9, "slow_period": 30, "atr_period": 14,
             "stop_atr_multiplier": 1.0, "reward_risk": 2.0,
             "risk_percent": 0.5}
        )
        approved = self.approved()
        manifest = self.worker.promotion_manifest(approved.proposal_id)
        self.assertEqual(self.config_path.read_bytes(), original)

        self.assertTrue(manifest["requires_human_review"] is True)
        self.assertFalse(manifest["auto_promotion"])
        self.assertIsInstance(manifest["steps"], list)
        self.assertTrue(manifest["steps"])
        self.assertEqual(manifest["proposal_id"], approved.proposal_id)
        self.assertEqual(manifest["strategy_id"], approved.strategy_id)
        self.assertEqual(manifest["approved_by"], "risk.owner")
        self.assertEqual(manifest["config_path"], str(self.config_path))
        self.assertIn("parameter_diff", manifest)
        self.assertIn("evidence_verdict", manifest)
        self.assertIn("fast_period", manifest["parameter_diff"])

    # -- listing / malformed tolerance / candidate grid --------------------- #

    def test_list_filter_and_malformed_tolerance(self):
        p1 = self.propose(rationale="one")            # proposed
        p2 = self.propose(rationale="two")            # -> validated
        self.worker.validate(p2.proposal_id, good_outcomes())
        p3 = self.propose(rationale="three")          # -> approved
        self.worker.validate(p3.proposal_id, good_outcomes())
        self.worker.approve(p3.proposal_id, approver="alice")

        # Malformed / unexpected JSON files must be skipped, never raise.
        (self.proposals_dir / "broken.json").write_text("{{{not json", encoding="utf-8")
        (self.proposals_dir / "missing.json").write_text("{}", encoding="utf-8")
        (self.proposals_dir / "array.json").write_text("[1, 2, 3]", encoding="utf-8")

        all_proposals = self.worker.list_proposals()
        self.assertEqual(len(all_proposals), 3)
        self.assertEqual(
            [p.created_at for p in all_proposals],
            sorted(p.created_at for p in all_proposals),
        )
        self.assertEqual(len(self.worker.list_proposals(status="proposed")), 1)
        self.assertEqual(len(self.worker.list_proposals(status="validated")), 1)
        self.assertEqual(len(self.worker.list_proposals(status="approved")), 1)
        self.assertEqual(len(self.worker.list_proposals(status="rejected")), 0)
        self.assertEqual(
            {p.proposal_id for p in all_proposals},
            {p1.proposal_id, p2.proposal_id, p3.proposal_id},
        )

    def test_build_candidate_parameters_all_valid(self):
        candidates = build_candidate_parameters(self.good_params())
        self.assertGreaterEqual(len(candidates), 6)
        self.assertLessEqual(len(candidates), 10)
        self.assertEqual(candidates, build_candidate_parameters(self.good_params()))

        # Extra / unknown keys in the base are ignored; a partial base is fine.
        partial = build_candidate_parameters(
            {"fast_period": 6.0, "unknown_knob": 999.0}
        )
        for candidate in tuple(candidates) + partial:
            self.assertEqual(set(candidate), set(SAFE_PARAMETER_BOUNDS))
            for key, value in candidate.items():
                low, high = SAFE_PARAMETER_BOUNDS[key]
                self.assertTrue(math.isfinite(value))
                self.assertGreaterEqual(value, low)
                self.assertLessEqual(value, high)
            self.assertLess(candidate["fast_period"], candidate["slow_period"])


if __name__ == "__main__":
    unittest.main()
