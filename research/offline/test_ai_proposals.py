import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from ai_proposals import (
    DevelopmentSummary,
    JsonCLIProvider,
    ProposalError,
    ProposalLimits,
    propose_strategies,
)

SUMMARY = DevelopmentSummary(
    bars_tested=120,
    trade_count=7,
    final_equity=10_125.5,
    max_drawdown=80.0,
    max_drawdown_fraction=0.008,
)


class FakeProvider:
    def __init__(self, response):
        self.response = response
        self.request = None
        self.budgets = None

    def generate(self, request_json, *, timeout_seconds, max_stdout_bytes):
        self.request = json.loads(request_json)
        self.budgets = (timeout_seconds, max_stdout_bytes)
        return self.response


def cli_script(source):
    directory = tempfile.TemporaryDirectory()
    path = Path(directory.name) / "provider"
    path.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    path.chmod(0o700)
    return directory, path


class AIProposalTests(unittest.TestCase):
    def test_fake_local_provider_gets_only_sanitized_summary_and_returns_allowlist(
        self,
    ):
        provider = FakeProvider(
            b'{"proposals":[{"fast_period":4,"slow_period":18,"allow_short":true}]}'
        )
        limits = ProposalLimits(
            max_proposals=2, timeout_seconds=1.25, max_stdout_bytes=512
        )
        result = propose_strategies(SUMMARY, provider, limits)
        self.assertEqual(
            result, ({"fast_period": 4, "slow_period": 18, "allow_short": True},)
        )
        self.assertEqual(provider.budgets, (1.25, 512))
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
        self.assertNotIn("holdout", json.dumps(provider.request).lower())
        self.assertNotIn("timestamp", json.dumps(provider.request).lower())
        self.assertEqual(provider.request["max_proposals"], 2)

    def test_rejects_malformed_json(self):
        with self.assertRaises(ProposalError):
            propose_strategies(SUMMARY, FakeProvider(b"not json"))

    def test_rejects_extra_fields_bad_types_and_out_of_bounds(self):
        responses = [
            b'{"proposals":[{"fast_period":4,"slow_period":18,"allow_short":false,"code":"x"}]}',
            b'{"proposals":[{"fast_period":true,"slow_period":18,"allow_short":false}]}',
            b'{"proposals":[{"fast_period":18,"slow_period":18,"allow_short":false}]}',
            b'{"proposals":[{"fast_period":1,"slow_period":201,"allow_short":false}]}',
            b'{"proposals":[{"fast_period":4,"slow_period":18,"allow_short":false}],"command":"x"}',
        ]
        for response in responses:
            with self.subTest(response=response), self.assertRaises(ProposalError):
                propose_strategies(SUMMARY, FakeProvider(response))

    def test_rejects_duplicate_keys_and_count_over_cap(self):
        with self.assertRaises(ProposalError):
            propose_strategies(
                SUMMARY, FakeProvider(b'{"proposals":[],"proposals":[]}')
            )
        too_many = (
            b'{"proposals":['
            + b'{"fast_period":2,"slow_period":3,"allow_short":false},' * 3
            + b'{"fast_period":2,"slow_period":3,"allow_short":false}]}'
        )
        with self.assertRaises(ProposalError):
            propose_strategies(
                SUMMARY, FakeProvider(too_many), ProposalLimits(max_proposals=3)
            )

    @unittest.skipUnless(
        sys.platform.startswith("linux"), "test CLI script uses a POSIX shebang"
    )
    def test_adapter_timeout(self):
        directory, path = cli_script("import time\ntime.sleep(2)\n")
        try:
            with self.assertRaisesRegex(ProposalError, "timed out"):
                propose_strategies(
                    SUMMARY, JsonCLIProvider(path), ProposalLimits(timeout_seconds=0.1)
                )
        finally:
            directory.cleanup()

    @unittest.skipUnless(
        sys.platform.startswith("linux"), "test CLI script uses a POSIX shebang"
    )
    def test_adapter_enforces_stdout_cap(self):
        directory, path = cli_script(
            "import sys\nsys.stdin.read()\nsys.stdout.write('x' * 100000)\n"
        )
        try:
            with self.assertRaisesRegex(ProposalError, "stdout exceeded"):
                propose_strategies(
                    SUMMARY, JsonCLIProvider(path), ProposalLimits(max_stdout_bytes=128)
                )
        finally:
            directory.cleanup()

    @unittest.skipUnless(
        sys.platform.startswith("linux"), "process-tree regression uses Linux /proc"
    )
    def test_adapter_timeout_kills_child_holding_stdout_within_deadline(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            pid_file = Path(temp_dir) / "child.pid"
            source = (
                "import pathlib,subprocess,sys\n"
                "sys.stdin.read()\n"
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
            )
            directory, path = cli_script(source)
            try:
                started = time.monotonic()
                with self.assertRaisesRegex(ProposalError, "timed out"):
                    propose_strategies(
                        SUMMARY,
                        JsonCLIProvider(path),
                        ProposalLimits(timeout_seconds=0.15),
                    )
                elapsed = time.monotonic() - started
                self.assertLess(
                    elapsed, 1.5, "provider exceeded the bounded timeout cleanup"
                )
                self.assertTrue(pid_file.exists(), "provider did not launch its child")
                child_pid = int(pid_file.read_text(encoding="utf-8"))

                # A killed orphan can briefly remain as a zombie until init
                # reaps it; it must not remain an executing process.
                for _ in range(50):
                    stat_path = Path(f"/proc/{child_pid}/stat")
                    if not stat_path.exists():
                        break
                    state = (
                        stat_path.read_text(encoding="utf-8")
                        .split(") ", 1)[1]
                        .split()[0]
                    )
                    if state == "Z":
                        break
                    time.sleep(0.02)
                else:
                    self.fail(f"provider child {child_pid} was left running")
            finally:
                directory.cleanup()

    def test_cli_path_injection_and_non_absolute_paths_rejected(self):
        for unsafe in ("provider", "-c", "; touch /tmp/nope"):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                JsonCLIProvider(unsafe)

    @unittest.skipUnless(
        sys.platform.startswith("linux"), "test CLI script uses a POSIX shebang"
    )
    def test_cli_receives_only_json_request_and_returns_schema_response(self):
        source = (
            "import json,sys\n"
            "request=json.load(sys.stdin)\n"
            "assert set(request['development_summary']) == {'bars_tested','trade_count','final_equity','max_drawdown','max_drawdown_fraction'}\n"
            "print(json.dumps({'proposals':[{'fast_period':3,'slow_period':12,'allow_short':False}]}))\n"
        )
        directory, path = cli_script(source)
        try:
            result = propose_strategies(SUMMARY, JsonCLIProvider(path))
            self.assertEqual(result[0]["fast_period"], 3)
        finally:
            directory.cleanup()

    def test_summary_rejects_non_integer_counts_and_nonfinite_values(self):
        with self.assertRaises(ValueError):
            DevelopmentSummary(True, 1, 100.0, 0, 0)
        with self.assertRaises(ValueError):
            DevelopmentSummary(10, 1, float("nan"), 0, 0)


if __name__ == "__main__":
    unittest.main()
