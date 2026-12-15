"""Regression tests for exact observations, report identities and reviewed exceptions."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

from cross_validation.adapters import (
    PYTHON_VERSION,
    decode_oracle_report,
    decode_tool_report,
)
from cross_validation.comparison import (
    Expectation,
    apply_expectations,
    compare_reports,
    load_expectations,
    validate_invariants,
)
from cross_validation.models import (
    Capabilities,
    ComparisonResult,
    Disposal,
    Finding,
    Holding,
    JsonValue,
    Match,
    NormalizedReport,
    OracleIdentity,
    ValidationError,
)

D = Decimal
SHA = "a" * 64
TOOL = OracleIdentity("cgt-tool", "local")
PYTHON = OracleIdentity("cgt-calc", PYTHON_VERSION)
GROUPS = frozenset({"disposals", "matches", "years", "holdings", "income"})
CAPABILITIES = Capabilities(
    GROUPS, {"leg_money": "Presentation allocation is not comparable"}
)
SALE = Disposal(
    date(2024, 6, 1),
    "CHECK",
    "2024/25",
    D(10),
    D(150),
    D(150),
    D(100),
    D(50),
    (Match("Section104", D(10), None, D(100), D(50)),),
)
YEAR: dict[str, Decimal | int] = {
    "disposal_count": 1,
    "total_gain": D(50),
    "total_loss": D(0),
    "net_gain": D(50),
    "gross_proceeds": D(150),
    "total_allowable_cost": D(100),
    "exempt_amount": D(3000),
    "taxable_gain": D(0),
    "dividend_income": D(0),
    "dividend_tax_paid": D(0),
}


def report(identity: OracleIdentity = TOOL) -> NormalizedReport:
    return NormalizedReport(
        identity,
        {"2024/25": dict(YEAR)},
        {SALE.key: SALE},
        {"CHECK": Holding("CHECK", D(5), D(50))},
        CAPABILITIES,
        input_sha256=SHA,
    )


def with_sales(value: NormalizedReport, *sales: Disposal) -> NormalizedReport:
    return replace(value, disposals={sale.key: sale for sale in sales})


def differences(result: ComparisonResult) -> tuple[Finding, ...]:
    return tuple(item for item in result.findings if item.kind == "difference")


class ComparisonTests(unittest.TestCase):
    def test_one_penny_fails_without_oracle_precedence(self) -> None:
        tool = report()
        agreeing = report(PYTHON)
        changed = replace(SALE, gain_or_loss=D("50.01"))
        disagreeing = with_sales(report(PYTHON), changed)
        self.assertEqual(differences(compare_reports(tool, agreeing)), ())
        found = differences(compare_reports(tool, disagreeing))
        self.assertTrue(any(value.field.endswith("/gain_or_loss") for value in found))
        self.assertTrue(any(value.delta == D("0.01") for value in found))
        self.assertTrue(differences(compare_reports(disagreeing, tool)))

    def test_opposing_disposal_errors_do_not_cancel(self) -> None:
        later = replace(SALE, date=date(2024, 7, 1))
        tool = with_sales(report(), SALE, later)
        oracle = with_sales(
            report(PYTHON),
            replace(SALE, gain_or_loss=D("50.01")),
            replace(later, gain_or_loss=D("49.99")),
        )
        found = differences(compare_reports(tool, oracle))
        gains = [item for item in found if item.field.endswith("/gain_or_loss")]
        self.assertEqual(len(gains), 2)
        self.assertEqual({item.delta for item in gains}, {D("0.01"), D("-0.01")})
        self.assertFalse(any(item.field.startswith("/years/") for item in found))

    def test_missing_zero_gain_disposal_year_is_not_zero(self) -> None:
        zero_sale = replace(SALE, proceeds=D(100), gain_or_loss=D(0))
        tool = with_sales(report(), zero_sale)
        oracle = replace(report(PYTHON), disposals={}, years={})
        comparison = compare_reports(tool, oracle)
        found = differences(comparison)
        self.assertIn(
            ("/years/2024~125", "years"), {(item.field, item.group) for item in found}
        )
        self.assertNotIn("matches", comparison.observations)
        self.assertNotIn("years", comparison.observations)
        self.assertTrue(any(item.group == "disposals" for item in found))
        self.assertTrue(all(item.oracle_value is None for item in found))
        self.assertTrue(all("Missing oracle" in item.reason for item in found))

    def test_income_only_year_is_required_when_supported(self) -> None:
        income = {
            **YEAR,
            "disposal_count": 0,
            "total_gain": D(0),
            "total_loss": D(0),
            "net_gain": D(0),
            "gross_proceeds": D(0),
            "total_allowable_cost": D(0),
            "dividend_income": D(10),
            "dividend_tax_paid": D(2),
        }
        tool = replace(report(), years={"2021/22": income}, disposals={})
        oracle = replace(report(PYTHON), years={}, disposals={})
        absent = compare_reports(tool, oracle)
        self.assertEqual(
            [(item.field, item.group) for item in differences(absent)],
            [("/years/2021~122", "income")],
        )
        self.assertNotIn("income", absent.observations)
        present = compare_reports(tool, replace(oracle, years=tool.years))
        self.assertEqual(differences(present), ())
        self.assertEqual(present.observations["income"], ("2021/22",))
        swift = replace(
            oracle,
            capabilities=Capabilities(
                GROUPS - {"income"},
                {"income": "Not exposed", "leg_money": "Presentation only"},
            ),
        )
        self.assertEqual(differences(compare_reports(tool, swift)), ())
        self.assertTrue(
            any(
                item.kind == "unsupported" and item.field.endswith("/income")
                for item in compare_reports(tool, swift).findings
            )
        )

    def test_income_is_penny_exact_and_missing_is_not_zero(self) -> None:
        tool = report()
        oracle = replace(
            report(PYTHON), years={"2024/25": {**YEAR, "dividend_income": D("0.01")}}
        )
        found = differences(compare_reports(tool, oracle))
        self.assertEqual(
            [item.field for item in found], ["/years/2024~125/dividend_income"]
        )
        missing = dict(YEAR)
        del missing["dividend_tax_paid"]
        found = differences(
            compare_reports(tool, replace(oracle, years={"2024/25": missing}))
        )
        self.assertEqual(found[0].oracle_value, None)

    def test_acquisition_date_quantity_reassignment_is_visible(self) -> None:
        first = Match("BedAndBreakfast", D(4), date(2024, 6, 2))
        second = Match("BedAndBreakfast", D(6), date(2024, 6, 3))
        tool = with_sales(report(), replace(SALE, matches=(first, second)))
        oracle = with_sales(
            report(PYTHON),
            replace(
                SALE,
                matches=(
                    replace(first, quantity=D(6)),
                    replace(second, quantity=D(4)),
                ),
            ),
        )
        found = differences(compare_reports(tool, oracle))
        self.assertEqual(len(found), 2)
        self.assertTrue(
            all("/matches/BedAndBreakfast|2024-06-0" in item.field for item in found)
        )

    def test_repeated_display_legs_aggregate_quantities_not_money(self) -> None:
        tool = with_sales(
            report(),
            replace(
                SALE,
                matches=(
                    Match("Section104", D(3), None, D(30), D(15)),
                    Match("Section104", D(7), None, D(70), D(35)),
                ),
            ),
        )
        self.assertEqual(differences(compare_reports(tool, report(PYTHON))), ())
        self.assertTrue(
            any(
                item.kind == "unsupported" and item.field.endswith("/leg_money")
                for item in compare_reports(tool, report(PYTHON)).findings
            )
        )

    def test_quantity_aggregation_never_uses_money_or_context_rounding(self) -> None:
        quantity = D("1000000000000000000000000000000")
        tool = with_sales(
            report(),
            replace(
                SALE,
                quantity=quantity,
                matches=(
                    Match("Section104", D("999999999999999999999999999999.5"), None),
                    Match("Section104", D("0.5"), None),
                ),
            ),
        )
        oracle = with_sales(
            report(PYTHON),
            replace(
                SALE,
                quantity=quantity,
                matches=(Match("Section104", quantity, None),),
            ),
        )
        self.assertEqual(differences(compare_reports(tool, oracle)), ())

    def test_disposal_half_up_rounding_occurs_after_whole_sum(self) -> None:
        tiny = replace(
            SALE,
            quantity=D(1),
            gross_proceeds=D("0.01"),
            proceeds=D("0.01"),
            allowable_cost=D("0.01"),
            gain_or_loss=D("0.01"),
            matches=(Match("Section104", D(1), None, D("0.01"), D("0.01")),),
            rounding_adjustment=D("0.01"),
        )
        raw = replace(
            tiny,
            allowable_cost=D("0.005"),
            gain_or_loss=D("0.005"),
            matches=(Match("Section104", D(1), None),),
        )
        self.assertEqual(
            differences(
                compare_reports(
                    with_sales(report(), tiny),
                    with_sales(report(PYTHON), raw),
                )
            ),
            (),
        )
        negative = replace(raw, gain_or_loss=D("-0.005"))
        findings = differences(
            compare_reports(
                with_sales(report(), replace(tiny, gain_or_loss=D("-0.01"))),
                with_sales(report(PYTHON), negative),
            )
        )
        self.assertEqual(findings, ())

    def test_holding_quantity_exact_cost_precision_visible(self) -> None:
        oracle = replace(
            report(PYTHON), holdings={"CHECK": Holding("CHECK", D(5), D("50.001"))}
        )
        found = compare_reports(report(), oracle).findings
        precision = [item for item in found if item.kind == "precision_only"]
        self.assertEqual(len(precision), 1)
        self.assertEqual(precision[0].oracle_value, "50.001")
        self.assertEqual(precision[0].delta, D("0.001"))
        oracle = replace(
            oracle, holdings={"CHECK": Holding("CHECK", D("5.00001"), D("50.01"))}
        )
        self.assertEqual(len(differences(compare_reports(report(), oracle))), 2)

    def test_depleted_pool_only_disappears_when_both_values_are_zero(self) -> None:
        tool = replace(report(), holdings={"X": Holding("X", D(0), D(0))})
        oracle = replace(report(PYTHON), holdings={})
        self.assertEqual(differences(compare_reports(tool, oracle)), ())
        tool = replace(tool, holdings={"X": Holding("X", D(0), D("0.001"))})
        self.assertEqual(len(differences(compare_reports(tool, oracle))), 1)

    def test_pointer_escaping_in_disposal_match_and_holding_paths(self) -> None:
        sale = replace(SALE, ticker="A/B~C")
        tool = with_sales(report(), sale)
        oracle = with_sales(report(PYTHON), replace(sale, quantity=D(11)))
        found = differences(compare_reports(tool, oracle))
        self.assertEqual(
            found[0].field, "/disposals/2024~125|2024-06-01|A~1B~0C/quantity"
        )
        tool = replace(tool, holdings={"A/B~C": Holding("A/B~C", D(1), D(1))})
        oracle = replace(oracle, holdings={})
        self.assertTrue(
            any(
                item.field == "/holdings/A~1B~0C"
                for item in differences(compare_reports(tool, oracle))
            )
        )

    def test_real_decoders_feed_the_comparison(self) -> None:
        tool = decode_tool_report(
            {
                "tax_years": [
                    {
                        "period": "2024/25",
                        "disposals": [
                            {
                                "date": "2024-06-01",
                                "ticker": "CHECK",
                                "quantity": "10",
                                "gross_proceeds": "150",
                                "proceeds": "150",
                                "matches": [
                                    {
                                        "rule": "Section104",
                                        "quantity": "10",
                                        "allowable_cost": "100",
                                        "gain_or_loss": "50",
                                    }
                                ],
                            }
                        ],
                        **{
                            key: str(value) if isinstance(value, Decimal) else value
                            for key, value in YEAR.items()
                        },
                    }
                ],
                "holdings": [{"ticker": "CHECK", "quantity": "5", "total_cost": "50"}],
            },
            input_sha256=SHA,
        )
        oracle = decode_oracle_report(
            {
                "schema_version": 1,
                "oracle": {"name": PYTHON.name, "version": PYTHON.version},
                "disposals": [
                    {
                        "period": "2024/25",
                        "date": "2024-06-01",
                        "ticker": "CHECK",
                        "quantity": "10",
                        "gross_proceeds": "150",
                        "proceeds": "150",
                        "allowable_cost": "100",
                        "gain_or_loss": "50.01",
                        "matches": [
                            {
                                "rule": "Section104",
                                "quantity": "10",
                            }
                        ],
                    }
                ],
                "holdings": [{"ticker": "CHECK", "quantity": "5", "total_cost": "50"}],
                "income": [
                    {
                        "period": "2024/25",
                        "dividend_income": "0",
                        "dividend_tax_paid": "0",
                    }
                ],
                "capabilities": {
                    "compared": ["disposals", "matches", "holdings", "income"],
                    "unavailable": {},
                },
            },
            PYTHON,
            input_sha256=SHA,
        )
        self.assertTrue(differences(compare_reports(tool, oracle)))
        self.assertEqual(validate_invariants(tool), ())


class InvariantTests(unittest.TestCase):
    def test_valid_report_has_no_findings(self) -> None:
        self.assertEqual(validate_invariants(report()), ())

    def test_rounding_adjustment_is_part_of_identity(self) -> None:
        sale = replace(
            SALE,
            quantity=D(1),
            gross_proceeds=D("0.01"),
            proceeds=D("0.01"),
            allowable_cost=D("0.01"),
            gain_or_loss=D("0.01"),
            matches=(Match("Section104", D(1), None, D("0.01"), D("0.01")),),
            rounding_adjustment=D("0.01"),
        )
        year = {
            **YEAR,
            "total_gain": D("0.01"),
            "net_gain": D("0.01"),
            "gross_proceeds": D("0.01"),
            "total_allowable_cost": D("0.01"),
        }
        tool = replace(with_sales(report(), sale), years={"2024/25": year})
        self.assertEqual(validate_invariants(tool), ())
        broken = with_sales(tool, replace(sale, rounding_adjustment=D(0)))
        self.assertTrue(
            any(
                item.field.endswith("/gain_identity")
                for item in validate_invariants(broken)
            )
        )

    def test_wrong_period_and_wrong_bucket_fail_independently(self) -> None:
        sale = replace(SALE, date=date(2024, 4, 5))
        self.assertTrue(
            any(
                item.field.endswith("/period")
                for item in validate_invariants(with_sales(report(), sale))
            )
        )
        year = {**YEAR, "total_gain": D(0), "total_loss": D(-50)}
        found = validate_invariants(replace(report(), years={"2024/25": year}))
        self.assertTrue(any(item.field.endswith("/total_gain") for item in found))
        self.assertTrue(any(item.field.endswith("/total_loss") for item in found))
        april_six = replace(SALE, date=date(2024, 4, 6))
        self.assertEqual(validate_invariants(with_sales(report(), april_six)), ())

    def test_match_quantity_rule_and_date_constraints(self) -> None:
        invalid = (
            Match("SameDay", D(10), date(2024, 6, 2), D(100), D(50)),
            Match("BedAndBreakfast", D(10), date(2024, 7, 2), D(100), D(50)),
            Match("BedAndBreakfast", D(10), None, D(100), D(50)),
            Match("Section104", D(10), date(2024, 1, 1), D(100), D(50)),
            Match("Section104", D(0), None, D(100), D(50)),
            Match("Unknown", D(10), None, D(100), D(50)),
        )
        for match in invalid:
            with self.subTest(match=match):
                self.assertTrue(
                    validate_invariants(
                        with_sales(report(), replace(SALE, matches=(match,)))
                    )
                )
        valid = Match("BedAndBreakfast", D(10), date(2024, 7, 1), D(100), D(50))
        self.assertEqual(
            validate_invariants(with_sales(report(), replace(SALE, matches=(valid,)))),
            (),
        )

    def test_missing_year_annual_values_and_taxable_gain_fail(self) -> None:
        self.assertTrue(
            any(
                item.field == "/years/2024~125"
                for item in validate_invariants(replace(report(), years={}))
            )
        )
        for field in (
            "disposal_count",
            "net_gain",
            "gross_proceeds",
            "total_allowable_cost",
            "taxable_gain",
        ):
            with self.subTest(field=field):
                year = {**YEAR, field: D("999")}
                self.assertTrue(
                    any(
                        item.field.endswith("/" + field)
                        for item in validate_invariants(
                            replace(report(), years={"2024/25": year})
                        )
                    )
                )

    def test_negative_holdings_are_invalid_even_with_zero_quantity(self) -> None:
        value = replace(report(), holdings={"X": Holding("X", D(0), D("-0.001"))})
        self.assertEqual(validate_invariants(value)[0].field, "/holdings/X/total_cost")


class ExpectationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.finding = Finding(
            SHA,
            PYTHON,
            "difference",
            "/holdings/CHECK/total_cost",
            "50.00",
            "50.01",
            D("0.01"),
            "Exact mismatch",
        )
        self.entry = Expectation(
            "reviewed-1",
            "tests/inputs/Case.cgt",
            SHA,
            PYTHON.name,
            PYTHON.version,
            "difference",
            self.finding.field,
            "50.00",
            "50.01",
            "Worked derivation",
            ("https://example.org/tax-rule",),
        )

    def apply(
        self,
        entry: Expectation,
        findings: tuple[Finding, ...] | None = None,
        **changes: str,
    ) -> tuple[Finding, ...]:
        return apply_expectations(
            (self.finding,) if findings is None else findings,
            (entry,),
            fixture=changes.get("fixture", self.entry.fixture),
            input_sha256=changes.get("input_sha256", SHA),
            selected_oracles={
                PYTHON.name: changes.get("oracle_version", PYTHON.version)
            },
        )

    def test_exact_acceptance_remains_visible(self) -> None:
        found = self.apply(self.entry)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].kind, "expected_difference")
        self.assertEqual(found[0].expectation_id, "reviewed-1")
        self.assertEqual(found[0].delta, D("0.01"))
        self.assertIn("Worked derivation", found[0].reason)
        self.assertIn("https://example.org/tax-rule", found[0].reason)

    def test_every_selector_is_exact(self) -> None:
        replacements = {
            "fixture": replace(self.entry, fixture="tests/inputs/Other.cgt"),
            "input_sha256": replace(self.entry, input_sha256="b" * 64),
            "oracle": replace(self.entry, oracle="cgtcalc"),
            "oracle_version": replace(self.entry, oracle_version="old-version"),
            "kind": replace(self.entry, kind="oracle_rejected"),
            "field": replace(self.entry, field="/holdings/CHECK/quantity"),
            "tool_value": replace(self.entry, tool_value="49.99"),
            "oracle_value": replace(self.entry, oracle_value="50.02"),
        }
        for field, value in replacements.items():
            with self.subTest(field=field):
                found = self.apply(value)
                self.assertEqual(found[0], self.finding)
                self.assertFalse(
                    any(item.kind == "expected_difference" for item in found)
                )
                if field not in {"fixture", "oracle"}:
                    self.assertTrue(
                        any(item.kind == "stale_expectation" for item in found)
                    )

    def test_changed_hash_disappeared_difference_and_version_are_stale(self) -> None:
        for kwargs in ({"input_sha256": "b" * 64}, {"oracle_version": "other"}):
            with self.subTest(kwargs=kwargs):
                self.assertTrue(
                    any(
                        item.kind == "stale_expectation"
                        for item in self.apply(
                            self.entry,
                            input_sha256=kwargs.get("input_sha256", SHA),
                            oracle_version=kwargs.get("oracle_version", PYTHON.version),
                        )
                    )
                )
        found = self.apply(self.entry, ())
        self.assertEqual([item.kind for item in found], ["stale_expectation"])

    def test_unselected_fixture_or_oracle_is_not_stale(self) -> None:
        self.assertEqual(
            self.apply(self.entry, (), fixture="tests/inputs/Other.cgt"), ()
        )
        self.assertEqual(
            apply_expectations(
                (),
                (self.entry,),
                fixture=self.entry.fixture,
                input_sha256=SHA,
                selected_oracles={"cgtcalc": "revision"},
            ),
            (),
        )

    def test_finding_hash_identity_and_typed_values_must_match(self) -> None:
        for finding in (
            replace(self.finding, input_sha256="b" * 64),
            replace(self.finding, oracle=OracleIdentity(PYTHON.name, "other")),
            replace(self.finding, tool_value=50),
            replace(self.finding, kind="error"),
        ):
            with self.subTest(finding=finding):
                found = self.apply(self.entry, (finding,))
                self.assertEqual(found[0], finding)
                self.assertEqual(found[-1].kind, "stale_expectation")

    def record(self) -> dict[str, JsonValue]:
        return {
            "id": self.entry.id,
            "fixture": self.entry.fixture,
            "input_sha256": SHA,
            "oracle": PYTHON.name,
            "oracle_version": PYTHON.version,
            "kind": "difference",
            "field": self.entry.field,
            "tool_value": "50.00",
            "oracle_value": "50.01",
            "reason": self.entry.reason,
            "evidence": list(self.entry.evidence),
        }

    def load(self, entries: list[dict[str, JsonValue]]) -> tuple[Expectation, ...]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "expectations.json"
            path.write_text(
                json.dumps({"schema_version": 1, "expectations": entries}),
                encoding="utf-8",
            )
            return load_expectations(path)

    def test_loads_complete_and_empty_registries(self) -> None:
        self.assertEqual(self.load([self.record()]), (self.entry,))
        self.assertEqual(self.load([]), ())

    def test_duplicate_ids_and_conflicting_selectors_error(self) -> None:
        record = self.record()
        for other in (
            dict(record),
            {**record, "id": "different-id", "oracle_value": "60.00"},
        ):
            with self.subTest(other=other), self.assertRaises(ValidationError):
                self.load([record, other])

    def test_strict_registry_schema(self) -> None:
        invalid: dict[str, JsonValue] = {
            "fixture": "../private.cgt",
            "input_sha256": "not-a-hash",
            "oracle": "unknown",
            "oracle_version": "*",
            "kind": "unsupported",
            "field": "/holdings/*",
            "reason": "",
            "evidence": [],
            "tool_value": 0.01,
        }
        for field, value in invalid.items():
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.load([{**self.record(), field: value}])
        missing = self.record()
        del missing["evidence"]
        with self.assertRaises(ValidationError):
            self.load([missing])
        with self.assertRaises(ValidationError):
            self.load([{**self.record(), "threshold": "0.01"}])

    def test_duplicate_json_fields_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "expectations.json"
            path.write_text(
                '{"schema_version":1,"schema_version":1,"expectations":[]}',
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_expectations(path)


if __name__ == "__main__":
    unittest.main()
