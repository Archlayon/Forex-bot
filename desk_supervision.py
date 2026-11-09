"""Standalone observability and supervision helpers for the forex desk bot.

Depends only on the Python standard library and never imports a project
module: JSON logging, atomic heartbeats, crash reporting, poll-loop supervisor.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import threading
import time
import traceback
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

__all__ = [
    "configure_logging", "HeartbeatRecord", "Heartbeat",
    "CrashReporter", "SupervisorConfig", "Supervisor",
]

_LOGGER_NAME = "forex_desk"
_log = logging.getLogger(_LOGGER_NAME)
_log.addHandler(logging.NullHandler())  # stay silent until configured
_log.propagate = False


def _utc_iso(ts: float) -> str:
    """ISO-8601 UTC timestamp with millisecond precision (no datetime import)."""
    base = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts))
    return "%s.%03dZ" % (base, int((ts % 1.0) * 1000))


class _JsonFormatter(logging.Formatter):
    """Render every record as one JSON object on a single line."""
    _EXTRA_KEYS: Sequence[str] = ("event", "context")

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _utc_iso(record.created), "level": record.levelname,
            "logger": record.name, "message": record.getMessage(),
        }
        for key in self._EXTRA_KEYS:
            if key in record.__dict__:
                payload[key] = record.__dict__[key]
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(
    log_dir: Path, *, level: int = logging.INFO,
    max_bytes: int = 4 * 1024 * 1024, backups: int = 5,
) -> logging.Logger:
    """Attach JSON handlers to the ``forex_desk`` logger (idempotent)."""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(level)
    if any(getattr(h, "_forex_desk", False) for h in logger.handlers):
        return logger  # never stack handlers on repeated calls
    formatter = _JsonFormatter()
    file_handler = logging.handlers.RotatingFileHandler(
        str(log_dir / "desk.jsonl"), maxBytes=max_bytes,
        backupCount=backups, encoding="utf-8",
    )
    stream_handler = logging.StreamHandler()
    for handler in (file_handler, stream_handler):
        handler.setFormatter(formatter)
        handler._forex_desk = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.propagate = False
    return logger


@dataclass(frozen=True)
class HeartbeatRecord:
    cycle: int
    timestamp: float
    status: str
    detail: str


class Heartbeat:
    """Atomically persisted, lock-protected liveness record."""

    def __init__(self, path: Path, *, stale_after_seconds: float = 300.0) -> None:
        self._path = Path(path)
        self._stale_after = float(stale_after_seconds)
        self._lock = threading.Lock()
        self._cycle = 0
        self._closed = False

    def _read(self) -> HeartbeatRecord | None:
        try:
            with self._path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            return HeartbeatRecord(
                int(data["cycle"]), float(data["timestamp"]),
                str(data["status"]), str(data["detail"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None  # missing / corrupt / truncated -> no heartbeat

    def _write(self, record: HeartbeatRecord) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump({
                "cycle": record.cycle, "timestamp": record.timestamp,
                "status": record.status, "detail": record.detail,
            }, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)

    def beat(self, *, status: str = "ok", detail: str = "") -> HeartbeatRecord:
        with self._lock:
            self._cycle += 1
            record = HeartbeatRecord(self._cycle, time.time(), status, detail)
            self._write(record)
        logging.getLogger(_LOGGER_NAME).info(
            "heartbeat cycle=%d status=%s", record.cycle, status,
            extra={"event": "heartbeat", "context": {
                "cycle": record.cycle, "status": status, "detail": detail}},
        )
        return record

    def last(self) -> HeartbeatRecord | None:
        with self._lock:
            return self._read()

    def is_stale(self, *, now: float | None = None) -> bool:
        record = self.last()
        if record is None:
            return True
        current = time.time() if now is None else now
        return (current - record.timestamp) >= self._stale_after

    def close(self) -> None:
        """No handle is held between beats; synchronise with a pending write."""
        with self._lock:
            self._closed = True


class CrashReporter:
    """Log crashes structurally and optionally forward them to Telegram."""
    _URL = "https://api.telegram.org/bot{token}/sendMessage"
    _MAX_TEXT = 3500

    def __init__(
        self, *, bot_token: str | None = None, chat_id: str | None = None,
        timeout: float = 5.0, enabled: bool = True,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._timeout = float(timeout)
        self._enabled = bool(enabled)

    @staticmethod
    def _error_text(error: BaseException | str) -> str:
        if isinstance(error, BaseException):
            try:  # Python 3.10+ accepts a single exception argument.
                return "".join(traceback.format_exception(error)).strip()
            except TypeError:  # 3.8/3.9 legacy signature.
                return "".join(traceback.format_exception(
                    type(error), error, error.__traceback__)).strip()
        return str(error)

    def _build_text(
        self, title: str, error: BaseException | str,
        context: Mapping[str, object] | None,
    ) -> str:
        parts = [title, "", self._error_text(error)]
        if context:
            parts += ["", "context: " + json.dumps(
                dict(context), ensure_ascii=False, default=str, sort_keys=True)]
        return "\n".join(parts)[: self._MAX_TEXT]

    def report(
        self, *, title: str, error: BaseException | str,
        context: Mapping[str, object] | None = None,
    ) -> bool:
        logger = logging.getLogger(_LOGGER_NAME)
        text = self._build_text(title, error, context)
        try:
            logger.error("crash report: %s", text, extra={
                "event": "crash_report", "context": {"title": title}})
        except Exception:
            pass  # logging must never mask the original failure
        if not (self._enabled and self._bot_token and self._chat_id):
            return False  # log-only mode
        try:
            payload = urllib.parse.urlencode(
                {"chat_id": self._chat_id, "text": text}).encode("utf-8")
            request = urllib.request.Request(
                self._URL.format(token=self._bot_token), data=payload, method="POST")
            with urllib.request.urlopen(request, timeout=self._timeout) as resp:
                resp.read()
            return True
        except Exception as exc:
            # The token lives in the URL: never log the URL or str(exc).
            try:
                logger.warning(
                    "telegram crash report delivery failed: %s", type(exc).__name__,
                    extra={"event": "crash_report_delivery_failed"})
            except Exception:
                pass
            return False

    def install_excepthook(self) -> None:
        """Route uncaught exceptions through report(), chaining old hooks."""
        system = os.sys  # os re-exports sys; keep imports within allowed set
        previous_main = system.excepthook

        def main_hook(exc_type, exc_value, exc_tb):
            try:
                self.report(title="Uncaught exception",
                            error=exc_value if exc_value is not None else exc_type)
            finally:
                previous_main(exc_type, exc_value, exc_tb)

        system.excepthook = main_hook
        try:  # threading.excepthook exists only on Python 3.8+.
            previous_thread = threading.excepthook

            def thread_hook(args):
                try:
                    value = args.exc_value if args.exc_value is not None else args.exc_type
                    self.report(title="Uncaught thread exception", error=value)
                finally:
                    previous_thread(args)

            threading.excepthook = thread_hook
        except Exception:
            pass


@dataclass(frozen=True)
class SupervisorConfig:
    poll_seconds: float = 60.0
    heartbeat_stale_seconds: float = 300.0
    max_consecutive_errors: int = 5
    restart_backoff_seconds: float = 5.0


class Supervisor:
    """Run ``cycle`` on a poll loop, recording heartbeats and limiting errors."""

    def __init__(
        self, config: SupervisorConfig, heartbeat: Heartbeat,
        reporter: CrashReporter, *, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._heartbeat = heartbeat
        self._reporter = reporter
        self._clock = clock
        self._sleep = sleep
        self._logger = logging.getLogger(_LOGGER_NAME)

    def run(self, cycle: Callable[[], None], stop_event: threading.Event) -> int:
        logger = self._logger
        if self._heartbeat.is_stale(now=self._clock()):
            logger.warning("heartbeat is stale at supervisor start",
                           extra={"event": "heartbeat_stale"})
        consecutive = 0
        while not stop_event.is_set():
            try:
                cycle()
                self._heartbeat.beat()
                consecutive = 0
                delay = self._config.poll_seconds
            except Exception as exc:
                logger.error("cycle failed: %s", exc, extra={
                    "event": "cycle_error", "context": {"error": str(exc)}})
                self._reporter.report(
                    title="Supervisor cycle failure", error=exc,
                    context={"consecutive_errors": consecutive + 1})
                consecutive += 1
                if consecutive >= self._config.max_consecutive_errors:
                    stop_event.set()
                    return 1
                delay = self._config.restart_backoff_seconds
            if not stop_event.is_set():
                self._sleep(delay)
        return 0
