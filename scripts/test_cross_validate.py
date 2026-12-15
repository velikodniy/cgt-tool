"""Run-level regressions: independent disagreement, absent coverage, and evidence."""

import io
import json
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast
from unittest.mock import patch

from cross_validation import adapters, cli
from cross_validation.adapters import (
    ORACLE_NAMES,
    decode_oracle_report,
    decode_tool_report,
    oracle_command,
    oracle_identity,
)
from cross_validation.comparison import compare_reports
from cross_validation.transactions import decode_transactions

REPO = Path(__file__).resolve().parents[1]


def oracle_data(name: str, gain: str = "-19.86") -> dict[str, object]:
    return {
        "schema_version": 1,
        "oracle": {"name": name, "version": oracle_identity(name).version},
        "disposals": [
            {
                "date": "2018-08-28",
                "ticker": "GB00B41YBW71",
                "period": "2018/19",
                "quantity": "10",
                "gross_proceeds": "46.70",
                "proceeds": "34.20",
                "allowable_cost": "54.07",
                "gain_or_loss": gain,
                "matches": [
                    {
                        "rule": "SameDay",
                        "quantity": "10",
                        "acquisition_date": "2018-08-28",
                    }
                ],
            }
        ],
        "holdings": [],
        "income": [
            {"period": "2018/19", "dividend_income": "0", "dividend_tax_paid": "0"}
        ],
        "capabilities": {
            "compared": ["disposals", "matches", "holdings", "income"],
            "unavailable": {},
        },
    }


def oracle_process(data: dict[str, object]) -> list[str]:
    identity = {**data, "disposals": [], "holdings": [], "income": []}
    return [
        sys.executable,
        "-c",
        f"import sys; print({json.dumps(identity)!r} if '--identity' in sys.argv else {json.dumps(data)!r})",
    ]


def tool_process(report: dict[str, object], *, rename_report: bool = True) -> list[str]:
    return [
        sys.executable,
        "-c",
        f"""
import json
import sys
from pathlib import Path

report = json.loads({json.dumps(report)!r})
transactions = report.get("transactions", [])
path = Path(sys.argv[2])
if sys.argv[1] == "parse":
    print(json.dumps(transactions))
else:
    if {rename_report!r} and path.name == "ticker-renaming.cgt":
        tickers = {{
            row["ticker"]: line.split()[2]
            for row, line in zip(transactions, path.read_text().splitlines(), strict=True)
        }}
        for row in [
            *report["holdings"],
            *(row for year in report["tax_years"] for row in year["disposals"]),
            *transactions,
        ]:
            row["ticker"] = tickers[row["ticker"]]
    print(json.dumps(report))
""",
    ]


class RunnerPolicyTests(unittest.TestCase):
    def run_validation(
        self, data: dict[str, dict[str, object]], *, rename_report: bool = True
    ) -> tuple[int, dict[str, object], str, bool]:
        report = json.loads(
            (REPO / "tests/json/Simple.json").read_text(encoding="utf-8")
        )
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory) / "evidence"
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch.object(
                    cli,
                    "resolve_cgt_tool",
                    return_value=tool_process(report, rename_report=rename_report),
                ),
                patch.object(
                    cli,
                    "oracle_command",
                    side_effect=lambda name, _path: oracle_process(data[name]),
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli.main(
                    [
                        str(REPO / "tests/inputs/Simple.cgt"),
                        "--artifacts",
                        str(artifacts),
                    ]
                )
            results = json.loads(
                (artifacts / "results.json").read_text(encoding="utf-8")
            )
            bundles = (
                list((artifacts / "cases").glob("*/case.json"))
                if (artifacts / "cases").exists()
                else []
            )
            return code, results, stdout.getvalue() + stderr.getvalue(), bool(bundles)

    def test_either_oracles_one_penny_difference_fails_despite_other_agreeing(
        self,
    ) -> None:
        for differing in ORACLE_NAMES:
            with self.subTest(differing=differing):
                data = {
                    name: oracle_data(name, "-19.85" if name == differing else "-19.86")
                    for name in ORACLE_NAMES
                }
                code, results, output, bundled = self.run_validation(data)
                self.assertEqual(code, 1)
                self.assertEqual(results["outcome"], "FAIL")
                self.assertIn("gain_or_loss", output)
                self.assertIn("0.01", output)
                self.assertTrue(bundled)

    def test_missing_disposal_does_not_count_as_completed_matching(self) -> None:
        data = {name: oracle_data(name) for name in ORACLE_NAMES}
        data["cgt-calc"]["disposals"] = []
        code, results, output, _ = self.run_validation(data)
        self.assertEqual(code, 1, output)
        summary = cast(dict[str, dict[str, dict[str, int]]], results["summary"])
        self.assertEqual(summary["cgt-calc"]["matches"]["completed"], 0)
        self.assertEqual(summary["cgt-calc"]["disposals"]["unexpected"], 1)
        self.assertEqual(summary["cgtcalc"]["matches"]["completed"], 1)
        self.assertEqual(summary["cgtcalc"]["years"]["completed"], 1)

    def test_swift_expected_identity_comes_from_resolved_pin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            lock = repo / "scripts/adapters/swift/Package.resolved"
            lock.parent.mkdir(parents=True)
            revision = "a" * 40
            lock.write_text(
                json.dumps(
                    {"pins": [{"identity": "cgtcalc", "state": {"revision": revision}}]}
                ),
                encoding="utf-8",
            )
            with patch.object(adapters, "REPO", repo):
                self.assertEqual(oracle_identity("cgtcalc").version, revision)

    def test_report_that_ignores_ticker_renaming_fails(self) -> None:
        code, results, output, bundled = self.run_validation(
            {name: oracle_data(name) for name in ORACLE_NAMES}, rename_report=False
        )
        self.assertEqual(code, 1)
        self.assertEqual(results["outcome"], "FAIL")
        self.assertTrue(bundled)
        self.assertIn("Unexpected ticker in renamed report: GB00B41YBW71", output)

    def test_permutation_preserves_split_before_same_day_unsplit(self) -> None:
        report = {
            "tax_years": [],
            "holdings": [{"ticker": "V0", "quantity": "3", "total_cost": "30"}],
            "transactions": [
                {
                    "date": "2024-01-01",
                    "action": "BUY",
                    "ticker": "V0",
                    "amount": "3",
                    "price": {"amount": "10", "currency": "GBP"},
                    "fees": {"amount": "0", "currency": "GBP"},
                },
                {"date": "2024-01-02", "action": "SPLIT", "ticker": "V0", "ratio": "2"},
                {
                    "date": "2024-01-02",
                    "action": "UNSPLIT",
                    "ticker": "V0",
                    "ratio": "2",
                },
            ],
        }
        transactions = decode_transactions(report["transactions"])
        case = cli.CaseResult("reorganizations", "reorganizations.cgt", "0" * 64)
        case.reports["cgt-tool"] = decode_tool_report(report)
        with tempfile.TemporaryDirectory() as directory:
            context = cli.RunContext(
                tuple(tool_process(report)),
                {},
                (),
                Path(directory),
                Path(directory),
                {},
            )
            cli.check_metamorphic(case, transactions, context)
        self.assertEqual(case.findings, [])
        actions = [
            line.split()[1]
            for line in case.converted["transform-permutation"].splitlines()
        ]
        self.assertLess(actions.index("SPLIT"), actions.index("UNSPLIT"))
        renamed = case.converted["transform-ticker-renaming"].splitlines()
        self.assertNotIn("V0", {line.split()[2] for line in renamed})

    def test_malformed_calculator_output_is_not_an_empty_success(self) -> None:
        data = {name: oracle_data(name) for name in ORACLE_NAMES}
        data["cgt-calc"]["disposals"] = [{}]
        code, results, output, bundled = self.run_validation(data)
        self.assertEqual(code, 1)
        self.assertEqual(results["outcome"], "FAIL")
        self.assertIn("error", output.lower())
        self.assertTrue(bundled)

    def test_missing_required_binary_writes_run_level_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory) / "evidence"
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch.dict(
                    "os.environ", {"CGT_TOOL_BIN": str(Path(directory) / "missing")}
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli.main(
                    [
                        str(REPO / "tests/inputs/Simple.cgt"),
                        "--artifacts",
                        str(artifacts),
                    ]
                )
            results = json.loads(
                (artifacts / "results.json").read_text(encoding="utf-8")
            )
            self.assertEqual(code, 1)
            self.assertEqual(results["outcome"], "FAIL")
            self.assertIn("Required executable", stderr.getvalue())
            self.assertTrue(results["errors"])

    def test_empty_results_cannot_complete_a_comparison(self) -> None:
        empty_tool: dict[str, object] = {
            "tax_years": [],
            "holdings": [],
            "transactions": [],
        }
        data = {
            name: {**oracle_data(name), "disposals": [], "holdings": [], "income": []}
            for name in ORACLE_NAMES
        }
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with (
                patch.object(
                    cli, "resolve_cgt_tool", return_value=tool_process(empty_tool)
                ),
                patch.object(
                    cli,
                    "oracle_command",
                    side_effect=lambda name, _path: oracle_process(data[name]),
                ),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                code = cli.main(
                    [str(REPO / "tests/inputs/Simple.cgt"), "--artifacts", directory]
                )
            self.assertEqual(code, 1)
            self.assertIn("zero substantive", output.getvalue())
            self.assertIn("NO INDEPENDENT COMPARISON", output.getvalue())

    def test_broken_invariant_is_persisted_and_reproduced_by_replay(self) -> None:
        report = json.loads(
            (REPO / "tests/json/Simple.json").read_text(encoding="utf-8")
        )
        report["tax_years"][0]["net_gain"] = "-19.85"
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory) / "original"
            output = io.StringIO()
            with (
                patch.object(
                    cli, "resolve_cgt_tool", return_value=tool_process(report)
                ),
                patch.object(
                    cli,
                    "oracle_command",
                    side_effect=lambda name, _path: oracle_process(oracle_data(name)),
                ),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                code = cli.main(
                    [
                        str(REPO / "tests/inputs/Simple.cgt"),
                        "--artifacts",
                        str(artifacts),
                    ]
                )
                bundle = next((artifacts / "cases").iterdir())
                replay_code = cli.main(
                    [
                        "--replay",
                        str(bundle),
                        "--artifacts",
                        str(Path(directory) / "replay"),
                    ]
                )
            self.assertEqual((code, replay_code), (1, 1))
            original = json.loads(
                (artifacts / "results.json").read_text(encoding="utf-8")
            )
            replay = json.loads(
                (Path(directory) / "replay/results.json").read_text(encoding="utf-8")
            )
            for result in (original, replay):
                findings = result["cases"][0]["findings"]
                self.assertTrue(
                    any(
                        item["field"].endswith("/net_gain")
                        and item["kind"] == "difference"
                        for item in findings
                    )
                )
            manifest = json.loads((bundle / "case.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["input_sha256"],
                cli.sha256((bundle / "input.cgt").read_bytes()),
            )

    def test_all_unsupported_selected_oracles_fail_coverage(self) -> None:
        report = json.loads(
            (REPO / "tests/json/WithAssetEventsBB.json").read_text(encoding="utf-8")
        )
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with (
                patch.object(
                    cli, "resolve_cgt_tool", return_value=tool_process(report)
                ),
                patch.object(
                    cli,
                    "oracle_command",
                    side_effect=lambda name, _path: oracle_process(oracle_data(name)),
                ),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                code = cli.main(
                    [
                        str(REPO / "tests/inputs/WithAssetEventsBB.cgt"),
                        "--oracles",
                        "cgt-calc",
                        "--artifacts",
                        directory,
                    ]
                )
            self.assertEqual(code, 1)
            result = json.loads(
                (Path(directory) / "results.json").read_text(encoding="utf-8")
            )
            self.assertTrue(
                all(
                    count["completed"] == 0
                    for count in result["summary"]["cgt-calc"].values()
                )
            )
            self.assertIn("zero substantive", output.getvalue())

    def test_random_trades_cannot_claim_missing_income_motif_coverage(self) -> None:
        from cross_validation.models import Capabilities

        case = cli.CaseResult("generated", "generated/v1/2119/10/cash_income", "a" * 64)
        case.metadata = {"seed": 2119, "cycle": 0, "family": "cash_income"}
        case.capabilities["cgtcalc"] = Capabilities(
            frozenset(("disposals", "matches", "holdings")),
            {"income": "Cash income is unavailable"},
        )
        case.observations["cgtcalc"] = {"disposals": ("2021/22|2021-07-14|R0",)}
        coverage, _errors = cli.check_generated_coverage(
            [case], ["cgtcalc"], [(2119, 0)]
        )
        income = next(row for row in coverage if row["family"] == "cash_income")
        self.assertEqual(income["outcome"], "unsupported")
        self.assertIn("Cash income", str(income["reason"]))

    def test_random_trades_cannot_replace_a_missing_capital_motif(self) -> None:
        from cross_validation.models import Capabilities

        case = cli.CaseResult("generated", "generated/v1/2119/0/pool", "a" * 64)
        case.metadata = {"seed": 2119, "cycle": 0, "family": "pool"}
        case.capabilities["cgtcalc"] = Capabilities(
            frozenset(("disposals", "matches", "holdings", "income")), {}
        )
        tool = json.loads((REPO / "tests/json/Simple.json").read_text(encoding="utf-8"))
        case.reports["cgt-tool"] = decode_tool_report(tool)
        case.reports["cgtcalc"] = decode_oracle_report(
            oracle_data("cgtcalc"),
            oracle_identity("cgtcalc"),
        )
        case.observations["cgtcalc"] = compare_reports(
            case.reports["cgt-tool"], case.reports["cgtcalc"]
        ).observations
        coverage, errors = cli.check_generated_coverage(
            [case], ["cgtcalc"], [(2119, 0)]
        )
        pool = next(row for row in coverage if row["family"] == "pool")
        self.assertEqual(pool["outcome"], "error")
        self.assertTrue(any("pool/cgtcalc" in error for error in errors))

    def test_python_only_replay_without_swift_preserves_selection_and_quoted_paths(
        self,
    ) -> None:
        report = json.loads(
            (REPO / "tests/json/Simple.json").read_text(encoding="utf-8")
        )

        def oracle(name: str, swift: Path | None) -> list[str]:
            if name == "cgt-calc":
                return oracle_process(oracle_data(name))
            return oracle_command(name, swift)

        with tempfile.TemporaryDirectory(prefix="replay 'space ") as directory:
            artifacts = Path(directory) / "original evidence"
            output = io.StringIO()
            with (
                patch.object(
                    cli, "resolve_cgt_tool", return_value=tool_process(report)
                ),
                patch.object(cli, "oracle_command", side_effect=oracle),
                patch.dict(
                    "os.environ",
                    {"CGT_SWIFT_ORACLE_BIN": str(Path(directory) / "absent swift")},
                ),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                original_code = cli.main(
                    [
                        str(REPO / "tests/inputs/Simple.cgt"),
                        "--oracles",
                        "cgt-calc",
                        "--artifacts",
                        str(artifacts),
                    ]
                )
                original = json.loads(
                    (artifacts / "results.json").read_text(encoding="utf-8")
                )
                bundle = Path(original["cases"][0]["bundle_path"])
                saved_command = shlex.split(original["cases"][0]["replay_command"])
                replay_dir = Path(directory) / "replayed evidence"
                direct_code = cli.main(
                    ["--replay", str(bundle), "--artifacts", str(replay_dir)]
                )
                command_code = cli.main(
                    [
                        *saved_command[2:],
                        "--artifacts",
                        str(Path(directory) / "command replay"),
                    ]
                )
            self.assertEqual(
                (original_code, direct_code, command_code), (0, 0, 0), output.getvalue()
            )
            replayed = json.loads(
                (replay_dir / "results.json").read_text(encoding="utf-8")
            )
            self.assertEqual(set(replayed["summary"]), {"cgt-calc"})
            self.assertEqual(
                replayed["summary"]["cgt-calc"]["disposals"]["completed"], 1
            )
            self.assertEqual(
                replayed["cases"][0]["findings"], original["cases"][0]["findings"]
            )
            manifest = json.loads((bundle / "case.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["oracle_versions"],
                {"cgt-calc": oracle_identity("cgt-calc").version},
            )

    def test_same_input_records_replay_their_own_swift_override(self) -> None:
        report = json.loads(
            (REPO / "tests/json/Simple.json").read_text(encoding="utf-8")
        )

        def oracle(name: str, swift: Path | None) -> list[str]:
            return (
                oracle_process(oracle_data(name))
                if name == "cgt-calc"
                else oracle_command(name, swift)
            )

        with tempfile.TemporaryDirectory(prefix="bridge 'space ") as directory:
            artifacts = Path(directory) / "shared evidence"
            bridge = Path(directory) / "custom bridge"
            data = oracle_data("cgtcalc")
            identity = {**data, "disposals": [], "holdings": [], "income": []}
            bridge.write_text(
                f"#!{sys.executable}\nimport sys\nprint({json.dumps(identity)!r} if '--identity' in sys.argv else {json.dumps(data)!r})\n",
                encoding="utf-8",
            )
            bridge.chmod(0o755)
            output = io.StringIO()
            with (
                patch.object(
                    cli, "resolve_cgt_tool", return_value=tool_process(report)
                ),
                patch.object(cli, "oracle_command", side_effect=oracle),
                patch.dict(
                    "os.environ",
                    {"CGT_SWIFT_ORACLE_BIN": str(Path(directory) / "absent bridge")},
                ),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                python_code = cli.main(
                    [
                        str(REPO / "tests/inputs/Simple.cgt"),
                        "--oracles",
                        "cgt-calc",
                        "--artifacts",
                        str(artifacts),
                    ]
                )
                swift_code = cli.main(
                    [
                        str(REPO / "tests/inputs/Simple.cgt"),
                        "--oracles",
                        "cgtcalc",
                        "--swift-oracle",
                        str(bridge),
                        "--artifacts",
                        str(artifacts),
                    ]
                )
                swift_result = json.loads(
                    (artifacts / "results.json").read_text(encoding="utf-8")
                )
                bundle = Path(swift_result["cases"][0]["bundle_path"])
                saved_command = shlex.split(swift_result["cases"][0]["replay_command"])
                replay_dir = Path(directory) / "swift replay"
                direct_code = cli.main(
                    ["--replay", str(bundle), "--artifacts", str(replay_dir)]
                )
                command_code = cli.main(
                    [
                        *saved_command[2:],
                        "--artifacts",
                        str(Path(directory) / "command replay"),
                    ]
                )
            self.assertEqual(
                (python_code, swift_code, direct_code, command_code),
                (0, 0, 0, 0),
                output.getvalue(),
            )
            replayed = json.loads(
                (replay_dir / "results.json").read_text(encoding="utf-8")
            )
            self.assertEqual(set(replayed["summary"]), {"cgtcalc"})
            self.assertEqual(
                replayed["summary"]["cgtcalc"]["disposals"]["completed"], 1
            )
            self.assertEqual(
                replayed["cases"][0]["findings"], swift_result["cases"][0]["findings"]
            )
            self.assertEqual(
                replayed["run"]["oracles"]["cgtcalc"]["command"],
                [str(bridge.resolve())],
            )
