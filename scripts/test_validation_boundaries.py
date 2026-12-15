"""Regression coverage for strict transaction and lossless conversion boundaries."""

import csv
import io
import json
import os
import unittest
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from cross_validation.conversion import render_cgtcalc, render_raw
from cross_validation.models import (
    Accumulation,
    CapitalReturn,
    Dividend,
    JsonValue,
    Money,
    Reorganization,
    Trade,
    Transaction,
    ValidationError,
)
from cross_validation.process import ProcessResult
from cross_validation.transactions import (
    decode_transactions,
    parse_transactions,
    render_transactions,
    transaction_wire,
)

DAY = date(2024, 1, 2)
GBP_ZERO = Money(Decimal("0"), "GBP")


def trade_wire() -> dict[str, JsonValue]:
    return {
        "date": "2024-01-02",
        "ticker": "BRK.B/A-C_D",
        "action": "BUY",
        "amount": "2.50",
        "price": {"amount": "10.125", "currency": "USD"},
        "fees": {"amount": "0", "currency": "GBP"},
    }


class TransactionBoundaryTests(unittest.TestCase):
    def test_preserves_decimal_currency_index_and_punctuation(self) -> None:
        original = trade_wire()
        decoded = decode_transactions([original, original])
        self.assertEqual([tx.index for tx in decoded], [0, 1])
        self.assertEqual(decoded[0].ticker, "BRK.B/A-C_D")
        self.assertIsInstance(decoded[0], Trade)
        self.assertEqual(transaction_wire(decoded[0]), original)

    def test_requires_array_objects_and_complete_exact_schema(self) -> None:
        invalid: object
        for invalid in (None, {}, "[]", [None], [False]):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                decode_transactions(invalid)
        for field in trade_wire():
            value = trade_wire()
            del value[field]
            with self.subTest(missing=field), self.assertRaises(ValidationError):
                decode_transactions([value])
        value = trade_wire()
        value["extra"] = "ignored?"
        with self.assertRaisesRegex(ValidationError, "unknown fields"):
            decode_transactions([value])
        value = trade_wire()
        value["price"] = {"amount": "1", "currency": "GBP", "extra": "x"}
        with self.assertRaises(ValidationError):
            decode_transactions([value])
        value["price"] = {"currency": "GBP"}
        with self.assertRaises(ValidationError):
            decode_transactions([value])

    def test_unknown_actions_never_become_empty_success(self) -> None:
        for action in ("UNKNOWN", "buy", "CAP_RETURN", 1, None):
            value = trade_wire()
            value["action"] = action
            with self.subTest(action=action), self.assertRaises(ValidationError):
                decode_transactions([value])

    def test_rejects_nonfinite_numeric_and_wrong_decimal_types(self) -> None:
        for amount in (
            "NaN",
            "sNaN",
            "Infinity",
            "-Infinity",
            "1_000",
            " 1",
            "",
            "-1",
            "0",
            1,
            1.5,
            True,
            None,
        ):
            value = trade_wire()
            value["amount"] = amount
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                decode_transactions([value])
        for amount in ("NaN", "Infinity", "-1", 1):
            value = trade_wire()
            value["fees"] = {"amount": amount, "currency": "GBP"}
            with self.subTest(fee=amount), self.assertRaises(ValidationError):
                decode_transactions([value])

    def test_rejects_invalid_dates_currencies_and_tickers(self) -> None:
        for day in ("2024-02-30", "20240102", "2024-1-02", "2024-01-02T00:00:00", None):
            value = trade_wire()
            value["date"] = day
            with self.subTest(day=day), self.assertRaises(ValidationError):
                decode_transactions([value])
        for currency in ("gbp", "GB", "", 123):
            value = trade_wire()
            value["price"] = {"amount": "1", "currency": currency}
            with self.subTest(currency=currency), self.assertRaises(ValidationError):
                decode_transactions([value])
        for ticker in ("", "A B", "#COMMENT", "A\nSELL"):
            value = trade_wire()
            value["ticker"] = ticker
            with self.subTest(ticker=ticker), self.assertRaises(ValidationError):
                decode_transactions([value])

    def test_all_actions_round_trip_through_canonical_wire(self) -> None:
        transactions = (
            Trade(
                DAY,
                "X.A",
                0,
                "SELL",
                Decimal("2"),
                Money(Decimal("3"), "USD"),
                GBP_ZERO,
            ),
            Dividend(DAY, "X.A", 1, "DIVIDEND", Money(Decimal("10"), "USD"), GBP_ZERO),
            Accumulation(
                DAY,
                "X.A",
                2,
                "ACCUMULATION",
                Decimal("0"),
                Money(Decimal("9"), "EUR"),
                GBP_ZERO,
            ),
            CapitalReturn(
                DAY,
                "X.A",
                3,
                "CAPRETURN",
                Decimal("2"),
                Money(Decimal("10"), "GBP"),
                Money(Decimal("2"), "GBP"),
            ),
            Reorganization(DAY, "X.A", 4, "SPLIT", Decimal("2.5")),
            Reorganization(DAY, "X.A", 5, "UNSPLIT", Decimal("2")),
        )
        self.assertEqual(
            decode_transactions([transaction_wire(tx) for tx in transactions]),
            transactions,
        )
        text = render_transactions(transactions)
        self.assertIn("SELL X.A 2 @ 3 USD FEES 0 GBP", text)
        self.assertIn("DIVIDEND X.A TOTAL 10 USD TAX 0 GBP", text)
        self.assertIn("CAPRETURN X.A 2 TOTAL 10 GBP FEES 2 GBP", text)
        self.assertIn("SPLIT X.A RATIO 2.5", text)
        self.assertIn("UNSPLIT X.A RATIO 2", text)
        self.assertEqual(render_transactions(()), "")

    def test_missing_income_event_and_ratio_fields_fail(self) -> None:
        examples: list[Transaction] = [
            Dividend(DAY, "X", 0, "DIVIDEND", GBP_ZERO, GBP_ZERO),
            Accumulation(DAY, "X", 0, "ACCUMULATION", Decimal(0), GBP_ZERO, GBP_ZERO),
            CapitalReturn(DAY, "X", 0, "CAPRETURN", Decimal(1), GBP_ZERO, GBP_ZERO),
            Reorganization(DAY, "X", 0, "SPLIT", Decimal(2)),
        ]
        for tx in examples:
            for field in transaction_wire(tx):
                value = transaction_wire(tx)
                del value[field]
                with (
                    self.subTest(action=tx.action, field=field),
                    self.assertRaises(ValidationError),
                ):
                    decode_transactions([value])
        value = transaction_wire(Reorganization(DAY, "X", 0, "UNSPLIT", Decimal("1.5")))
        with self.assertRaisesRegex(ValidationError, "integer"):
            decode_transactions([value])

    def test_parser_isolates_home_cwd_and_uses_absolute_input(self) -> None:
        calls: list[tuple[str, ...]] = []

        def run(argv: Sequence[str], **kwargs: object) -> ProcessResult:
            calls.append(tuple(argv))
            cwd = kwargs["cwd"]
            env = kwargs["env"]
            self.assertIsInstance(cwd, str)
            self.assertIsInstance(env, dict)
            if isinstance(cwd, str) and isinstance(env, dict):
                self.assertNotEqual(cwd, os.getcwd())
                self.assertEqual(Path(str(env["HOME"])).parent, Path(cwd))
                self.assertTrue(Path(str(env["HOME"])).is_dir())
            self.assertEqual(kwargs["timeout"], 120)
            return ProcessResult(
                tuple(argv), 0, json.dumps([trade_wire()]), "diagnostic", False, None
            )

        with patch("cross_validation.transactions.run_process", side_effect=run):
            decoded = parse_transactions(Path("relative.cgt"), ["/resolved/cgt-tool"])
        self.assertEqual(len(decoded), 1)
        self.assertEqual(
            calls,
            [("/resolved/cgt-tool", "parse", str(Path("relative.cgt").resolve()))],
        )

    def test_parser_rejects_malformed_and_duplicate_json(self) -> None:
        for text in (
            "not JSON",
            '{"x":',
            "{}",
            "null",
            '[{"action":"BUY","action":"SELL"}]',
        ):
            result = ProcessResult(("tool", "parse"), 0, text, "", False, None)
            with (
                self.subTest(text=text),
                patch("cross_validation.transactions.run_process", return_value=result),
            ):
                with self.assertRaises(ValidationError):
                    parse_transactions(Path("unused.cgt"), ["/tool"])


class ConversionBoundaryTests(unittest.TestCase):
    def test_raw_header_sort_and_zero_fee_currency_exception(self) -> None:
        buy = decode_transactions([trade_wire()])[0]
        sell = Trade(
            DAY,
            "BRK.B/A-C_D",
            1,
            "SELL",
            Decimal("1"),
            Money(Decimal("20"), "USD"),
            GBP_ZERO,
        )
        result = render_raw((sell, buy))
        self.assertTrue(result.supported)
        rows = list(csv.reader(io.StringIO(result.text)))
        self.assertEqual(
            rows[0],
            ["date", "action", "symbol", "quantity", "price", "fees", "currency"],
        )
        self.assertEqual([row[1] for row in rows[1:]], ["BUY", "SELL"])
        self.assertEqual(rows[1][2], "BRK.B/A-C_D")
        self.assertEqual(rows[1][-2:], ["0", "USD"])

    def test_raw_rejects_nonzero_independent_fee_without_partial_output(self) -> None:
        tx = Trade(
            DAY,
            "X",
            3,
            "BUY",
            Decimal(1),
            Money(Decimal(10), "USD"),
            Money(Decimal(1), "GBP"),
        )
        result = render_raw((decode_transactions([trade_wire()])[0], tx))
        self.assertFalse(result.supported)
        self.assertEqual(result.text, "")
        self.assertEqual(result.issues[0].index, 3)
        self.assertEqual(result.issues[0].action, "BUY")
        self.assertTrue(result.issues[0].fatal)

    def test_raw_rejects_every_capital_event(self) -> None:
        events = (
            Accumulation(DAY, "X", 0, "ACCUMULATION", Decimal(1), GBP_ZERO, GBP_ZERO),
            CapitalReturn(DAY, "X", 1, "CAPRETURN", Decimal(1), GBP_ZERO, GBP_ZERO),
            Reorganization(DAY, "X", 2, "SPLIT", Decimal(2)),
            Reorganization(DAY, "X", 3, "UNSPLIT", Decimal(2)),
        )
        for event in events:
            with self.subTest(action=event.action):
                result = render_raw((event,))
                self.assertFalse(result.supported)
                self.assertEqual(result.text, "")

    def test_foreign_cash_income_is_explicit_nonfatal_omission(self) -> None:
        tx = Dividend(
            DAY, "X", 4, "DIVIDEND", Money(Decimal(10), "USD"), Money(Decimal(2), "EUR")
        )
        for renderer in (render_raw, render_cgtcalc):
            with self.subTest(renderer=renderer.__name__):
                result = renderer((tx,))
                self.assertTrue(result.supported)
                self.assertEqual(len(result.issues), 1)
                self.assertEqual(result.issues[0].group, "income")
                self.assertFalse(result.issues[0].fatal)

    def test_zero_quantity_accumulation_is_noop_even_with_foreign_values(self) -> None:
        tx = Accumulation(
            DAY,
            "X",
            0,
            "ACCUMULATION",
            Decimal(0),
            Money(Decimal(100), "USD"),
            Money(Decimal(20), "EUR"),
        )
        swift = render_cgtcalc((tx,))
        self.assertEqual(swift.text, "")
        self.assertEqual(swift.issues, ())
        self.assertTrue(render_raw((tx,)).supported)

    def test_swift_accumulation_checks_capital_not_income_currency(self) -> None:
        tx = Accumulation(
            DAY,
            "X",
            0,
            "ACCUMULATION",
            Decimal(10),
            Money(Decimal(100), "GBP"),
            Money(Decimal(20), "USD"),
        )
        result = render_cgtcalc((tx,))
        self.assertTrue(result.supported)
        self.assertEqual(result.text, "DIVIDEND 02/01/2024 X 10 100\n")
        self.assertTrue(
            any(issue.group == "income" and not issue.fatal for issue in result.issues)
        )
        foreign = Accumulation(
            DAY,
            "X",
            1,
            "ACCUMULATION",
            Decimal(10),
            Money(Decimal(100), "USD"),
            GBP_ZERO,
        )
        self.assertFalse(render_cgtcalc((foreign,)).supported)

    def test_swift_capital_return_deducts_fees_and_rejects_negative_net(self) -> None:
        tx = CapitalReturn(
            DAY,
            "X",
            0,
            "CAPRETURN",
            Decimal(10),
            Money(Decimal(10), "GBP"),
            Money(Decimal(2), "GBP"),
        )
        self.assertEqual(render_cgtcalc((tx,)).text, "CAPRETURN 02/01/2024 X 10 8\n")
        negative = CapitalReturn(
            DAY,
            "X",
            1,
            "CAPRETURN",
            Decimal(10),
            Money(Decimal(1), "GBP"),
            Money(Decimal(2), "GBP"),
        )
        result = render_cgtcalc((tx, negative))
        self.assertFalse(result.supported)
        self.assertEqual(result.text, "")
        self.assertIn("negative", result.issues[0].reason)

    def test_swift_rejects_foreign_nonzero_capital_fields_only(self) -> None:
        zero_usd = Money(Decimal(0), "USD")
        valid = Trade(
            DAY, "X", 0, "BUY", Decimal(1), Money(Decimal(10), "GBP"), zero_usd
        )
        self.assertTrue(render_cgtcalc((valid,)).supported)
        cases = (
            Trade(DAY, "X", 1, "SELL", Decimal(1), Money(Decimal(10), "USD"), GBP_ZERO),
            Trade(
                DAY,
                "X",
                2,
                "BUY",
                Decimal(1),
                Money(Decimal(10), "GBP"),
                Money(Decimal(1), "USD"),
            ),
            CapitalReturn(
                DAY,
                "X",
                3,
                "CAPRETURN",
                Decimal(1),
                Money(Decimal(10), "USD"),
                GBP_ZERO,
            ),
            CapitalReturn(
                DAY,
                "X",
                4,
                "CAPRETURN",
                Decimal(1),
                Money(Decimal(10), "GBP"),
                Money(Decimal(1), "USD"),
            ),
        )
        for tx in cases:
            with self.subTest(index=tx.index):
                result = render_cgtcalc((valid, tx))
                self.assertFalse(result.supported)
                self.assertEqual(result.text, "")


if __name__ == "__main__":
    unittest.main()
