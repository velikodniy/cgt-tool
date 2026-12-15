"""Independent input ledgers must detect plausible but incorrect tax reports."""

import unittest
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal

from cross_validation.comparison import validate_invariants
from cross_validation.invariants import check_inputs, semantic_transform_report
from cross_validation.models import (
    Accumulation,
    Capabilities,
    CapitalReturn,
    Disposal,
    Dividend,
    Finding,
    Holding,
    Match,
    Money,
    NormalizedReport,
    OracleIdentity,
    Reorganization,
    Trade,
    Transaction,
    ValidationError,
)

D = Decimal
SHA = "f" * 64
TOOL = OracleIdentity("cgt-tool", "test-build")
CAPABILITIES = Capabilities(
    frozenset({"disposals", "holdings", "years", "income", "matches"}), {}
)


def money(amount: str, currency: str = "GBP") -> Money:
    return Money(D(amount), currency)


def trade(
    day: str,
    amount: str,
    *,
    sell: bool = False,
    index: int = 0,
    ticker: str = "CHECK",
    price: str = "10",
) -> Trade:
    return Trade(
        date.fromisoformat(day),
        ticker,
        index,
        "SELL" if sell else "BUY",
        D(amount),
        money(price),
        money("0"),
    )


def income_year(income: str = "0", tax: str = "0") -> dict[str, Decimal | int]:
    return {"dividend_income": D(income), "dividend_tax_paid": D(tax)}


def report(
    *,
    holdings: Sequence[Holding] = (),
    disposals: Sequence[Disposal] = (),
    years: Mapping[str, Mapping[str, Decimal | int]] | None = None,
) -> NormalizedReport:
    return NormalizedReport(
        TOOL,
        {} if years is None else years,
        {value.key: value for value in disposals},
        {value.ticker: value for value in holdings},
        CAPABILITIES,
        input_sha256=SHA,
    )


def sale(
    *,
    ticker: str = "CHECK",
    day: str = "2024-06-01",
    quantity: str = "4",
    cost: str = "40",
    gain: str = "40",
) -> Disposal:
    return Disposal(
        date.fromisoformat(day),
        ticker,
        "2024/25",
        D(quantity),
        D(80),
        D(80),
        D(cost),
        D(gain),
        (Match("Section104", D(quantity), None, D(cost), D(gain)),),
    )


def fields(findings: tuple[Finding, ...]) -> set[str]:
    return {value.field for value in findings}


class InputLedgerTests(unittest.TestCase):
    def test_ledger_uses_dates_and_daily_acquisitions_before_sales(self) -> None:
        records: tuple[Transaction, ...] = (
            trade("2024-06-01", "3", sell=True, index=0, price="20"),
            trade("2024-06-01", "8", index=1),
        )
        value = report(
            holdings=(Holding("CHECK", D(5), D(50)),),
            disposals=(
                replace(
                    sale(quantity="3", cost="30", gain="30"),
                    gross_proceeds=D(60),
                    proceeds=D(60),
                ),
            ),
            years={"2024/25": income_year()},
        )
        self.assertEqual(check_inputs(value, records, {}), ())
        self.assertEqual(check_inputs(value, tuple(reversed(records)), {}), ())

    def test_future_bb_purchase_cannot_rescue_actual_short_sale(self) -> None:
        records = (
            trade("2024-06-01", "4", sell=True),
            trade("2024-06-20", "10", index=1),
        )
        value = report(
            holdings=(Holding("CHECK", D(6), D(60)),),
            disposals=(sale(),),
            years={"2024/25": income_year()},
        )
        findings = check_inputs(value, records, {})
        errors = [item for item in findings if item.kind == "error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].field, "/inputs/0/quantity")
        self.assertIn("future B&B", errors[0].reason)

    def test_incorrect_final_pool_is_detected_without_oracle(self) -> None:
        records = (trade("2024-01-01", "10"),)
        value = report(holdings=(Holding("CHECK", D("9.9999"), D(100)),))
        findings = check_inputs(value, records, {})
        self.assertEqual(fields(findings), {"/holdings/CHECK/quantity"})
        self.assertEqual(findings[0].delta, D("0.0001"))
        self.assertEqual(findings[0].input_sha256, SHA)
        self.assertEqual(findings[0].oracle, TOOL)

    def test_nonpositive_and_nonfinite_ledger_fields_are_errors(self) -> None:
        for quantity in ("-1", "0", "NaN", "Infinity"):
            with self.subTest(quantity=quantity):
                found = check_inputs(report(), (trade("2024-01-01", quantity),), {})
                self.assertTrue(any(item.kind == "error" for item in found))
        negative_fee = replace(trade("2024-01-01", "1"), fees=money("-1"))
        found = check_inputs(report(), (negative_fee,), {})
        self.assertIn("/inputs/0/money/1", fields(found))

    def test_negative_report_quantity_and_cost_are_findings(self) -> None:
        value = report(holdings=(Holding("CHECK", D(-1), D(-2)),))
        found = fields(check_inputs(value, (), {}))
        self.assertIn("/holdings/CHECK/quantity", found)
        self.assertIn("/holdings/CHECK/total_cost", found)

    def test_omitted_depleted_pool_is_equivalent_to_zero(self) -> None:
        records = (
            trade("2024-01-01", "4"),
            trade("2024-06-01", "4", sell=True, index=1, price="20"),
        )
        value = report(disposals=(sale(),), years={"2024/25": income_year()})
        self.assertEqual(check_inputs(value, records, {}), ())

    def test_sales_group_by_date_ticker_not_input_rows(self) -> None:
        records = (
            trade("2024-01-01", "10"),
            trade("2024-06-01", "1.25", sell=True, index=1, price="20"),
            trade("2024-06-01", "2.75", sell=True, index=2, price="20"),
        )
        value = report(
            disposals=(sale(),),
            holdings=(Holding("CHECK", D(6), D(60)),),
            years={"2024/25": income_year()},
        )
        self.assertEqual(check_inputs(value, records, {}), ())
        changed = replace(value, disposals={sale().key: sale(quantity="3.99")})
        self.assertIn(
            "/disposals/2024~125|2024-06-01|CHECK/quantity",
            fields(check_inputs(changed, records, {})),
        )
        missing = replace(value, disposals={})
        found = check_inputs(missing, records, {})
        self.assertTrue(any(item.tool_value is None for item in found))

    def test_grouped_proceeds_keep_own_fx_rates_and_round_after_grouping(self) -> None:
        records = (
            replace(trade("2024-01-01", "7"), price=money("0.02", "USD")),
            replace(
                trade("2024-06-01", "2", sell=True, index=1),
                price=money("0.5", "USD"),
                fees=money("0.034"),
            ),
            replace(
                trade("2024-06-01", "4", sell=True, index=2),
                price=money("0.25", "USD"),
                fees=money("0.062", "EUR"),
            ),
            replace(
                trade("2024-06-01", "1", sell=True, index=3),
                price=money("1", "USD"),
            ),
        )
        rates = {
            ("2024-01", "USD"): D(2),
            ("2024-06", "USD"): D(3),
            ("2024-06", "EUR"): D(2),
        }

        def calculated(proceeds: str, gain: str) -> NormalizedReport:
            disposal = replace(
                sale(quantity="7", cost="0.07", gain=gain),
                gross_proceeds=D("1.00"),
                proceeds=D(proceeds),
            )
            return report(
                disposals=(disposal,),
                years={
                    "2024/25": {
                        **income_year(),
                        "disposal_count": 1,
                        "gross_proceeds": D("1.00"),
                        "total_allowable_cost": D("0.07"),
                        "total_gain": D(gain),
                        "total_loss": D(0),
                        "net_gain": D(gain),
                        "exempt_amount": D(3000),
                        "taxable_gain": D(0),
                    }
                },
            )

        # Three USD 1 rows convert to exactly GBP 1. Net is GBP 0.935.
        correct = calculated("0.94", "0.87")
        self.assertEqual(validate_invariants(correct), ())
        self.assertEqual(check_inputs(correct, records, rates), ())

        # Treating the GBP fee as USD changes the rounded proceeds and gain.
        wrong = calculated("0.96", "0.89")
        self.assertEqual(validate_invariants(wrong), ())
        findings = check_inputs(wrong, records, rates)
        self.assertEqual(
            fields(findings), {"/disposals/2024~125|2024-06-01|CHECK/proceeds"}
        )
        self.assertEqual(findings[0].delta, D("-0.02"))

        disposal = next(iter(correct.disposals.values()))
        altered_gross = replace(disposal, gross_proceeds=D("0.99"))
        wrong = replace(correct, disposals={altered_gross.key: altered_gross})
        self.assertEqual(
            fields(check_inputs(wrong, records, rates)),
            {"/disposals/2024~125|2024-06-01|CHECK/gross_proceeds"},
        )

        del rates[("2024-06", "EUR")]
        self.assertEqual(
            fields(check_inputs(wrong, records, rates)),
            {"/inputs/2/fx/EUR", "/disposals/2024~125|2024-06-01|CHECK/gross_proceeds"},
        )

    def test_split_inside_bb_window_uses_actual_post_action_shares(self) -> None:
        records = (
            trade("2024-01-01", "40"),
            trade("2024-06-01", "8", sell=True, index=1),
            Reorganization(date(2024, 6, 11), "CHECK", 2, "SPLIT", D(2)),
            trade("2024-06-21", "16", index=3, price="12"),
        )
        value = report(
            disposals=(sale(quantity="8", cost="192", gain="-112"),),
            holdings=(Holding("CHECK", D(80), D(400)),),
            years={"2024/25": income_year()},
        )
        self.assertEqual(
            check_inputs(
                value,
                records,
                {},
                expected_quantities={"CHECK": D(80)},
                expected_costs={"CHECK": D(400)},
                expected_disposals={sale().key: {"allowable_cost": D(192)}},
            ),
            (),
        )

    def test_unsplit_requires_integer_ratio_and_whole_actual_shares(self) -> None:
        for quantity, ratio in (("10", "3"), ("12", "2.5"), ("12", "0")):
            with self.subTest(quantity=quantity, ratio=ratio):
                records = (
                    trade("2024-01-01", quantity),
                    Reorganization(date(2024, 2, 1), "CHECK", 1, "UNSPLIT", D(ratio)),
                )
                found = check_inputs(report(), records, {})
                self.assertTrue(any(item.kind == "error" for item in found))
        records = (
            trade("2024-01-01", "12"),
            Reorganization(date(2024, 2, 1), "CHECK", 1, "UNSPLIT", D(4)),
        )
        value = report(holdings=(Holding("CHECK", D(3), D(120)),))
        self.assertEqual(check_inputs(value, records, {}), ())

    def test_same_day_reorganization_trade_collision_is_error(self) -> None:
        records = (
            trade("2024-01-01", "12"),
            Reorganization(date(2024, 1, 1), "CHECK", 1, "SPLIT", D(2)),
        )
        found = check_inputs(report(), records, {})
        self.assertTrue(any("ambiguous" in item.reason for item in found))

    def test_missing_foreign_trade_rate_is_error_even_without_income(self) -> None:
        record = replace(trade("2024-01-01", "1"), price=money("20", "USD"))
        value = report(holdings=(Holding("CHECK", D(1), D(10)),))
        found = check_inputs(value, (record,), {})
        self.assertEqual(fields(found), {"/inputs/0/fx/USD"})
        self.assertEqual(found[0].kind, "error")


class InputIncomeTests(unittest.TestCase):
    def test_income_fields_convert_their_own_currencies(self) -> None:
        record = Dividend(
            date(2024, 3, 1),
            "CASH",
            0,
            "DIVIDEND",
            money("20", "USD"),
            money("8", "EUR"),
        )
        rates = {("2024-03", "USD"): D(2), ("2024-03", "EUR"): D(4)}
        correct = report(years={"2023/24": income_year("10", "2")})
        self.assertEqual(check_inputs(correct, (record,), rates), ())
        wrong = report(years={"2023/24": income_year("10", "4")})
        found = check_inputs(wrong, (record,), rates)
        self.assertEqual(fields(found), {"/years/2023~124/dividend_tax_paid"})
        self.assertEqual(found[0].delta, D(-2))

    def test_income_aggregates_before_penny_rounding(self) -> None:
        records = tuple(
            Dividend(
                date(2024, 3, day),
                "CASH",
                day,
                "DIVIDEND",
                money("0.008", "USD"),
                money("0.004"),
            )
            for day in (1, 2)
        )
        rates = {("2024-03", "USD"): D(2)}
        correct = report(years={"2023/24": income_year("0.01", "0.01")})
        self.assertEqual(check_inputs(correct, records, rates), ())
        rounded_per_row = report(years={"2023/24": income_year()})
        self.assertEqual(len(check_inputs(rounded_per_row, records, rates)), 2)

    def test_cash_and_accumulation_contribute_across_tax_boundary(self) -> None:
        records: tuple[Transaction, ...] = (
            trade("2024-01-01", "10"),
            Accumulation(
                date(2024, 4, 5),
                "CHECK",
                1,
                "ACCUMULATION",
                D(10),
                money("10"),
                money("2"),
            ),
            Dividend(date(2024, 4, 6), "CHECK", 2, "DIVIDEND", money("20"), money("3")),
        )
        correct = report(
            holdings=(Holding("CHECK", D(10), D(110)),),
            years={
                "2023/24": income_year("10", "2"),
                "2024/25": income_year("20", "3"),
            },
        )
        self.assertEqual(check_inputs(correct, records, {}), ())
        wrong = replace(correct, years={"2024/25": income_year("30", "5")})
        found = fields(check_inputs(wrong, records, {}))
        self.assertIn("/years/2023~124", found)
        self.assertIn("/years/2024~125/dividend_income", found)
        self.assertIn("/years/2024~125/dividend_tax_paid", found)

    def test_zero_income_only_period_must_not_disappear(self) -> None:
        record = Dividend(
            date(2022, 4, 5), "CASH", 0, "DIVIDEND", money("0"), money("0")
        )
        found = check_inputs(report(), (record,), {})
        self.assertEqual(fields(found), {"/years/2021~122"})
        self.assertIsNone(found[0].tool_value)
        self.assertEqual(found[0].oracle_value, "2021/22")
        self.assertEqual(
            check_inputs(report(years={"2021/22": income_year()}), (record,), {}), ()
        )

    def test_foreign_nominal_zero_quantity_accumulation_is_noop(self) -> None:
        record = Accumulation(
            date(2024, 1, 1),
            "NO/HOLDING~",
            0,
            "ACCUMULATION",
            D(0),
            money("99", "USD"),
            money("7", "EUR"),
        )
        self.assertEqual(check_inputs(report(), (record,), {}), ())
        invented = report(years={"2023/24": income_year("99", "7")})
        self.assertTrue(check_inputs(invented, (record,), {}))
        invalid = replace(record, tax_paid=money("-1", "EUR"))
        self.assertTrue(
            any(item.kind == "error" for item in check_inputs(report(), (invalid,), {}))
        )

    def test_missing_fx_is_error_not_fabricated_income_difference(self) -> None:
        record = Dividend(
            date(2024, 3, 1), "CASH", 0, "DIVIDEND", money("20", "USD"), money("2")
        )
        value = report(years={"2023/24": income_year("10", "2")})
        for rates in ({}, {("2024-03", "USD"): D(0)}, {("2024-03", "USD"): D("NaN")}):
            with self.subTest(rates=rates):
                found = check_inputs(value, (record,), rates)
                self.assertEqual(fields(found), {"/inputs/0/fx/USD"})
                self.assertEqual(found[0].kind, "error")

    def test_acquisition_only_year_and_invented_income_are_not_accepted(self) -> None:
        records = (trade("2024-01-01", "1"),)
        value = report(
            holdings=(Holding("CHECK", D(1), D(10)),),
            years={"2023/24": income_year("1", "0")},
        )
        found = fields(check_inputs(value, records, {}))
        self.assertIn("/years/2023~124", found)
        self.assertIn("/years/2023~124/dividend_income", found)


class ClosedFormTests(unittest.TestCase):
    def test_capital_return_cost_and_gain_checked_independently(self) -> None:
        records: tuple[Transaction, ...] = (
            trade("2024-01-01", "10"),
            CapitalReturn(
                date(2024, 2, 1),
                "CHECK",
                1,
                "CAPRETURN",
                D(10),
                money("10"),
                money("2"),
            ),
            trade("2024-06-01", "5", sell=True, index=2, price="20"),
        )
        disposal = replace(
            sale(quantity="5", cost="46", gain="54"),
            gross_proceeds=D(100),
            proceeds=D(100),
        )
        correct = report(
            disposals=(disposal,),
            holdings=(Holding("CHECK", D(5), D(46)),),
            years={"2024/25": income_year()},
        )
        expected = {
            disposal.key: {
                "quantity": D(5),
                "allowable_cost": D(46),
                "gain_or_loss": D(54),
            }
        }
        self.assertEqual(
            check_inputs(
                correct,
                records,
                {},
                expected_costs={"CHECK": D(46)},
                expected_disposals=expected,
            ),
            (),
        )
        wrong_disposal = replace(disposal, allowable_cost=D(50), gain_or_loss=D(50))
        wrong = replace(
            correct,
            disposals={wrong_disposal.key: wrong_disposal},
            holdings={"CHECK": Holding("CHECK", D(5), D(50))},
        )
        found = fields(
            check_inputs(
                wrong,
                records,
                {},
                expected_costs={"CHECK": D(46)},
                expected_disposals=expected,
            )
        )
        self.assertEqual(
            found,
            {
                "/holdings/CHECK/total_cost",
                "/disposals/2024~125|2024-06-01|CHECK/allowable_cost",
                "/disposals/2024~125|2024-06-01|CHECK/gain_or_loss",
            },
        )

    def test_whole_disposal_half_penny_rounding_not_leg_rounding(self) -> None:
        records = (
            trade("2024-01-01", "1", price="0.005"),
            trade("2024-06-01", "1", sell=True, index=1, price="0.01"),
        )
        disposal = replace(
            sale(quantity="1", cost="0.01", gain="0.01"),
            gross_proceeds=D("0.01"),
            proceeds=D("0.01"),
        )
        value = report(disposals=(disposal,), years={"2024/25": income_year()})
        found = check_inputs(
            value,
            records,
            {},
            expected_disposals={
                disposal.key: {"allowable_cost": D("0.005"), "gain_or_loss": D("0.005")}
            },
        )
        self.assertEqual(found, ())

    def test_accumulation_after_same_day_leg_only_credits_surviving_pool(self) -> None:
        records: tuple[Transaction, ...] = (
            trade("2024-01-01", "40"),
            trade("2024-06-01", "20", sell=True, index=1, price="20"),
            trade("2024-06-01", "10", index=2, price="12"),
            Accumulation(
                date(2024, 7, 15),
                "CHECK",
                3,
                "ACCUMULATION",
                D(30),
                money("10"),
                money("2"),
            ),
        )
        # Ten same-day shares cost 120; ten pooled shares cost 100.
        # Thirty pooled shares retain 300, then the later event adds 10.
        disposal = replace(
            sale(quantity="20", cost="220", gain="180"),
            gross_proceeds=D(400),
            proceeds=D(400),
        )
        correct = report(
            disposals=(disposal,),
            holdings=(Holding("CHECK", D(30), D(310)),),
            years={"2024/25": income_year("10", "2")},
        )
        expected = {disposal.key: {"allowable_cost": D(220), "gain_or_loss": D(180)}}
        self.assertEqual(
            check_inputs(
                correct,
                records,
                {},
                expected_costs={"CHECK": D(310)},
                expected_disposals=expected,
            ),
            (),
        )
        wrong = replace(correct, holdings={"CHECK": Holding("CHECK", D(30), D(315))})
        found = check_inputs(
            wrong,
            records,
            {},
            expected_costs={"CHECK": D(310)},
            expected_disposals=expected,
        )
        self.assertEqual(fields(found), {"/holdings/CHECK/total_cost"})

    def test_bad_generator_quantity_expectation_is_error(self) -> None:
        value = report(holdings=(Holding("CHECK", D(10), D(100)),))
        found = check_inputs(
            value,
            (trade("2024-01-01", "10"),),
            {},
            expected_quantities={"CHECK": D(11)},
        )
        self.assertTrue(
            any(
                item.field == "/inputs/ledger/CHECK/quantity" and item.kind == "error"
                for item in found
            )
        )

    def test_unknown_closed_form_field_is_error(self) -> None:
        found = check_inputs(
            report(), (), {}, expected_disposals={"invalid": {"gain_typo": D(1)}}
        )
        self.assertEqual(found[0].kind, "error")
        self.assertIn("Unknown closed-form", found[0].reason)

    def test_pointer_escapes_ticker_and_preserves_unrounded_quantity(self) -> None:
        records = (trade("2024-01-01", "0.25", ticker="A/B~C"),)
        value = report(holdings=(Holding("A/B~C", D("0.249"), D(1)),))
        found = check_inputs(value, records, {})
        self.assertEqual(fields(found), {"/holdings/A~1B~0C/quantity"})
        self.assertEqual(found[0].delta, D("0.001"))


class SemanticRenamingTests(unittest.TestCase):
    def test_inverse_rename_rekeys_reports_without_mutation(self) -> None:
        original_sale = sale(ticker="A/B~")
        original = report(
            holdings=(Holding("A/B~", D(6), D(60)),),
            disposals=(original_sale,),
            years={"2024/25": income_year()},
        )
        renamed_sale = replace(original_sale, ticker="RENAMED")
        renamed = replace(
            original,
            disposals={renamed_sale.key: renamed_sale},
            holdings={"RENAMED": Holding("RENAMED", D(6), D(60))},
        )
        restored = semantic_transform_report(renamed, {"RENAMED": "A/B~"})
        self.assertEqual(restored, original)
        self.assertIn("RENAMED", renamed.holdings)
        self.assertNotIn("A/B~", renamed.holdings)
        self.assertEqual(
            restored.disposals[original_sale.key].matches, original_sale.matches
        )

    def test_colliding_or_unchanged_rename_is_rejected(self) -> None:
        value = report(holdings=(Holding("A", D(1), D(10)), Holding("B", D(2), D(20))))
        for inverse in ({"A": "C", "B": "C"}, {"A": "A", "B": "C"}):
            with self.subTest(inverse=inverse):
                with self.assertRaisesRegex(ValidationError, "distinct new identities"):
                    semantic_transform_report(value, inverse)

    def test_report_with_unmapped_ticker_is_rejected(self) -> None:
        for ticker in ("OLD", "UNKNOWN"):
            with self.subTest(ticker=ticker):
                for value in (
                    report(holdings=(Holding(ticker, D(1), D(10)),)),
                    report(disposals=(sale(ticker=ticker),)),
                ):
                    with self.assertRaisesRegex(
                        ValidationError,
                        f"Unexpected ticker in renamed report: {ticker}",
                    ):
                        semantic_transform_report(value, {"NEW": "OLD"})


if __name__ == "__main__":
    unittest.main()
