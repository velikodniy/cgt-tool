"""Strict frozen monthly FX data; validation never fetches live rates."""

import csv
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .models import (
    Accumulation,
    CapitalReturn,
    Dividend,
    Money,
    Trade,
    Transaction,
    ValidationError,
)


def load_rates(path: Path) -> dict[tuple[str, str], Decimal]:
    rates: dict[tuple[str, str], Decimal] = {}
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != ["month", "currency", "rate"]:
                raise ValidationError(f"{path}: expected month,currency,rate header")
            for row in reader:
                month, currency, text = row["month"], row["currency"], row["rate"]
                if month is None or currency is None or text is None or None in row:
                    raise ValidationError(f"{path}: incomplete or extra CSV columns")
                day = date.fromisoformat(month)
                if day.day != 1 or day.isoformat() != month:
                    raise ValidationError(f"{path}: invalid monthly date {month!r}")
                if (
                    len(currency) != 3
                    or not currency.isascii()
                    or not currency.isupper()
                ):
                    raise ValidationError(f"{path}: invalid currency {currency!r}")
                value = Decimal(text)
                if not value.is_finite() or value <= 0:
                    raise ValidationError(f"{path}: rate must be finite and positive")
                key = (month[:7], currency)
                if key in rates:
                    raise ValidationError(f"{path}: duplicate rate {key}")
                rates[key] = value
    except (OSError, ValueError, InvalidOperation, csv.Error) as exc:
        raise ValidationError(f"Cannot load FX snapshot {path}: {exc}") from exc
    return rates


def transaction_money(transaction: Transaction) -> tuple[Money, ...]:
    if isinstance(transaction, Trade):
        return transaction.price, transaction.fees
    if isinstance(transaction, Accumulation):
        if transaction.amount == 0:
            return ()
        return transaction.total_value, transaction.tax_paid
    if isinstance(transaction, Dividend):
        return transaction.total_value, transaction.tax_paid
    if isinstance(transaction, CapitalReturn):
        return transaction.total_value, transaction.fees
    return ()


def rates_for_dates(
    transactions: Sequence[Transaction],
    rates: Mapping[tuple[str, str], Decimal],
) -> dict[date, dict[str, Decimal]]:
    """Expand monthly values onto upstream's date-keyed cache, rejecting gaps."""
    result: dict[date, dict[str, Decimal]] = {}
    for transaction in transactions:
        available = result.setdefault(transaction.date, {"GBP": Decimal(1)})
        for money in transaction_money(transaction):
            if money.currency == "GBP":
                continue
            key = (transaction.date.isoformat()[:7], money.currency)
            if key not in rates:
                if money.amount == 0:
                    continue
                raise ValidationError(f"Missing frozen FX rate: {key[0]} {key[1]}")
            available[money.currency] = rates[key]
    return result


def to_gbp(
    money: Money, day: date, rates: Mapping[tuple[str, str], Decimal]
) -> Decimal:
    if money.currency == "GBP" or money.amount == 0:
        return money.amount
    key = (day.isoformat()[:7], money.currency)
    if key not in rates:
        raise ValidationError(f"Missing frozen FX rate: {key[0]} {key[1]}")
    return money.amount / rates[key]
