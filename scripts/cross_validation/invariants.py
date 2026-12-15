"""Input-derived checks, deliberately independent of tax matching and SUT parsing."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext
from fractions import Fraction

from .models import (
    Accumulation,
    CapitalReturn,
    Disposal,
    Dividend,
    Finding,
    Holding,
    Money,
    NormalizedReport,
    Reorganization,
    Trade,
    Transaction,
    ValidationError,
)
from .rates import to_gbp, transaction_money

_ZERO = Decimal(0)
_INCOME = ("dividend_income", "dividend_tax_paid")
_DISPOSAL_FIELDS = frozenset(
    {"quantity", "gross_proceeds", "proceeds", "allowable_cost", "gain_or_loss"}
)
_ORDER = {
    "CAPRETURN": 0,
    "ACCUMULATION": 1,
    "DIVIDEND": 2,
    "BUY": 3,
    "SELL": 4,
    "SPLIT": 5,
    "UNSPLIT": 5,
}


def _path(*parts: str) -> str:
    return "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in parts)


def _period(day: date) -> str:
    year = day.year if (day.month, day.day) >= (4, 6) else day.year - 1
    return f"{year}/{(year + 1) % 100:02d}"


def _pennies(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _finding(
    report: NormalizedReport,
    field: str,
    actual: Decimal | int | str | None,
    expected: Decimal | int | str | None,
    reason: str,
    *,
    error: bool = False,
) -> Finding:
    delta = (
        Decimal(expected) - Decimal(actual)
        if isinstance(actual, (Decimal, int)) and isinstance(expected, (Decimal, int))
        else None
    )
    return Finding(
        report.input_sha256,
        report.identity,
        "error" if error else "difference",
        field,
        str(actual) if isinstance(actual, Decimal) else actual,
        str(expected) if isinstance(expected, Decimal) else expected,
        delta,
        reason,
    )


def _all_money(transaction: Transaction) -> tuple[Money, ...]:
    # Even a no-op accumulation must have valid numeric input fields, but it
    # neither consumes FX data nor contributes income (transaction_money).
    if isinstance(transaction, Accumulation):
        return transaction.total_value, transaction.tax_paid
    return transaction_money(transaction)


def _invalid_fields(transaction: Transaction) -> tuple[tuple[str, Decimal, bool], ...]:
    values: list[tuple[str, Decimal, bool]] = []
    if isinstance(transaction, Trade):
        values.append(("quantity", transaction.amount, True))
    elif isinstance(transaction, (Accumulation, CapitalReturn)):
        values.append(
            ("quantity", transaction.amount, isinstance(transaction, CapitalReturn))
        )
    elif isinstance(transaction, Reorganization):
        values.append(("ratio", transaction.ratio, True))
    for index, money in enumerate(_all_money(transaction)):
        values.append((f"money/{index}", money.amount, False))
    return tuple(
        (name, value, positive)
        for name, value, positive in values
        if not value.is_finite() or value < 0 or (positive and value == 0)
    )


def _check_inputs(
    report: NormalizedReport,
    transactions: Sequence[Transaction],
    rates: Mapping[tuple[str, str], Decimal],
    expected_quantities: Mapping[str, Decimal] | None,
    expected_costs: Mapping[str, Decimal] | None,
    expected_disposals: Mapping[str, Mapping[str, Decimal]] | None,
) -> tuple[Finding, ...]:
    findings: list[Finding] = []
    quantities: dict[str, Decimal] = {}
    invalid_tickers: set[str] = set()
    sales: dict[str, Decimal] = {}
    sale_money: dict[str, tuple[Fraction | None, Fraction | None]] = {}
    zero_money = Fraction()
    income: dict[str, dict[str, Decimal]] = {}
    failed_income: set[tuple[str, str]] = set()
    periods: set[str] = set()
    trade_days = {
        (record.date, record.ticker)
        for record in transactions
        if isinstance(record, Trade)
    }

    def compare(
        field: str,
        actual: Decimal | int | str | None,
        expected: Decimal | int | str | None,
        reason: str,
    ) -> None:
        if actual != expected:
            if actual is None:
                reason = f"Missing cgt-tool value; {reason}"
            elif expected is None:
                reason = f"No corresponding input value; {reason}"
            findings.append(_finding(report, field, actual, expected, reason))

    def add_sale_money(
        total: Fraction | None,
        amount: Decimal,
        currency: str,
        month: str,
        missing_fx: set[str],
    ) -> Fraction | None:
        if total is None or not amount:
            return total
        if currency in missing_fx:
            return None
        # Repeating FX quotients must not push an exact midpoint below half a penny.
        value = Fraction(amount)
        if currency != "GBP":
            value /= Fraction(rates[month, currency])
        return total + value

    def sale_pennies(value: Fraction) -> Decimal:
        pennies, remainder = divmod(abs(value.numerator) * 100, value.denominator)
        if 2 * remainder >= value.denominator:
            pennies += 1
        return Decimal(-pennies if value < 0 else pennies).scaleb(-2)

    for record in sorted(
        transactions, key=lambda value: (value.date, _ORDER[value.action], value.index)
    ):
        base = ("inputs", str(record.index))
        sale = None
        if isinstance(record, Trade) and record.action == "SELL":
            period = _period(record.date)
            sale = period, f"{period}|{record.date.isoformat()}|{record.ticker}"
        invalid = _invalid_fields(record)
        if invalid:
            invalid_tickers.add(record.ticker)
            if sale is not None:
                sale_money[sale[1]] = None, None
            for field, value, positive in invalid:
                findings.append(
                    _finding(
                        report,
                        _path(*base, *field.split("/")),
                        str(value),
                        None,
                        "Input ledger requires finite "
                        + ("positive" if positive else "nonnegative")
                        + " quantities and monetary fields",
                        error=True,
                    )
                )
            continue

        # Preflight every effective monetary field, not just income. No-op
        # accumulations and zero money never require an exchange rate.
        missing_fx: set[str] = set()
        for money in transaction_money(record):
            if money.currency == "GBP" or money.amount == 0:
                continue
            rate_key = (record.date.isoformat()[:7], money.currency)
            rate = rates.get(rate_key)
            if rate is None or not rate.is_finite() or rate <= 0:
                missing_fx.add(money.currency)
                findings.append(
                    _finding(
                        report,
                        _path(*base, "fx", money.currency),
                        None,
                        None,
                        f"Missing or invalid frozen FX rate: {rate_key[0]} {rate_key[1]}",
                        error=True,
                    )
                )

        ticker = record.ticker
        held = quantities.setdefault(ticker, _ZERO)
        if isinstance(record, Trade):
            if sale is None:
                quantities[ticker] = held + record.amount
            else:
                quantities[ticker] = held - record.amount
                period, key = sale
                sales[key] = sales.get(key, _ZERO) + record.amount
                periods.add(period)
                gross, fees = sale_money.get(key, (zero_money, zero_money))
                month = record.date.isoformat()[:7]
                sale_money[key] = (
                    add_sale_money(
                        gross,
                        record.amount * record.price.amount,
                        record.price.currency,
                        month,
                        missing_fx,
                    ),
                    add_sale_money(
                        fees,
                        record.fees.amount,
                        record.fees.currency,
                        month,
                        missing_fx,
                    ),
                )
                if quantities[ticker] < 0:
                    invalid_tickers.add(ticker)
                    findings.append(
                        _finding(
                            report,
                            _path(*base, "quantity"),
                            record.amount,
                            held,
                            "Actual-share ledger forbids sales exceeding shares held "
                            "on the sale date, even if a future B&B acquisition exists",
                            error=True,
                        )
                    )
        elif isinstance(record, Reorganization):
            reason = ""
            if (record.date, ticker) in trade_days:
                reason = "Reorganization and trade on one ticker/date are ambiguous"
            elif record.action == "UNSPLIT" and (
                record.ratio != record.ratio.to_integral_value()
                or held % record.ratio != 0
            ):
                reason = "Consolidation requires an integer ratio leaving whole actual shares"
            if reason:
                invalid_tickers.add(ticker)
                findings.append(
                    _finding(
                        report,
                        _path(*base, "ratio"),
                        record.ratio,
                        None,
                        reason,
                        error=True,
                    )
                )
            else:
                quantities[ticker] = (
                    held * record.ratio
                    if record.action == "SPLIT"
                    else held / record.ratio
                )

        if isinstance(record, (Dividend, Accumulation)):
            if isinstance(record, Accumulation) and record.amount == 0:
                continue
            period = _period(record.date)
            periods.add(period)
            totals = income.setdefault(period, dict.fromkeys(_INCOME, _ZERO))
            for field, money in zip(
                _INCOME, (record.total_value, record.tax_paid), strict=True
            ):
                if money.amount and money.currency in missing_fx:
                    failed_income.add((period, field))
                    continue
                totals[field] += to_gbp(money, record.date, rates)

    for ticker in sorted(quantities.keys() | report.holdings.keys()):
        holding = report.holdings.get(ticker)
        if holding is not None:
            for field, value in (
                ("quantity", holding.quantity),
                ("total_cost", holding.total_cost),
            ):
                if not value.is_finite() or value < 0:
                    findings.append(
                        _finding(
                            report,
                            _path("holdings", ticker, field),
                            str(value),
                            None,
                            "Final holding quantities and costs must be finite and nonnegative",
                        )
                    )
        if ticker not in invalid_tickers:
            # The report contract permits omission of depleted zero pools.
            ledger_quantity = quantities.get(ticker, _ZERO)
            compare(
                _path("holdings", ticker, "quantity"),
                holding.quantity
                if holding is not None
                else _ZERO
                if ledger_quantity == 0
                else None,
                ledger_quantity,
                "Final pool quantity must equal the independent actual-share ledger",
            )

    for key in sorted(sales.keys() | report.disposals.keys()):
        disposal = report.disposals.get(key)
        compare(
            _path("disposals", key, "quantity"),
            disposal.quantity if disposal is not None else None,
            sales.get(key),
            "Disposal presence and exact quantity must equal grouped input sales",
        )
        if disposal is None:
            continue
        gross, fees = sale_money.get(key, (None, None))
        if gross is not None:
            compare(
                _path("disposals", key, "gross_proceeds"),
                disposal.gross_proceeds,
                sale_pennies(gross),
                "Gross proceeds must sum independently converted sale prices before penny rounding",
            )
            if fees is not None:
                compare(
                    _path("disposals", key, "proceeds"),
                    disposal.proceeds,
                    sale_pennies(gross - fees),
                    "Net proceeds must deduct independently converted sale fees before penny rounding",
                )

    for period in sorted(periods | report.years.keys()):
        year = report.years.get(period)
        if year is None or period not in periods:
            compare(
                _path("years", period),
                period if year is not None else None,
                period if period in periods else None,
                "Report periods must equal input sale and effective income periods, including zero income",
            )
        if year is None:
            continue
        for field in _INCOME:
            if (period, field) in failed_income:
                continue
            expected = _pennies(income.get(period, {}).get(field, _ZERO))
            compare(
                _path("years", period, field),
                year.get(field),
                expected,
                "Income must sum independently converted input fields before aggregate penny rounding",
            )

    if expected_quantities is not None:
        for ticker in sorted(expected_quantities.keys() | quantities.keys()):
            ledger_quantity = quantities.get(ticker, _ZERO)
            expected_quantity = expected_quantities.get(ticker)
            if ledger_quantity != expected_quantity:
                findings.append(
                    _finding(
                        report,
                        _path("inputs", "ledger", ticker, "quantity"),
                        ledger_quantity,
                        expected_quantity,
                        "Generated quantity expectation must cover and equal the "
                        "independent input ledger",
                        error=True,
                    )
                )
        for ticker, expected in sorted(expected_quantities.items()):
            holding = report.holdings.get(ticker)
            compare(
                _path("holdings", ticker, "quantity"),
                holding.quantity
                if holding is not None
                else _ZERO
                if expected == 0
                else None,
                expected,
                "Generated final quantity must equal its independent closed-form expectation",
            )
    if expected_costs is not None:
        for ticker, expected in sorted(expected_costs.items()):
            holding = report.holdings.get(ticker)
            compare(
                _path("holdings", ticker, "total_cost"),
                _pennies(holding.total_cost)
                if holding is not None
                else _ZERO
                if expected == 0
                else None,
                _pennies(expected),
                "Generated remaining basis must equal its closed-form corporate-action expectation",
            )
    if expected_disposals is not None:
        for key, values in sorted(expected_disposals.items()):
            disposal = report.disposals.get(key)
            for field, expected in sorted(values.items()):
                if field not in _DISPOSAL_FIELDS:
                    findings.append(
                        _finding(
                            report,
                            _path("inputs", "expectations", key, field),
                            None,
                            None,
                            "Unknown closed-form disposal expectation field",
                            error=True,
                        )
                    )
                    continue
                actual: Decimal | None = None
                if disposal is not None:
                    actual = {
                        "quantity": disposal.quantity,
                        "gross_proceeds": disposal.gross_proceeds,
                        "proceeds": disposal.proceeds,
                        "allowable_cost": disposal.allowable_cost,
                        "gain_or_loss": disposal.gain_or_loss,
                    }[field]
                if field != "quantity":
                    actual = _pennies(actual) if actual is not None else None
                    expected = _pennies(expected)
                compare(
                    _path("disposals", key, field),
                    actual,
                    expected,
                    "Generated complete-disposal value must equal its independent closed-form expectation",
                )
    return tuple(findings)


def check_inputs(
    report: NormalizedReport,
    transactions: Sequence[Transaction],
    rates: Mapping[tuple[str, str], Decimal],
    *,
    expected_quantities: Mapping[str, Decimal] | None = None,
    expected_costs: Mapping[str, Decimal] | None = None,
    expected_disposals: Mapping[str, Mapping[str, Decimal]] | None = None,
) -> tuple[Finding, ...]:
    """Check input validity, actual shares, income and optional known-basis motifs.

    This never reconstructs tax matching or a general cost ledger. Generated
    motif costs are supplied as independent closed-form expectations instead.
    """
    try:
        # Leave ample exact precision for a complete finite-decimal share
        # history, including successive splits; FX division alone may recur.
        with localcontext() as context:
            values = [
                value
                for record in transactions
                for value in (
                    *(money.amount for money in _all_money(record)),
                    *((record.ratio,) if isinstance(record, Reorganization) else ()),
                    *(
                        (record.amount,)
                        if isinstance(record, (Trade, Accumulation, CapitalReturn))
                        else ()
                    ),
                )
                if value.is_finite()
            ]
            context.prec = max(
                64,
                sum(
                    len(value.as_tuple().digits) + abs(int(value.as_tuple().exponent))
                    for value in values
                )
                + 32,
            )
            return _check_inputs(
                report,
                transactions,
                rates,
                expected_quantities,
                expected_costs,
                expected_disposals,
            )
    except (DecimalException, ValidationError) as exc:
        return (
            _finding(
                report,
                _path("inputs", "error"),
                None,
                None,
                f"Independent input invariant arithmetic failed: {exc}",
                error=True,
            ),
        )


def semantic_transform_report(
    report: NormalizedReport, inverse_tickers: Mapping[str, str]
) -> NormalizedReport:
    """Restore original tickers using a disjoint, one-to-one inverse map."""
    originals = set(inverse_tickers.values())
    if len(originals) != len(inverse_tickers) or not originals.isdisjoint(
        inverse_tickers
    ):
        raise ValidationError("Ticker renaming must use distinct new identities")

    def restore(ticker: str) -> str:
        try:
            return inverse_tickers[ticker]
        except KeyError as exc:
            raise ValidationError(
                f"Unexpected ticker in renamed report: {ticker}"
            ) from exc

    disposals: dict[str, Disposal] = {}
    for value in report.disposals.values():
        renamed = replace(value, ticker=restore(value.ticker))
        disposals[renamed.key] = renamed
    holdings: dict[str, Holding] = {}
    for holding in report.holdings.values():
        ticker = restore(holding.ticker)
        holdings[ticker] = replace(holding, ticker=ticker)
    return replace(report, disposals=disposals, holdings=holdings)
