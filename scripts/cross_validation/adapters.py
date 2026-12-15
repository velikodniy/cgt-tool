"""Pinned adapter discovery, capabilities, and strict report decoding."""

import json
import os
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import cast

from .conversion import render_cgtcalc
from .models import (
    Accumulation,
    AdapterPreparation,
    Capabilities,
    CapabilityIssue,
    CapitalReturn,
    Disposal,
    Dividend,
    Holding,
    Match,
    NormalizedReport,
    OracleIdentity,
    Reorganization,
    Trade,
    Transaction,
    ValidationError,
)
from .process import REPO
from .transactions import (
    _DECIMAL,
    _fields,
    _object,
    _string,
    _unique_object,
    decode_transactions,
    transaction_wire,
)

PYTHON_VERSION = "2.0.0"
ORACLE_NAMES = ("cgt-calc", "cgtcalc")
FIELD_GROUPS = ("disposals", "matches", "holdings", "income")
COMPARISON_GROUPS = (*FIELD_GROUPS, "years", "leg_money", "tax_policy")
_PYTHON_TRADE_START = date(2010, 1, 1)


@cache
def _swift_revision(path: Path) -> str:
    lock = _object(decode_json(path.read_text(encoding="utf-8")), str(path))
    pins = _array(lock.get("pins"), "Package.resolved.pins")
    resolved = [_object(pin, "Package.resolved pin") for pin in pins]
    swift = [pin for pin in resolved if pin.get("identity") == "cgtcalc"]
    if len(swift) != 1:
        raise ValidationError(f"{path}: expected exactly one cgtcalc pin")
    state = _object(swift[0].get("state"), "cgtcalc pin state")
    revision = state.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValidationError(f"{path}: expected a full cgtcalc Git revision")
    return revision


def oracle_identity(name: str) -> OracleIdentity:
    if name == "cgt-calc":
        return OracleIdentity(name, PYTHON_VERSION)
    if name == "cgtcalc":
        return OracleIdentity(
            name, _swift_revision(REPO / "scripts/adapters/swift/Package.resolved")
        )
    raise ValidationError(f"Unknown oracle {name!r}")


def oracle_command(name: str, swift_path: Path | None = None) -> list[str]:
    if name == "cgt-calc":
        return [sys.executable, "-m", "adapters.python_adapter"]
    if name != "cgtcalc":
        raise ValidationError(f"Unknown oracle {name!r}")
    path = swift_path or Path(
        os.environ.get(
            "CGT_SWIFT_ORACLE_BIN",
            str(REPO / "scripts/adapters/swift/.build/release/cgt-validation-oracle"),
        )
    )
    found = shutil.which(str(path))
    if found is None:
        raise ValidationError(f"Required Swift oracle not executable: {path}")
    return [str(Path(found).resolve())]


def oracle_environment(home: Path) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(home),
        "PYTHONPATH": str(REPO / "scripts"),
        "PYTHONNOUSERSITE": "1",
    }


def python_eligibility(
    transactions: Sequence[Transaction],
) -> tuple[CapabilityIssue, ...]:
    """Identify inputs the pinned Python calculator cannot represent faithfully."""
    issues: list[CapabilityIssue] = []
    dividend_currencies: dict[tuple[str, date], str] = {}
    for tx in transactions:
        reason: str | None = None
        group = "capital"
        if isinstance(tx, (CapitalReturn, Reorganization)):
            reason = "Corporate action is not representable by cgt-calc"
        elif isinstance(tx, Accumulation) and tx.amount != 0:
            reason = "Accumulation cost and income are not representable by cgt-calc"
        elif isinstance(tx, Trade):
            # The upstream capital calculation starts at INTERNAL_START_DATE.
            if tx.date < _PYTHON_TRADE_START:
                reason = f"cgt-calc starts trading history on {_PYTHON_TRADE_START}"
            elif tx.fees.amount != 0 and tx.fees.currency != tx.price.currency:
                reason = "Trade and nonzero fee have independent currencies"
        elif isinstance(tx, Dividend):
            group = "income"
            currency = tx.total_value.currency
            if tx.tax_paid.amount != 0 and tx.tax_paid.currency != currency:
                reason = "Income and nonzero tax have independent currencies"
            elif (
                dividend_currencies.setdefault((tx.ticker, tx.date), currency)
                != currency
            ):
                reason = (
                    "Dividends for the same ticker and date have different currencies"
                )
        if reason is not None:
            issues.append(CapabilityIssue(tx.index, tx.action, group, reason))
    return tuple(issues)


def prepare_oracle(
    name: str, transactions: Sequence[Transaction], rates_file: Path
) -> AdapterPreparation:
    """Prepare the exact adapter request and its retained input evidence once."""
    if name == "cgtcalc":
        converted = render_cgtcalc(transactions)
        if not converted.supported:
            return AdapterPreparation(converted.issues)
        return AdapterPreparation(
            converted.issues, converted.text, json.dumps({"input": converted.text})
        )
    if name == "cgt-calc":
        issues = python_eligibility(transactions)
        if issues:
            return AdapterPreparation(issues)
        request = json.dumps(
            {
                "transactions": [transaction_wire(tx) for tx in transactions],
                "rates_file": str(rates_file),
            },
            indent=2,
        )
        return AdapterPreparation(issues, request, request)
    raise ValidationError(f"Unknown oracle {name!r}")


_ANNUAL_MONEY_FIELDS = frozenset(
    {
        "total_gain",
        "total_loss",
        "net_gain",
        "gross_proceeds",
        "total_allowable_cost",
        "exempt_amount",
        "taxable_gain",
        "dividend_income",
        "dividend_tax_paid",
    }
)
_LEG_MONEY_REASON = (
    "Individual leg money is cumulative display allocation, not independently "
    "comparable oracle precision."
)
_PENNY = Decimal("0.01")
_MAX_SHARE_COEFFICIENT = (1 << 96) - 1
_MATCH_ORDER = ("SameDay", "BedAndBreakfast", "Section104")
_TOOL_IDENTITY = OracleIdentity("cgt-tool", "local")


class OracleRejected(ValidationError):
    """The identified oracle rejected a representable calculation request."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def _reject_constant(value: str) -> object:
    raise ValidationError(f"Nonfinite JSON number {value!r}")


def decode_json(text: str) -> object:
    """Decode one JSON document without duplicate fields or nonfinite numbers."""
    try:
        value: object = json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=_reject_constant
        )
    except (json.JSONDecodeError, RecursionError) as error:
        raise ValidationError(f"Invalid JSON: {error}") from error
    return value


def _array(value: object, context: str) -> list[object]:
    if not isinstance(value, list):
        raise ValidationError(f"{context}: expected an array")
    return cast(list[object], value)


def _number(value: object, context: str) -> Decimal:
    text = _string(value, context)
    if not _DECIMAL.fullmatch(text):
        raise ValidationError(f"{context}: expected a finite decimal string")
    try:
        number = Decimal(text)
    except InvalidOperation as error:
        raise ValidationError(f"{context}: invalid decimal {text!r}") from error
    if not number.is_finite():
        raise ValidationError(f"{context}: expected a finite decimal string")
    return number


def _integer(value: object, context: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValidationError(f"{context}: expected a nonnegative integer")
    return value


def _day(value: object, context: str) -> date:
    text = _string(value, context)
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise ValidationError(f"{context}: expected YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise ValidationError(f"{context}: invalid date {text!r}") from error


def _period(value: object, context: str) -> str:
    text = _string(value, context)
    if (
        not re.fullmatch(r"[0-9]{4}/[0-9]{2}", text)
        or not 1 <= int(text[:4]) <= 9998
        or int(text[-2:]) != (int(text[:4]) + 1) % 100
    ):
        raise ValidationError(f"{context}: expected a consecutive UK tax year YYYY/YY")
    return text


def _ticker(value: object, context: str) -> str:
    text = _string(value, context)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./_-]*", text):
        raise ValidationError(f"{context}: invalid ticker {text!r}")
    return text


def _sum(values: Sequence[Decimal]) -> Decimal:
    """Add finite decimals without truncating the externally supplied precision."""
    if not values:
        return Decimal(0)
    places = min(int(value.as_tuple().exponent) for value in values)
    with localcontext() as context:
        context.prec = max(
            28,
            max(value.adjusted() for value in values)
            - places
            + len(str(len(values)))
            + 2,
        )
        return sum(values, Decimal(0))


def _public_share(value: Decimal) -> Decimal:
    """Project a Swift share quantity onto the public Rust decimal domain."""
    if value.copy_abs() > _MAX_SHARE_COEFFICIENT:
        raise ValidationError(
            f"Swift share quantity exceeds public decimal range: {value}"
        )
    with localcontext() as context:
        context.prec = 58  # At most 29 integral digits and 28 fractional digits.
        for scale in range(28, -1, -1):
            rounded = value.quantize(Decimal((0, (1,), -scale)), rounding=ROUND_HALF_UP)
            if rounded.copy_abs().scaleb(scale) <= _MAX_SHARE_COEFFICIENT:
                if value and not rounded:
                    raise ValidationError(
                        f"Swift share quantity rounds to zero: {value}"
                    )
                return value if rounded == value else rounded
    raise ValidationError(f"Cannot convert Swift share quantity: {value}")


def _swift_matches(matches: tuple[Match, ...]) -> tuple[Match, ...]:
    # Reject underflow even on a later leg, where the preceding rounding
    # residue could otherwise make a tiny match appear representable.
    exact = True
    for match in matches:
        if _public_share(match.quantity) != match.quantity:
            exact = False
    if exact:
        return matches
    # Use differences between rounded cumulative endpoints in matching order.
    # Do not use the reported sale quantity as an endpoint: it is a separate check.
    raw_total = previous = Decimal(0)
    projected = []
    for match in sorted(
        matches,
        key=lambda match: (_MATCH_ORDER.index(match.rule), match.acquisition_date),
    ):
        raw_total = _sum((raw_total, match.quantity))
        endpoint = _public_share(raw_total)
        quantity = _sum((endpoint, previous.copy_negate()))
        if (match.quantity and not quantity) or _public_share(quantity) != quantity:
            raise ValidationError(f"Cannot represent Swift match quantity: {match.key}")
        projected.append(replace(match, quantity=quantity))
        previous = endpoint
    return tuple(projected)


def _pennies(value: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = max(28, len(value.as_tuple().digits), value.adjusted() + 3)
        try:
            return value.quantize(_PENNY, rounding=ROUND_HALF_UP)
        except InvalidOperation as error:
            raise ValidationError(f"Cannot normalize monetary value {value}") from error


def _matches(value: object, context: str, *, tool: bool) -> tuple[Match, ...]:
    matches: list[Match] = []
    for index, item in enumerate(_array(value, context)):
        label = f"{context}[{index}]"
        record = _object(item, label)
        rule = _string(record.get("rule"), f"{label}.rule")
        if rule not in ("SameDay", "BedAndBreakfast", "Section104"):
            raise ValidationError(f"{label}.rule: unknown matching rule {rule!r}")
        fields = {"rule", "quantity"}
        if tool:
            fields |= {"allowable_cost", "gain_or_loss"}
        if rule != "Section104":
            fields.add("acquisition_date")
        _fields(record, fields, label)
        matches.append(
            Match(
                rule,
                _number(record["quantity"], f"{label}.quantity"),
                _day(record["acquisition_date"], f"{label}.acquisition_date")
                if rule != "Section104"
                else None,
                _number(record["allowable_cost"], f"{label}.allowable_cost")
                if tool
                else None,
                _number(record["gain_or_loss"], f"{label}.gain_or_loss")
                if tool
                else None,
            )
        )
    return tuple(matches)


def _disposal(value: object, context: str, *, period: str | None = None) -> Disposal:
    tool = period is not None
    record = _object(value, context)
    fields = {"date", "ticker", "quantity", "gross_proceeds", "proceeds", "matches"}
    optional = {"rounding_adjustment"} if tool else set()
    if not tool:
        fields |= {"period", "allowable_cost", "gain_or_loss"}
    _fields(record, fields | (record.keys() & optional), context)
    matches = _matches(record["matches"], f"{context}.matches", tool=tool)
    return Disposal(
        _day(record["date"], f"{context}.date"),
        _ticker(record["ticker"], f"{context}.ticker"),
        period
        if period is not None
        else _period(record["period"], f"{context}.period"),
        _number(record["quantity"], f"{context}.quantity"),
        _number(record["gross_proceeds"], f"{context}.gross_proceeds"),
        _number(record["proceeds"], f"{context}.proceeds"),
        _sum(
            [
                match.allowable_cost
                for match in matches
                if match.allowable_cost is not None
            ]
        )
        if tool
        else _number(record["allowable_cost"], f"{context}.allowable_cost"),
        _sum(
            [match.gain_or_loss for match in matches if match.gain_or_loss is not None]
        )
        if tool
        else _number(record["gain_or_loss"], f"{context}.gain_or_loss"),
        matches,
        _number(record["rounding_adjustment"], f"{context}.rounding_adjustment")
        if "rounding_adjustment" in record
        else Decimal(0),
    )


def _holdings(value: object, *, swift: bool = False) -> Mapping[str, Holding]:
    holdings: dict[str, Holding] = {}
    seen: set[str] = set()
    for index, item in enumerate(_array(value, "holdings")):
        context = f"holdings[{index}]"
        record = _object(item, context)
        _fields(record, {"ticker", "quantity", "total_cost"}, context)
        ticker = _ticker(record["ticker"], f"{context}.ticker")
        if ticker in seen:
            raise ValidationError(f"{context}: duplicate holding ticker {ticker!r}")
        seen.add(ticker)
        quantity = _number(record["quantity"], f"{context}.quantity")
        if swift:
            quantity = _public_share(quantity)
        cost = _number(record["total_cost"], f"{context}.total_cost")
        if quantity != 0 or cost != 0:
            holdings[ticker] = Holding(ticker, quantity, cost)
    return MappingProxyType(holdings)


def _insert_disposal(disposals: dict[str, Disposal], disposal: Disposal) -> None:
    if disposal.key in disposals:
        raise ValidationError(f"Duplicate disposal key {disposal.key!r}")
    disposals[disposal.key] = disposal


def derived_years(
    disposals: Sequence[Disposal],
    income: Mapping[str, Mapping[str, Decimal | int]],
) -> dict[str, dict[str, Decimal | int]]:
    """Derive annual values after rounding each complete disposal, never each leg."""
    grouped: dict[str, list[Disposal]] = {}
    for disposal in disposals:
        grouped.setdefault(disposal.period, []).append(disposal)
    years: dict[str, dict[str, Decimal | int]] = {}
    for period in sorted(grouped.keys() | income.keys()):
        rows = grouped.get(period, [])
        gains = [_pennies(row.gain_or_loss) for row in rows]
        gain = _sum([value for value in gains if value > 0])
        loss = _sum([value.copy_negate() for value in gains if value < 0])
        years[period] = {
            "disposal_count": len(rows),
            "total_gain": gain,
            "total_loss": loss,
            "net_gain": _sum([gain, loss.copy_negate()]),
            "gross_proceeds": _sum([_pennies(row.gross_proceeds) for row in rows]),
            "total_allowable_cost": _sum(
                [_pennies(row.allowable_cost) for row in rows]
            ),
            **income.get(period, {}),
        }
    return years


def decode_tool_report(
    value: object,
    identity: OracleIdentity = _TOOL_IDENTITY,
    input_sha256: str = "",
) -> NormalizedReport:
    """Decode only the current public report schema; no missing numeric defaults."""
    report = _object(value, "report")
    optional = {"transactions", "warnings"} & report.keys()
    _fields(report, {"tax_years", "holdings"} | optional, "report")
    if "transactions" in report:
        decode_transactions(report["transactions"])
    warnings = tuple(
        _string(item, f"warnings[{index}]")
        for index, item in enumerate(_array(report.get("warnings", []), "warnings"))
    )
    years: dict[str, Mapping[str, Decimal | int]] = {}
    disposals: dict[str, Disposal] = {}
    for index, item in enumerate(_array(report["tax_years"], "tax_years")):
        context = f"tax_years[{index}]"
        record = _object(item, context)
        _fields(
            record,
            {"period", "disposals", "disposal_count"} | _ANNUAL_MONEY_FIELDS,
            context,
        )
        period = _period(record["period"], f"{context}.period")
        if period in years:
            raise ValidationError(f"{context}: duplicate report period {period!r}")
        totals: dict[str, Decimal | int] = {
            field: _number(record[field], f"{context}.{field}")
            for field in sorted(_ANNUAL_MONEY_FIELDS)
        }
        totals["disposal_count"] = _integer(
            record["disposal_count"], f"{context}.disposal_count"
        )
        years[period] = MappingProxyType(totals)
        for disposal_index, disposal in enumerate(
            _array(record["disposals"], f"{context}.disposals")
        ):
            _insert_disposal(
                disposals,
                _disposal(
                    disposal, f"{context}.disposals[{disposal_index}]", period=period
                ),
            )
    return NormalizedReport(
        identity,
        MappingProxyType(years),
        MappingProxyType(disposals),
        _holdings(report["holdings"]),
        Capabilities(
            frozenset((*FIELD_GROUPS, "years")),
            MappingProxyType({"leg_money": _LEG_MONEY_REASON}),
        ),
        warnings,
        input_sha256,
    )


def _capabilities(value: object) -> Capabilities:
    record = _object(value, "capabilities")
    _fields(record, {"compared", "unavailable"}, "capabilities")
    compared_list = [
        _string(item, "capabilities.compared")
        for item in _array(record["compared"], "capabilities.compared")
    ]
    compared = frozenset(compared_list)
    if len(compared) != len(compared_list):
        raise ValidationError("capabilities.compared: duplicate field group")
    unavailable = {
        group: _string(reason, f"capabilities.unavailable.{group}")
        for group, reason in _object(
            record["unavailable"], "capabilities.unavailable"
        ).items()
    }
    if any(not reason.strip() for reason in unavailable.values()):
        raise ValidationError("capabilities.unavailable: reasons must be nonempty")
    if compared & unavailable.keys():
        raise ValidationError("capabilities: compared and unavailable groups overlap")
    if compared | unavailable.keys() != frozenset(FIELD_GROUPS):
        raise ValidationError(
            "capabilities: must classify every known field group exactly"
        )
    if "disposals" in compared:
        compared |= {"years"}
    else:
        unavailable["years"] = unavailable["disposals"]
    unavailable["leg_money"] = _LEG_MONEY_REASON
    unavailable["tax_policy"] = (
        "Exemptions and taxable gain are checked internally, not against external "
        "allowance or carried-loss policies; carried losses are outside cgt-tool's report contract."
    )
    return Capabilities(compared, MappingProxyType(unavailable))


def decode_oracle_report(
    value: object,
    expected: OracleIdentity,
    input_sha256: str = "",
) -> NormalizedReport:
    """Require pinned identity and the complete structured adapter wire schema."""
    report = _object(value, "oracle report")
    fields = {"schema_version", "oracle"}
    fields |= (
        {"error"}
        if "error" in report
        else {"disposals", "holdings", "income", "capabilities"}
    )
    _fields(report, fields, "oracle report")
    if (
        not isinstance(report["schema_version"], int)
        or isinstance(report["schema_version"], bool)
        or report["schema_version"] != 1
    ):
        raise ValidationError("oracle report.schema_version: expected integer 1")
    identity = _object(report["oracle"], "oracle")
    _fields(identity, {"name", "version"}, "oracle")
    actual = OracleIdentity(
        _string(identity["name"], "oracle.name"),
        _string(identity["version"], "oracle.version"),
    )
    if actual != expected:
        raise ValidationError(
            f"Oracle identity mismatch: expected {expected}, got {actual}"
        )
    if "error" in report:
        error = _object(report["error"], "error")
        _fields(error, {"code", "message"}, "error")
        code = _string(error["code"], "error.code")
        message = _string(error["message"], "error.message")
        if not code.strip() or not message.strip():
            raise ValidationError("error: code and message must be nonempty")
        if code == "oracle_rejected":
            raise OracleRejected(code, message)
        raise ValidationError(f"{code}: {message}")
    capabilities = _capabilities(report["capabilities"])
    for group in ("disposals", "holdings", "income"):
        values = _array(report[group], group)
        if group in capabilities.unavailable and values:
            raise ValidationError(
                f"{group}: unavailable field group contains numeric data"
            )
    # Swift also prorates ordinary B&B purchases across same-day lots.
    # The wire precision of derived quantities is independent of the input mix.
    swift = actual.name == "cgtcalc"
    disposals: dict[str, Disposal] = {}
    for index, item in enumerate(_array(report["disposals"], "disposals")):
        disposal = _disposal(item, f"disposals[{index}]")
        if "matches" in capabilities.unavailable and disposal.matches:
            raise ValidationError(
                "matches: unavailable field group contains numeric data"
            )
        if swift:
            matches = _swift_matches(disposal.matches)
            if matches is not disposal.matches:
                disposal = replace(disposal, matches=matches)
        _insert_disposal(disposals, disposal)
    income: dict[str, Mapping[str, Decimal | int]] = {}
    for index, item in enumerate(_array(report["income"], "income")):
        context = f"income[{index}]"
        record = _object(item, context)
        _fields(record, {"period", "dividend_income", "dividend_tax_paid"}, context)
        period = _period(record["period"], f"{context}.period")
        if period in income:
            raise ValidationError(f"{context}: duplicate income period {period!r}")
        income[period] = {
            field: _number(record[field], f"{context}.{field}")
            for field in ("dividend_income", "dividend_tax_paid")
        }
    years = (
        derived_years(tuple(disposals.values()), income)
        if "disposals" in capabilities.compared
        else {period: dict(totals) for period, totals in income.items()}
    )
    return NormalizedReport(
        actual,
        MappingProxyType(
            {period: MappingProxyType(totals) for period, totals in years.items()}
        ),
        MappingProxyType(disposals),
        _holdings(report["holdings"], swift=swift),
        capabilities,
        input_sha256=input_sha256,
    )
