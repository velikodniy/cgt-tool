"""Subprocess evidence, binary selection, and standalone converter regressions."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType
from typing import cast
from unittest.mock import patch

from cross_validation import process
from cross_validation.models import ValidationError


class ProcessTests(unittest.TestCase):
    def test_success_preserves_unicode_stderr_and_literal_arguments(self) -> None:
        command = [
            sys.executable,
            "-c",
            "import sys; print(sys.argv[1]); print('diagnostic £', file=sys.stderr)",
            "a space; $(not-a-shell) £",
        ]
        result = process.run_process(command)
        self.assertEqual(result.argv, tuple(command))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.require_success(), "a space; $(not-a-shell) £\n")
        self.assertEqual(result.stderr, "diagnostic £\n")
        self.assertFalse(result.timed_out)
        self.assertIsNone(result.error)

    def test_utf8_stdin_working_directory_and_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = process.run_process(
                [
                    sys.executable,
                    "-c",
                    "import os,sys; print(os.getcwd()); "
                    "print(os.environ['VALIDATION_MARKER']); "
                    "sys.stdout.write(sys.stdin.read())",
                ],
                input_text="input £\n",
                cwd=directory,
                env={**os.environ, "VALIDATION_MARKER": "isolated"},
            )
            self.assertEqual(
                result.require_success(),
                f"{Path(directory).resolve()}\nisolated\ninput £\n",
            )

    def test_nonzero_exit_retains_both_streams_and_status(self) -> None:
        result = process.run_process(
            [
                sys.executable,
                "-c",
                "import sys; print('partial result'); "
                "print('invalid input', file=sys.stderr); sys.exit(7)",
            ]
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, "partial result\n")
        self.assertEqual(result.stderr, "invalid input\n")
        with self.assertRaises(ValidationError) as raised:
            result.require_success()
        for detail in ("exited 7", sys.executable, "partial result", "invalid input"):
            self.assertIn(detail, str(raised.exception))

    def test_missing_executable_is_captured_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "missing executable")
            result = process.run_process([missing, "parse", "input.cgt"])
        self.assertIsNone(result.returncode)
        self.assertIsNotNone(result.error)
        self.assertFalse(result.timed_out)
        with self.assertRaises(ValidationError) as raised:
            result.require_success()
        self.assertIn(missing, str(raised.exception))
        self.assertIn(str(result.error), str(raised.exception))

    def test_timeout_preserves_partial_utf8_bytes_and_diagnostics(self) -> None:
        result = process.run_process(
            [
                sys.executable,
                "-c",
                "import os,time; os.write(1, b'partial \\xc2\\xa3\\xe2'); "
                "os.write(2, b'before timeout'); time.sleep(30)",
            ],
            timeout=1,
        )
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.returncode)
        self.assertEqual(result.stdout, "partial £\ufffd")
        self.assertEqual(result.stderr, "before timeout")
        with self.assertRaises(ValidationError) as raised:
            result.require_success()
        for detail in ("Timed out after 1 seconds", "partial £", "before timeout"):
            self.assertIn(detail, str(raised.exception))

    def test_invalid_utf8_diagnostics_do_not_mask_exit_failure(self) -> None:
        result = process.run_process(
            [
                sys.executable,
                "-c",
                "import os; os.write(2, b'bad \\xff'); raise SystemExit(3)",
            ]
        )
        self.assertEqual(result.stderr, "bad \ufffd")
        with self.assertRaisesRegex(ValidationError, "exited 3"):
            result.require_success()


class BinarySelectionTests(unittest.TestCase):
    def test_explicit_binary_override_is_one_command_token(self) -> None:
        with patch.dict(os.environ, {"CGT_TOOL_BIN": "/tmp/my build/cgt-tool"}):
            self.assertEqual(process.find_cgt_tool(), ["/tmp/my build/cgt-tool"])

    def test_newest_build_comes_from_the_script_repository(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            name = "cgt-tool.exe" if os.name == "nt" else "cgt-tool"
            debug = repo / "target" / "debug" / name
            release = repo / "target" / "release" / name
            for path, timestamp in ((debug, 200), (release, 100)):
                path.parent.mkdir(parents=True)
                path.write_text("test binary", encoding="utf-8")
                os.utime(path, (timestamp, timestamp))
            with (
                patch.object(process, "REPO", repo),
                patch.dict(os.environ, {"CGT_TOOL_BIN": ""}),
                patch.object(
                    subprocess, "run", side_effect=AssertionError("PATH lookup")
                ),
            ):
                self.assertEqual(process.find_cgt_tool(), [str(debug)])
            os.utime(release, (300, 300))
            with (
                patch.object(process, "REPO", repo),
                patch.dict(os.environ, {"CGT_TOOL_BIN": ""}),
            ):
                self.assertEqual(process.find_cgt_tool(), [str(release)])

    def test_missing_build_uses_this_repository_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            with (
                patch.object(process, "REPO", repo),
                patch.dict(os.environ, {"CGT_TOOL_BIN": ""}),
                patch.object(
                    subprocess, "run", side_effect=AssertionError("PATH lookup")
                ),
            ):
                self.assertEqual(
                    process.find_cgt_tool(),
                    [
                        "cargo",
                        "run",
                        "--quiet",
                        "--manifest-path",
                        str(repo / "Cargo.toml"),
                        "--",
                    ],
                )

    def test_resolve_path_override_before_working_directory_changes(self) -> None:
        relative = os.path.relpath(sys.executable)
        with patch.dict(os.environ, {"CGT_TOOL_BIN": relative}):
            self.assertEqual(
                process.resolve_cgt_tool(), [str(Path(sys.executable).resolve())]
            )

    def test_resolve_rejects_missing_explicit_binary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "missing")
            with patch.dict(os.environ, {"CGT_TOOL_BIN": missing}):
                with self.assertRaisesRegex(ValidationError, "Required executable"):
                    process.resolve_cgt_tool()


def _load_converter(filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "standalone_converter", Path(__file__).with_name(filename)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ConverterCliTests(unittest.TestCase):
    def run_converter(
        self, filename: str, transactions_json: str
    ) -> tuple[int, str, str, str]:
        module = _load_converter(filename)
        main = cast(Callable[[Sequence[str] | None], int], module.main)
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input with spaces.cgt"
            input_path.write_text("parser fixture", encoding="utf-8")
            program = f"print({transactions_json!r})"
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch.object(
                    module,
                    "resolve_cgt_tool",
                    return_value=[sys.executable, "-c", program],
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                status = main([str(input_path)])
            return status, stdout.getvalue(), stderr.getvalue(), str(input_path)

    def test_positional_raw_cli_renders_header_and_trade(self) -> None:
        payload = json.dumps(
            [
                {
                    "date": "2024-01-01",
                    "ticker": "TEST",
                    "action": "BUY",
                    "amount": "2",
                    "price": {"amount": "10", "currency": "GBP"},
                    "fees": {"amount": "1", "currency": "GBP"},
                }
            ]
        )
        status, stdout, stderr, _ = self.run_converter("convert-to-raw.py", payload)
        self.assertEqual(status, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            stdout.splitlines(),
            [
                "date,action,symbol,quantity,price,fees,currency",
                "2024-01-01,BUY,TEST,2,10,1,GBP",
            ],
        )

    def test_cash_income_omission_is_explicit_on_stderr(self) -> None:
        payload = json.dumps(
            [
                {
                    "date": "2024-01-01",
                    "ticker": "TEST",
                    "action": "DIVIDEND",
                    "total_value": {"amount": "10", "currency": "GBP"},
                    "tax_paid": {"amount": "2", "currency": "GBP"},
                }
            ]
        )
        for filename in ("convert-to-raw.py", "convert-to-cgtcalc.py"):
            with self.subTest(filename=filename):
                status, _, stderr, _ = self.run_converter(filename, payload)
                self.assertEqual(status, 0)
                self.assertIn("Omitted:", stderr)
                self.assertIn("DIVIDEND", stderr)

    def test_fatal_conversion_never_emits_partial_output(self) -> None:
        payload = json.dumps(
            [
                {
                    "date": "2024-01-01",
                    "ticker": "TEST",
                    "action": "BUY",
                    "amount": "2",
                    "price": {"amount": "10", "currency": "GBP"},
                    "fees": {"amount": "1", "currency": "GBP"},
                },
                {
                    "date": "2024-01-02",
                    "ticker": "TEST",
                    "action": "BUY",
                    "amount": "2",
                    "price": {"amount": "10", "currency": "USD"},
                    "fees": {"amount": "1", "currency": "EUR"},
                },
            ]
        )
        for filename in ("convert-to-raw.py", "convert-to-cgtcalc.py"):
            with self.subTest(filename=filename):
                status, stdout, stderr, _ = self.run_converter(filename, payload)
                self.assertEqual(status, 1)
                self.assertEqual(stdout, "")
                self.assertIn("Unsupported:", stderr)

    def test_invalid_parser_json_is_not_empty_success(self) -> None:
        for filename in ("convert-to-raw.py", "convert-to-cgtcalc.py"):
            with self.subTest(filename=filename):
                status, stdout, stderr, _ = self.run_converter(filename, "not JSON")
                self.assertEqual(status, 1)
                self.assertEqual(stdout, "")
                self.assertIn("Error:", stderr)


if __name__ == "__main__":
    unittest.main()
