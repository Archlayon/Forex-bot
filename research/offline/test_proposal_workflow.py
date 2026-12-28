"""End-to-end regression tests using synthetic bars only; never evaluate holdout."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import proposal_workflow as workflow
import research_engine as engine
from ai_proposals import ProposalError, ProposalLimits
from proposal_workflow import run_proposal_workflow
from research_controller import SearchSpace


def synthetic_bars(n=120, *, holdout_sentinel=False, validation_sentinel=False):
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    result = []
    for i in range(n):
        close = 1.1 + 0.002 * ((i % 16) / 8 - 1)
        if validation_sentinel and 72 <= i < 96:
            close = 98765.4321
        if holdout_sentinel and i >= 96:
            close = 98765.4321
        result.append(
            engine.Bar(
                start + timedelta(hours=i),
                close,
                close + 0.0005,
                close - 0.0005,
                close,
                0.0001,
            )
        )
    return tuple(result)


class StubProvider:
    def __init__(self, response):
        self.response = response
        self.request = None
        self.budgets = None

    def generate(self, request_json, *, timeout_seconds, max_stdout_bytes):
        self.request = json.loads(request_json.decode("utf-8"))
        self.budgets = (timeout_seconds, max_stdout_bytes)
        return self.response


class BrokenProvider:
    def __init__(self):
        self.calls = 0

    def generate(self, request_json, *, timeout_seconds, max_stdout_bytes):
        self.calls += 1
        raise OSError("provider unavailable")


class ProposalWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.space = SearchSpace((2,), (5,), (False,), max_candidates=10)

    def tearDown(self):
        self.temp.cleanup()

    def test_provider_data_is_development_only_and_proposals_expand_controller_grid(
        self,
    ):
        provider = StubProvider(
            b'{"proposals":[{"fast_period":3,"slow_period":6,"allow_short":false}]}'
        )
        with mock.patch(
            "research_controller.ResearchController.evaluate_final_holdout",
            side_effect=AssertionError("holdout must not be evaluated"),
        ) as holdout:
            result = run_proposal_workflow(
                synthetic_bars(holdout_sentinel=True),
                self.root / "final.sqlite3",
                provider=provider,
                allow_trusted_external_process=True,
                limits=ProposalLimits(
                    max_proposals=2, timeout_seconds=1.25, max_stdout_bytes=512
                ),
                search_space=self.space,
            )
        holdout.assert_not_called()
        self.assertEqual(
            result.proposals,
            ({"fast_period": 3, "slow_period": 6, "allow_short": False},),
        )
        self.assertEqual(result.baseline_candidate_count, 1)
        self.assertEqual(result.final_candidate_count, 4)
        self.assertEqual(result.search_report["candidate_count"], 4)
        self.assertLessEqual(
            result.total_candidate_evaluations, result.candidate_evaluation_budget
        )
        self.assertEqual(
            result.total_candidate_evaluations,
            result.baseline_candidate_count + result.final_candidate_count,
        )
        self.assertEqual(result.development_summary.bars_tested, 72)
        receipt_path = Path(result.proposal_receipt_path)
        self.assertTrue(receipt_path.is_file())
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["status"], "complete")
        self.assertEqual(receipt["proposals"], [dict(result.proposals[0])])
        self.assertEqual(receipt["receipt_sha256"], result.proposal_receipt_sha256)
        self.assertEqual(
            receipt["provider_identity"]["strength"],
            "class_only; exact provider implementation/configuration is not introspected",
        )
        receipt_text = receipt_path.read_text().lower()
        self.assertNotIn("98765.4321", receipt_text)
        self.assertNotIn("timestamp", receipt_text)
        self.assertEqual(provider.budgets, (1.25, 512))
        self.assertEqual(
            set(provider.request),
            {
                "protocol",
                "task",
                "development_summary",
                "parameter_bounds",
                "max_proposals",
                "output_schema",
                "metric_semantics",
            },
        )
        self.assertIn(
            "not unique market bars",
            provider.request["metric_semantics"]["bars_tested"],
        )
        self.assertIn(
            "not one combined equity path",
            provider.request["metric_semantics"]["max_drawdown"],
        )
        self.assertEqual(result.summary_semantics, provider.request["metric_semantics"])
        self.assertEqual(
            set(provider.request["development_summary"]),
            {
                "bars_tested",
                "trade_count",
                "final_equity",
                "max_drawdown",
                "max_drawdown_fraction",
            },
        )
        serialized = json.dumps(provider.request).lower()
        self.assertNotIn("timestamp", serialized)
        self.assertNotIn("98765.4321", serialized)
        self.assertNotIn('"code":', serialized)
        self.assertIn("NOT OS sandboxed", result.provider_notice)
        self.assertFalse(result.holdout_evaluated)

        # Same ledger resumes from the exact durable proposal result, without
        # invoking even a same-class provider again.
        resumed_provider = StubProvider(b'{"proposals":[]}')
        resumed = run_proposal_workflow(
            synthetic_bars(holdout_sentinel=True),
            self.root / "final.sqlite3",
            provider=resumed_provider,
            allow_trusted_external_process=True,
            limits=ProposalLimits(
                max_proposals=2, timeout_seconds=1.25, max_stdout_bytes=512
            ),
            search_space=self.space,
        )
        self.assertIsNone(resumed_provider.request)
        self.assertEqual(resumed.proposals, result.proposals)
        self.assertEqual(
            resumed.proposal_receipt_sha256, result.proposal_receipt_sha256
        )

    def test_summary_uses_training_rows_only_and_aggregates_candidate_windows(self):
        fake = {
            "results": [
                {
                    "windows": [
                        {
                            "role": "training_data",
                            "bars": 8,
                            "trades": 1,
                            "final_equity": 100.0,
                            "max_drawdown": 3.0,
                            "max_drawdown_fraction": 0.03,
                        },
                        {
                            "role": "training_data",
                            "bars": 10,
                            "trades": 2,
                            "final_equity": 200.0,
                            "max_drawdown": 8.0,
                            "max_drawdown_fraction": 0.20,
                        },
                        {
                            "role": "selection_data",
                            "bars": 999,
                            "trades": 999,
                            "final_equity": 99999.0,
                            "max_drawdown": 999.0,
                            "max_drawdown_fraction": 0.99,
                        },
                    ]
                }
            ]
        }
        summary = workflow._summary_from_development(fake)
        self.assertEqual(summary.bars_tested, 18)
        self.assertEqual(summary.trade_count, 3)
        self.assertEqual(summary.final_equity, 150.0)
        self.assertEqual(summary.max_drawdown, 8.0)
        self.assertEqual(summary.max_drawdown_fraction, 0.20)

    def test_validation_and_holdout_sentinels_do_not_leak_into_proposal_summary(self):
        normal = StubProvider(
            b'{"proposals":[{"fast_period":3,"slow_period":6,"allow_short":false}]}'
        )
        altered = StubProvider(
            b'{"proposals":[{"fast_period":3,"slow_period":6,"allow_short":false}]}'
        )
        run_proposal_workflow(
            synthetic_bars(),
            self.root / "normal.sqlite3",
            provider=normal,
            allow_trusted_external_process=True,
            search_space=self.space,
        )
        run_proposal_workflow(
            synthetic_bars(validation_sentinel=True, holdout_sentinel=True),
            self.root / "altered.sqlite3",
            provider=altered,
            allow_trusted_external_process=True,
            search_space=self.space,
        )
        self.assertEqual(
            normal.request["development_summary"],
            altered.request["development_summary"],
        )
        self.assertNotIn("98765.4321", json.dumps(altered.request))
        self.assertEqual(altered.request["development_summary"]["bars_tested"], 72)

    def test_external_provider_requires_explicit_opt_in_before_any_work(self):
        provider = StubProvider(b'{"proposals":[]}')
        with self.assertRaisesRegex(PermissionError, "explicit opt-in"):
            run_proposal_workflow(
                synthetic_bars(),
                self.root / "should-not-exist.sqlite3",
                provider=provider,
                search_space=self.space,
            )
        self.assertIsNone(provider.request)
        self.assertFalse((self.root / "should-not-exist.sqlite3").exists())

    def test_provider_failure_stops_before_durable_controller_creation_and_blocks_retry(
        self,
    ):
        target = self.root / "provider-error.sqlite3"
        provider = BrokenProvider()
        with self.assertRaisesRegex(ProposalError, "provider failed"):
            run_proposal_workflow(
                synthetic_bars(),
                target,
                provider=provider,
                allow_trusted_external_process=True,
                search_space=self.space,
            )
        self.assertFalse(target.exists())
        self.assertEqual(provider.calls, 1)
        with self.assertRaisesRegex(
            RuntimeError, "incomplete.*refusing provider retry"
        ):
            run_proposal_workflow(
                synthetic_bars(),
                target,
                provider=provider,
                allow_trusted_external_process=True,
                search_space=self.space,
            )
        self.assertEqual(provider.calls, 1)

    def test_proposal_count_cap_fails_closed_before_durable_search(self):
        provider = StubProvider(
            b'{"proposals":['
            b'{"fast_period":3,"slow_period":6,"allow_short":false},'
            b'{"fast_period":4,"slow_period":7,"allow_short":false}]}'
        )
        target = self.root / "too-many.sqlite3"
        with self.assertRaisesRegex(ProposalError, "count outside"):
            run_proposal_workflow(
                synthetic_bars(),
                target,
                provider=provider,
                allow_trusted_external_process=True,
                limits=ProposalLimits(max_proposals=1),
                search_space=self.space,
            )
        self.assertFalse(target.exists())

    def test_expansion_candidate_budget_is_hard_and_fail_closed(self):
        provider = StubProvider(
            b'{"proposals":[{"fast_period":3,"slow_period":6,"allow_short":false}]}'
        )
        tight_space = SearchSpace((2,), (5,), (False,), max_candidates=2)
        target = self.root / "over-budget.sqlite3"
        with self.assertRaisesRegex(RuntimeError, "candidate budget"):
            run_proposal_workflow(
                synthetic_bars(),
                target,
                provider=provider,
                allow_trusted_external_process=True,
                search_space=tight_space,
            )
        self.assertFalse(target.exists())

    def test_deterministic_fallback_runs_without_provider_and_is_repeatable(self):
        target_a, target_b = (
            self.root / "fallback-a.sqlite3",
            self.root / "fallback-b.sqlite3",
        )
        first = run_proposal_workflow(
            synthetic_bars(), target_a, search_space=self.space
        )
        second = run_proposal_workflow(
            synthetic_bars(), target_b, search_space=self.space
        )
        self.assertEqual(first.proposals, second.proposals)
        self.assertEqual(first.proposal_source, "deterministic_fallback")
        self.assertEqual(
            first.provider_notice,
            "Deterministic provider-free fallback; no external process was invoked.",
        )
        self.assertEqual(
            first.search_report["candidate_count"],
            second.search_report["candidate_count"],
        )
        self.assertFalse(first.holdout_evaluated)

    def test_invalid_allow_short_is_rejected_against_finite_search_protocol(self):
        provider = StubProvider(
            b'{"proposals":[{"fast_period":3,"slow_period":6,"allow_short":true}]}'
        )
        target = self.root / "invalid-short.sqlite3"
        with self.assertRaisesRegex(RuntimeError, "finite search protocol"):
            run_proposal_workflow(
                synthetic_bars(),
                target,
                provider=provider,
                allow_trusted_external_process=True,
                search_space=self.space,
            )
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
