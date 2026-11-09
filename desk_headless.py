"""Headless 24/5 trading service — no Tkinter, no GUI, just the loop.

Runs the DeskAgentCoordinator on a Supervisor-managed poll loop:
  - Reads MT5 snapshots and executes the same run_cycle as the GUI desk.
  - Active exit management after each cycle.
  - Structured JSONL logging + heartbeat + crash reporting.
  - Graceful shutdown via SIGINT/SIGTERM (or a stop file on Windows).
  - Automatic crash recovery with backoff.

Usage:
    python desk_headless.py                    # foreground, demo only
    python desk_headless.py --live             # allow live orders (dangerous!)
    python desk_headless.py --poll 60          # 60-second poll interval
    pythonw desk_headless.py &                 # background on Windows

Environment variables (all optional):
    FOREX_POLL_SECONDS          Poll interval (default 60)
    FOREX_RISK_PERCENT          Risk per trade (default 0.25)
    FOREX_REWARD_RISK           Reward:risk ratio (default 2.0)
    FOREX_MAX_DAILY_LOSS        Max daily loss % (default 2.0)
    FOREX_MAX_OVERALL_LOSS      Max overall loss % (default 10)
    FOREX_ALLOW_LIVE            "1" to allow live orders (must also pass --live)
    FOREX_HEADLESS_STOP_FILE    Path to a stop file; existence stops the service
    FOREX_NEWS_GATE_MODE        News gate mode (default "deterministic")
    FOREX_EXIT_MANAGEMENT       "1" to enable exit management (default "1")
    FOREX_ENFORCE_DEMO_FORWARD  "1" to enforce demo-forward gate (default "0")
    FOREX_LOCAL_LLM_ENABLED     "1" to enable local LLM advisory
    FOREX_SUPERVISION_ALERTS    "1" to enable Telegram crash alerts
    FOREX_TELEGRAM_BOT_TOKEN    Telegram bot token for crash alerts
    FOREX_TELEGRAM_CHAT_ID      Telegram chat ID for crash alerts
    FOREX_LLM_DEBATE            "1" for advisory LLM multi-agent debate
    FOREX_PORTFOLIO_SIZING      "1" for downward-only portfolio risk sizing
    FOREX_MULTI_SOURCE_NEWS     "1" for RSS/central-bank news enrichment
    FOREX_RESEARCH_WORKER       "1" for human-gated offline proposals
    FOREX_EDGE_DECAY            "1" for realized edge-decay monitoring
    FOREX_EDGE_DECAY_MODE       "review" (default, read-only) or "enforce"
    FOREX_REGIME_STRATEGY       "1" for regime-conditional demo strategy
    FOREX_SESSION_GATE          "1" to block new entries outside allowed sessions
    FOREX_SHARED_FILTERS        "1" for the per-EA shared filter gate (new entries)
    FOREX_PLAYBOOK_SIGNALS      "1" for advisory research detector annotations

SAFETY: The headless service preserves every safety boundary:
  - LLM is advisory-only; deterministic RiskGuard is the hard floor.
  - Live orders require both --live flag AND FOREX_ALLOW_LIVE=1 env.
  - Demo-forward gate is enforced when enabled.
  - Kill switch is checked every cycle.
  - Edge demotion, the session gate and the shared EA filters block NEW
    ENTRIES only; exits and position management always continue, and
    demotions need a human reset. A missing ATR percentile or an unreadable
    per-setup trade counter fails closed.
  - Playbook signals are ADVISORY annotations only: they are visible on the
    PairAgentReport but are never consulted by the entry/action chain and
    never reach _place_order().
  - Human must explicitly authorize; there is no auto-live mode.
"""

from __future__ import annotations

import logging
import math
import os
import signal
import sys
import threading
from pathlib import Path

from desk_paths import HEARTBEAT_PATH, LOG_DIRECTORY
from desk_runtime import DeskAgentCoordinator
from desk_supervision import (
    CrashReporter,
    Heartbeat,
    Supervisor,
    SupervisorConfig,
    configure_logging,
)
from local_llm_advisor import LocalLLMReviewer
from local_llm_trader import LocalLLMTrader

__all__ = ["HeadlessService", "main"]

_LOGGER = logging.getLogger("forex_desk")

_APP_DIRECTORY = Path(__file__).resolve().parent


def _load_env_file() -> None:
    """Load KEY=VALUE pairs from .env into os.environ without overriding.

    A lightweight replacement for python-dotenv: parses the .env file next
    to this script, skips comments and blank lines, and only sets variables
    that are not already present in the environment (so explicit shell
    exports always win). Missing file is a no-op.
    """
    env_path = _APP_DIRECTORY / ".env"
    if not env_path.is_file():
        return
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if not key or key.startswith("#"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value


def _env_flag(name: str, default: str = "0") -> bool:
    """Opt-in env flag; anything other than a truthy token keeps it off."""
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    """Read a numeric setting without letting a typo crash a 24/5 service."""
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


class HeadlessService:
    """Run the forex desk coordinator without a GUI."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.coordinator: DeskAgentCoordinator | None = None
        self.heartbeat: Heartbeat | None = None
        self.crash_reporter: CrashReporter | None = None
        self.supervisor: Supervisor | None = None
        self._cycle_count = 0
        self._live_authorized = False
        self._stop_file: Path | None = None

    def _configure(self) -> SupervisorConfig:
        """Build the supervisor config from environment variables."""
        poll = _env_float("FOREX_POLL_SECONDS", 60.0)
        if poll < 10:
            poll = 10
        stale = poll * 3.0
        return SupervisorConfig(
            poll_seconds=poll,
            heartbeat_stale_seconds=stale,
            max_consecutive_errors=5,
            restart_backoff_seconds=5.0,
        )

    def _build_coordinator(self) -> DeskAgentCoordinator:
        """Construct the coordinator with env-controlled capability flags."""
        reviewer = LocalLLMReviewer()
        trader = LocalLLMTrader()
        return DeskAgentCoordinator(
            local_llm_reviewer=reviewer,
            local_llm_trader=trader,
            news_gate_mode=os.environ.get("FOREX_NEWS_GATE_MODE", "deterministic"),
            enable_exit_management=_env_flag("FOREX_EXIT_MANAGEMENT", "1"),
            enforce_demo_forward_gate=_env_flag("FOREX_ENFORCE_DEMO_FORWARD"),
            # The headless service and the GUI desk honour the same opt-in
            # agentic capabilities. Without these the service would silently
            # ignore documented .env settings.
            enable_llm_debate=_env_flag("FOREX_LLM_DEBATE"),
            enable_portfolio_sizing=_env_flag("FOREX_PORTFOLIO_SIZING"),
            enable_multi_source_news=_env_flag("FOREX_MULTI_SOURCE_NEWS"),
            enable_research_worker=_env_flag("FOREX_RESEARCH_WORKER"),
            # Realized-edge monitoring + regime/session wiring. The edge gate
            # blocks NEW ENTRIES only; a human reset clears the demotion.
            enable_edge_decay=_env_flag("FOREX_EDGE_DECAY"),
            edge_decay_mode=os.environ.get("FOREX_EDGE_DECAY_MODE", "review"),
            enable_regime_strategy=_env_flag("FOREX_REGIME_STRATEGY"),
            enforce_session_gate=_env_flag("FOREX_SESSION_GATE"),
            # Shared EA filters are a NEW-ENTRY gate only and fail closed
            # when the durable per-setup counter cannot be read or written.
            enforce_shared_filters=_env_flag("FOREX_SHARED_FILTERS"),
            # Advisory research detector annotations — visible on reports
            # but never consulted by the entry/action chain.
            enable_playbook_signals=_env_flag("FOREX_PLAYBOOK_SIGNALS"),
        )

    def _cycle(self) -> None:
        """One trading cycle: run_cycle + exit management."""
        if self.coordinator is None:
            raise RuntimeError("Coordinator is not initialized.")

        self._cycle_count += 1
        risk_percent = _env_float("FOREX_RISK_PERCENT", 0.25)
        reward_risk = _env_float("FOREX_REWARD_RISK", 2.0)
        max_daily = _env_float("FOREX_MAX_DAILY_LOSS", 2.0)
        max_overall = _env_float("FOREX_MAX_OVERALL_LOSS", 10.0)

        cycle = self.coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=self._live_authorized,
            risk_percent=risk_percent,
            reward_risk=reward_risk,
            max_daily_loss_percent=max_daily,
            max_overall_loss_percent=max_overall,
        )

        _LOGGER.info(
            "cycle %d complete: %s, %d reports",
            self._cycle_count,
            cycle.bot_status,
            len(cycle.reports),
            extra={
                "event": "cycle_complete",
                "context": {
                    "cycle": self._cycle_count,
                    "status": cycle.bot_status,
                    "reports": len(cycle.reports),
                },
            },
        )

        # Log any trade actions
        for report in cycle.reports:
            if report.action and "filled" in report.action.lower():
                _LOGGER.info(
                    "trade executed: %s", report.action,
                    extra={
                        "event": "trade_executed",
                        "context": {"action": report.action},
                    },
                )

        # Active exit management
        if getattr(self.coordinator, "exit_management_enabled", False):
            try:
                exit_actions = self.coordinator.manage_open_positions(
                    allow_live_orders=self._live_authorized,
                )
                for action_msg in exit_actions:
                    _LOGGER.info(
                        "exit management: %s", action_msg,
                        extra={
                            "event": "exit_management",
                            "context": {"action": action_msg},
                        },
                    )
            except Exception as exc:
                _LOGGER.warning(
                    "exit management failed: %s", exc,
                    extra={"event": "exit_management_error"},
                )

        # Check for stop file
        if self._stop_file is not None and self._stop_file.exists():
            _LOGGER.info(
                "stop file detected; initiating graceful shutdown",
                extra={"event": "stop_file_detected"},
            )
            self.stop_event.set()

    def _install_signal_handlers(self) -> None:
        """Handle SIGINT and SIGTERM for graceful shutdown."""
        def handler(signum, frame):
            _LOGGER.info(
                "signal %d received; initiating graceful shutdown", signum,
                extra={"event": "signal_received", "context": {"signal": signum}},
            )
            self.stop_event.set()

        # SIGINT (Ctrl+C) works everywhere
        signal.signal(signal.SIGINT, handler)
        # SIGTERM may not exist on Windows but try anyway
        sigterm = getattr(signal, "SIGTERM", None)
        if sigterm is not None:
            signal.signal(sigterm, handler)

    def run(self, *, allow_live: bool = False) -> int:
        """Start the headless service. Returns exit code (0=clean, 1=error)."""
        # Logging
        try:
            configure_logging(LOG_DIRECTORY)
        except Exception:
            pass  # observability must never stop the service

        # Live authorization requires both flag AND env
        self._live_authorized = allow_live and _env_flag("FOREX_ALLOW_LIVE")

        if self._live_authorized:
            _LOGGER.warning(
                "*** LIVE ORDER MODE ENABLED *** The headless service will place "
                "real orders. Ensure you understand the risks.",
                extra={"event": "live_mode_enabled"},
            )
        else:
            _LOGGER.info(
                "Headless service starting in DEMO-ONLY mode.",
                extra={"event": "service_start"},
            )

        # Stop file (optional graceful shutdown mechanism)
        stop_file_path = os.environ.get("FOREX_HEADLESS_STOP_FILE", "")
        if stop_file_path:
            self._stop_file = Path(stop_file_path)
            _LOGGER.info(
                "Stop file: %s (create this file to stop the service)",
                self._stop_file,
            )

        # Coordinator
        try:
            self.coordinator = self._build_coordinator()
        except Exception as exc:
            _LOGGER.error("Failed to initialize coordinator: %s", exc)
            return 1

        # Supervision
        config = self._configure()
        self.heartbeat = Heartbeat(
            HEARTBEAT_PATH, stale_after_seconds=config.heartbeat_stale_seconds,
        )
        self.crash_reporter = CrashReporter(
            bot_token=os.environ.get("FOREX_TELEGRAM_BOT_TOKEN", "").strip() or None,
            chat_id=os.environ.get("FOREX_TELEGRAM_CHAT_ID", "").strip() or None,
            enabled=_env_flag("FOREX_SUPERVISION_ALERTS", "1"),
        )
        self.crash_reporter.install_excepthook()
        self.supervisor = Supervisor(
            config, self.heartbeat, self.crash_reporter,
        )

        # Signal handlers
        self._install_signal_handlers()

        # Check for stale heartbeat from a previous run
        last = self.heartbeat.last()
        if last is not None and last.status == "ok" and self.heartbeat.is_stale():
            _LOGGER.warning(
                "Previous session ended without a clean shutdown "
                f"(last heartbeat cycle {last.cycle} is stale).",
                extra={"event": "heartbeat_stale"},
            )
            self.crash_reporter.report(
                title="Headless service: stale heartbeat detected",
                error=f"Last heartbeat cycle {last.cycle} was stale at startup.",
            )

        # Run the supervised loop
        _LOGGER.info(
            "Starting supervised poll loop (interval=%.0fs, max_errors=%d)",
            config.poll_seconds, config.max_consecutive_errors,
            extra={
                "event": "supervisor_start",
                "context": {
                    "poll_seconds": config.poll_seconds,
                    "max_errors": config.max_consecutive_errors,
                },
            },
        )

        exit_code = self.supervisor.run(self._cycle, self.stop_event)

        # Clean shutdown
        try:
            self.heartbeat.beat(status="stopped", detail="graceful shutdown")
        except Exception:
            pass

        _LOGGER.info(
            "Headless service stopped (exit_code=%d, cycles=%d)",
            exit_code, self._cycle_count,
            extra={
                "event": "service_stop",
                "context": {
                    "exit_code": exit_code,
                    "cycles": self._cycle_count,
                },
            },
        )
        return exit_code


def main() -> int:
    """CLI entry point for the headless trading service."""
    _load_env_file()
    allow_live = "--live" in sys.argv

    # Parse --poll override
    poll_override = None
    for i, arg in enumerate(sys.argv):
        if arg == "--poll" and i + 1 < len(sys.argv):
            try:
                poll_override = float(sys.argv[i + 1])
            except ValueError:
                pass
    if poll_override is not None:
        os.environ["FOREX_POLL_SECONDS"] = str(poll_override)

    service = HeadlessService()
    return service.run(allow_live=allow_live)


if __name__ == "__main__":
    raise SystemExit(main())
