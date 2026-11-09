"""Offline tests for the headless 24/5 trading service.

No MT5, no GUI, no network and no real poll loop: the Supervisor, heartbeat,
crash reporter and coordinator are all injected test doubles. The point of
these tests is the service *shell* — env parsing, the live-order double gate,
cycle wiring, graceful shutdown and CLI parsing — because that is the part
that decides whether an unattended process is safe to run at all.
"""
from __future__ import annotations

import contextlib
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import desk_headless
from desk_headless import HeadlessService

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

def _cycle_result(*actions: str):
    return SimpleNamespace(
        bot_status="Monitoring",
        reports=tuple(SimpleNamespace(action=action) for action in actions),
    )


def _coordinator(*actions: str):
    coordinator = mock.Mock()
    coordinator.run_cycle.return_value = _cycle_result(*actions)
    coordinator.exit_management_enabled = False
    return coordinator


class HeadlessTestBase(unittest.TestCase):
    def setUp(self):
        # Isolate FOREX_* settings while leaving the rest of the environment
        # (TMPDIR, PATH, ...) intact.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("FOREX_")}
        env_patch = mock.patch.dict(os.environ, clean, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)

    def _patched_run(
        self,
        *,
        coordinator=None,
        exit_code=0,
        invoke_cycle=True,
        last_beat=None,
        stale=False,
    ):
        """Patch every external effect of ``HeadlessService.run``."""
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)

        coordinator = coordinator if coordinator is not None else _coordinator()
        heartbeat = mock.Mock()
        heartbeat.last.return_value = last_beat
        heartbeat.is_stale.return_value = stale
        reporter = mock.Mock()
        supervisor = mock.Mock()

        def _supervised_run(cycle, stop_event):
            del stop_event
            if invoke_cycle:
                cycle()
            return exit_code

        supervisor.run.side_effect = _supervised_run

        stack.enter_context(mock.patch.object(desk_headless, "configure_logging"))
        stack.enter_context(mock.patch.object(
            desk_headless, "Heartbeat", return_value=heartbeat
        ))
        stack.enter_context(mock.patch.object(
            desk_headless, "CrashReporter", return_value=reporter
        ))
        stack.enter_context(mock.patch.object(
            desk_headless, "Supervisor", return_value=supervisor
        ))
        stack.enter_context(mock.patch.object(
            HeadlessService, "_install_signal_handlers"
        ))
        stack.enter_context(mock.patch.object(
            HeadlessService, "_build_coordinator", return_value=coordinator
        ))
        return SimpleNamespace(
            coordinator=coordinator,
            heartbeat=heartbeat,
            reporter=reporter,
            supervisor=supervisor,
        )


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

class ConfigurationTests(HeadlessTestBase):
    def test_default_config_is_sixty_second_poll_with_3x_stale_window(self):
        config = HeadlessService()._configure()
        self.assertEqual(config.poll_seconds, 60.0)
        self.assertEqual(config.heartbeat_stale_seconds, 180.0)
        self.assertEqual(config.max_consecutive_errors, 5)

    def test_poll_override_is_honoured_and_clamped_to_a_safe_minimum(self):
        with mock.patch.dict(os.environ, {"FOREX_POLL_SECONDS": "120"}):
            config = HeadlessService()._configure()
        self.assertEqual(config.poll_seconds, 120.0)
        self.assertEqual(config.heartbeat_stale_seconds, 360.0)

        with mock.patch.dict(os.environ, {"FOREX_POLL_SECONDS": "0.1"}):
            config = HeadlessService()._configure()
        self.assertEqual(config.poll_seconds, 10.0)
        self.assertEqual(config.heartbeat_stale_seconds, 30.0)

    def test_malformed_numeric_env_falls_back_instead_of_crashing_service(self):
        for bad in ("abc", "", "nan", "inf"):
            with self.subTest(bad=bad), mock.patch.dict(
                os.environ, {"FOREX_POLL_SECONDS": bad}
            ):
                config = HeadlessService()._configure()
                self.assertEqual(config.poll_seconds, 60.0)

    def test_build_coordinator_wires_all_opt_in_agentic_flags(self):
        with mock.patch.dict(os.environ, {
            "FOREX_LLM_DEBATE": "1",
            "FOREX_PORTFOLIO_SIZING": "true",
            "FOREX_MULTI_SOURCE_NEWS": "yes",
            "FOREX_RESEARCH_WORKER": "on",
            "FOREX_SHARED_FILTERS": "1",
            "FOREX_PLAYBOOK_SIGNALS": "1",
            "FOREX_NEWS_GATE_MODE": "deterministic",
        }):
            with mock.patch.object(
                desk_headless, "DeskAgentCoordinator"
            ) as factory:
                HeadlessService()._build_coordinator()
        kwargs = factory.call_args.kwargs
        for name in (
            "enable_llm_debate", "enable_portfolio_sizing",
            "enable_multi_source_news", "enable_research_worker",
            "enforce_shared_filters", "enable_playbook_signals",
        ):
            self.assertTrue(kwargs[name], name)
        self.assertEqual(kwargs["news_gate_mode"], "deterministic")
        self.assertTrue(kwargs["enable_exit_management"])  # default "1"
        self.assertFalse(kwargs["enforce_demo_forward_gate"])
        self.assertIsNotNone(kwargs["local_llm_reviewer"])
        self.assertIsNotNone(kwargs["local_llm_trader"])

    def test_build_coordinator_leaves_agentic_flags_off_by_default(self):
        with mock.patch.object(desk_headless, "DeskAgentCoordinator") as factory:
            HeadlessService()._build_coordinator()
        kwargs = factory.call_args.kwargs
        for name in (
            "enable_llm_debate", "enable_portfolio_sizing",
            "enable_multi_source_news", "enable_research_worker",
            "enable_edge_decay", "enable_regime_strategy",
            "enforce_session_gate", "enforce_demo_forward_gate",
            "enforce_shared_filters", "enable_playbook_signals",
        ):
            self.assertFalse(kwargs[name], name)
        self.assertEqual(kwargs["edge_decay_mode"], "review")

    def test_build_coordinator_wires_edge_decay_and_regime_session_flags(self):
        with mock.patch.dict(os.environ, {
            "FOREX_EDGE_DECAY": "1",
            "FOREX_EDGE_DECAY_MODE": "enforce",
            "FOREX_REGIME_STRATEGY": "1",
            "FOREX_SESSION_GATE": "1",
            "FOREX_SHARED_FILTERS": "1",
            "FOREX_PLAYBOOK_SIGNALS": "1",
        }):
            with mock.patch.object(
                desk_headless, "DeskAgentCoordinator"
            ) as factory:
                HeadlessService()._build_coordinator()
        kwargs = factory.call_args.kwargs
        self.assertTrue(kwargs["enable_edge_decay"])
        self.assertEqual(kwargs["edge_decay_mode"], "enforce")
        self.assertTrue(kwargs["enable_regime_strategy"])
        self.assertTrue(kwargs["enforce_session_gate"])
        self.assertTrue(kwargs["enforce_shared_filters"])
        self.assertTrue(kwargs["enable_playbook_signals"])

    def test_build_coordinator_honours_safety_gate_flags(self):
        with mock.patch.dict(os.environ, {
            "FOREX_EXIT_MANAGEMENT": "0",
            "FOREX_ENFORCE_DEMO_FORWARD": "1",
        }):
            with mock.patch.object(
                desk_headless, "DeskAgentCoordinator"
            ) as factory:
                HeadlessService()._build_coordinator()
        kwargs = factory.call_args.kwargs
        self.assertFalse(kwargs["enable_exit_management"])
        self.assertTrue(kwargs["enforce_demo_forward_gate"])


# --------------------------------------------------------------------------- #
# Cycle wiring
# --------------------------------------------------------------------------- #

class CycleTests(HeadlessTestBase):
    def test_cycle_requires_an_initialized_coordinator(self):
        with self.assertRaisesRegex(RuntimeError, "not initialized"):
            HeadlessService()._cycle()

    def test_cycle_passes_env_settings_and_demo_only_authorization(self):
        coordinator = _coordinator("BUY EURUSD filled; ticket 1")
        with mock.patch.dict(os.environ, {
            "FOREX_RISK_PERCENT": "0.5",
            "FOREX_REWARD_RISK": "2.5",
            "FOREX_MAX_DAILY_LOSS": "1.5",
            "FOREX_MAX_OVERALL_LOSS": "8",
        }):
            with self.assertLogs("forex_desk", level="INFO") as logs:
                service = HeadlessService()
                service.coordinator = coordinator
                service._cycle()

        kwargs = coordinator.run_cycle.call_args.kwargs
        self.assertTrue(kwargs["auto_demo_enabled"])
        self.assertFalse(kwargs["allow_live_orders"])
        self.assertEqual(kwargs["risk_percent"], 0.5)
        self.assertEqual(kwargs["reward_risk"], 2.5)
        self.assertEqual(kwargs["max_daily_loss_percent"], 1.5)
        self.assertEqual(kwargs["max_overall_loss_percent"], 8.0)
        self.assertEqual(service._cycle_count, 1)
        output = "\n".join(logs.output)
        self.assertIn("cycle 1 complete", output)
        self.assertIn("trade executed", output)

    def test_cycle_uses_safe_defaults_for_malformed_risk_env(self):
        coordinator = _coordinator()
        with mock.patch.dict(os.environ, {
            "FOREX_RISK_PERCENT": "oops",
            "FOREX_REWARD_RISK": "nan",
            "FOREX_MAX_DAILY_LOSS": "",
        }):
            service = HeadlessService()
            service.coordinator = coordinator
            service._cycle()
        kwargs = coordinator.run_cycle.call_args.kwargs
        self.assertEqual(kwargs["risk_percent"], 0.25)
        self.assertEqual(kwargs["reward_risk"], 2.0)
        self.assertEqual(kwargs["max_daily_loss_percent"], 2.0)
        self.assertEqual(kwargs["max_overall_loss_percent"], 10.0)

    def test_cycle_runs_exit_management_when_enabled(self):
        coordinator = _coordinator()
        coordinator.exit_management_enabled = True
        coordinator.manage_open_positions.return_value = (
            "Moved EURUSD to breakeven",
        )
        service = HeadlessService()
        service.coordinator = coordinator
        service._live_authorized = True
        with self.assertLogs("forex_desk", level="INFO") as logs:
            service._cycle()
        coordinator.manage_open_positions.assert_called_once_with(
            allow_live_orders=True
        )
        self.assertIn("exit management", "\n".join(logs.output))

    def test_exit_management_failure_never_stops_the_service_cycle(self):
        coordinator = _coordinator()
        coordinator.exit_management_enabled = True
        coordinator.manage_open_positions.side_effect = RuntimeError("MT5 gone")
        service = HeadlessService()
        service.coordinator = coordinator
        with self.assertLogs("forex_desk", level="WARNING") as logs:
            service._cycle()
        self.assertIn("exit management failed", "\n".join(logs.output))
        coordinator.run_cycle.assert_called_once()

    def test_stop_file_requests_graceful_shutdown(self):
        stop_file = self.root / "stop.now"
        coordinator = _coordinator()
        service = HeadlessService()
        service.coordinator = coordinator
        service._stop_file = stop_file
        self.assertFalse(stop_file.exists())
        service._cycle()
        self.assertFalse(service.stop_event.is_set())
        stop_file.write_text("stop", encoding="utf-8")
        service._cycle()
        self.assertTrue(service.stop_event.is_set())

    def test_signal_handlers_set_the_stop_event(self):
        handlers = {}

        def _capture(sig, handler):
            handlers[sig] = handler
            return None

        service = HeadlessService()
        with mock.patch.object(signal, "signal", side_effect=_capture):
            service._install_signal_handlers()
        self.assertIn(signal.SIGINT, handlers)
        handlers[signal.SIGINT](int(signal.SIGINT), None)
        self.assertTrue(service.stop_event.is_set())
        if hasattr(signal, "SIGTERM"):
            service.stop_event.clear()
            self.assertIn(signal.SIGTERM, handlers)
            handlers[signal.SIGTERM](int(signal.SIGTERM), None)
            self.assertTrue(service.stop_event.is_set())


# --------------------------------------------------------------------------- #
# Service lifecycle and live-order safety
# --------------------------------------------------------------------------- #

class RunTests(HeadlessTestBase):
    def test_live_orders_require_both_the_flag_and_the_env_token(self):
        cases = (
            (False, "", False),
            (False, "1", False),
            (True, "", False),
            (True, "0", False),
            (True, "1", True),
            (True, "yes", True),
        )
        for allow_live, token, expected in cases:
            with self.subTest(allow_live=allow_live, token=token):
                coordinator = _coordinator()
                self._patched_run(coordinator=coordinator)
                with mock.patch.dict(os.environ, {"FOREX_ALLOW_LIVE": token}):
                    service = HeadlessService()
                    code = service.run(allow_live=allow_live)
                self.assertEqual(code, 0)
                self.assertEqual(service._live_authorized, expected)
                self.assertEqual(
                    coordinator.run_cycle.call_args.kwargs["allow_live_orders"],
                    expected,
                )

    def test_live_authorization_is_also_passed_to_exit_management(self):
        coordinator = _coordinator()
        coordinator.exit_management_enabled = True
        coordinator.manage_open_positions.return_value = ()
        self._patched_run(coordinator=coordinator)
        with mock.patch.dict(os.environ, {"FOREX_ALLOW_LIVE": "1"}):
            HeadlessService().run(allow_live=True)
        coordinator.manage_open_positions.assert_called_once_with(
            allow_live_orders=True
        )

    def test_coordinator_startup_failure_returns_error_code(self):
        self._patched_run()
        with mock.patch.object(
            HeadlessService, "_build_coordinator", side_effect=RuntimeError("MT5")
        ):
            self.assertEqual(HeadlessService().run(), 1)

    def test_clean_shutdown_writes_stopped_heartbeat_and_returns_supervisor_code(self):
        for code in (0, 1):
            with self.subTest(code=code):
                mocks = self._patched_run(exit_code=code, invoke_cycle=False)
                with self.assertLogs("forex_desk", level="INFO"):
                    result = HeadlessService().run()
                self.assertEqual(result, code)
                mocks.heartbeat.beat.assert_called_once_with(
                    status="stopped", detail="graceful shutdown"
                )
                self.assertEqual(
                    mocks.reporter.install_excepthook.call_count, 1
                )

    def test_stale_heartbeat_from_previous_run_is_reported(self):
        stale = SimpleNamespace(cycle=7, status="ok")
        mocks = self._patched_run(
            invoke_cycle=False, last_beat=stale, stale=True
        )
        with self.assertLogs("forex_desk", level="WARNING"):
            self.assertEqual(HeadlessService().run(), 0)
        mocks.reporter.report.assert_called_once()
        self.assertIn(
            "stale heartbeat",
            mocks.reporter.report.call_args.kwargs["title"].lower(),
        )

    def test_fresh_heartbeat_does_not_raise_a_crash_report(self):
        fresh = SimpleNamespace(cycle=7, status="ok")
        mocks = self._patched_run(
            invoke_cycle=False, last_beat=fresh, stale=False
        )
        with self.assertLogs("forex_desk", level="INFO"):
            HeadlessService().run()
        mocks.reporter.report.assert_not_called()

    def test_stop_file_path_from_env_is_honoured(self):
        mocks = self._patched_run(invoke_cycle=False)
        del mocks
        stop_file = self.root / "shutdown.flag"
        with mock.patch.dict(
            os.environ, {"FOREX_HEADLESS_STOP_FILE": str(stop_file)}
        ):
            service = HeadlessService()
            service.run()
        self.assertEqual(service._stop_file, stop_file)


class CliTests(HeadlessTestBase):
    def test_main_parses_live_and_poll_flags(self):
        service = mock.Mock()
        service.run.return_value = 0
        argv = ["desk_headless.py", "--live", "--poll", "45"]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(
            desk_headless, "HeadlessService", return_value=service
        ), mock.patch.object(desk_headless, "_load_env_file"):
            self.assertEqual(desk_headless.main(), 0)
        service.run.assert_called_once_with(allow_live=True)
        self.assertEqual(os.environ["FOREX_POLL_SECONDS"], "45.0")

    def test_main_defaults_to_demo_only_and_ignores_malformed_poll(self):
        service = mock.Mock()
        service.run.return_value = 0
        argv = ["desk_headless.py", "--poll", "not-a-number"]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(
            desk_headless, "HeadlessService", return_value=service
        ), mock.patch.object(desk_headless, "_load_env_file"):
            self.assertEqual(desk_headless.main(), 0)
        service.run.assert_called_once_with(allow_live=False)
        self.assertNotIn("FOREX_POLL_SECONDS", os.environ)


if __name__ == "__main__":
    unittest.main()
