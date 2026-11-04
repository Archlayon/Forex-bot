from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

APP_DIRECTORY = Path(__file__).resolve().parent
APP_SCRIPT = APP_DIRECTORY / "native_desk.py"
LOG_DIRECTORY = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ForexTradingDesk" / "logs"
LOG_PATH = LOG_DIRECTORY / "native_desk.log"
LAUNCHER_LOG_PATH = LOG_DIRECTORY / "native_desk_launcher.log"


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


def main() -> int:
    if not APP_SCRIPT.is_file():
        report(f"Native desk script was not found: {APP_SCRIPT}", error=True)
        return 1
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
    return exit_code or 1


if __name__ == "__main__":
    raise SystemExit(main())
