"""Standard-library regression tests: run with python -m unittest -v."""

import hashlib
import json
import sqlite3
import statistics
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import research_engine as engine
from research_controller import (
    Constraints,
    HoldoutAlreadyUsedError,
    LedgerMismatchError,
    NoFeasibleStrategyError,
    ResearchController,
    SearchSpace,
    parse_proposals,
)


def bars(n=120, flat=False):
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    result = []
    for i in range(n):
        close = 1.1 if flat else 1.1 + 0.002 * ((i % 16) / 8 - 1)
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


class ResearchControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def setup_controller(self, folder=None, data=None, **kwargs):
        path = self.root / (folder or "ledger.sqlite3")
        return ResearchController(
            data if data is not None else bars(),
            path,
            search_space=kwargs.pop(
                "search_space", SearchSpace((2,), (5,), (True,), max_candidates=10)
            ),
            constraints=kwargs.pop(
                "constraints",
                Constraints(min_total_trades=1, max_drawdown_fraction=1.0),
            ),
            **kwargs,
        )

    def test_resume_keeps_committed_trials_and_completes_missing(self):
        space = SearchSpace((2, 3), (5,), (True,), max_candidates=10)
        c1 = self.setup_controller(search_space=space)
        original = c1._trial(c1.candidates[0])
        c2 = self.setup_controller(search_space=space)
        resumed = c2.run_search()
        self.assertEqual(resumed["results"][0], original)
        self.assertEqual(len(resumed["results"]), 2)
        self.assertEqual(c2.report()["search"]["trials_completed"], 2)

    def test_development_and_stress_use_only_strictly_preceding_warmup(self):
        c = self.setup_controller()
        holdout_start = c.splits.holdout[0].timestamp
        with mock.patch.object(
            engine, "run_backtest", wraps=engine.run_backtest
        ) as run:
            result = c.run_search()
            c.freeze_best()
        # One candidate search plus two cost stresses; each scores only its own
        # development window and receives precisely that window's prior history.
        # Search, persisted-trial verification during freeze, and two stress replays.
        self.assertEqual(len(run.call_args_list), 4 * len(c.windows))
        for i, (name, window) in enumerate(c.windows):
            expected_prior = c._window_prior(c.candidates[0], name)
            self.assertEqual(
                len(expected_prior), result["results"][0]["windows"][i]["warmup_bars"]
            )
            self.assertEqual(
                result["results"][0]["windows"][i]["role"],
                "selection_data" if name.startswith("validation_") else "training_data",
            )
            for call in (
                run.call_args_list[i],
                run.call_args_list[len(c.windows) + i],
                run.call_args_list[2 * len(c.windows) + i],
            ):
                (scored,) = call.args[:1]
                prior = call.kwargs["prior_bars"]
                self.assertEqual(
                    tuple(b.timestamp for b in prior),
                    tuple(b.timestamp for b in expected_prior),
                )
                self.assertEqual(
                    tuple(b.timestamp for b in scored),
                    tuple(b.timestamp for b in window),
                )
                self.assertTrue(all(b.timestamp < scored[0].timestamp for b in prior))
                self.assertLess(max(b.timestamp for b in scored), holdout_start)
                self.assertTrue(all(b.timestamp < holdout_start for b in prior))
        report = c.report()
        self.assertEqual(
            report["provenance"]["validation_role"],
            "selection_data_not_independent_confirmation",
        )
        self.assertTrue(
            all(
                w["role"] == "selection_data"
                for w in report["provenance"]["development_windows"]
                if w["name"].startswith("validation_")
            )
        )

        with mock.patch.object(
            engine, "run_backtest", wraps=engine.run_backtest
        ) as run_holdout:
            holdout_result = c.evaluate_final_holdout()
        # Frozen integrity replays trial windows and both stresses before the
        # actual holdout backtest, which is the final call.
        self.assertEqual(len(run_holdout.call_args_list), 1 + 3 * len(c.windows))
        holdout_call = run_holdout.call_args_list[-1]
        self.assertEqual(
            tuple(b.timestamp for b in holdout_call.args[0]),
            tuple(b.timestamp for b in c.splits.holdout),
        )
        expected_holdout_prior = c._holdout_prior(
            engine.StrategyConfig(**holdout_result["strategy"])
        )
        self.assertEqual(
            tuple(b.timestamp for b in holdout_call.kwargs["prior_bars"]),
            tuple(b.timestamp for b in expected_holdout_prior),
        )
        self.assertTrue(
            all(
                b.timestamp < c.splits.holdout[0].timestamp
                for b in holdout_call.kwargs["prior_bars"]
            )
        )
        self.assertEqual(holdout_result["warmup_bars"], len(expected_holdout_prior))

    def test_holdout_consumed_once_across_controller_restart(self):
        c = self.setup_controller()
        c.run_search()
        frozen = c.freeze_best()
        result = c.evaluate_final_holdout()
        self.assertEqual(result["strategy"], frozen)
        self.assertTrue(c.report()["holdout"]["used"])
        restarted = self.setup_controller()
        self.assertEqual(restarted.report()["holdout"]["result"], result)
        with self.assertRaises(HoldoutAlreadyUsedError):
            restarted.evaluate_final_holdout()

    def test_repeated_reports_never_replay_completed_holdout(self):
        c = self.setup_controller()
        c.run_search()
        c.freeze_best()
        saved = c.evaluate_final_holdout()
        restarted = self.setup_controller()
        holdout_timestamps = tuple(b.timestamp for b in c.splits.holdout)
        original = engine.run_backtest
        development_calls = []

        def reject_holdout_replay(data, strategy, config, *, prior_bars=()):
            timestamps = tuple(b.timestamp for b in data)
            if timestamps == holdout_timestamps:
                raise AssertionError("report attempted to replay the consumed holdout")
            development_calls.append(timestamps)
            return original(data, strategy, config, prior_bars=prior_bars)

        with mock.patch.object(
            engine, "run_backtest", side_effect=reject_holdout_replay
        ) as run:
            first = c.report()
            second = c.report()
            after_restart = restarted.report()

        self.assertGreater(
            len(development_calls), 0
        )  # Development integrity checks remain allowed.
        self.assertEqual(run.call_count, len(development_calls))
        self.assertEqual(first["holdout"]["result"], saved)
        self.assertEqual(second["holdout"]["result"], saved)
        self.assertEqual(after_restart["holdout"]["result"], saved)

    def test_invalid_proposals_rejected_without_code_execution(self):
        space = SearchSpace((2,), (5,), (True,), max_candidates=5)
        good = json.dumps(
            [
                {
                    "family": "sma_crossover",
                    "fast_period": 2,
                    "slow_period": 5,
                    "allow_short": True,
                }
            ]
        )
        self.assertEqual(
            parse_proposals(good, space)[0], engine.StrategyConfig(2, 5, True)
        )
        malicious = json.dumps(
            [
                {
                    "family": "sma_crossover",
                    "fast_period": 2,
                    "slow_period": 5,
                    "allow_short": True,
                    "code": "print(1)",
                }
            ]
        )
        with self.assertRaises(ValueError):
            parse_proposals(malicious, space)
        outside = json.dumps(
            [
                {
                    "family": "sma_crossover",
                    "fast_period": 3,
                    "slow_period": 5,
                    "allow_short": True,
                }
            ]
        )
        with self.assertRaises(ValueError):
            parse_proposals(outside, space)

    def test_empty_data_and_zero_trade_search_fail_closed(self):
        with self.assertRaises(engine.DataValidationError):
            ResearchController([], self.root / "empty.sqlite3")
        controller = self.setup_controller(
            data=bars(flat=True),
            search_space=SearchSpace((2,), (5,), (False, True), max_candidates=10),
        )
        result = controller.run_search()
        self.assertTrue(
            all(x["total_trades"] == 0 and not x["feasible"] for x in result["results"])
        )
        with self.assertRaises(NoFeasibleStrategyError):
            controller.freeze_best()
        self.assertFalse(controller.report()["holdout"]["used"])

    def test_dataset_or_protocol_change_refuses_ledger_reuse(self):
        c = self.setup_controller()
        c.run_search()
        changed = list(bars())
        b = changed[-1]
        changed[-1] = engine.Bar(
            b.timestamp,
            b.open + 0.0002,
            b.high + 0.0002,
            b.low + 0.0002,
            b.close + 0.0002,
            b.spread,
        )
        with self.assertRaises(LedgerMismatchError):
            self.setup_controller(data=tuple(changed))
        with self.assertRaises(LedgerMismatchError):
            ResearchController(
                bars(),
                self.root / "ledger.sqlite3",
                backtest_config=engine.BacktestConfig(initial_equity=5000),
                search_space=SearchSpace((2,), (5,), (True,), max_candidates=10),
                constraints=Constraints(min_total_trades=1, max_drawdown_fraction=1.0),
            )

    def test_corrupted_persisted_result_hash_is_rejected(self):
        c = self.setup_controller()
        c._trial(c.candidates[0])
        with closing(sqlite3.connect(self.root / "ledger.sqlite3")) as db, db:
            db.execute("UPDATE trials SET result_json='{}'")
        restarted = self.setup_controller()
        with self.assertRaises(LedgerMismatchError):
            restarted.run_search()
        with self.assertRaises(LedgerMismatchError):
            restarted.report()

    def test_individually_tampered_trial_columns_fail_closed(self):
        for column, value in (
            (
                "strategy_json",
                '{"fast_period":99,"slow_period":100,"allow_short":true}',
            ),
            ("feasible", 0),
            ("score", 123.0),
        ):
            with self.subTest(column=column):
                path = self.root / f"tamper_{column}.sqlite3"
                c = self.setup_controller(path.name)
                c._trial(c.candidates[0])
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(f"UPDATE trials SET {column}=?", (value,))
                restarted = self.setup_controller(path.name)
                with self.assertRaises(LedgerMismatchError):
                    restarted.report()
                with self.assertRaises(LedgerMismatchError):
                    restarted.run_search()

    def test_trial_result_strategy_and_aggregates_are_checked_even_with_new_hash(self):
        c = self.setup_controller()
        c._trial(c.candidates[0])
        path = self.root / "ledger.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            row = db.execute("SELECT result_json FROM trials").fetchone()[0]
            result = json.loads(row)
            result["strategy"]["fast_period"] = 77
            forged = json.dumps(result, sort_keys=True, separators=(",", ":"))
            import hashlib

            db.execute(
                "UPDATE trials SET result_json=?,result_sha256=?",
                (forged, hashlib.sha256(forged.encode()).hexdigest()),
            )
        with self.assertRaises(LedgerMismatchError):
            self.setup_controller().report()

    def test_rehashed_trial_financial_fields_must_match_backtest_and_config(self):
        initial_equity = engine.BacktestConfig().initial_equity
        for field in ("net_pnl", "final_equity", "return_fraction"):
            with self.subTest(field=field):
                path = self.root / f"forged_{field}.sqlite3"
                c = self.setup_controller(path.name)
                c._trial(c.candidates[0])
                with closing(sqlite3.connect(path)) as db, db:
                    row = db.execute(
                        "SELECT candidate_id,result_json FROM trials"
                    ).fetchone()
                    result = json.loads(row[1])
                    window = result["windows"][0]
                    if field == "net_pnl":
                        window["net_pnl"] += 50.0
                        window["final_equity"] = initial_equity + window["net_pnl"]
                        window["return_fraction"] = window["net_pnl"] / initial_equity
                    elif field == "final_equity":
                        window["final_equity"] += 50.0
                        window["net_pnl"] = window["final_equity"] - initial_equity
                        window["return_fraction"] = window["net_pnl"] / initial_equity
                    else:
                        window["return_fraction"] += 0.01
                        window["net_pnl"] = window["return_fraction"] * initial_equity
                        window["final_equity"] = initial_equity + window["net_pnl"]
                    returns = [w["return_fraction"] for w in result["windows"]]
                    result["total_trades"] = sum(w["trades"] for w in result["windows"])
                    result["worst_window_drawdown_fraction"] = max(
                        w["max_drawdown_fraction"] for w in result["windows"]
                    )
                    result["profitable_windows"] = sum(
                        w["net_pnl"] > 0 for w in result["windows"]
                    )
                    result["mean_window_return_fraction"] = statistics.fmean(returns)
                    result["median_window_return_fraction"] = statistics.median(returns)
                    result["rank_score"] = result["median_window_return_fraction"]
                    result["feasible"] = (
                        result["total_trades"] >= c.constraints.min_total_trades
                        and result["worst_window_drawdown_fraction"]
                        <= c.constraints.max_drawdown_fraction
                        and result["profitable_windows"]
                        >= c.constraints.min_profitable_windows
                    )
                    forged = json.dumps(result, sort_keys=True, separators=(",", ":"))
                    db.execute(
                        "UPDATE trials SET result_json=?,result_sha256=?,feasible=?,score=? WHERE candidate_id=?",
                        (
                            forged,
                            hashlib.sha256(forged.encode()).hexdigest(),
                            int(result["feasible"]),
                            result["rank_score"],
                            row[0],
                        ),
                    )
                with self.assertRaises(LedgerMismatchError):
                    self.setup_controller(path.name).report()

    def test_rehashed_holdout_accounting_must_match_configured_backtest(self):
        c = self.setup_controller()
        c.run_search()
        c.freeze_best()
        c.evaluate_final_holdout()
        with closing(sqlite3.connect(self.root / "ledger.sqlite3")) as db, db:
            row = db.execute("SELECT result_json FROM holdout WHERE id=1").fetchone()
            result = json.loads(row[0])
            result["net_pnl"] += 50.0
            result["final_equity"] += 50.0
            result["return_fraction"] = (
                result["net_pnl"] / c.backtest_config.initial_equity
            )
            forged = json.dumps(result, sort_keys=True, separators=(",", ":"))
            db.execute(
                "UPDATE holdout SET result_json=?,result_sha256=? WHERE id=1",
                (forged, hashlib.sha256(forged.encode()).hexdigest()),
            )
        with self.assertRaises(LedgerMismatchError):
            self.setup_controller().report()

    def test_frozen_strategy_score_and_stress_are_rechecked(self):
        c = self.setup_controller()
        c.run_search()
        c.freeze_best()
        with closing(sqlite3.connect(self.root / "ledger.sqlite3")) as db, db:
            db.execute("UPDATE frozen SET development_score=development_score+0.5")
        with self.assertRaises(LedgerMismatchError):
            self.setup_controller().freeze_best()
        with self.assertRaises(LedgerMismatchError):
            self.setup_controller().evaluate_final_holdout()

    def test_failed_holdout_evaluation_is_durably_consumed(self):
        c = self.setup_controller()
        c.run_search()
        c.freeze_best()
        original = engine.run_backtest

        def fail_only_on_holdout(data, strategy, config, *, prior_bars=()):
            if len(data) == len(c.splits.holdout):
                raise RuntimeError("simulated evaluator crash")
            return original(data, strategy, config, prior_bars=prior_bars)

        with mock.patch.object(
            engine, "run_backtest", side_effect=fail_only_on_holdout
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated evaluator crash"):
                c.evaluate_final_holdout()
        restarted = self.setup_controller()
        self.assertEqual(restarted.report()["status"], "holdout_attempted")
        self.assertTrue(restarted.report()["holdout"]["used"])
        with self.assertRaises(HoldoutAlreadyUsedError):
            restarted.evaluate_final_holdout()
        with closing(sqlite3.connect(self.root / "ledger.sqlite3")) as db, db:
            self.assertEqual(
                db.execute("SELECT status,result_json FROM holdout").fetchone(),
                ("attempted", None),
            )

    def test_concurrent_holdout_controllers_cannot_evaluate_twice(self):
        first = self.setup_controller()
        first.run_search()
        first.freeze_best()
        second = self.setup_controller()
        original = engine.run_backtest
        entered = threading.Event()
        release = threading.Event()
        outcomes = []

        def paused(data, strategy, config, *, prior_bars=()):
            if len(data) == len(first.splits.holdout):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test synchronization timeout")
            return original(data, strategy, config, prior_bars=prior_bars)

        def evaluate():
            try:
                outcomes.append(("ok", first.evaluate_final_holdout()))
            except Exception as exc:
                outcomes.append(("error", exc))

        with mock.patch.object(engine, "run_backtest", side_effect=paused):
            worker = threading.Thread(target=evaluate)
            worker.start()
            self.assertTrue(entered.wait(5), "first evaluator never reached holdout")
            try:
                with self.assertRaises(HoldoutAlreadyUsedError):
                    second.evaluate_final_holdout()
            finally:
                release.set()
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0][0], "ok")

    def test_failed_ledger_initialization_closes_connection(self):
        self.setup_controller()
        changed = list(bars())
        b = changed[-1]
        changed[-1] = engine.Bar(
            b.timestamp,
            b.open + 0.001,
            b.high + 0.001,
            b.low + 0.001,
            b.close + 0.001,
            b.spread,
        )
        original_connect = sqlite3.connect
        tracked = []

        class ConnectionProxy:
            def __init__(self, *args, **kwargs):
                self.inner = original_connect(*args, **kwargs)
                self.closed = False
                tracked.append(self)

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def close(self):
                self.closed = True
                return self.inner.close()

        with mock.patch(
            "research_controller.sqlite3.connect", side_effect=ConnectionProxy
        ):
            with self.assertRaises(LedgerMismatchError):
                ResearchController(
                    tuple(changed),
                    self.root / "ledger.sqlite3",
                    search_space=SearchSpace((2,), (5,), (True,), max_candidates=10),
                    constraints=Constraints(
                        min_total_trades=1, max_drawdown_fraction=1.0
                    ),
                )
        self.assertEqual(len(tracked), 1)
        self.assertTrue(tracked[0].closed)

    def test_results_are_deterministic_and_report_has_provenance(self):
        a = self.setup_controller("one.sqlite3")
        b = self.setup_controller("two.sqlite3")
        ra, rb = a.run_search(), b.run_search()
        self.assertEqual(ra["results"], rb["results"])
        a.freeze_best()
        b.freeze_best()
        report = a.report()
        self.assertEqual(
            report["provenance"]["dataset_sha256"],
            b.report()["provenance"]["dataset_sha256"],
        )
        self.assertTrue(report["provenance"]["engine_sha256"])
        self.assertEqual(report["provenance"]["ledger_version"], "5")
        self.assertIn(
            "at most its slow_period", report["provenance"]["warmup_protocol"]
        )
        self.assertEqual(
            [w["name"] for w in report["provenance"]["development_windows"]],
            ["train_1", "train_2", "validation_1", "validation_2"],
        )
        self.assertEqual(len(report["frozen"]["stress_tests"]), 2)
        self.assertIn("holdout excluded", report["provenance"]["rank_method"])

    def test_holdout_requires_completed_frozen_search(self):
        c = self.setup_controller()
        with self.assertRaises(RuntimeError):
            c.evaluate_final_holdout()
        c.run_search()
        c.freeze_best()
        self.assertEqual(c.evaluate_final_holdout()["bars"], len(c.splits.holdout))

    def test_warmup_storage_and_work_are_bounded_without_changing_signals(self):
        strategy = engine.StrategyConfig(2, 5, True)
        c = self.setup_controller(data=bars(4000), windows_per_split=8)
        # Retained history is O(windows * lookback), not O(bars * windows).
        self.assertLessEqual(
            sum(map(len, c.window_priors.values())),
            len(c.windows) * strategy.slow_period,
        )
        with mock.patch.object(
            engine, "run_backtest", wraps=engine.run_backtest
        ) as run:
            c._evaluate_windows(strategy)
        self.assertEqual(run.call_count, len(c.windows))
        for call, (name, window) in zip(run.call_args_list, c.windows):
            prior = call.kwargs["prior_bars"]
            self.assertLessEqual(len(prior), strategy.slow_period)
            self.assertTrue(all(b.timestamp < window[0].timestamp for b in prior))
            # Long-history reference validates exact causal SMA semantics.
            full_prior = tuple(b for b in c.bars if b.timestamp < window[0].timestamp)
            bounded_result = engine.run_backtest(
                window,
                strategy,
                c.backtest_config,
                prior_bars=c._window_prior(strategy, name),
            )
            reference = engine.run_backtest(
                window, strategy, c.backtest_config, prior_bars=full_prior
            )
            self.assertEqual(bounded_result, reference)
        holdout_prior = c._holdout_prior(strategy)
        self.assertEqual(len(holdout_prior), strategy.slow_period)
        self.assertTrue(
            all(b.timestamp < c.splits.holdout[0].timestamp for b in holdout_prior)
        )
        bounded_holdout = engine.run_backtest(
            c.splits.holdout, strategy, c.backtest_config, prior_bars=holdout_prior
        )
        full_development = tuple(
            b for b in c.bars if b.timestamp < c.splits.holdout[0].timestamp
        )
        reference_holdout = engine.run_backtest(
            c.splits.holdout, strategy, c.backtest_config, prior_bars=full_development
        )
        self.assertEqual(bounded_holdout, reference_holdout)

    def test_configuration_validation_and_short_dataset(self):
        with self.assertRaises(ValueError):
            SearchSpace((2,), (2,), (True,))
        with self.assertRaises(ValueError):
            SearchSpace((2,), (10_001,), (True,))
        with self.assertRaises(ValueError):
            self.setup_controller(data=bars(4))
        with self.assertRaises(ValueError):
            self.setup_controller(windows_per_split=33)


if __name__ == "__main__":
    unittest.main()
