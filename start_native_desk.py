from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from desk_paths import HEARTBEAT_PATH, LOG_DIRECTORY
from desk_supervision import CrashReporter, Heartbeat

APP_DIRECTORY = Path(__file__).resolve().parent
APP_SCRIPT = APP_DIRECTORY / "native_desk.py"
LOG_PATH = LOG_DIRECTORY / "native_desk.log"
LAUNCHER_LOG_PATH = LOG_DIRECTORY / "native_desk_launcher.log"


def _load_env_file() -> None:
    """Load KEY=VALUE pairs from .env into os.environ without overriding.

    A lightweight replacement for python-dotenv: parses the .env file next
    to this script, skips comments and blank lines, and only sets variables
    that are not already present in the environment (so explicit shell
    exports always win). Missing file is a no-op.
    """
    env_path = APP_DIRECTORY / ".env"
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
        # Strip optional surrounding quotes.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        # Never override an explicit environment export.
        if key not in os.environ:
            os.environ[key] = value


def report(message: str, *, error: bool = False) -> None:
    try:
        LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
        with LAUNCHER_LOG_PATH.open("a", encoding="utf-8") as launcher_log:
            launcher_log.write(f"{message}\n")
    except OSError as log_error:
        stream = sys.stderr if error else sys.stdout
        if stream is not None:
            print(f"{message}\nCould not write launcher log: {log_error}", file=stream)
        return

    stream = sys.stderr if error else sys.stdout
    if stream is not None:
        print(message, file=stream)


def supervision() -> tuple[Heartbeat, CrashReporter]:
    """Liveness record and crash reporter for the short-lived launcher.

    Deliberately does NOT install the rotating JSONL file handler here: this
    process exits in seconds, and a persisted file handle would lock the log
    directory on Windows. The desk app configures structured JSONL logging
    itself; the launcher keeps its own plain-text startup log.
    """
    reporter = CrashReporter(
        bot_token=os.environ.get("FOREX_TELEGRAM_BOT_TOKEN", "").strip() or None,
        chat_id=os.environ.get("FOREX_TELEGRAM_CHAT_ID", "").strip() or None,
        enabled=os.environ.get("FOREX_SUPERVISION_ALERTS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
    )
    return Heartbeat(HEARTBEAT_PATH), reporter


def main() -> int:
    _load_env_file()
    if not APP_SCRIPT.is_file():
        report(f"Native desk script was not found: {APP_SCRIPT}", error=True)
        return 1
    heartbeat, crash_reporter = supervision()
    last_heartbeat = heartbeat.last()
    if (
        last_heartbeat is not None
        and last_heartbeat.status == "ok"
        and heartbeat.is_stale()
    ):
        # The app process will raise the Telegram alert; the launcher only
        # leaves a durable local warning so users see it without Telegram.
        report(
            "WARNING: the previous desk session ended without a clean shutdown "
            f"(last heartbeat cycle {last_heartbeat.cycle} is stale)."
        )
    try:
        LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("w", encoding="utf-8", buffering=1) as log_file:
            if sys.platform == "win32":
                creationflags = (
                    subprocess.DETACHED_PROCESS
                    | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                creationflags = 0

            process = subprocess.Popen(
                [sys.executable, str(APP_SCRIPT)],
                cwd=APP_DIRECTORY,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
    except (OSError, ValueError) as error:
        report(f"Could not launch the native desk: {error}", error=True)
        return 1

    log_file.close()
    try:
        exit_code = process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        report(
            "Forex Trading Desk started in the background. "
            "The console can now be closed; use the tray icon to restore or exit."
        )
        report(f"Process id: {process.pid}")
        report(f"Startup log: {LOG_PATH}")
        return 0

    try:
        startup_log = LOG_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        startup_log = f"Could not read startup log: {error}"
    report("The native desk exited during startup.", error=True)
    if startup_log.strip():
        report(startup_log, error=True)
    crash_text = startup_log.strip() or f"Process exited with code {exit_code}."
    crash_reporter.report(
        title="Native desk failed during startup",
        error=crash_text,
        context={
            "exit_code": exit_code,
            "pid": getattr(process, "pid", None),
        },
    )
    # Local, durable record even in log-only (no Telegram token) mode.
    report(f"Crash report recorded: {crash_text[:500]}", error=True)
    return exit_code or 1


if __name__ == "__main__":
    raise SystemExit(main())
