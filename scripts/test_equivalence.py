"""Offline equivalence gates using real subprocesses and isolated goldens."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import equivalence as eq
from cross_validation.process import run_process


def report() -> eq.View:
    return {
        "tax_years": [
            {
                "period": "2023/24",
                "disposal_count": 1,
                "total_gain": "12",
                "total_loss": "0",
                "net_gain": "12",
                "gross_proceeds": "30",
                "total_allowable_cost": "18",
                "exempt_amount": "6000",
                "taxable_gain": "0",
                "dividend_income": "0",
                "dividend_tax_paid": "0",
                "disposals": [
                    {
                        "date": "2024-01-01",
                        "ticker": "CHECK",
                        "quantity": "3",
                        "gross_proceeds": "30",
                        "proceeds": "30",
                        "matches": [
                            {
                                "rule": "BedAndBreakfast",
                                "quantity": "1",
                                "allowable_cost": "6",
                                "gain_or_loss": "4",
                                "acquisition_date": "2024-01-02",
                            },
                            {
                                "rule": "BedAndBreakfast",
                                "quantity": "2",
                                "allowable_cost": "12",
                                "gain_or_loss": "8",
                                "acquisition_date": "2024-01-03",
                            },
                        ],
                    }
                ],
            }
        ],
        "holdings": [{"ticker": "CHECK", "quantity": "3", "total_cost": "18"}],
    }


def object_at(value: eq.Value, *path: str | int) -> eq.View:
    for key in path:
        if isinstance(key, int) and isinstance(value, list):
            value = value[key]
        elif isinstance(key, str) and isinstance(value, dict):
            value = value[key]
        else:
            raise AssertionError(f"wrong test path {path}")
    if not isinstance(value, dict):
        raise AssertionError(f"not an object at {path}")
    return value


class ViewTests(unittest.TestCase):
    def test_all_current_annual_financial_fields_compare(self) -> None:
        for field in eq.YEAR_MONEY:
            with self.subTest(field=field):
                before = report()
                after = copy.deepcopy(before)
                object_at(after, "tax_years", 0)[field] = "9.01"
                differences = eq.diff_views(eq.view(before), eq.view(after))
                self.assertEqual(len(differences), 1)
                self.assertTrue(differences[0][1].endswith(f".{field}"))

    def test_missing_money_is_not_zero(self) -> None:
        before = report()
        after = copy.deepcopy(before)
        del object_at(after, "tax_years", 0)["dividend_income"]
        differences = eq.diff_views(eq.view(before), eq.view(after))
        self.assertEqual(len(differences), 1)
        self.assertEqual(differences[0][3], "<absent>")

    def test_attribution_reassignment_does_not_disappear(self) -> None:
        for field in ("quantity", "allowable_cost", "gain_or_loss"):
            with self.subTest(field=field):
                before = report()
                after = copy.deepcopy(before)
                first = object_at(after, "tax_years", 0, "disposals", 0, "matches", 0)
                second = object_at(after, "tax_years", 0, "disposals", 0, "matches", 1)
                first[field], second[field] = second[field], first[field]
                differences = eq.diff_views(eq.view(before), eq.view(after))
                self.assertEqual(len(differences), 2)
                self.assertTrue(
                    all("BedAndBreakfast|2024-01-0" in item[1] for item in differences)
                )

    def test_unknown_fields_at_every_level_are_retained(self) -> None:
        paths: tuple[tuple[str | int, ...], ...] = (
            (),
            ("tax_years", 0),
            ("tax_years", 0, "disposals", 0),
            ("tax_years", 0, "disposals", 0, "matches", 0),
            ("holdings", 0),
        )
        for path in paths:
            with self.subTest(path=path):
                before = report()
                after = copy.deepcopy(before)
                object_at(after, *path)["future_field"] = {"nested": "new"}
                self.assertTrue(eq.diff_views(eq.view(before), eq.view(after)))

    def test_missing_top_collections_fail_closed(self) -> None:
        for field in ("tax_years", "holdings"):
            value = report()
            del value[field]
            normalized, error = eq.safe_view(value, "test")
            self.assertIsNone(normalized)
            self.assertIn(field, error or "")

    def test_duplicate_json_keys_are_rejected(self) -> None:
        for text in (
            '{"holdings": [], "holdings": []}',
            '{"nested": {"x": 1, "x": 2}}',
        ):
            with self.assertRaises(eq.ShapeError):
                eq.decode_json(text)

    def test_duplicate_report_identities_are_rejected(self) -> None:
        for field, path in (
            ("tax_years", ()),
            ("holdings", ()),
            ("disposals", ("tax_years", 0)),
        ):
            value = report()
            collection = object_at(value, *path)[field]
            self.assertIsInstance(collection, list)
            if not isinstance(collection, list):
                self.fail("invalid test fixture")
            collection.append(copy.deepcopy(collection[0]))
            with self.assertRaises(eq.ShapeError):
                eq.view(value)

    def test_decimal_date_and_rule_shapes_are_strict(self) -> None:
        invalid_values: tuple[eq.Value, ...] = (
            "NaN",
            "Infinity",
            "not-a-number",
            True,
            None,
            [],
        )
        for invalid in invalid_values:
            with self.subTest(invalid=invalid), self.assertRaises(eq.ShapeError):
                eq.dec(invalid)
        for text in ('{"n": NaN}', '{"n": Infinity}', '{"n": -Infinity}'):
            with self.assertRaises(eq.ShapeError):
                eq.decode_json(text)
        for field, invalid in (
            ("acquisition_date", "2024-02-30"),
            ("acquisition_date", "20240102"),
            ("acquisition_date", None),
            ("rule", "Other"),
        ):
            value = report()
            object_at(value, "tax_years", 0, "disposals", 0, "matches", 0)[field] = (
                invalid
            )
            with self.assertRaises(eq.ShapeError):
                eq.view(value)
        value = report()
        del object_at(value, "tax_years", 0, "disposals", 0, "matches", 0)[
            "acquisition_date"
        ]
        with self.assertRaises(eq.ShapeError):
            eq.view(value)

    def test_rounding_adjustment_optional_zero_current_contract_only(self) -> None:
        before = report()
        after = copy.deepcopy(before)
        object_at(after, "tax_years", 0, "disposals", 0)["rounding_adjustment"] = "0"
        self.assertFalse(eq.diff_views(eq.view(before), eq.view(after)))
        object_at(after, "tax_years", 0, "disposals", 0)["rounding_adjustment"] = "0.01"
        self.assertEqual(len(eq.diff_views(eq.view(before), eq.view(after))), 1)

    def test_historical_aliases_preserve_attribution(self) -> None:
        value = report()
        disposal = object_at(value, "tax_years", 0, "disposals", 0)
        disposal["rounding_adjustment"] = "0"
        disposal["qty"] = disposal.pop("quantity")
        disposal["legs"] = disposal.pop("matches")
        for index in range(2):
            match = object_at(value, "tax_years", 0, "disposals", 0, "legs", index)
            for modern, old in (
                ("quantity", "qty"),
                ("allowable_cost", "cost"),
                ("gain_or_loss", "gain"),
                ("acquisition_date", "acq_date"),
            ):
                match[old] = match.pop(modern)
        holding = object_at(value, "holdings", 0)
        holding["qty"] = holding.pop("quantity")
        holding["cost"] = holding.pop("total_cost")
        normalized = eq.view(value)
        self.assertFalse(eq.diff_views(eq.view(report()), normalized))
        self.assertIn(
            "BedAndBreakfast|2024-01-02",
            object_at(normalized, "disposals", "2023/24|2024-01-01|CHECK", "rules"),
        )

    def test_unknown_rules_field_is_not_overwritten_by_projection(self) -> None:
        before = report()
        after = copy.deepcopy(before)
        object_at(after, "tax_years", 0, "disposals", 0)["rules"] = "future metadata"
        self.assertTrue(eq.diff_views(eq.view(before), eq.view(after)))

    def test_unknown_leg_count_named_field_is_not_allowable_granularity(self) -> None:
        before = report()
        after = copy.deepcopy(before)
        before["legs"] = 1
        after["legs"] = 2
        self.assertEqual(
            eq.diff_views(eq.view(before), eq.view(after))[0][0], "semantic"
        )

    def test_leg_granularity_is_distinct_from_attribution(self) -> None:
        before = report()
        after = copy.deepcopy(before)
        matches = object_at(after, "tax_years", 0, "disposals", 0)["matches"]
        if not isinstance(matches, list):
            self.fail("invalid test fixture")
        original = object_at(matches, 0)
        original.update({"quantity": "0.5", "allowable_cost": "3", "gain_or_loss": "2"})
        matches.append(copy.deepcopy(original))
        differences = eq.diff_views(eq.view(before), eq.view(after))
        self.assertEqual([item[0] for item in differences], ["leg-granularity"])

    def test_match_quantity_aggregation_keeps_the_last_split_thirds_digit(self) -> None:
        fixture = eq.GOLDEN_JSON / "SplitThirds.json"
        before = eq.decode_json(fixture.read_text(encoding="utf-8"))
        after = copy.deepcopy(before)
        object_at(after, "tax_years", 0, "disposals", 0, "matches", 1)["quantity"] = (
            "1.3333333333333333333333333334"
        )
        differences = eq.diff_views(eq.view(before), eq.view(after))
        self.assertEqual(
            [difference[:2] for difference in differences],
            [("semantic", "disposals.2023~124|2024-02-01|ABC.rules.Section104|.qty")],
        )


class ExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="equivalence-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.json_dir = self.root / "json"
        self.json_dir.mkdir()
        self.plain_dir = self.root / "plain"
        self.plain_dir.mkdir()
        self.fixture = self.inputs / "Example.cgt"
        self.fixture.write_text("# offline subprocess fixture\n", encoding="utf-8")
        self.binary = self.root / "fake-tool"
        self.binary.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, sys\n"
            "fixture = pathlib.Path(sys.argv[2])\n"
            "assert fixture.is_absolute(), 'input path is not absolute'\n"
            "assert pathlib.Path.cwd().resolve() == pathlib.Path(os.environ['HOME']).resolve()\n"
            "assert pathlib.Path.cwd() != fixture.parent\n"
            "if fixture.with_suffix('.error').exists():\n"
            "    print('retained oracle diagnostic', file=sys.stderr)\n"
            "    sys.exit(9)\n"
            "if sys.argv[1] == 'parse':\n"
            "    suffix = '.parse.json'\n"
            "elif sys.argv[-1] == 'json':\n"
            "    suffix = '.live.json'\n"
            "else:\n"
            "    suffix = '.live.txt'\n"
            "sys.stdout.buffer.write(fixture.with_suffix(suffix).read_bytes())\n",
            encoding="utf-8",
        )
        self.binary.chmod(0o755)
        self.save_report(report())
        self.fixture.with_suffix(".live.txt").write_bytes(b"plain output\n")
        self.fixture.with_suffix(".parse.json").write_text("[]", encoding="utf-8")
        (self.json_dir / "Example.json").write_text(
            json.dumps(report()), encoding="utf-8"
        )
        (self.plain_dir / "Example.txt").write_bytes(b"plain output\n")
        self.addCleanup(patch.stopall)
        patch.object(eq, "INPUTS", self.inputs).start()
        patch.object(eq, "GOLDEN_JSON", self.json_dir).start()
        patch.object(eq, "GOLDEN_PLAIN", self.plain_dir).start()

    def save_report(self, value: eq.View) -> None:
        self.fixture.with_suffix(".live.json").write_text(
            json.dumps(value), encoding="utf-8"
        )

    def invoke(self, mode: str = "sweep", *extra: str) -> tuple[int, str]:
        arguments = ["--mode", mode, "--old", str(self.binary)]
        if mode != "sweep":
            arguments += ["--new", str(self.binary)]
        arguments.extend(extra)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = eq.main(arguments)
        return code, output.getvalue()

    def test_matching_goldens_pass_with_actual_isolated_program(self) -> None:
        code, output = self.invoke()
        self.assertEqual(code, 0, output)
        self.assertIn("MATCH", output)
        self.assertEqual(self.invoke("compare")[0], 0)
        self.assertEqual(self.invoke("parse")[0], 0)

    def test_missing_either_golden_fails(self) -> None:
        for path in (self.json_dir / "Example.json", self.plain_dir / "Example.txt"):
            with self.subTest(path=path):
                original = path.read_bytes()
                path.unlink()
                try:
                    code, output = self.invoke()
                    self.assertEqual(code, 1, output)
                    self.assertIn("golden ERROR", output)
                finally:
                    path.write_bytes(original)

    def test_changed_financial_field_and_added_live_field_fail(self) -> None:
        for field in ("taxable_gain", "future_financial_field"):
            changed = report()
            object_at(changed, "tax_years", 0)[field] = "1"
            self.save_report(changed)
            code, output = self.invoke()
            self.assertEqual(code, 1, output)
            self.assertIn(field, output)

    def test_sweep_compares_the_complete_ordered_transaction_echo(self) -> None:
        original = report()
        original["transactions"] = [
            {"date": "2024-01-01", "ticker": "CHECK", "action": "SPLIT", "ratio": "2"},
            {"date": "2024-01-02", "ticker": "CHECK", "action": "SPLIT", "ratio": "3"},
        ]
        (self.json_dir / "Example.json").write_text(
            json.dumps(original), encoding="utf-8"
        )
        self.save_report(original)
        self.assertEqual(self.invoke()[0], 0)

        changed = copy.deepcopy(original)
        object_at(changed, "transactions", 0)["ratio"] = "4"
        self.save_report(changed)
        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("transactions.0.ratio: 2 -> 4", output)

        reordered = copy.deepcopy(original)
        transactions = reordered["transactions"]
        if not isinstance(transactions, list):
            self.fail("invalid test fixture")
        transactions.reverse()
        self.save_report(reordered)
        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("transactions.0.date: 2024-01-01 -> 2024-01-02", output)

        self.save_report(report())
        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("transactions.", output)

    def test_sweep_rejects_identical_reports_with_noncurrent_schema(self) -> None:
        golden = self.json_dir / "Example.json"
        for field, change in (
            ("qty", {"qty": "3"}),
            ("quantity", {"quantity": 3}),
            ("matches", {"matches": None}),
        ):
            with self.subTest(field=field):
                invalid = report()
                object_at(invalid, "tax_years", 0, "disposals", 0).update(change)
                self.save_report(invalid)
                golden.write_text(json.dumps(invalid), encoding="utf-8")
                code, output = self.invoke()
                self.assertEqual(code, 1, output)
                self.assertIn("json ERROR", output)
                self.assertIn("json golden ERROR", output)
                self.assertIn(field, output)

    def test_process_capture_retains_exact_bytes_and_decoded_diagnostics(self) -> None:
        result = run_process(
            [
                sys.executable,
                "-c",
                "import os; os.write(1, b'line\\r\\n'); os.write(2, b'bad\\xff')",
            ]
        )
        self.assertEqual(result.stdout_bytes, b"line\r\n")
        self.assertEqual(result.stderr_bytes, b"bad\xff")
        self.assertEqual(result.stdout, "line\r\n")
        self.assertEqual(result.stderr, "bad\ufffd")

    def test_plain_comparison_preserves_crlf_bytes(self) -> None:
        self.fixture.with_suffix(".live.txt").write_bytes(b"plain output\r\n")
        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("byte diff", output)
        self.assertIn(r"\r\n", output)

    def test_process_failure_is_nonzero_and_stderr_is_retained(self) -> None:
        self.fixture.with_suffix(".error").touch()
        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("retained oracle diagnostic", output)
        self.assertIn("exited 9", output)
        self.assertIn("plain ERROR", output)

    def test_malformed_live_or_golden_json_fails(self) -> None:
        for path in (
            self.fixture.with_suffix(".live.json"),
            self.json_dir / "Example.json",
        ):
            original = path.read_bytes()
            for malformed in (
                '{"tax_years": []}',
                '{"tax_years": [], "tax_years": []}',
                "not json",
            ):
                with self.subTest(path=path, malformed=malformed):
                    path.write_text(malformed, encoding="utf-8")
                    try:
                        code, output = self.invoke()
                        self.assertEqual(code, 1, output)
                        self.assertIn("ERROR", output)
                    finally:
                        path.write_bytes(original)

    def test_empty_fixture_discovery_fails_all_modes(self) -> None:
        self.fixture.unlink()
        for mode in ("sweep", "compare", "parse"):
            with self.subTest(mode=mode):
                code, output = self.invoke(mode)
                self.assertEqual(code, 1, output)
                self.assertIn("no fixtures", output)

    def test_allow_both_errors_cannot_pass_zero_comparisons(self) -> None:
        self.fixture.with_suffix(".error").touch()
        for mode in ("compare", "parse"):
            code, output = self.invoke(mode, "--allow-both-error")
            self.assertEqual(code, 1, output)
            self.assertIn("BOTH-ERROR ALLOWED", output)
            self.assertIn("no fixtures were successfully compared", output)
            self.assertIn("allowed both-error: 1", output)

    def test_allowed_errors_with_a_real_comparison_still_pass(self) -> None:
        rejected = self.inputs / "Rejected.cgt"
        rejected.write_text("# deliberately rejected\n", encoding="utf-8")
        rejected.with_suffix(".error").touch()
        for mode in ("compare", "parse"):
            code, output = self.invoke(mode, "--allow-both-error")
            self.assertEqual(code, 0, output)
            self.assertIn("compared: 1", output)
            self.assertIn("allowed both-error: 1", output)

    def test_malformed_parser_json_cannot_count_as_comparison(self) -> None:
        self.fixture.with_suffix(".parse.json").write_text(
            '{"action": "BUY", "action": "SELL"}',
            encoding="utf-8",
        )
        code, output = self.invoke("parse", "--allow-both-error")
        self.assertEqual(code, 1, output)
        self.assertIn("duplicate JSON key", output)
        self.assertIn("no fixtures were successfully compared", output)

    def test_all_sweep_differences_print_even_with_legacy_limit(self) -> None:
        value = report()
        for field in eq.YEAR_MONEY:
            object_at(value, "tax_years", 0)[field] = "12345"
        self.save_report(value)
        code, output = self.invoke("sweep", "--max-diffs", "1")
        self.assertEqual(code, 1, output)
        for field in eq.YEAR_MONEY:
            self.assertIn(f".{field}:", output)

    def test_allowed_differences_are_printed_and_tallied(self) -> None:
        other = self.root / "other-tool"
        other.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            "value = json.loads(pathlib.Path(sys.argv[2]).with_suffix('.live.json').read_text())\n"
            "value['tax_years'][0]['total_gain'] = '12.01'\n"
            "print(json.dumps(value))\n",
            encoding="utf-8",
        )
        other.chmod(0o755)
        arguments = ["--old", str(self.binary), "--new", str(other)]
        for allowed in (False, True):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = eq.main(
                    arguments + (["--allow", "rounding-policy"] if allowed else [])
                )
            self.assertEqual(code, 0 if allowed else 1, output.getvalue())
            if allowed:
                self.assertIn("[rounding-policy ALLOWED]", output.getvalue())
                self.assertIn("allowed differences: 1", output.getvalue())

    def test_missing_executable_fails_cleanly(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = eq.main(["--mode", "sweep", "--old", str(self.root / "missing")])
        self.assertEqual(code, 1)
        self.assertIn("Required executable", output.getvalue())


if __name__ == "__main__":
    unittest.main()
