"""Structured, offline IO boundary for cgt-calc 2.0.0.

The upstream calculator owns all matching and tax calculations. This module only
translates transactions and exposes its unrounded calculation logs.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal, DecimalException
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, cast

from cross_validation.models import (
    Accumulation,
    Dividend,
    JsonValue,
    Trade,
    Transaction,
    ValidationError,
)
from cross_validation.rates import load_rates, rates_for_dates
from cross_validation.transactions import decode_transactions

if TYPE_CHECKING:
    from cgt_calc.model import BrokerTransaction, CapitalGainsReport

VERSION = "2.0.0"
NAME = "cgt-calc"
ZERO = Decimal(0)


class NetworkDisabledError(RuntimeError):
    """An upstream code path attempted unapproved live data access."""


class RejectingSession:
    """The only session interface the adapter exposes to upstream providers."""

    def request(self, method: str, url: str, **kwargs: object) -> object:
        raise NetworkDisabledError(f"network disabled: {method} {url}")

    def get(self, url: str, **kwargs: object) -> object:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: object) -> object:
        return self.request("POST", url, **kwargs)


def identity() -> dict[str, JsonValue]:
    return {"schema_version": 1, "oracle": {"name": NAME, "version": VERSION}}


def empty_result() -> dict[str, JsonValue]:
    return {
        **identity(),
        "disposals": [],
        "holdings": [],
        "income": [],
        "capabilities": {
            "compared": ["disposals", "matches", "holdings", "income"],
            "unavailable": {},
        },
    }


def error_result(code: str, message: str) -> dict[str, JsonValue]:
    return {**identity(), "error": {"code": code, "message": message}}


def verify_version() -> None:
    installed = metadata.version(NAME)
    if installed != VERSION:
        raise ValidationError(f"required {NAME}=={VERSION}; installed {installed}")


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def decode_request(text: str) -> tuple[tuple[Transaction, ...], Path]:
    value: object = json.loads(text, object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise ValidationError("request must be an object")
    record = cast(dict[str, object], value)
    if record.keys() != {"transactions", "rates_file"}:
        raise ValidationError("request requires exactly transactions and rates_file")
    path = record["rates_file"]
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValidationError("rates_file must be an absolute path")
    return decode_transactions(record["transactions"]), Path(path)


def unsupported_reasons(transactions: Sequence[Transaction]) -> tuple[str, ...]:
    reasons: list[str] = []
    for tx in transactions:
        prefix = f"transaction {tx.index} {tx.action}: "
        if isinstance(tx, Accumulation) and tx.amount == 0:
            continue
        if isinstance(tx, Trade):
            if tx.fees.amount != 0 and tx.fees.currency != tx.price.currency:
                reasons.append(
                    prefix + "nonzero fees and price have different currencies"
                )
        elif isinstance(tx, Dividend):
            if (
                tx.tax_paid.amount != 0
                and tx.tax_paid.currency != tx.total_value.currency
            ):
                reasons.append(
                    prefix + "nonzero tax and income have different currencies"
                )
        else:
            reasons.append(
                prefix + "capital operation is not representable by cgt-calc"
            )
    return tuple(reasons)


def tax_year(day: date) -> int:
    return day.year if (day.month, day.day) >= (4, 6) else day.year - 1


def period(year: int) -> str:
    return f"{year}/{str(year + 1)[-2:]}"


def effective_transactions(
    transactions: Sequence[Transaction],
) -> tuple[Transaction, ...]:
    return tuple(
        sorted(
            (tx for tx in transactions if not isinstance(tx, Accumulation)),
            key=lambda tx: (
                tx.date,
                0 if isinstance(tx, Trade) and tx.action == "BUY" else 1,
            ),
        )
    )


def relevant_years(transactions: Sequence[Transaction]) -> tuple[int, ...]:
    if not transactions:
        return ()
    years = {
        tax_year(tx.date)
        for tx in transactions
        if isinstance(tx, Dividend) or isinstance(tx, Trade) and tx.action == "SELL"
    }
    years.add(tax_year(max(tx.date for tx in transactions)))
    return tuple(sorted(years))


def broker_transactions(transactions: Sequence[Transaction]) -> list[BrokerTransaction]:
    # Imported only after the distribution identity has been verified by main.
    from cgt_calc.model import ActionType, BrokerTransaction

    result: list[BrokerTransaction] = []
    for tx in transactions:
        if isinstance(tx, Trade):
            fees = tx.fees.amount
            cash = tx.amount * tx.price.amount
            amount = -(cash + fees) if tx.action == "BUY" else cash - fees
            result.append(
                BrokerTransaction(
                    date=tx.date,
                    action=ActionType.BUY if tx.action == "BUY" else ActionType.SELL,
                    symbol=tx.ticker,
                    description="validation",
                    quantity=tx.amount,
                    price=tx.price.amount,
                    fees=fees,
                    amount=amount,
                    currency=tx.price.currency,
                    broker="validation",
                    isin=None,
                )
            )
        elif isinstance(tx, Dividend):
            for action, amount in (
                (ActionType.DIVIDEND, tx.total_value.amount),
                (ActionType.DIVIDEND_TAX, -tx.tax_paid.amount),
            ):
                result.append(
                    BrokerTransaction(
                        date=tx.date,
                        action=action,
                        symbol=tx.ticker,
                        description="validation",
                        quantity=None,
                        price=None,
                        fees=ZERO,
                        amount=amount,
                        currency=tx.total_value.currency,
                        broker="validation",
                        isin=None,
                    )
                )
        else:
            raise ValidationError(f"unexpected unsupported {tx.action}")
    return result


def decimal_wire(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError(
            f"upstream returned a nonfinite or nondecimal value: {value!r}"
        )
    return str(value)


def report_disposals(report: CapitalGainsReport) -> list[JsonValue]:
    from cgt_calc.model import RuleType

    rules = {
        RuleType.SAME_DAY: "SameDay",
        RuleType.BED_AND_BREAKFAST: "BedAndBreakfast",
        RuleType.SECTION_104: "Section104",
    }
    disposals: list[JsonValue] = []
    for day, records in sorted(report.calculation_log.items()):
        for key, entries in sorted(records.items()):
            if not key.startswith("sell$"):
                continue
            if not entries:
                raise ValidationError(f"empty disposal log {day} {key}")
            matches: list[JsonValue] = []
            for entry in entries:
                if entry.rule_type not in rules:
                    raise ValidationError(f"unexpected disposal rule {entry.rule_type}")
                match: dict[str, JsonValue] = {
                    "rule": rules[entry.rule_type],
                    "quantity": decimal_wire(entry.quantity),
                }
                if entry.rule_type == RuleType.SAME_DAY:
                    match["acquisition_date"] = day.isoformat()
                elif entry.rule_type == RuleType.BED_AND_BREAKFAST:
                    if entry.bed_and_breakfast_date_index is None:
                        raise ValidationError(
                            "B&B calculation log has no acquisition date"
                        )
                    match["acquisition_date"] = (
                        entry.bed_and_breakfast_date_index.isoformat()
                    )
                matches.append(match)
            disposals.append(
                {
                    "date": day.isoformat(),
                    "ticker": key.removeprefix("sell$"),
                    "period": period(report.tax_year),
                    "quantity": decimal_wire(
                        sum((entry.quantity for entry in entries), ZERO)
                    ),
                    "gross_proceeds": decimal_wire(
                        sum((entry.amount + entry.fees for entry in entries), ZERO)
                    ),
                    "proceeds": decimal_wire(
                        sum((entry.amount for entry in entries), ZERO)
                    ),
                    "allowable_cost": decimal_wire(
                        sum(
                            (entry.allowable_cost - entry.fees for entry in entries),
                            ZERO,
                        )
                    ),
                    "gain_or_loss": decimal_wire(
                        sum((entry.gain for entry in entries), ZERO)
                    ),
                    "matches": matches,
                }
            )
    return disposals


def report_income(report: CapitalGainsReport) -> dict[str, JsonValue]:
    from cgt_calc.model import RuleType

    income, tax = ZERO, ZERO
    for records in report.calculation_log_yields.values():
        for entries in records.values():
            for entry in entries:
                if entry.rule_type != RuleType.DIVIDEND or entry.dividend is None:
                    raise ValidationError("unexpected income calculation log entry")
                income += entry.dividend.amount
                tax -= entry.dividend.tax_at_source
    return {
        "period": period(report.tax_year),
        "dividend_income": decimal_wire(income),
        "dividend_tax_paid": decimal_wire(tax),
    }


def calculate(
    transactions: Sequence[Transaction], rates_file: Path
) -> dict[str, JsonValue]:
    from cgt_calc.currency_converter import CurrencyConverter
    from cgt_calc.current_price_fetcher import CurrentPriceFetcher
    from cgt_calc.initial_prices import InitialPrices
    from cgt_calc.isin_converter import IsinConverter
    from cgt_calc.main import CapitalGainsCalculator
    from cgt_calc.spin_off_handler import SpinOffHandler

    effective = effective_transactions(transactions)
    rates = rates_for_dates(effective, load_rates(rates_file))
    result = empty_result()
    disposals: list[JsonValue] = []
    income: list[JsonValue] = []
    holdings: list[JsonValue] = []
    years = relevant_years(effective)
    records = broker_transactions(effective)
    for year in years:
        converter = CurrencyConverter(initial_data=rates)
        converter.session = RejectingSession()
        isin = IsinConverter()
        isin.session = RejectingSession()
        calculator = CapitalGainsCalculator(
            tax_year=year,
            currency_converter=converter,
            isin_converter=isin,
            price_fetcher=CurrentPriceFetcher(converter),
            spin_off_handler=SpinOffHandler(),
            initial_prices=InitialPrices(),
            interest_fund_tickers=[],
            balance_check=False,
            calc_unrealized_gains=False,
        )
        calculator.convert_to_hmrc_transactions(records)
        report = calculator.calculate_capital_gain()
        disposals.extend(report_disposals(report))
        # A zero income row is meaningful for an existing disposal year, but a
        # buy-only year is not an expected report period.
        if any(
            tax_year(tx.date) == year
            and (
                isinstance(tx, Dividend)
                or isinstance(tx, Trade)
                and tx.action == "SELL"
            )
            for tx in effective
        ):
            income.append(report_income(report))
        if year == years[-1]:
            holdings = [
                {
                    "ticker": holding.symbol,
                    "quantity": decimal_wire(holding.quantity),
                    "total_cost": decimal_wire(holding.amount),
                }
                for holding in sorted(
                    report.portfolio, key=lambda holding: holding.symbol
                )
            ]
    result.update(disposals=disposals, holdings=holdings, income=income)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", action="store_true")
    args = parser.parse_args(argv)
    try:
        verify_version()
    except (metadata.PackageNotFoundError, ValidationError) as error:
        result = error_result("identity_error", f"{type(error).__name__}: {error}")
    else:
        if args.identity:
            result = empty_result()
        else:
            try:
                transactions, rates_file = decode_request(sys.stdin.read())
            except (json.JSONDecodeError, ValidationError, RecursionError) as error:
                result = error_result(
                    "schema_error", f"{type(error).__name__}: {error}"
                )
            else:
                reasons = unsupported_reasons(transactions)
                if reasons:
                    result = error_result("unsupported", "; ".join(reasons))
                else:
                    # Upstream uses print for progress. Even imports must not
                    # contaminate the single JSON document on stdout.
                    with redirect_stdout(sys.stderr):
                        from cgt_calc.exceptions import CgtError

                        try:
                            result = calculate(transactions, rates_file)
                        except CgtError as error:
                            result = error_result(
                                "oracle_rejected", f"{type(error).__name__}: {error}"
                            )
                        except (
                            OSError,
                            ValidationError,
                            DecimalException,
                            NetworkDisabledError,
                        ) as error:
                            result = error_result(
                                "adapter_error", f"{type(error).__name__}: {error}"
                            )
    print(json.dumps(result, allow_nan=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
