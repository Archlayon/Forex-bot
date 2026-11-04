import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import start_native_desk


class NativeLauncherTests(unittest.TestCase):
    @unittest.skipIf(sys.platform != "win32", "launcher flags are Windows-only")
    def test_launcher_spawns_detached_process_with_startup_log(self):
        class RunningProcess:
            pid = 12345

            def wait(self, timeout):
                _ = timeout
                raise subprocess.TimeoutExpired("native_desk.py", timeout)

        with tempfile.TemporaryDirectory() as temporary:
            log_directory = Path(temporary)
            log_path = log_directory / "native_desk.log"
            output = io.StringIO()
            with (
                mock.patch.object(start_native_desk, "LOG_DIRECTORY", log_directory),
                mock.patch.object(start_native_desk, "LOG_PATH", log_path),
                mock.patch.object(
                    start_native_desk.subprocess,
                    "Popen",
                    return_value=RunningProcess(),
                ) as popen,
                contextlib.redirect_stdout(output),
            ):
                result = start_native_desk.main()

            self.assertEqual(result, 0)
            self.assertIn("console can now be closed", output.getvalue())
            command, = popen.call_args.args
            self.assertEqual(command[0], start_native_desk.sys.executable)
            self.assertEqual(command[1], str(start_native_desk.APP_SCRIPT))
            self.assertEqual(
                popen.call_args.kwargs["creationflags"],
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            self.assertEqual(popen.call_args.kwargs["cwd"], start_native_desk.APP_DIRECTORY)
            self.assertIs(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertTrue(log_path.exists())

    def test_launcher_reports_startup_exit_and_log(self):
        class ExitedProcess:
            def wait(self, timeout):
                _ = timeout
                return 1

        with tempfile.TemporaryDirectory() as temporary:
            log_directory = Path(temporary)
            log_path = log_directory / "native_desk.log"
            errors = io.StringIO()
            with (
                mock.patch.object(start_native_desk, "LOG_DIRECTORY", log_directory),
                mock.patch.object(start_native_desk, "LOG_PATH", log_path),
                mock.patch.object(
                    start_native_desk.subprocess,
                    "Popen",
                    return_value=ExitedProcess(),
                ),
                contextlib.redirect_stderr(errors),
            ):
                result = start_native_desk.main()
            self.assertEqual(result, 1)
            self.assertIn("exited during startup", errors.getvalue())

    def test_launcher_persists_startup_status_without_console(self):
        class RunningProcess:
            pid = 12345

            def wait(self, timeout):
                raise subprocess.TimeoutExpired("native_desk.py", timeout)

        with tempfile.TemporaryDirectory() as temporary:
            log_directory = Path(temporary)
            launcher_log_path = log_directory / "native_desk_launcher.log"
            with (
                mock.patch.object(start_native_desk, "LOG_DIRECTORY", log_directory),
                mock.patch.object(start_native_desk, "LOG_PATH", log_directory / "native_desk.log"),
                mock.patch.object(start_native_desk, "LAUNCHER_LOG_PATH", launcher_log_path),
                mock.patch.object(
                    start_native_desk.subprocess,
                    "Popen",
                    return_value=RunningProcess(),
                ),
                mock.patch.object(start_native_desk.sys, "stdout", None),
                mock.patch.object(start_native_desk.sys, "stderr", None),
            ):
                result = start_native_desk.main()

            self.assertEqual(result, 0)
            self.assertIn("started in the background", launcher_log_path.read_text())
            self.assertIn("Process id: 12345", launcher_log_path.read_text())


if __name__ == "__main__":
    unittest.main()
