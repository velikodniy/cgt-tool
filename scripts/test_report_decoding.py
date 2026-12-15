"""Strict current-report and pinned-oracle schema regression coverage."""

import copy
import json
import unittest
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import cast

from cross_validation.adapters import (
    FIELD_GROUPS,
    OracleRejected,
    decode_json,
    decode_oracle_report,
    decode_tool_report,
    derived_years,
    oracle_identity,
)
from cross_validation.comparison import compare_reports
from cross_validation.models import (
    Disposal,
    OracleIdentity,
    ValidationError,
)

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = OracleIdentity("cgt-calc", "2.0.0")


def object_value(value: object) -> dict[str, object]:
    return cast(dict[str, object], value)


def array_value(value: object) -> list[object]:
    return cast(list[object], value)


def tool_wire() -> dict[str, object]:
    return object_value(decode_json((ROOT / "tests/json/Simple.json").read_text()))


def year(value: dict[str, object]) -> dict[str, object]:
    return object_value(array_value(value["tax_years"])[0])


def tool_disposal(value: dict[str, object]) -> dict[str, object]:
    return object_value(array_value(year(value)["disposals"])[0])


def oracle_wire() -> dict[str, object]:
    return {
        "schema_version": 1,
        "oracle": {"name": IDENTITY.name, "version": IDENTITY.version},
        "disposals": [
            {
                "period": "2024/25",
                "date": "2024-06-01",
                "ticker": "CHECK.A/B-C_D",
                "quantity": "4",
                "gross_proceeds": "80",
                "proceeds": "79.50",
                "allowable_cost": "40.40",
                "gain_or_loss": "39.10",
                "matches": [{"rule": "Section104", "quantity": "4"}],
            }
        ],
        "holdings": [
            {"ticker": "CHECK.A/B-C_D", "quantity": "6", "total_cost": "60.60"}
        ],
        "income": [
            {"period": "2024/25", "dividend_income": "0", "dividend_tax_paid": "0"}
        ],
        "capabilities": {"compared": list(FIELD_GROUPS), "unavailable": {}},
    }


def oracle_disposal(value: dict[str, object]) -> dict[str, object]:
    return object_value(array_value(value["disposals"])[0])


def decode_oracle(value: object) -> object:
    return decode_oracle_report(value, IDENTITY)


class JsonBoundaryTests(unittest.TestCase):
    def test_duplicate_fields_rejected_at_every_depth(self) -> None:
        for text in (
            '{"tax_years":[],"tax_years":[],"holdings":[]}',
            '{"holdings":[{"ticker":"A","ticker":"B"}]}',
            '{"oracle":{"name":"a","name":"b"}}',
        ):
            with (
                self.subTest(text=text),
                self.assertRaisesRegex(ValidationError, "duplicate JSON field"),
            ):
                decode_json(text)

    def test_malformed_and_nonfinite_json_rejected(self) -> None:
        for text in ("", "{", "[] []", '{"x":NaN}', "[Infinity]", "[-Infinity]"):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                decode_json(text)


class ToolReportTests(unittest.TestCase):
    def test_all_real_fixtures_decode_and_json_round_trip(self) -> None:
        paths = sorted((ROOT / "tests/json").glob("*.json"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(fixture=path.name):
                wire = decode_json(path.read_text())
                report = decode_tool_report(wire, input_sha256="fixture-hash")
                self.assertEqual(
                    report,
                    decode_tool_report(
                        decode_json(json.dumps(wire)), input_sha256="fixture-hash"
                    ),
                )
                self.assertEqual(report.input_sha256, "fixture-hash")
                income = {
                    period: {
                        "dividend_income": totals["dividend_income"],
                        "dividend_tax_paid": totals["dividend_tax_paid"],
                    }
                    for period, totals in report.years.items()
                }
                derived = derived_years(tuple(report.disposals.values()), income)
                for period, totals in derived.items():
                    for field, amount in totals.items():
                        self.assertEqual(
                            report.years[period][field],
                            amount,
                            f"{path.name}: {period}/{field}",
                        )

    def test_sums_displayed_legs_and_keeps_rounding_adjustment(self) -> None:
        wire = decode_json((ROOT / "tests/json/DisposalRounding.json").read_text())
        report = decode_tool_report(wire)
        disposal = next(iter(report.disposals.values()))
        self.assertEqual(disposal.allowable_cost, Decimal("0.05"))
        self.assertEqual(disposal.gain_or_loss, Decimal("0.02"))
        self.assertEqual(disposal.rounding_adjustment, Decimal("0.01"))
        self.assertEqual(
            [leg.allowable_cost for leg in disposal.matches],
            [Decimal("0.02"), Decimal("0.01"), Decimal("0.02")],
        )
        self.assertIn("leg_money", report.capabilities.unavailable)

    def test_only_documented_optional_fields_default(self) -> None:
        wire = tool_wire()
        del wire["transactions"]
        del tool_disposal(wire)["rounding_adjustment"]
        report = decode_tool_report(wire)
        self.assertEqual(report.warnings, ())
        self.assertEqual(next(iter(report.disposals.values())).rounding_adjustment, 0)
        wire["warnings"] = ["one", "two"]
        self.assertEqual(decode_tool_report(wire).warnings, ("one", "two"))
        warnings: object
        for warnings in (None, "text", {}, [1], [None], [True]):
            wire["warnings"] = warnings
            with self.subTest(warnings=warnings), self.assertRaises(ValidationError):
                decode_tool_report(wire)

    def test_every_annual_field_required_and_count_is_integer_not_bool(self) -> None:
        for field in year(tool_wire()):
            wire = tool_wire()
            del year(wire)[field]
            with self.subTest(missing=field), self.assertRaises(ValidationError):
                decode_tool_report(wire)
        for count in (True, False, "1", 1.0, -1, None):
            wire = tool_wire()
            year(wire)["disposal_count"] = count
            with self.subTest(count=count), self.assertRaises(ValidationError):
                decode_tool_report(wire)

    def test_unknown_action_in_optional_echo_is_not_ignored(self) -> None:
        echo: object
        for echo in (None, {}, [{"action": "UNKNOWN"}]):
            wire = tool_wire()
            wire["transactions"] = echo
            with self.subTest(echo=echo), self.assertRaises(ValidationError):
                decode_tool_report(wire)
        wire = tool_wire()
        object_value(array_value(wire["transactions"])[0])["extra"] = "discard?"
        with self.assertRaises(ValidationError):
            decode_tool_report(wire)

    def test_duplicate_period_and_disposal_are_errors(self) -> None:
        wire = tool_wire()
        array_value(wire["tax_years"]).append(copy.deepcopy(year(wire)))
        with self.assertRaisesRegex(ValidationError, "duplicate report period"):
            decode_tool_report(wire)
        wire = tool_wire()
        array_value(year(wire)["disposals"]).append(copy.deepcopy(tool_disposal(wire)))
        with self.assertRaisesRegex(ValidationError, "Duplicate disposal"):
            decode_tool_report(wire)

    def test_duplicate_match_attributions_retain_each_displayed_leg(self) -> None:
        wire = tool_wire()
        matches = array_value(tool_disposal(wire)["matches"])
        matches.append(copy.deepcopy(matches[0]))
        disposal = next(iter(decode_tool_report(wire).disposals.values()))
        self.assertEqual(len(disposal.matches), 2)
        self.assertEqual(disposal.matches[0].key, disposal.matches[1].key)
        self.assertEqual(disposal.allowable_cost, Decimal("108.14"))
        self.assertEqual(disposal.gain_or_loss, Decimal("-39.72"))

    def test_holding_precision_is_not_rounded(self) -> None:
        wire = decode_json(
            (ROOT / "tests/renderers/holding_precision.json").read_text()
        )
        report = decode_tool_report(wire)
        self.assertEqual(report.holdings["FRACTION"].quantity, Decimal("0.1"))
        self.assertEqual(report.holdings["FRACTION"].total_cost, Decimal("10.0005"))
        self.assertEqual(report.years, {})


class SharedReportSchemaTests(unittest.TestCase):
    def test_all_external_object_levels_reject_missing_and_unknown_fields(self) -> None:
        cases: tuple[
            tuple[
                Callable[[], dict[str, object]],
                Callable[[object], object],
                Callable[[dict[str, object]], dict[str, object]],
            ],
            ...,
        ] = (
            (tool_wire, decode_tool_report, lambda wire: wire),
            (tool_wire, decode_tool_report, year),
            (tool_wire, decode_tool_report, tool_disposal),
            (
                tool_wire,
                decode_tool_report,
                lambda wire: object_value(
                    array_value(tool_disposal(wire)["matches"])[0]
                ),
            ),
            (oracle_wire, decode_oracle, lambda wire: wire),
            (oracle_wire, decode_oracle, lambda wire: object_value(wire["oracle"])),
            (oracle_wire, decode_oracle, oracle_disposal),
            (
                oracle_wire,
                decode_oracle,
                lambda wire: object_value(
                    array_value(oracle_disposal(wire)["matches"])[0]
                ),
            ),
            (
                oracle_wire,
                decode_oracle,
                lambda wire: object_value(array_value(wire["holdings"])[0]),
            ),
            (
                oracle_wire,
                decode_oracle,
                lambda wire: object_value(array_value(wire["income"])[0]),
            ),
            (
                oracle_wire,
                decode_oracle,
                lambda wire: object_value(wire["capabilities"]),
            ),
        )
        for factory, decode, select in cases:
            wire = factory()
            selected = select(wire)
            selected["unrecognized"] = "never silently discarded"
            with (
                self.subTest(level=select, kind="unknown"),
                self.assertRaises(ValidationError),
            ):
                decode(wire)
            for field in select(factory()):
                # These are the only optional fields on the selected fixture.
                if field in ("transactions", "rounding_adjustment"):
                    continue
                wire = factory()
                del select(wire)[field]
                with (
                    self.subTest(level=select, missing=field),
                    self.assertRaises(ValidationError),
                ):
                    decode(wire)

    def test_wrong_collection_and_object_shapes_rejected(self) -> None:
        invalid: object
        for factory, decode in (
            (tool_wire, decode_tool_report),
            (oracle_wire, decode_oracle),
        ):
            for invalid in (None, [], "{}", True):
                with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                    decode(invalid)
            fields = (
                ("tax_years", "holdings")
                if factory is tool_wire
                else ("disposals", "holdings", "income")
            )
            for field in fields:
                for invalid in (None, {}, "[]", True, [None]):
                    wire = factory()
                    wire[field] = invalid
                    with (
                        self.subTest(field=field, invalid=invalid),
                        self.assertRaises(ValidationError),
                    ):
                        decode(wire)

    def test_monetary_and_quantity_fields_require_finite_decimal_strings(self) -> None:
        invalid_values = (
            "NaN",
            "sNaN",
            "Infinity",
            "-Infinity",
            "1_000",
            " 1",
            "",
            1,
            1.5,
            True,
            None,
        )
        for factory, decode, select in (
            (tool_wire, decode_tool_report, year),
            (tool_wire, decode_tool_report, tool_disposal),
            (
                tool_wire,
                decode_tool_report,
                lambda wire: object_value(
                    array_value(tool_disposal(wire)["matches"])[0]
                ),
            ),
            (oracle_wire, decode_oracle, oracle_disposal),
            (
                oracle_wire,
                decode_oracle,
                lambda wire: object_value(array_value(wire["holdings"])[0]),
            ),
            (
                oracle_wire,
                decode_oracle,
                lambda wire: object_value(array_value(wire["income"])[0]),
            ),
        ):
            fields = [
                field
                for field, value in select(factory()).items()
                if isinstance(value, str)
                and field
                not in ("period", "date", "ticker", "rule", "acquisition_date")
            ]
            for field in fields:
                for invalid in invalid_values:
                    wire = factory()
                    select(wire)[field] = invalid
                    with (
                        self.subTest(field=field, invalid=invalid),
                        self.assertRaises(ValidationError),
                    ):
                        decode(wire)

    def test_dates_periods_and_matching_rule_contract(self) -> None:
        for factory, decode, select in (
            (tool_wire, decode_tool_report, tool_disposal),
            (oracle_wire, decode_oracle, oracle_disposal),
        ):
            invalid: object
            for invalid in (
                "20240201",
                "2024-2-01",
                "2024-02-30",
                "2024-06-01T00:00:00Z",
                None,
            ):
                wire = factory()
                select(wire)["date"] = invalid
                with self.subTest(date=invalid), self.assertRaises(ValidationError):
                    decode(wire)
            for invalid in ("", "A B", "#COMMENT", 1):
                wire = factory()
                select(wire)["ticker"] = invalid
                with self.subTest(ticker=invalid), self.assertRaises(ValidationError):
                    decode(wire)
            for rule in ("Unknown", "same_day", None, 1):
                wire = factory()
                match = object_value(array_value(select(wire)["matches"])[0])
                match["rule"] = rule
                with self.subTest(rule=rule), self.assertRaises(ValidationError):
                    decode(wire)
            for rule in ("SameDay", "BedAndBreakfast"):
                for invalid in (None, "2024-02-30", "20240601"):
                    wire = factory()
                    match = object_value(array_value(select(wire)["matches"])[0])
                    match.update(rule=rule, acquisition_date=invalid)
                    with (
                        self.subTest(rule=rule, day=invalid),
                        self.assertRaises(ValidationError),
                    ):
                        decode(wire)
                wire = factory()
                match = object_value(array_value(select(wire)["matches"])[0])
                match["rule"] = rule
                match.pop("acquisition_date", None)
                with self.assertRaises(ValidationError):
                    decode(wire)
            wire = factory()
            match = object_value(array_value(select(wire)["matches"])[0])
            match.update(rule="Section104", acquisition_date="2024-01-01")
            with self.assertRaises(ValidationError):
                decode(wire)
        for invalid in ("2024/26", "24/25", "2024-25", "0000/01", "9999/00", None):
            for factory, decode, select in (
                (tool_wire, decode_tool_report, year),
                (oracle_wire, decode_oracle, oracle_disposal),
            ):
                wire = factory()
                select(wire)["period"] = invalid
                with self.subTest(period=invalid), self.assertRaises(ValidationError):
                    decode(wire)

    def test_zero_zero_pool_only_is_normalized_absent_and_duplicates_still_fail(
        self,
    ) -> None:
        for factory, decode in (
            (tool_wire, decode_tool_report),
            (oracle_wire, decode_oracle),
        ):
            wire = factory()
            wire["holdings"] = [
                {"ticker": "EMPTY", "quantity": "0", "total_cost": "0.000"},
                {"ticker": "COST", "quantity": "0", "total_cost": "0.0001"},
                {"ticker": "QUANTITY", "quantity": "0.0001", "total_cost": "0"},
            ]
            report = (
                decode_tool_report(wire)
                if factory is tool_wire
                else decode_oracle_report(wire, IDENTITY)
            )
            self.assertEqual(set(report.holdings), {"COST", "QUANTITY"})
            array_value(wire["holdings"]).append(
                {"ticker": "EMPTY", "quantity": "0", "total_cost": "0"}
            )
            with self.assertRaisesRegex(ValidationError, "duplicate holding"):
                decode(wire)


class OracleReportTests(unittest.TestCase):
    def test_swift_split_projects_exact_quantities_without_hiding_attribution(
        self,
    ) -> None:
        swift = oracle_identity("cgtcalc")
        tool = decode_tool_report(
            decode_json((ROOT / "tests/json/SplitThirds.json").read_text())
        )
        # The pinned bridge's actual SplitThirds report.
        wire = oracle_wire()
        wire.update(
            oracle={"name": swift.name, "version": swift.version},
            income=[],
            capabilities={
                "compared": ["disposals", "matches", "holdings"],
                "unavailable": {"income": "not reported by CGTCalcCore"},
            },
            holdings=[
                {
                    "ticker": "ABC",
                    "quantity": "26.0000000000000000000000000000000100001",
                    "total_cost": "86.6666666666666666666666666666667",
                }
            ],
        )
        sale = oracle_disposal(wire)
        sale.update(
            ticker="ABC",
            date="2024-02-01",
            period="2023/24",
            quantity="2",
            gross_proceeds="24",
            proceeds="24",
            allowable_cost="21.3333333333333333333333333333333333334",
            gain_or_loss="2.6666666666666666666666666666666666666",
            matches=[
                {
                    "rule": "BedAndBreakfast",
                    "quantity": "0.66666666666666666666666666666666666665",
                    "acquisition_date": "2024-02-20",
                },
                {
                    "rule": "Section104",
                    "quantity": "1.33333333333333333333333333333333333334",
                },
            ],
        )

        def differences() -> list[str]:
            oracle = decode_oracle_report(wire, swift)
            return [
                item.field
                for item in compare_reports(tool, oracle).findings
                if item.kind == "difference"
            ]

        self.assertEqual(differences(), [])
        array_value(sale["matches"]).reverse()
        self.assertEqual(differences(), [])
        acquisition = object_value(array_value(sale["matches"])[1])
        acquisition["acquisition_date"] = "2024-02-21"
        self.assertEqual(len(differences()), 2)
        acquisition["acquisition_date"] = "2024-02-20"
        acquisition["quantity"] = "0.6666666666666666666666666668"
        pool = object_value(array_value(sale["matches"])[0])
        pool["quantity"] = "1.3333333333333333333333333332"
        self.assertEqual(len(differences()), 2)
        acquisition["quantity"] = "0.000000000000000000000000000001"
        with self.assertRaisesRegex(ValidationError, "rounds to zero"):
            differences()

    def test_swift_retains_exact_quantities_and_uses_96_bit_coefficient(
        self,
    ) -> None:
        swift = oracle_identity("cgtcalc")
        wire = oracle_wire()
        wire["oracle"] = {"name": swift.name, "version": swift.version}
        wire["holdings"] = [
            {
                "ticker": "ABC",
                "quantity": "8.1000000000000000000000000005",
                "total_cost": "0",
            },
            {
                "ticker": "R0",
                "quantity": "467.25000000000000000000000000000000007",
                "total_cost": "0",
            },
        ]
        report = decode_oracle_report(wire, swift)
        self.assertEqual(
            report.holdings["ABC"].quantity, Decimal("8.100000000000000000000000001")
        )
        self.assertEqual(report.holdings["R0"].quantity, Decimal("467.25"))
        wire["holdings"] = [
            {
                "ticker": "ABC",
                "quantity": "1.0000000000000000000000000001",
                "total_cost": "0",
            }
        ]
        report = decode_oracle_report(wire, swift)
        self.assertEqual(
            report.holdings["ABC"].quantity, Decimal("1.0000000000000000000000000001")
        )

    def test_swift_prorated_repurchase_keeps_date_and_last_supported_digit(
        self,
    ) -> None:
        swift = oracle_identity("cgtcalc")
        wire = oracle_wire()
        wire["oracle"] = {"name": swift.name, "version": swift.version}
        sale = oracle_disposal(wire)
        purchase = {
            "rule": "BedAndBreakfast",
            "quantity": "17.9999999999999999999999999999999999999",
            "acquisition_date": "2024-06-06",
        }
        sale.update(quantity="18", matches=[purchase])
        report = decode_oracle_report(wire, swift)
        match = next(iter(report.disposals.values())).matches[0]
        self.assertEqual(match.quantity, Decimal(18))
        self.assertEqual(match.acquisition_date, date(2024, 6, 6))
        purchase["quantity"] = "17.999999999999999999999999999"
        report = decode_oracle_report(wire, swift)
        self.assertEqual(
            next(iter(report.disposals.values())).matches[0].quantity,
            Decimal(purchase["quantity"]),
        )

    def test_raw_precision_identity_and_income_are_retained(self) -> None:
        wire = oracle_wire()
        oracle_disposal(wire)["allowable_cost"] = "40.40499999999999999999999999999"
        oracle_disposal(wire)["gain_or_loss"] = "-0.005"
        report = decode_oracle_report(wire, IDENTITY, "input-hash")
        disposal = next(iter(report.disposals.values()))
        self.assertEqual(
            disposal.allowable_cost, Decimal("40.40499999999999999999999999999")
        )
        self.assertEqual(disposal.gain_or_loss, Decimal("-0.005"))
        self.assertEqual(report.years["2024/25"]["total_loss"], Decimal("0.01"))
        self.assertIsNone(disposal.matches[0].allowable_cost)
        self.assertIsNone(disposal.matches[0].gain_or_loss)
        self.assertEqual(report.identity, IDENTITY)
        self.assertEqual(report.input_sha256, "input-hash")

    def test_schema_version_and_pinned_identity_are_exact(self) -> None:
        for version in (True, "1", 1.0, 0, 2, None):
            wire = oracle_wire()
            wire["schema_version"] = version
            with self.subTest(version=version), self.assertRaises(ValidationError):
                decode_oracle(wire)
        for field, value in (
            ("name", "cgtcalc"),
            ("version", "latest"),
            ("name", 1),
            ("version", None),
        ):
            wire = oracle_wire()
            object_value(wire["oracle"])[field] = value
            with self.subTest(field=field), self.assertRaises(ValidationError):
                decode_oracle(wire)

    def test_structured_rejection_is_distinct_from_harness_error(self) -> None:
        response: dict[str, object] = {
            "schema_version": 1,
            "oracle": {"name": IDENTITY.name, "version": IDENTITY.version},
            "error": {
                "code": "oracle_rejected",
                "message": "Distribution entitlement mismatch",
            },
        }
        with self.assertRaises(OracleRejected) as raised:
            decode_oracle(response)
        self.assertEqual(raised.exception.code, "oracle_rejected")
        self.assertEqual(raised.exception.message, "Distribution entitlement mismatch")
        object_value(response["error"])["code"] = "invalid_request"
        with self.assertRaises(ValidationError) as other:
            decode_oracle(response)
        self.assertNotIsInstance(other.exception, OracleRejected)
        for error in (
            None,
            {},
            {"code": "oracle_rejected"},
            {"code": "", "message": ""},
            {"code": "oracle_rejected", "message": "x", "extra": 1},
        ):
            response["error"] = error
            with self.subTest(error=error), self.assertRaises(ValidationError):
                decode_oracle(response)
        response["error"] = {"code": "oracle_rejected", "message": "x"}
        response["holdings"] = []
        with self.assertRaisesRegex(ValidationError, "unknown fields"):
            decode_oracle(response)

    def test_capabilities_classify_every_group_exactly_with_reasons(self) -> None:
        invalid: tuple[object, ...] = (
            None,
            {},
            {"compared": list(FIELD_GROUPS)},
            {"compared": list(FIELD_GROUPS), "unavailable": {}, "extra": "x"},
            {"compared": [*FIELD_GROUPS, "income"], "unavailable": {}},
            {"compared": list(FIELD_GROUPS), "unavailable": {"income": "unavailable"}},
            {"compared": ["disposals", "matches", "holdings"], "unavailable": {}},
            {"compared": [*FIELD_GROUPS, "unknown"], "unavailable": {}},
            {
                "compared": ["disposals", "matches", "holdings"],
                "unavailable": {"income": ""},
            },
            {
                "compared": ["disposals", "matches", "holdings"],
                "unavailable": {"income": 1},
            },
            {"compared": "disposals", "unavailable": {}},
        )
        for capabilities in invalid:
            wire = oracle_wire()
            wire["capabilities"] = capabilities
            with (
                self.subTest(capabilities=capabilities),
                self.assertRaises(ValidationError),
            ):
                decode_oracle(wire)
        wire = oracle_wire()
        wire["income"] = []
        wire["capabilities"] = {
            "compared": ["disposals", "matches", "holdings"],
            "unavailable": {"income": "No independent income output"},
        }
        report = decode_oracle_report(wire, IDENTITY)
        self.assertNotIn("dividend_income", report.years["2024/25"])
        self.assertIn("income", report.capabilities.unavailable)
        self.assertIn("leg_money", report.capabilities.unavailable)
        self.assertIn("years", report.capabilities.compared)
        wire["income"] = [
            {"period": "2024/25", "dividend_income": "0", "dividend_tax_paid": "0"}
        ]
        with self.assertRaisesRegex(ValidationError, "unavailable"):
            decode_oracle(wire)

    def test_unavailable_capital_groups_never_acquire_fabricated_zero_totals(
        self,
    ) -> None:
        wire = oracle_wire()
        wire["disposals"] = []
        wire["holdings"] = []
        wire["capabilities"] = {
            "compared": ["income"],
            "unavailable": {
                "disposals": "Capital semantics unavailable",
                "matches": "Capital semantics unavailable",
                "holdings": "Capital semantics unavailable",
            },
        }
        report = decode_oracle_report(wire, IDENTITY)
        self.assertEqual(
            set(report.years["2024/25"]), {"dividend_income", "dividend_tax_paid"}
        )
        self.assertIn("years", report.capabilities.unavailable)
        for group in ("disposals", "holdings"):
            wire[group] = oracle_wire()[group]
            with (
                self.subTest(group=group),
                self.assertRaisesRegex(ValidationError, "unavailable"),
            ):
                decode_oracle(wire)
            wire[group] = []
        wire = oracle_wire()
        wire["capabilities"] = {
            "compared": ["disposals", "holdings", "income"],
            "unavailable": {"matches": "No attribution output"},
        }
        with self.assertRaisesRegex(ValidationError, "unavailable"):
            decode_oracle(wire)
        oracle_disposal(wire)["matches"] = []
        decode_oracle(wire)

    def test_dated_oracle_matches_and_duplicate_keys_retain_raw_quantities(
        self,
    ) -> None:
        wire = oracle_wire()
        oracle_disposal(wire)["matches"] = [
            {"rule": "SameDay", "quantity": "1.25", "acquisition_date": "2024-06-01"},
            {
                "rule": "BedAndBreakfast",
                "quantity": "1.125",
                "acquisition_date": "2024-06-30",
            },
            {
                "rule": "BedAndBreakfast",
                "quantity": "0.125",
                "acquisition_date": "2024-06-30",
            },
            {"rule": "Section104", "quantity": "1.5"},
        ]
        report = decode_oracle_report(wire, IDENTITY)
        disposal = next(iter(report.disposals.values()))
        self.assertEqual(
            [match.quantity for match in disposal.matches],
            [Decimal("1.25"), Decimal("1.125"), Decimal("0.125"), Decimal("1.5")],
        )
        self.assertEqual(disposal.matches[1].key, disposal.matches[2].key)
        self.assertEqual(disposal.matches[0].acquisition_date, date(2024, 6, 1))
        self.assertIsNone(disposal.matches[-1].acquisition_date)
        object_value(array_value(oracle_disposal(wire)["matches"])[-1])[
            "acquisition_date"
        ] = None
        with self.assertRaises(ValidationError):
            decode_oracle(wire)

    def test_duplicate_disposal_and_income_period_rejected(self) -> None:
        for field in ("disposals", "income"):
            wire = oracle_wire()
            rows = array_value(wire[field])
            rows.append(copy.deepcopy(rows[0]))
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValidationError, "[Dd]uplicate"),
            ):
                decode_oracle(wire)

    def test_income_only_zero_row_and_empty_or_buy_only_do_not_invent_years(
        self,
    ) -> None:
        wire = oracle_wire()
        wire["disposals"] = []
        wire["income"] = []
        self.assertEqual(decode_oracle_report(wire, IDENTITY).years, {})
        wire["holdings"] = []
        self.assertEqual(decode_oracle_report(wire, IDENTITY).years, {})
        wire["income"] = [
            {"period": "2021/22", "dividend_income": "0", "dividend_tax_paid": "0"}
        ]
        report = decode_oracle_report(wire, IDENTITY)
        self.assertEqual(set(report.years), {"2021/22"})
        self.assertEqual(report.years["2021/22"]["disposal_count"], 0)
        self.assertEqual(report.years["2021/22"]["dividend_income"], Decimal(0))

    def test_whole_disposal_half_up_precedes_annual_summing(self) -> None:
        rows = [
            Disposal(
                date(2024, 6, day),
                "A",
                "2024/25",
                Decimal(1),
                Decimal("0.005"),
                Decimal("0.005"),
                Decimal("0.005"),
                Decimal(gain),
                (),
            )
            for day, gain in ((1, "0.005"), (2, "0.005"), (3, "-0.005"))
        ]
        totals = derived_years(rows, {})["2024/25"]
        self.assertEqual(totals["disposal_count"], 3)
        self.assertEqual(totals["total_gain"], Decimal("0.02"))
        self.assertEqual(totals["total_loss"], Decimal("0.01"))
        self.assertEqual(totals["net_gain"], Decimal("0.01"))
        self.assertEqual(totals["gross_proceeds"], Decimal("0.03"))
        self.assertEqual(totals["total_allowable_cost"], Decimal("0.03"))


if __name__ == "__main__":
    unittest.main()
