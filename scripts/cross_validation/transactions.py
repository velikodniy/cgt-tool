"""Strict canonical transaction JSON decoding and lossless DSL rendering."""

import json
import os
import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from .models import (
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
from .process import run_process

_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_TICKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9./_-]*\Z")


def _object(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValidationError(f"{context}: expected an object")
    raw = cast(dict[object, object], value)
    if not all(isinstance(key, str) for key in raw):
        raise ValidationError(f"{context}: object keys must be strings")
    return cast(dict[str, object], raw)


def _fields(value: dict[str, object], expected: set[str], context: str) -> None:
    missing = expected - value.keys()
    unknown = value.keys() - expected
    if missing or unknown:
        raise ValidationError(
            f"{context}: missing fields {sorted(missing)}; unknown fields {sorted(unknown)}"
        )


def _string(value: object, context: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{context}: expected a string")
    return value


def _decimal(value: object, context: str, *, positive: bool = False) -> Decimal:
    text = _string(value, context)
    if not _DECIMAL.fullmatch(text):
        raise ValidationError(
            f"{context}: expected a finite decimal string, got {text!r}"
        )
    try:
        number = Decimal(text)
    except InvalidOperation as error:
        raise ValidationError(f"{context}: invalid decimal {text!r}") from error
    if not number.is_finite() or number < 0 or (positive and number == 0):
        qualifier = "positive" if positive else "nonnegative"
        raise ValidationError(f"{context}: expected a finite {qualifier} decimal")
    return number


def _money(value: object, context: str) -> Money:
    record = _object(value, context)
    _fields(record, {"amount", "currency"}, context)
    currency = _string(record["currency"], f"{context}.currency")
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValidationError(
            f"{context}.currency: expected an uppercase ISO currency code"
        )
    return Money(_decimal(record["amount"], f"{context}.amount"), currency)


def decode_transactions(value: object) -> tuple[Transaction, ...]:
    """Decode the complete parse response; missing and unknown fields are errors."""
    if not isinstance(value, list):
        raise ValidationError("transactions: expected an array")
    transactions: list[Transaction] = []
    for index, item in enumerate(cast(list[object], value)):
        context = f"transactions[{index}]"
        record = _object(item, context)
        action = _string(record.get("action"), f"{context}.action")
        base = {"date", "ticker", "action"}
        if action in ("BUY", "SELL"):
            expected = base | {"amount", "price", "fees"}
        elif action == "DIVIDEND":
            expected = base | {"total_value", "tax_paid"}
        elif action == "ACCUMULATION":
            expected = base | {"amount", "total_value", "tax_paid"}
        elif action == "CAPRETURN":
            expected = base | {"amount", "total_value", "fees"}
        elif action in ("SPLIT", "UNSPLIT"):
            expected = base | {"ratio"}
        else:
            raise ValidationError(f"{context}.action: unknown action {action!r}")
        _fields(record, expected, context)
        date_text = _string(record["date"], f"{context}.date")
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_text):
            raise ValidationError(f"{context}.date: expected YYYY-MM-DD")
        try:
            day = date.fromisoformat(date_text)
        except ValueError as error:
            raise ValidationError(
                f"{context}.date: invalid date {date_text!r}"
            ) from error
        ticker = _string(record["ticker"], f"{context}.ticker")
        if not _TICKER.fullmatch(ticker):
            raise ValidationError(f"{context}.ticker: invalid ticker {ticker!r}")
        if action == "BUY" or action == "SELL":
            transactions.append(
                Trade(
                    day,
                    ticker,
                    index,
                    cast(Literal["BUY", "SELL"], action),
                    _decimal(record["amount"], f"{context}.amount", positive=True),
                    _money(record["price"], f"{context}.price"),
                    _money(record["fees"], f"{context}.fees"),
                )
            )
        elif action == "DIVIDEND":
            transactions.append(
                Dividend(
                    day,
                    ticker,
                    index,
                    "DIVIDEND",
                    _money(record["total_value"], f"{context}.total_value"),
                    _money(record["tax_paid"], f"{context}.tax_paid"),
                )
            )
        elif action == "ACCUMULATION":
            transactions.append(
                Accumulation(
                    day,
                    ticker,
                    index,
                    "ACCUMULATION",
                    _decimal(record["amount"], f"{context}.amount"),
                    _money(record["total_value"], f"{context}.total_value"),
                    _money(record["tax_paid"], f"{context}.tax_paid"),
                )
            )
        elif action == "CAPRETURN":
            transactions.append(
                CapitalReturn(
                    day,
                    ticker,
                    index,
                    "CAPRETURN",
                    _decimal(record["amount"], f"{context}.amount", positive=True),
                    _money(record["total_value"], f"{context}.total_value"),
                    _money(record["fees"], f"{context}.fees"),
                )
            )
        elif action == "SPLIT" or action == "UNSPLIT":
            ratio = _decimal(record["ratio"], f"{context}.ratio", positive=True)
            if action == "UNSPLIT" and ratio != ratio.to_integral_value():
                raise ValidationError(f"{context}.ratio: UNSPLIT requires an integer")
            transactions.append(
                Reorganization(
                    day,
                    ticker,
                    index,
                    cast(Literal["SPLIT", "UNSPLIT"], action),
                    ratio,
                )
            )
    return tuple(transactions)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record: dict[str, object] = {}
    for key, value in pairs:
        if key in record:
            raise ValidationError(f"duplicate JSON field {key!r}")
        record[key] = value
    return record


def parse_transactions(path: Path, command: Sequence[str]) -> tuple[Transaction, ...]:
    """Run the resolved parser once, away from user/repository configuration."""
    absolute_path = path.resolve()
    if not command:
        raise ValidationError("parser command must not be empty")
    with TemporaryDirectory(prefix="cgt-parse-") as temporary:
        home = Path(temporary) / "home"
        home.mkdir()
        environment = dict(os.environ)
        environment["HOME"] = str(home)
        result = run_process(
            [*command, "parse", str(absolute_path)],
            cwd=temporary,
            env=environment,
            timeout=120,
        )
    text = result.require_success()
    evidence = (
        f"argv={result.argv!r}; returncode={result.returncode!r}; "
        f"stdout={text!r}; stderr={result.stderr!r}; "
        f"timed_out={result.timed_out!r}; error={result.error!r}"
    )
    try:
        value: object = json.loads(text, object_pairs_hook=_unique_object)
        return decode_transactions(value)
    except (json.JSONDecodeError, RecursionError, ValidationError) as error:
        raise ValidationError(
            f"invalid parser response: {error}; {evidence}"
        ) from error


def _money_wire(money: Money) -> dict[str, JsonValue]:
    return {"amount": str(money.amount), "currency": money.currency}


def transaction_wire(tx: Transaction) -> dict[str, JsonValue]:
    """Return canonical parser wire fields (the source index is diagnostic only)."""
    result: dict[str, JsonValue] = {
        "date": tx.date.isoformat(),
        "ticker": tx.ticker,
        "action": tx.action,
    }
    if isinstance(tx, Trade):
        result.update(
            amount=str(tx.amount),
            price=_money_wire(tx.price),
            fees=_money_wire(tx.fees),
        )
    elif isinstance(tx, Dividend):
        result.update(
            total_value=_money_wire(tx.total_value), tax_paid=_money_wire(tx.tax_paid)
        )
    elif isinstance(tx, Accumulation):
        result.update(
            amount=str(tx.amount),
            total_value=_money_wire(tx.total_value),
            tax_paid=_money_wire(tx.tax_paid),
        )
    elif isinstance(tx, CapitalReturn):
        result.update(
            amount=str(tx.amount),
            total_value=_money_wire(tx.total_value),
            fees=_money_wire(tx.fees),
        )
    elif isinstance(tx, Reorganization):
        result["ratio"] = str(tx.ratio)
    else:
        raise ValidationError(f"unknown transaction type: {type(tx).__name__}")
    return result


def _money_dsl(money: Money) -> str:
    return f"{money.amount:f} {money.currency}"


def render_transactions(transactions: Sequence[Transaction]) -> str:
    """Render canonical DSL in supplied order, retaining every currency."""
    lines: list[str] = []
    for tx in transactions:
        prefix = f"{tx.date.isoformat()} {tx.action} {tx.ticker}"
        if isinstance(tx, Trade):
            suffix = (
                f"{tx.amount:f} @ {_money_dsl(tx.price)} FEES {_money_dsl(tx.fees)}"
            )
        elif isinstance(tx, Dividend):
            suffix = f"TOTAL {_money_dsl(tx.total_value)} TAX {_money_dsl(tx.tax_paid)}"
        elif isinstance(tx, Accumulation):
            suffix = f"{tx.amount:f} TOTAL {_money_dsl(tx.total_value)} TAX {_money_dsl(tx.tax_paid)}"
        elif isinstance(tx, CapitalReturn):
            suffix = f"{tx.amount:f} TOTAL {_money_dsl(tx.total_value)} FEES {_money_dsl(tx.fees)}"
        elif isinstance(tx, Reorganization):
            suffix = f"RATIO {tx.ratio:f}"
        else:
            raise ValidationError(f"unknown transaction type: {type(tx).__name__}")
        lines.append(f"{prefix} {suffix}")
    return "\n".join(lines) + ("\n" if lines else "")
