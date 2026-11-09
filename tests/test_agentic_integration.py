"""Integration tests for the agentic capability wiring.

These cover the seams between the new pure-Python modules and the live desk:
coordinator capability flags, the enforced demo-forward gate, per-cycle
heartbeats / crash reporting, clean-shutdown liveness, launcher crash capture,
and the human-gated offline research CLI.
"""
from __future__ import annotations

import contextlib
import io
import json
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import desk_evidence
import desk_exit_manager
import desk_market_state
import desk_research_worker
import desk_supervision
import native_desk
import run_research_worker
import start_native_desk
from desk_agents import Candle, NewsItem
from desk_journal import DemoTradeJournal
from desk_paths import RESEARCH_PROPOSALS_DIRECTORY
from desk_research_worker import ResearchWorker
from desk_runtime import DeskAgentCoordinator
from desk_strategy import (
    BASELINE_STRATEGY,
    STRATEGY_CANDIDATES,
    STRATEGY_LIBRARY_VERSION,
)
from mt5_demo import AccountSnapshot, BrokerSnapshot, PairSnapshot


class _News:
    def fetch(self):
        return (
            [NewsItem(int(time.time()), "Wire", "Forex markets update", "", "https://example.test")],
            "Finnhub: 1 Forex headline(s) retrieved.",
        )


class _Calendar:
    def fetch(self):
        return (), "FinanceCalendar: 0 high-impact event(s)."


class _Gateway:
    """Minimal gateway: no orders can be sent unless a test explicitly allows."""

    def __init__(self):
        self.orders: list[str] = []
        self.calls = 0

    def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
        del symbols
        self.calls += 1
        server_now = 1_700_000_000 + self.calls * 300
        timeframes = {}
        for name, period in (("D1", 86_400), ("H4", 14_400), ("H1", 3_600),
                             ("M30", 1_800), ("M15", 900), ("M5", 300)):
            timeframes[name] = tuple(
                Candle(server_now - (50 - i) * period, 1.0, 1.01, 0.99, 1.0)
                for i in range(50)
            )
        pair = PairSnapshot(
            "EURUSD", "EURUSD", timeframes["H1"],
            bid=1.1, ask=1.1001, spread=0.0001,
            tick_size=0.0001, tick_value=10.0,
            volume_min=0.01, volume_max=10.0, volume_step=0.01,
            digits=5, stop_level=0.0, positions=(),
            candles_by_timeframe=timeframes, server_time=server_now,
        )
        return BrokerSnapshot(AccountSnapshot(10_000, 10_000, 0, "USD", 77), (pair,))

    def calculate_demo_volume(self, pair, equity, risk_percent, stop_distance):
        del pair, equity, risk_percent, stop_distance
        return 0.01, "risk sized"

    def place_demo_buy(self, pair, analysis, *, risk_percent, reward_risk):
        del pair, analysis, risk_percent, reward_risk
        self.orders.append("buy")
        return "BUY EURUSD filled; ticket 345, volume 0.01."

    def place_demo_sell(self, pair, analysis, *, risk_percent, reward_risk):
        del pair, analysis, risk_percent, reward_risk
        self.orders.append("sell")
        return "SELL EURUSD filled; ticket 346, volume 0.01."

    def close_demo_position(self, ticket, symbol, volume=None):
        del ticket, symbol, volume
        return "closed"


class CapabilityWiringTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)

    def tearDown(self):
        self._temporary.cleanup()

    def _coordinator(self, **overrides):
        options = dict(
            gateway=_Gateway(),
            news_agent=_News(),
            calendar_agent=_Calendar(),
            journal=DemoTradeJournal(self.root / "journal.sqlite3"),
            state_path=self.root / "risk.json",
            news_gate_mode="off",
        )
        options.update(overrides)
        return DeskAgentCoordinator(**options)

    def test_all_new_capability_modules_import(self):
        for module in (
            desk_evidence, desk_market_state, desk_exit_manager,
            desk_supervision, desk_research_worker,
        ):
            self.assertTrue(hasattr(module, "__all__"), module.__name__)

    def test_coordinator_wires_strategy_state_evidence_and_gates(self):
        coordinator = self._coordinator(
            enable_exit_management=True,
            enforce_demo_forward_gate=True,
        )
        self.assertIsNotNone(coordinator.strategy_selection)
        self.assertIsNotNone(coordinator.order_state)
        self.assertIsNotNone(coordinator.demo_forward_gate)
        self.assertTrue(coordinator.exit_management_enabled)
        self.assertTrue(coordinator.demo_forward_enforced)
        self.assertEqual(
            coordinator.demo_forward_config["strategy_version"],
            STRATEGY_LIBRARY_VERSION,
        )
        self.assertIn(
            coordinator.selected_strategy("EURUSD", account_login=77),
            (BASELINE_STRATEGY,) + tuple(STRATEGY_CANDIDATES),
        )
        self.assertTrue(hasattr(coordinator, "manage_open_positions"))
        self.assertTrue(hasattr(coordinator, "evaluate_evidence"))
        self.assertTrue(hasattr(coordinator, "run_strategy_sweep"))

    def test_enforced_demo_forward_gate_halts_new_entries(self):
        gateway = _Gateway()
        coordinator = self._coordinator(
            gateway=gateway, enforce_demo_forward_gate=True
        )
        cycle = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.25,
            reward_risk=2,
            max_daily_loss_percent=2,
        )
        self.assertEqual(gateway.orders, [])
        self.assertIn("Demo-forward gate", cycle.bot_status)

    def test_exit_management_disabled_is_a_noop(self):
        coordinator = self._coordinator(enable_exit_management=False)
        self.assertEqual(coordinator.manage_open_positions(), ())

    def test_evidence_report_uses_realized_journal_outcomes(self):
        coordinator = self._coordinator()
        with mock.patch.object(
            coordinator.journal,
            "learning_report",
            return_value=SimpleNamespace(
                recent_trades=tuple(
                    SimpleNamespace(actual_net_r=value)
                    for value in (0.8, -0.4, 1.2, 0.5, -0.3)
                )
            ),
        ):
            text = coordinator.evaluate_evidence(account_login=77)
        self.assertIn("Evidence", text)
        self.assertIn("5", text)


@unittest.skipIf(sys.platform != "win32", "GUI runtime tests require Windows")
class SupervisionWiringTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)

    def tearDown(self):
        self._temporary.cleanup()

    def _desk(self, *, coordinator, heartbeat=None, reporter=None):
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.busy = False
        desk.cycle_busy = False
        desk.stop_event = threading.Event()
        desk.events = queue.Queue()
        desk.coordinator = coordinator
        coordinator.exit_management_enabled = False
        desk.heartbeat = heartbeat
        desk.crash_reporter = reporter
        desk.live_session_approved = False
        desk.session_account_login = None
        desk.session_trade_mode = None
        desk._settings = mock.Mock(return_value=(0.25, 2.0, 2.0, 10.0))
        desk.worker = None
        return desk

    def test_successful_cycle_records_heartbeat(self):
        heartbeat = mock.Mock()
        reporter = mock.Mock()
        coordinator = mock.Mock()
        coordinator.run_cycle.return_value = SimpleNamespace(reports=())
        coordinator.exit_management_enabled = False
        desk = self._desk(coordinator=coordinator, heartbeat=heartbeat, reporter=reporter)
        desk._start_worker(automatic=False)
        desk.worker.join(timeout=5)
        heartbeat.beat.assert_called_once()
        self.assertEqual(heartbeat.beat.call_args.kwargs["status"], "ok")
        reporter.report.assert_not_called()
        self.assertEqual(desk.events.get_nowait()[0], "cycle")

    def test_failed_cycle_reports_crash_and_keeps_ui_event(self):
        heartbeat = mock.Mock()
        reporter = mock.Mock()
        coordinator = mock.Mock()
        error = RuntimeError("MT5 terminal unavailable")
        coordinator.run_cycle.side_effect = error
        desk = self._desk(coordinator=coordinator, heartbeat=heartbeat, reporter=reporter)
        desk._start_worker(automatic=True)
        desk.worker.join(timeout=5)
        reporter.report.assert_called_once()
        self.assertEqual(reporter.report.call_args.kwargs["error"], error)
        heartbeat.beat.assert_not_called()
        kind, payload = desk.events.get_nowait()
        self.assertEqual(kind, "cycle_error")
        self.assertIs(payload[1], error)

    def test_clean_exit_writes_stopped_heartbeat(self):
        heartbeat = mock.Mock()
        desk = native_desk.NativeDesk.__new__(native_desk.NativeDesk)
        desk.heartbeat = heartbeat
        desk.tray_icon = None
        desk.root = mock.Mock()
        desk._finish_exit()
        self.assertEqual(heartbeat.beat.call_args.kwargs["status"], "stopped")
        desk.root.destroy.assert_called_once()


class LauncherSupervisionTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)

    def tearDown(self):
        self._temporary.cleanup()

    def _patches(self, *, wait_result, startup_output=""):
        log_path = self.root / "native_desk.log"
        launcher_log = self.root / "launcher.log"
        heartbeat_path = self.root / "heartbeat.json"
        process = mock.Mock()
        process.pid = 4321

        def wait(*args, **kwargs):
            del args, kwargs
            if startup_output:
                # The launcher opens LOG_PATH with mode "w" before Popen, so
                # the simulated child must write after that truncation.
                log_path.write_text(startup_output, encoding="utf-8")
            if isinstance(wait_result, Exception):
                raise wait_result
            return wait_result

        process.wait.side_effect = wait
        report_mock = mock.Mock()
        crash_mock = mock.Mock()
        patches = (
            mock.patch.object(start_native_desk, "LOG_DIRECTORY", self.root),
            mock.patch.object(start_native_desk, "LOG_PATH", log_path),
            mock.patch.object(start_native_desk, "LAUNCHER_LOG_PATH", launcher_log),
            mock.patch.object(start_native_desk, "HEARTBEAT_PATH", heartbeat_path),
            mock.patch.object(start_native_desk.subprocess, "Popen", return_value=process),
            mock.patch.object(start_native_desk, "report", new=report_mock),
            mock.patch.object(
                start_native_desk.CrashReporter, "report", new=crash_mock
            ),
            mock.patch.object(start_native_desk, "_load_env_file"),
        )
        return patches, report_mock, crash_mock

    def test_startup_failure_is_reported_structurally(self):
        patches, _, crash = self._patches(
            wait_result=1, startup_output="Traceback: import failure"
        )
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            self.assertEqual(start_native_desk.main(), 1)
        crash.assert_called_once()
        self.assertEqual(
            crash.call_args.kwargs["title"], "Native desk failed during startup"
        )
        self.assertIn("import failure", crash.call_args.kwargs["error"])

    def test_stale_heartbeat_warns_before_launch(self):
        patches, report, _ = self._patches(
            wait_result=subprocess.TimeoutExpired(cmd="desk", timeout=2.0)
        )
        stale = desk_supervision.HeartbeatRecord(7, 1.0, "ok", "")
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(
                start_native_desk.Heartbeat, "last", return_value=stale
            ))
            stack.enter_context(mock.patch.object(
                start_native_desk.Heartbeat, "is_stale", return_value=True
            ))
            self.assertEqual(start_native_desk.main(), 0)
        messages = " ".join(str(call.args[0]) for call in report.call_args_list)
        self.assertIn("WARNING", messages)
        self.assertIn("without a clean shutdown", messages)


class ResearchCliTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)
        self.proposals = self.root / "proposals"
        self.base = ["--proposals-dir", str(self.proposals)]

    def tearDown(self):
        self._temporary.cleanup()

    def _outcomes(self):
        path = self.root / "outcomes.json"
        path.write_text(
            json.dumps([0.8, 1.2, -0.6, 1.5, 0.9, 1.1, -0.4, 1.3, 0.7, 1.0] * 3),
            encoding="utf-8",
        )
        return path

    def test_full_human_gated_lifecycle(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                run_research_worker.main(self.base + ["propose"]), 0
            )
        proposals = ResearchWorker(self.proposals).list_proposals()
        self.assertGreaterEqual(len(proposals), 6)
        proposal_id = proposals[0].proposal_id

        # A proposal cannot be approved before offline validation.
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                run_research_worker.main(
                    self.base + ["approve", proposal_id, "--approver", "Risk Owner"]
                ),
                2,
            )

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                run_research_worker.main(
                    self.base + ["validate", proposal_id,
                                 "--outcomes-file", str(self._outcomes())]
                ),
                0,
            )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                run_research_worker.main(
                    self.base + ["approve", proposal_id, "--approver", "Risk Owner"]
                ),
                0,
            )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(
                run_research_worker.main(self.base + ["manifest", proposal_id]), 0
            )
        manifest = json.loads(buffer.getvalue())
        self.assertTrue(manifest["requires_human_review"])
        self.assertFalse(manifest["auto_promotion"])
        self.assertEqual(manifest["approved_by"], "Risk Owner")

    def test_validation_refuses_empty_outcomes(self):
        with contextlib.redirect_stdout(io.StringIO()):
            run_research_worker.main(self.base + ["propose"])
        proposal_id = ResearchWorker(self.proposals).list_proposals()[0].proposal_id
        path = self.root / "empty.json"
        path.write_text("[]", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                run_research_worker.main(
                    self.base + ["validate", proposal_id, "--outcomes-file", str(path)]
                ),
                2,
            )
        self.assertEqual(
            ResearchWorker(self.proposals).list_proposals(status="validated"), ()
        )

    def test_worker_never_writes_outside_proposals_directory(self):
        with contextlib.redirect_stdout(io.StringIO()):
            run_research_worker.main(self.base + ["propose"])
        produced = {p.relative_to(self.root).parts[0] for p in self.root.rglob("*")}
        self.assertEqual(produced, {"proposals"})
        self.assertNotEqual(
            Path(RESEARCH_PROPOSALS_DIRECTORY).resolve(), self.proposals.resolve()
        )


if __name__ == "__main__":
    unittest.main()
