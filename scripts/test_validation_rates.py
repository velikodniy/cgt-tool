"""Offline rates and semantic capability regressions."""

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from cross_validation.adapters import prepare_oracle
from cross_validation.models import ValidationError
from cross_validation.rates import load_rates, rates_for_dates, to_gbp
from cross_validation.transactions import decode_transactions


class FrozenRatesTests(unittest.TestCase):
    def test_snapshot_rates_expand_to_actual_dates_and_convert(self) -> None:
        rates = load_rates(
            Path(__file__).resolve().parents[1] / "tests/reference/hmrc-monthly.csv"
        )
        transactions = decode_transactions(
            [
                {
                    "date": "2024-01-15",
                    "ticker": "USD-SPLIT",
                    "action": "BUY",
                    "amount": "2",
                    "price": {"amount": "126.51", "currency": "USD"},
                    "fees": {"amount": "0", "currency": "GBP"},
                }
            ]
        )
        cache = rates_for_dates(transactions, rates)
        self.assertEqual(cache[date(2024, 1, 15)]["USD"], Decimal("1.2651"))
        transaction = transactions[0]
        from cross_validation.models import Trade

        self.assertIsInstance(transaction, Trade)
        if isinstance(transaction, Trade):
            self.assertEqual(
                to_gbp(transaction.price, transaction.date, rates), Decimal(100)
            )
        rates_path = Path("/rates.csv")
        python = prepare_oracle("cgt-calc", transactions, rates_path)
        self.assertEqual(python.issues, ())
        self.assertEqual(python.evidence, python.request)
        self.assertEqual(
            json.loads(python.request or "")["transactions"][0]["price"],
            {"amount": "126.51", "currency": "USD"},
        )
        swift = prepare_oracle("cgtcalc", transactions, rates_path)
        self.assertTrue(any(issue.fatal for issue in swift.issues))
        self.assertIsNone(swift.request)

    def test_missing_duplicate_nonfinite_or_conflicting_rates_fail(self) -> None:
        for rows in (
            "2024-01-01,USD,NaN\n",
            "2024-01-01,USD,0\n",
            "2024-01-01,USD,1\n2024-01-01,USD,1\n",
            "2024-01-01,USD,1\n2024-01-01,USD,2\n",
            "2024-01-02,USD,1\n",
            "2024-01-01,USD,1,extra\n",
        ):
            with self.subTest(rows=rows), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "rates.csv"
                path.write_text("month,currency,rate\n" + rows, encoding="utf-8")
                with self.assertRaises(ValidationError):
                    load_rates(path)
        transactions = decode_transactions(
            [
                {
                    "date": "2024-01-15",
                    "ticker": "TEST",
                    "action": "DIVIDEND",
                    "total_value": {"amount": "1", "currency": "USD"},
                    "tax_paid": {"amount": "0", "currency": "GBP"},
                }
            ]
        )
        with self.assertRaisesRegex(ValidationError, "Missing frozen FX rate"):
            rates_for_dates(transactions, {})

    def test_foreign_cash_income_does_not_disable_swift_capital(self) -> None:
        transactions = decode_transactions(
            [
                {
                    "date": "2024-01-15",
                    "ticker": "CAPRETURN",
                    "action": "BUY",
                    "amount": "2",
                    "price": {"amount": "10", "currency": "GBP"},
                    "fees": {"amount": "1", "currency": "GBP"},
                },
                {
                    "date": "2024-01-15",
                    "ticker": "CAPRETURN",
                    "action": "DIVIDEND",
                    "total_value": {"amount": "1", "currency": "USD"},
                    "tax_paid": {"amount": "0.1", "currency": "USD"},
                },
            ]
        )
        swift = prepare_oracle("cgtcalc", transactions, Path("/rates.csv"))
        self.assertEqual(swift.evidence, "BUY 15/01/2024 CAPRETURN 2 10 1\n")
        self.assertEqual(json.loads(swift.request or ""), {"input": swift.evidence})
        self.assertTrue(swift.issues)
        self.assertTrue(
            all(not issue.fatal and issue.group == "income" for issue in swift.issues)
        )
