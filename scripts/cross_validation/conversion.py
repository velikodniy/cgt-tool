"""Pure text adapters with explicit unsupported semantics and income omissions."""

import csv
import io
from collections.abc import Sequence
from decimal import localcontext

from .models import (
    Accumulation,
    CapabilityIssue,
    CapitalReturn,
    ConversionResult,
    Dividend,
    Money,
    Reorganization,
    Trade,
    Transaction,
    ValidationError,
)


def _issue(
    tx: Transaction, group: str, reason: str, *, fatal: bool = True
) -> CapabilityIssue:
    return CapabilityIssue(tx.index, tx.action, group, reason, fatal)


def _result(text: str, issues: list[CapabilityIssue]) -> ConversionResult:
    # A fatal conversion must not leak a plausible but incomplete capital history.
    return ConversionResult(
        "" if any(issue.fatal for issue in issues) else text, tuple(issues)
    )


def render_raw(transactions: Sequence[Transaction]) -> ConversionResult:
    """Render the seven-column RAW trade format, or reject altered capital history."""
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        ("date", "action", "symbol", "quantity", "price", "fees", "currency")
    )
    issues: list[CapabilityIssue] = []
    ordered = sorted(
        transactions, key=lambda tx: (tx.date, 0 if tx.action == "BUY" else 1)
    )
    for tx in ordered:
        if isinstance(tx, Trade):
            if tx.fees.amount != 0 and tx.fees.currency != tx.price.currency:
                issues.append(
                    _issue(
                        tx,
                        "capital",
                        "nonzero fees have a different currency from the trade price",
                    )
                )
                continue
            writer.writerow(
                (
                    tx.date.isoformat(),
                    tx.action,
                    tx.ticker,
                    format(tx.amount, "f"),
                    format(tx.price.amount, "f"),
                    format(tx.fees.amount, "f"),
                    tx.price.currency,
                )
            )
        elif isinstance(tx, Dividend):
            issues.append(
                _issue(
                    tx,
                    "income",
                    "RAW trade format omits cash dividend income and withholding tax",
                    fatal=False,
                )
            )
        elif isinstance(tx, Accumulation):
            if tx.amount != 0:
                issues.append(
                    _issue(
                        tx,
                        "capital",
                        "RAW trade format cannot represent accumulation cost adjustments",
                    )
                )
                issues.append(
                    _issue(
                        tx,
                        "income",
                        "RAW trade format omits accumulation income and withholding tax",
                        fatal=False,
                    )
                )
        elif isinstance(tx, CapitalReturn):
            issues.append(
                _issue(
                    tx,
                    "capital",
                    "RAW trade format cannot represent capital returns and their fees",
                )
            )
        elif isinstance(tx, Reorganization):
            issues.append(
                _issue(
                    tx,
                    "capital",
                    "RAW trade format cannot represent share reorganizations",
                )
            )
        else:
            raise ValidationError(f"unknown transaction type: {type(tx).__name__}")
    return _result(output.getvalue(), issues)


def _require_gbp(
    tx: Transaction, money: Money, field: str, issues: list[CapabilityIssue]
) -> None:
    if money.amount != 0 and money.currency != "GBP":
        issues.append(
            _issue(
                tx,
                "capital",
                f"Swift requires GBP for nonzero {field}, got {money.currency}",
            )
        )


def render_cgtcalc(transactions: Sequence[Transaction]) -> ConversionResult:
    """Render Swift capital operations, retaining net return and explicit coverage gaps."""
    lines: list[str] = []
    issues: list[CapabilityIssue] = []
    for tx in transactions:
        day = f"{tx.date.day:02d}/{tx.date.month:02d}/{tx.date.year:04d}"
        prefix = f"{tx.action} {day} {tx.ticker}"
        if isinstance(tx, Trade):
            _require_gbp(tx, tx.price, "price", issues)
            _require_gbp(tx, tx.fees, "fees", issues)
            lines.append(
                f"{prefix} {tx.amount:f} {tx.price.amount:f} {tx.fees.amount:f}"
            )
        elif isinstance(tx, Dividend):
            issues.append(
                _issue(
                    tx,
                    "income",
                    "Swift omits cash dividend income and withholding tax",
                    fatal=False,
                )
            )
        elif isinstance(tx, Accumulation):
            # The source engine treats zero quantity as a no-op, including nominal
            # foreign amounts. Do not invent FX or income coverage for that row.
            if tx.amount == 0:
                continue
            _require_gbp(tx, tx.total_value, "accumulation total", issues)
            issues.append(
                _issue(
                    tx,
                    "income",
                    "Swift accumulation represents capital cost only; income and withholding tax are not checked",
                    fatal=False,
                )
            )
            lines.append(
                f"DIVIDEND {day} {tx.ticker} {tx.amount:f} {tx.total_value.amount:f}"
            )
        elif isinstance(tx, CapitalReturn):
            _require_gbp(tx, tx.total_value, "capital return total", issues)
            _require_gbp(tx, tx.fees, "capital return fees", issues)
            # Do not round the net return through the caller's Decimal context.
            total, fees = tx.total_value.amount, tx.fees.amount
            with localcontext() as context:
                context.prec = (
                    max(
                        len(total.as_tuple().digits),
                        len(fees.as_tuple().digits),
                    )
                    + abs(total.adjusted() - fees.adjusted())
                    + 2
                )
                net_return = total - fees
            if net_return < 0:
                issues.append(
                    _issue(
                        tx,
                        "capital",
                        "Swift cannot represent a negative capital return after fees",
                    )
                )
            lines.append(f"{prefix} {tx.amount:f} {net_return:f}")
        elif isinstance(tx, Reorganization):
            lines.append(f"{prefix} {tx.ratio:f}")
        else:
            raise ValidationError(f"unknown transaction type: {type(tx).__name__}")
    text = "\n".join(lines) + ("\n" if lines else "")
    return _result(text, issues)
