"""Exact, capability-aware comparisons and independently checked report identities."""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path, PurePosixPath
from typing import cast
from urllib.parse import urlsplit

from .adapters import COMPARISON_GROUPS, ORACLE_NAMES, _sum, decode_json, derived_years
from .models import (
    ComparisonResult,
    Disposal,
    Finding,
    FindingKind,
    JsonValue,
    NormalizedReport,
    OracleIdentity,
    ValidationError,
)

_PENNY = Decimal("0.01")
_ZERO = Decimal(0)
_ANNUAL = (
    "disposal_count",
    "total_gain",
    "total_loss",
    "net_gain",
    "gross_proceeds",
    "total_allowable_cost",
)
_INCOME = ("dividend_income", "dividend_tax_paid")
_DISPOSAL_MONEY = ("gross_proceeds", "proceeds", "allowable_cost", "gain_or_loss")


def _money(value: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = max(28, len(value.as_tuple().digits), value.adjusted() + 3)
        return value.quantize(_PENNY, rounding=ROUND_HALF_UP)


def _escape(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _path(*parts: str) -> str:
    return "/" + "/".join(_escape(part) for part in parts)


def _wire(value: Decimal | int | str | None) -> JsonValue:
    return str(value) if isinstance(value, Decimal) else value


def _finding(
    report: NormalizedReport,
    identity: OracleIdentity,
    field: str,
    tool: Decimal | int | str | None,
    oracle: Decimal | int | str | None,
    reason: str = "Values differ after complete-disposal penny normalization",
    kind: FindingKind = "difference",
    *,
    group: str | None = None,
) -> Finding:
    numeric = (Decimal, int)
    delta = (
        _sum((Decimal(oracle), Decimal(tool).copy_negate()))
        if isinstance(tool, numeric) and isinstance(oracle, numeric)
        else None
    )
    return Finding(
        report.input_sha256,
        identity,
        kind,
        field,
        _wire(tool),
        _wire(oracle),
        delta,
        reason,
        group=group,
    )


def _match_quantities(disposal: Disposal) -> dict[str, Decimal]:
    quantities: dict[str, Decimal] = {}
    for match in disposal.matches:
        quantities[match.key] = _sum((quantities.get(match.key, _ZERO), match.quantity))
    return quantities


def _income(report: NormalizedReport) -> dict[str, dict[str, Decimal | int]]:
    return {
        period: {field: values[field] for field in _INCOME if field in values}
        for period, values in report.years.items()
    }


def compare_reports(
    tool: NormalizedReport,
    oracle: NormalizedReport,
) -> ComparisonResult:
    """Compare available observations and record which identities had evidence on both sides."""
    findings: list[Finding] = []
    identity = oracle.identity
    supported = tool.capabilities.compared & oracle.capabilities.compared
    observed: dict[str, list[str]] = {}

    def record(group: str, key: str) -> None:
        observed.setdefault(group, []).append(key)

    def compare(
        group: str,
        field: str,
        left: Decimal | int | str | None,
        right: Decimal | int | str | None,
    ) -> None:
        if left == right:
            return
        reason = (
            "Missing cgt-tool value"
            if left is None
            else "Missing oracle value"
            if right is None
            else "Values differ; no numerical tolerance is permitted"
        )
        findings.append(
            _finding(tool, identity, field, left, right, reason, group=group)
        )

    for group in sorted(
        set(COMPARISON_GROUPS)
        | tool.capabilities.unavailable.keys()
        | oracle.capabilities.unavailable.keys()
    ):
        reasons = []
        if group in tool.capabilities.unavailable:
            reasons.append(f"cgt-tool: {tool.capabilities.unavailable[group]}")
        if group in oracle.capabilities.unavailable:
            reasons.append(f"oracle: {oracle.capabilities.unavailable[group]}")
        if group not in supported:
            findings.append(
                _finding(
                    tool,
                    identity,
                    _path("capabilities", group),
                    None,
                    None,
                    "; ".join(reasons) or "Field group is not declared comparable",
                    "unsupported",
                    group=group,
                )
            )

    if "disposals" in supported or "matches" in supported:
        for key in sorted(tool.disposals.keys() | oracle.disposals.keys()):
            left = tool.disposals.get(key)
            right = oracle.disposals.get(key)
            if left is None or right is None:
                compare(
                    "disposals" if "disposals" in supported else "matches",
                    _path("disposals", key),
                    left.key if left else None,
                    right.key if right else None,
                )
                continue
            if "disposals" in supported:
                record("disposals", key)
                for field in ("date", "ticker", "period", "quantity", *_DISPOSAL_MONEY):
                    a = getattr(left, field)
                    b = getattr(right, field)
                    if field == "date":
                        a, b = a.isoformat(), b.isoformat()
                    elif field in _DISPOSAL_MONEY:
                        a, b = _money(a), _money(b)
                    compare("disposals", _path("disposals", key, field), a, b)
            if "matches" in supported:
                left_matches = _match_quantities(left)
                right_matches = _match_quantities(right)
                if left_matches and right_matches:
                    record("matches", key)
                for match_key in sorted(left_matches.keys() | right_matches.keys()):
                    compare(
                        "matches",
                        _path("disposals", key, "matches", match_key, "quantity"),
                        left_matches.get(match_key),
                        right_matches.get(match_key),
                    )

    if "years" in supported or "income" in supported:
        include_income = "income" in supported
        left_years = derived_years(
            tuple(tool.disposals.values()),
            _income(tool) if include_income else {},
        )
        right_years = derived_years(
            tuple(oracle.disposals.values()),
            _income(oracle) if include_income else {},
        )
        fields = (
            tuple(("years", field) for field in _ANNUAL) if "years" in supported else ()
        ) + (tuple(("income", field) for field in _INCOME) if include_income else ())
        for period in sorted(left_years.keys() | right_years.keys()):
            left_values = left_years.get(period)
            right_values = right_years.get(period)
            if left_values is None or right_values is None:
                present = (
                    left_values if left_values is not None else right_years[period]
                )
                compare(
                    "years"
                    if "years" in supported and present["disposal_count"]
                    else "income",
                    _path("years", period),
                    period if left_values is not None else None,
                    period if right_values is not None else None,
                )
                continue
            if "years" in supported and (
                left_values["disposal_count"] or right_values["disposal_count"]
            ):
                record("years", period)
            if (
                include_income
                and all(
                    field in values
                    for values in (left_values, right_values)
                    for field in _INCOME
                )
                and any(
                    values[field]
                    for values in (left_values, right_values)
                    for field in _INCOME
                )
            ):
                record("income", period)
            for group, field in fields:
                a, b = left_values.get(field), right_values.get(field)
                if field != "disposal_count":
                    a = _money(Decimal(a)) if a is not None else None
                    b = _money(Decimal(b)) if b is not None else None
                compare(group, _path("years", period, field), a, b)

    if "holdings" in supported:
        left_holdings = {
            key: value
            for key, value in tool.holdings.items()
            if value.quantity != 0 or value.total_cost != 0
        }
        right_holdings = {
            key: value
            for key, value in oracle.holdings.items()
            if value.quantity != 0 or value.total_cost != 0
        }
        for ticker in sorted(left_holdings.keys() | right_holdings.keys()):
            left_holding = left_holdings.get(ticker)
            right_holding = right_holdings.get(ticker)
            if left_holding is None or right_holding is None:
                compare(
                    "holdings",
                    _path("holdings", ticker),
                    ticker if left_holding else None,
                    ticker if right_holding else None,
                )
                continue
            record("holdings", ticker)
            compare(
                "holdings",
                _path("holdings", ticker, "quantity"),
                left_holding.quantity,
                right_holding.quantity,
            )
            a, b = _money(left_holding.total_cost), _money(right_holding.total_cost)
            compare("holdings", _path("holdings", ticker, "total_cost"), a, b)
            if a == b and left_holding.total_cost != right_holding.total_cost:
                findings.append(
                    _finding(
                        tool,
                        identity,
                        _path("holdings", ticker, "total_cost"),
                        left_holding.total_cost,
                        right_holding.total_cost,
                        "Raw holding costs differ below penny-normalized precision",
                        "precision_only",
                        group="holdings",
                    )
                )
    return ComparisonResult(
        tuple(findings), {group: tuple(keys) for group, keys in observed.items()}
    )


def _period(day: date) -> str:
    start = day.year if (day.month, day.day) >= (4, 6) else day.year - 1
    return f"{start}/{(start + 1) % 100:02d}"


def validate_invariants(report: NormalizedReport) -> tuple[Finding, ...]:
    """Check the report itself, independently of external calculator agreement."""
    findings: list[Finding] = []

    def check(
        field: str,
        actual: Decimal | int | str | None,
        expected: Decimal | int | str | None,
        reason: str,
    ) -> None:
        if actual != expected:
            findings.append(
                _finding(report, report.identity, field, actual, expected, reason)
            )

    for key, disposal in sorted(report.disposals.items()):
        check(
            _path("disposals", key, "key"),
            key,
            disposal.key,
            "Disposal mapping key must equal its complete identity",
        )
        check(
            _path("disposals", key, "period"),
            disposal.period,
            _period(disposal.date),
            "Disposal date must fall in its declared UK tax year",
        )
        if disposal.quantity <= 0:
            findings.append(
                _finding(
                    report,
                    report.identity,
                    _path("disposals", key, "quantity"),
                    disposal.quantity,
                    None,
                    "Disposal quantity must be positive",
                )
            )
        check(
            _path("disposals", key, "matches", "quantity"),
            _sum([match.quantity for match in disposal.matches]),
            disposal.quantity,
            "Match quantities must sum exactly to disposal quantity",
        )
        for index, match in enumerate(disposal.matches):
            base = _path("disposals", key, "matches", match.key)
            if match.quantity <= 0:
                findings.append(
                    _finding(
                        report,
                        report.identity,
                        base + "/quantity",
                        match.quantity,
                        None,
                        f"Displayed match leg {index} must have positive quantity",
                    )
                )
            if match.rule == "SameDay":
                check(
                    base + "/acquisition_date",
                    match.acquisition_date.isoformat()
                    if match.acquisition_date
                    else None,
                    disposal.date.isoformat(),
                    "Same Day acquisition must equal sale date",
                )
            elif match.rule == "BedAndBreakfast":
                days = (
                    (match.acquisition_date - disposal.date).days
                    if match.acquisition_date is not None
                    else None
                )
                if days is None or not 1 <= days <= 30:
                    findings.append(
                        _finding(
                            report,
                            report.identity,
                            base + "/acquisition_date",
                            match.acquisition_date.isoformat()
                            if match.acquisition_date
                            else None,
                            None,
                            "B&B acquisition must occur 1–30 days after disposal",
                        )
                    )
            elif match.rule == "Section104":
                check(
                    base + "/acquisition_date",
                    match.acquisition_date.isoformat()
                    if match.acquisition_date
                    else None,
                    None,
                    "Section104 pool must not have an acquisition date",
                )
            else:
                findings.append(
                    _finding(
                        report,
                        report.identity,
                        base + "/rule",
                        match.rule,
                        None,
                        "Unknown matching rule",
                    )
                )
        if all(
            match.allowable_cost is not None and match.gain_or_loss is not None
            for match in disposal.matches
        ):
            cost = _sum(
                [
                    match.allowable_cost
                    for match in disposal.matches
                    if match.allowable_cost is not None
                ]
            )
            gain = _sum(
                [
                    match.gain_or_loss
                    for match in disposal.matches
                    if match.gain_or_loss is not None
                ]
            )
            check(
                _path("disposals", key, "allowable_cost"),
                disposal.allowable_cost,
                cost,
                "Disposal cost must equal the sum of displayed match costs",
            )
            check(
                _path("disposals", key, "gain_or_loss"),
                disposal.gain_or_loss,
                gain,
                "Disposal gain must equal the sum of displayed match gains",
            )
            check(
                _path("disposals", key, "gain_identity"),
                gain,
                _sum(
                    (
                        disposal.proceeds,
                        cost.copy_negate(),
                        disposal.rounding_adjustment,
                    )
                ),
                "Displayed gain = net proceeds − displayed cost + rounding adjustment",
            )

    expected_years = derived_years(tuple(report.disposals.values()), _income(report))
    for period in sorted(expected_years.keys() | report.years.keys()):
        actual = report.years.get(period)
        expected = expected_years.get(period)
        if actual is None or expected is None:
            check(
                _path("years", period),
                period if actual is not None else None,
                period if expected is not None else None,
                "Every disposal/income year must have exactly one annual report",
            )
            continue
        if not re.fullmatch(r"[0-9]{4}/[0-9]{2}", period):
            check(
                _path("years", period, "period"), period, None, "Malformed UK tax year"
            )
        elif int(period[-2:]) != (int(period[:4]) + 1) % 100:
            check(
                _path("years", period, "period"),
                period,
                None,
                "Nonconsecutive UK tax year",
            )
        for field in _ANNUAL:
            check(
                _path("years", period, field),
                actual.get(field),
                expected.get(field),
                "Annual value must equal sums of penny-rounded complete disposals",
            )
        exempt = actual.get("exempt_amount")
        net = actual.get("net_gain")
        taxable = actual.get("taxable_gain")
        if exempt is None:
            findings.append(
                _finding(
                    report,
                    report.identity,
                    _path("years", period, "exempt_amount"),
                    None,
                    None,
                    "Annual exemption is required for taxable-gain identity",
                )
            )
        elif net is not None:
            check(
                _path("years", period, "taxable_gain"),
                taxable,
                max(_sum((Decimal(net), Decimal(exempt).copy_negate())), _ZERO),
                "Taxable gain must equal max(net gain − exemption, 0)",
            )
    for ticker, holding in sorted(report.holdings.items()):
        check(
            _path("holdings", ticker, "ticker"),
            ticker,
            holding.ticker,
            "Holding key must equal its ticker",
        )
        for field in ("quantity", "total_cost"):
            value = getattr(holding, field)
            if value < 0:
                findings.append(
                    _finding(
                        report,
                        report.identity,
                        _path("holdings", ticker, field),
                        value,
                        None,
                        "Final holding quantities and costs must be nonnegative",
                    )
                )
    return tuple(findings)


@dataclass(frozen=True)
class Expectation:
    id: str
    fixture: str
    input_sha256: str
    oracle: str
    oracle_version: str
    kind: str
    field: str
    tool_value: JsonValue
    oracle_value: JsonValue
    reason: str
    evidence: tuple[str, ...]


def _object(value: object, fields: set[str], context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValidationError(f"{context}: expected an object")
    raw = cast(dict[object, object], value)
    if raw.keys() != fields:
        raise ValidationError(f"{context}: expected exactly fields {sorted(fields)}")
    return cast(dict[str, object], raw)


def _text(value: object, context: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValidationError(f"{context}: expected a nonempty, unpadded string")
    return value


def _json_value(value: object, context: str) -> JsonValue:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, list):
        return [_json_value(item, context) for item in cast(list[object], value)]
    if isinstance(value, dict):
        raw = cast(dict[object, object], value)
        if all(isinstance(key, str) for key in raw):
            return {str(key): _json_value(item, context) for key, item in raw.items()}
    raise ValidationError(
        f"{context}: monetary values must be decimal strings, not floats"
    )


def _value_key(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def load_expectations(path: Path) -> tuple[Expectation, ...]:
    """Load reviewed exact exceptions, rejecting ambiguity and permissive selectors."""
    try:
        value = decode_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise ValidationError(f"Cannot read expectations {path}: {error}") from error
    top = _object(value, {"schema_version", "expectations"}, "expectations")
    if type(top["schema_version"]) is not int or top["schema_version"] != 1:
        raise ValidationError("expectations.schema_version must be 1")
    entries = top["expectations"]
    if not isinstance(entries, list):
        raise ValidationError("expectations.expectations must be an array")
    result: list[Expectation] = []
    ids: set[str] = set()
    selectors: set[tuple[str, ...]] = set()
    fields = {
        "id",
        "fixture",
        "input_sha256",
        "oracle",
        "oracle_version",
        "kind",
        "field",
        "tool_value",
        "oracle_value",
        "reason",
        "evidence",
    }
    for index, entry in enumerate(cast(list[object], entries)):
        context = f"expectations[{index}]"
        record = _object(entry, fields, context)
        text = {
            field: _text(record[field], f"{context}.{field}")
            for field in fields - {"tool_value", "oracle_value", "evidence"}
        }
        fixture = PurePosixPath(text["fixture"])
        if (
            not fixture.parts
            or fixture.is_absolute()
            or ".." in fixture.parts
            or "\\" in text["fixture"]
            or str(fixture) != text["fixture"]
            or "*" in text["fixture"]
        ):
            raise ValidationError(
                f"{context}.fixture must be an exact repository-relative path"
            )
        if not re.fullmatch(r"[0-9a-f]{64}", text["input_sha256"]):
            raise ValidationError(f"{context}.input_sha256 must be a lowercase SHA-256")
        if text["oracle"] not in ORACLE_NAMES:
            raise ValidationError(f"{context}.oracle is not a supported oracle")
        if (
            any(character.isspace() for character in text["oracle_version"])
            or "*" in text["oracle_version"]
        ):
            raise ValidationError(f"{context}.oracle_version must be an exact version")
        if text["kind"] not in {"difference", "oracle_rejected"}:
            raise ValidationError(
                f"{context}.kind must be difference or oracle_rejected"
            )
        if (
            not text["field"].startswith("/")
            or "*" in text["field"]
            or re.search(r"~(?![01])", text["field"])
        ):
            raise ValidationError(f"{context}.field must be an exact JSON Pointer")
        evidence = record["evidence"]
        if not isinstance(evidence, list) or not evidence:
            raise ValidationError(
                f"{context}.evidence must be a nonempty list of source URLs"
            )
        urls = tuple(
            _text(item, f"{context}.evidence") for item in cast(list[object], evidence)
        )
        for url in urls:
            try:
                parsed = urlsplit(url)
            except ValueError as error:
                raise ValidationError(
                    f"{context}.evidence contains an invalid URL"
                ) from error
            if parsed.scheme not in {"https", "http"} or not parsed.netloc:
                raise ValidationError(f"{context}.evidence must contain source URLs")
        selector = tuple(
            text[field]
            for field in (
                "fixture",
                "input_sha256",
                "oracle",
                "oracle_version",
                "kind",
                "field",
            )
        )
        if text["id"] in ids or selector in selectors:
            raise ValidationError(f"{context}: duplicate or conflicting expectation")
        ids.add(text["id"])
        selectors.add(selector)
        result.append(
            Expectation(
                text["id"],
                text["fixture"],
                text["input_sha256"],
                text["oracle"],
                text["oracle_version"],
                text["kind"],
                text["field"],
                _json_value(record["tool_value"], context),
                _json_value(record["oracle_value"], context),
                text["reason"],
                urls,
            )
        )
    return tuple(result)


def apply_expectations(
    findings: Sequence[Finding],
    expectations: Sequence[Expectation],
    *,
    fixture: str,
    input_sha256: str,
    selected_oracles: Mapping[str, str],
) -> tuple[Finding, ...]:
    """Retain accepted findings and fail selected exceptions that no longer match."""
    applicable = [
        entry
        for entry in expectations
        if entry.fixture == fixture and entry.oracle in selected_oracles
    ]
    matched: set[str] = set()
    result: list[Finding] = []
    for finding in findings:
        accepted = next(
            (
                entry
                for entry in applicable
                if (
                    entry.input_sha256 == input_sha256 == finding.input_sha256
                    and entry.oracle == finding.oracle.name
                    and entry.oracle_version
                    == finding.oracle.version
                    == selected_oracles[entry.oracle]
                    and entry.kind == finding.kind
                    and entry.field == finding.field
                    and _value_key(entry.tool_value) == _value_key(finding.tool_value)
                    and _value_key(entry.oracle_value)
                    == _value_key(finding.oracle_value)
                )
            ),
            None,
        )
        if accepted is None:
            result.append(finding)
        else:
            matched.add(accepted.id)
            result.append(
                replace(
                    finding,
                    kind="expected_difference",
                    expectation_id=accepted.id,
                    reason=f"{finding.reason}; reviewed: {accepted.reason}; evidence: "
                    + ", ".join(accepted.evidence),
                )
            )
    for entry in applicable:
        if entry.id not in matched:
            result.append(
                Finding(
                    input_sha256,
                    OracleIdentity(entry.oracle, selected_oracles[entry.oracle]),
                    "stale_expectation",
                    entry.field,
                    entry.tool_value,
                    entry.oracle_value,
                    reason="Selected fixture expectation did not exactly match current hash, "
                    "oracle identity, kind, field and values",
                    expectation_id=entry.id,
                )
            )
    return tuple(result)
