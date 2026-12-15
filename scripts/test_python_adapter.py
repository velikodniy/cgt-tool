"""Offline boundary tests; no installed oracle or network is required."""

from __future__ import annotations

import json
import sys
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from enum import Enum
from importlib import metadata
from io import StringIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from adapters import python_adapter as adapter
from cross_validation.adapters import prepare_oracle
from cross_validation.models import (
    Accumulation,
    Dividend,
    Money,
    Reorganization,
    Trade,
    Transaction,
    ValidationError,
)
from cross_validation.transactions import transaction_wire

if TYPE_CHECKING:
    from cgt_calc.model import (
        CapitalGainsReport,
        HmrcTransactionData,
        HmrcTransactionLog,
    )


class FakeAction(Enum):
    BUY = 1
    SELL = 2
    DIVIDEND = 5
    DIVIDEND_TAX = 6


class FakeRule(Enum):
    SECTION_104 = 1
    SAME_DAY = 2
    BED_AND_BREAKFAST = 3
    DIVIDEND = 5


@dataclass
class FakeBroker:
    date: date
    action: FakeAction
    symbol: str | None
    description: str
    quantity: Decimal | None
    price: Decimal | None
    fees: Decimal
    amount: Decimal | None
    currency: str
    broker: str
    isin: str | None = None


def fake_model() -> ModuleType:
    module = ModuleType("cgt_calc.model")
    module.__dict__.update(
        ActionType=FakeAction, RuleType=FakeRule, BrokerTransaction=FakeBroker
    )
    return module


def trade(day: str, action: str = "BUY", fees: str = "1") -> Trade:
    from typing import Literal

    return Trade(
        date.fromisoformat(day),
        "CHECK.X",
        0,
        cast(Literal["BUY", "SELL"], action),
        Decimal("4"),
        Money(Decimal("20"), "GBP"),
        Money(Decimal(fees), "GBP"),
    )


def report(**fields: object) -> CapitalGainsReport:
    return cast("CapitalGainsReport", SimpleNamespace(**fields))


def grouped_sale(amount: str, fees: str) -> HmrcTransactionData:
    return cast(
        "HmrcTransactionData",
        SimpleNamespace(amount=Decimal(amount), fees=Decimal(fees)),
    )


class PythonAdapterTests(unittest.TestCase):
    def test_request_strict_shape_and_finite_amounts(self) -> None:
        tx = trade("2024-06-01", "SELL")
        wire = {"transactions": [transaction_wire(tx)], "rates_file": "/tmp/rates.csv"}
        transactions, path = adapter.decode_request(json.dumps(wire))
        self.assertEqual(transactions, (tx,))
        self.assertEqual(path, Path("/tmp/rates.csv"))
        for text in (
            '{"transactions":[],"rates_file":"relative.csv"}',
            '{"transactions":[],"transactions":[],"rates_file":"/rates.csv"}',
            '{"transactions":[]}',
            json.dumps(wire).replace('"20"', '"NaN"'),
            json.dumps(wire).replace('"20"', "20"),
        ):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                adapter.decode_request(text)

    def test_capabilities_never_substitute_trade_only_history(self) -> None:
        split = Reorganization(date(2024, 2, 1), "CHECK.X", 1, "SPLIT", Decimal(2))
        self.assertIn(
            "not representable",
            prepare_oracle("cgt-calc", (split,), Path("/rates.csv")).issues[0].reason,
        )
        mixed = Trade(
            date(2024, 1, 1),
            "X",
            0,
            "BUY",
            Decimal(1),
            Money(Decimal(10), "USD"),
            Money(Decimal(1), "GBP"),
        )
        self.assertIsNone(
            prepare_oracle("cgt-calc", (mixed,), Path("/rates.csv")).request
        )
        zero = Trade(
            mixed.date,
            mixed.ticker,
            0,
            "BUY",
            mixed.amount,
            mixed.price,
            Money(Decimal(0), "GBP"),
        )
        self.assertIsNotNone(
            prepare_oracle("cgt-calc", (zero,), Path("/rates.csv")).request
        )
        noop = Accumulation(
            date(2025, 1, 1),
            "X",
            0,
            "ACCUMULATION",
            Decimal(0),
            Money(Decimal(99), "USD"),
            Money(Decimal(5), "EUR"),
        )
        self.assertIsNotNone(
            prepare_oracle("cgt-calc", (noop,), Path("/rates.csv")).request
        )
        self.assertEqual(adapter.effective_transactions((noop,)), ())
        self.assertEqual(
            adapter.relevant_years(adapter.effective_transactions((noop,))), ()
        )

    def test_pinned_eligibility_blocks_the_same_histories_at_both_boundaries(
        self,
    ) -> None:
        dividend = Dividend(
            date(2024, 6, 1),
            "X",
            0,
            "DIVIDEND",
            Money(Decimal(10), "GBP"),
            Money(Decimal(0), "GBP"),
        )
        usd = replace(dividend, index=1, total_value=Money(Decimal(10), "USD"))
        rates = Path("/rates.csv")
        unsupported: tuple[tuple[tuple[Transaction, ...], str], ...] = (
            ((trade("2009-12-31"), trade("2010-04-06", "SELL")), "2010-01-01"),
            ((dividend, usd), "same ticker and date"),
        )
        for transactions, reason in unsupported:
            with self.subTest(transactions=transactions):
                prepared = prepare_oracle("cgt-calc", transactions, rates)
                self.assertIsNone(prepared.request)
                self.assertIn(reason, prepared.issues[0].reason)

                # Invoke the adapter directly, bypassing harness preparation.
                request = json.dumps(
                    {
                        "transactions": [transaction_wire(tx) for tx in transactions],
                        "rates_file": str(rates),
                    }
                )
                output = StringIO()
                with (
                    patch.object(metadata, "version", return_value="2.0.0"),
                    patch.object(sys, "stdin", StringIO(request)),
                    redirect_stdout(output),
                ):
                    adapter.main([])
                error = json.loads(output.getvalue())["error"]
                self.assertEqual(error["code"], "unsupported")
                self.assertIn(reason, error["message"])

        for history in (
            (trade("2010-01-01"),),
            (dividend, replace(usd, ticker="Y")),
            (dividend, replace(usd, date=date(2024, 6, 2))),
        ):
            with self.subTest(history=history):
                self.assertIsNotNone(prepare_oracle("cgt-calc", history, rates).request)

    def test_exact_broker_cash_and_acquisition_first(self) -> None:
        sell = trade("2024-06-01", "SELL", "0.50")
        buy = trade("2024-06-01", "BUY", "1")
        dividend = Dividend(
            date(2024, 4, 5),
            "CHECK.X",
            2,
            "DIVIDEND",
            Money(Decimal(10), "USD"),
            Money(Decimal(2), "USD"),
        )
        with patch.dict(sys.modules, {"cgt_calc.model": fake_model()}):
            records = adapter.broker_transactions(
                adapter.effective_transactions((sell, buy, dividend))
            )
        self.assertEqual(
            [record.amount for record in records],
            [Decimal(10), Decimal(-2), Decimal(-81), Decimal("79.50")],
        )
        self.assertEqual(
            [record.currency for record in records], ["USD", "USD", "GBP", "GBP"]
        )
        self.assertTrue(
            all(
                record.isin is None and record.symbol == "CHECK.X" for record in records
            )
        )
        self.assertEqual(adapter.relevant_years((buy, dividend)), (2023, 2024))
        self.assertEqual(adapter.relevant_years(()), ())

    def test_raw_disposal_fees_and_attribution(self) -> None:
        day = date(2024, 6, 1)
        entry = SimpleNamespace(
            rule_type=FakeRule.SECTION_104,
            quantity=Decimal(4),
            fees=Decimal("0.50"),
            allowable_cost=Decimal("40.90"),
            bed_and_breakfast_date_index=None,
        )
        value = report(tax_year=2024, calculation_log={day: {"sell$CHECK.X": [entry]}})
        sales = {day: {"CHECK.X": grouped_sale("79.50", "0.50")}}
        with patch.dict(sys.modules, {"cgt_calc.model": fake_model()}):
            rows = adapter.report_disposals(value, sales)
        self.assertEqual(
            rows,
            [
                {
                    "date": "2024-06-01",
                    "ticker": "CHECK.X",
                    "period": "2024/25",
                    "quantity": "4",
                    "gross_proceeds": "80.00",
                    "proceeds": "79.50",
                    "allowable_cost": "40.40",
                    "gain_or_loss": "39.10",
                    "matches": [{"rule": "Section104", "quantity": "4"}],
                }
            ],
        )
        entry.rule_type = FakeRule.SAME_DAY
        with patch.dict(sys.modules, {"cgt_calc.model": fake_model()}):
            same_day = adapter.report_disposals(value, sales)
        self.assertIn('"acquisition_date": "2024-06-01"', json.dumps(same_day))
        entry.rule_type = FakeRule.BED_AND_BREAKFAST
        with (
            patch.dict(sys.modules, {"cgt_calc.model": fake_model()}),
            self.assertRaises(ValidationError),
        ):
            adapter.report_disposals(value, sales)
        entry.bed_and_breakfast_date_index = date(2024, 7, 1)
        with patch.dict(sys.modules, {"cgt_calc.model": fake_model()}):
            bnb = adapter.report_disposals(value, sales)
        self.assertIn('"acquisition_date": "2024-07-01"', json.dumps(bnb))

    def test_grouped_sale_preserves_half_penny_loss(self) -> None:
        day = date(2024, 7, 11)
        entry = SimpleNamespace(
            rule_type=FakeRule.SECTION_104,
            quantity=Decimal("19.25"),
            amount=Decimal("36.58900000000000000000000001"),
            fees=Decimal("1.911"),
            allowable_cost=Decimal("38.505"),
            gain=Decimal("-0.00499999999999999999999999"),
        )
        value = report(tax_year=2024, calculation_log={day: {"sell$CHECK.X": [entry]}})
        sales = {day: {"CHECK.X": grouped_sale("36.589", "1.911")}}
        with patch.dict(sys.modules, {"cgt_calc.model": fake_model()}):
            self.assertEqual(
                adapter.report_disposals(value, sales),
                [
                    {
                        "date": "2024-07-11",
                        "ticker": "CHECK.X",
                        "period": "2024/25",
                        "quantity": "19.25",
                        "gross_proceeds": "38.500",
                        "proceeds": "36.589",
                        "allowable_cost": "36.594",
                        "gain_or_loss": "-0.005",
                        "matches": [{"rule": "Section104", "quantity": "19.25"}],
                    }
                ],
            )

    def test_income_positive_tax_not_treaty_credit(self) -> None:
        value = report(
            tax_year=2023,
            calculation_log_yields={
                date(2024, 4, 5): {
                    "dividend$X": [
                        SimpleNamespace(
                            rule_type=FakeRule.DIVIDEND,
                            dividend=SimpleNamespace(
                                amount=Decimal("10.123"),
                                tax_at_source=Decimal("-2.456"),
                            ),
                        )
                    ],
                }
            },
        )
        with patch.dict(sys.modules, {"cgt_calc.model": fake_model()}):
            self.assertEqual(
                adapter.report_income(value),
                {
                    "period": "2023/24",
                    "dividend_income": "10.123",
                    "dividend_tax_paid": "2.456",
                },
            )

    def test_network_and_nonfinite_output_fail_closed(self) -> None:
        session = adapter.RejectingSession()
        for method in (session.get, session.post):
            with self.assertRaises(adapter.NetworkDisabledError):
                method("https://example.com", timeout=10)
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.assertRaises(ValidationError):
                adapter.decimal_wire(Decimal(value))

    def test_identity_verifies_pin_without_calculator_import(self) -> None:
        output = StringIO()
        with (
            patch.object(metadata, "version", return_value="2.0.0"),
            redirect_stdout(output),
        ):
            self.assertEqual(adapter.main(["--identity"]), 0)
        self.assertEqual(json.loads(output.getvalue()), adapter.empty_result())
        output = StringIO()
        with (
            patch.object(metadata, "version", return_value="2.1.0"),
            redirect_stdout(output),
        ):
            adapter.main(["--identity"])
        self.assertEqual(
            json.loads(output.getvalue())["error"]["code"], "identity_error"
        )

    def test_fresh_years_offline_rates_and_final_portfolio(self) -> None:
        calculators: list[FakeCalculator] = []
        providers: list[SimpleNamespace] = []

        class FakeCalculator:
            def __init__(self, **kwargs: object) -> None:
                self.year = cast(int, kwargs["tax_year"])
                self.options = kwargs
                self.disposal_list: HmrcTransactionLog = {}
                calculators.append(self)

            def convert_to_hmrc_transactions(self, records: object) -> None:
                self.records = records

            def calculate_capital_gain(self) -> CapitalGainsReport:
                # Earlier years deliberately have a different position.
                return report(
                    tax_year=self.year,
                    calculation_log={},
                    calculation_log_yields={},
                    portfolio=[
                        SimpleNamespace(
                            symbol="CHECK.X",
                            quantity=Decimal(self.year),
                            amount=Decimal(self.year) + Decimal("0.123"),
                        )
                    ],
                )

        def provider(*args: object, **kwargs: object) -> SimpleNamespace:
            instance = SimpleNamespace(
                session=None, initial_data=kwargs.get("initial_data")
            )
            providers.append(instance)
            return instance

        modules = {"cgt_calc.model": fake_model()}
        for name, exported, constructor in (
            ("currency_converter", "CurrencyConverter", provider),
            ("isin_converter", "IsinConverter", provider),
            ("current_price_fetcher", "CurrentPriceFetcher", provider),
            ("initial_prices", "InitialPrices", provider),
            ("spin_off_handler", "SpinOffHandler", provider),
            ("main", "CapitalGainsCalculator", FakeCalculator),
        ):
            module = ModuleType(f"cgt_calc.{name}")
            setattr(module, exported, constructor)
            modules[module.__name__] = module
        history = (
            trade("2023-01-01"),
            trade("2023-06-01", "SELL"),
            trade("2024-06-01"),
        )
        rates = {date(2023, 1, 1): {"USD": Decimal("1.234")}}
        with (
            patch.dict(sys.modules, modules),
            patch.object(adapter, "load_rates", return_value={}),
            patch.object(adapter, "rates_for_dates", return_value=rates),
        ):
            result = adapter.calculate(history, Path("/rates.csv"))
        self.assertEqual([calc.year for calc in calculators], [2023, 2024])
        self.assertTrue(
            all(calc.options["balance_check"] is False for calc in calculators)
        )
        self.assertTrue(
            all(calc.options["calc_unrealized_gains"] is False for calc in calculators)
        )
        self.assertTrue(
            all(calc.options["interest_fund_tickers"] == [] for calc in calculators)
        )
        self.assertEqual(
            result["holdings"],
            [
                {
                    "ticker": "CHECK.X",
                    "quantity": "2024",
                    "total_cost": "2024.123",
                }
            ],
        )
        converter_instances = [
            item for item in providers if item.initial_data is not None
        ]
        self.assertEqual(len(converter_instances), 2)
        for converter in converter_instances:
            self.assertEqual(converter.initial_data, rates)
            self.assertIsInstance(converter.session, adapter.RejectingSession)
        self.assertEqual(
            sum(
                isinstance(item.session, adapter.RejectingSession) for item in providers
            ),
            4,
        )

    def test_schema_unsupported_and_upstream_rejections_distinct(self) -> None:
        class UpstreamError(Exception):
            pass

        errors = ModuleType("cgt_calc.exceptions")
        errors.__dict__["CgtError"] = UpstreamError
        requests = [
            ("{}", "schema_error"),
            (
                json.dumps(
                    {
                        "transactions": [
                            transaction_wire(
                                Reorganization(
                                    date(2024, 1, 1),
                                    "X",
                                    0,
                                    "SPLIT",
                                    Decimal(2),
                                )
                            )
                        ],
                        "rates_file": "/rates.csv",
                    }
                ),
                "unsupported",
            ),
            ('{"transactions":[],"rates_file":"/rates.csv"}', "oracle_rejected"),
        ]
        for text, code in requests:
            output = StringIO()
            with (
                self.subTest(code=code),
                patch.object(metadata, "version", return_value="2.0.0"),
                patch.object(sys, "stdin", StringIO(text)),
                patch.dict(sys.modules, {"cgt_calc.exceptions": errors}),
                patch.object(
                    adapter,
                    "calculate",
                    side_effect=UpstreamError("original rejection"),
                ),
                redirect_stdout(output),
            ):
                adapter.main([])
            result = json.loads(output.getvalue())
            self.assertEqual(result["error"]["code"], code)
            if code == "oracle_rejected":
                self.assertEqual(
                    result["error"]["message"], "UpstreamError: original rejection"
                )


if __name__ == "__main__":
    unittest.main()
