#!/usr/bin/env python3
"""Compare old/new binaries, parser output, or one binary against goldens.

Compare mode accepts historical aliases and leaves the transaction echo to
parse mode. Sweep mode checks every field against the current-schema goldens.
--allow is an explicit diagnostic policy for compare mode, never sweep mode.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from cross_validation.adapters import _sum, decode_tool_report
from cross_validation.models import ValidationError
from cross_validation.process import ProcessResult, run_process

REPO = Path(__file__).resolve().parent.parent
INPUTS = REPO / "tests" / "inputs"
GOLDEN_JSON = REPO / "tests" / "json"
GOLDEN_PLAIN = REPO / "tests" / "plain"
ROUNDING_TOLERANCE = Decimal("0.01")
MONEY_LEAVES = {
    "total_gain",
    "total_loss",
    "net_gain",
    "exempt_amount",
    "taxable_gain",
    "dividend_income",
    "dividend_tax_paid",
    "gross_proceeds",
    "proceeds",
    "total_allowable_cost",
    "total_cost",
    "cost",
    "gain",
    "rounding_adjustment",
}
YEAR_MONEY = MONEY_LEAVES - {
    "proceeds",
    "total_cost",
    "cost",
    "gain",
    "rounding_adjustment",
}
DATED_RULES = {"SameDay", "BedAndBreakfast"}
RULES = DATED_RULES | {"Section104"}
type Value = str | int | Decimal | bool | None | list[Value] | dict[str, Value]
type View = dict[str, Value]
type Difference = tuple[str, str, Value, Value]


class ShapeError(ValueError):
    """Report JSON lacks a recognizable, finite report structure."""


def _value(value: object) -> Value:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ShapeError(f"nonfinite number {value}")
        return value
    if isinstance(value, list):
        return [_value(item) for item in value]
    if isinstance(value, dict):
        result: View = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ShapeError("object keys must be strings")
            result[key] = _value(item)
        return result
    raise ShapeError(f"invalid JSON value {value!r}")


def _pairs(pairs: list[tuple[str, object]]) -> View:
    result: View = {}
    for key, value in pairs:
        if key in result:
            raise ShapeError(f"duplicate JSON key {key!r}")
        result[key] = _value(value)
    return result


def _constant(value: str) -> Value:
    raise ShapeError(f"nonfinite JSON constant {value}")


def decode_json(text: str) -> Value:
    decoded: object = json.loads(
        text, parse_float=Decimal, object_pairs_hook=_pairs, parse_constant=_constant
    )
    return _value(decoded)


def _object(value: Value, label: str) -> View:
    if not isinstance(value, dict):
        raise ShapeError(f"{label} must be an object")
    return value


def _array(value: Value, label: str) -> list[Value]:
    if not isinstance(value, list):
        raise ShapeError(f"{label} must be an array")
    return value


def _text(value: Value, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ShapeError(f"{label} must be a nonempty string")
    return value


def dec(value: Value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ShapeError(f"invalid decimal {value!r}")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ShapeError(f"invalid decimal {value!r}") from exc
    if not result.is_finite():
        raise ShapeError(f"nonfinite decimal {value!r}")
    return result


def _date(value: Value) -> str:
    text = _text(value, "date")
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ShapeError(f"invalid date {text!r}") from exc
    if parsed.isoformat() != text:
        raise ShapeError(f"date must use YYYY-MM-DD: {text!r}")
    return text


def _period(value: Value) -> str:
    text = _text(value, "period")
    if not re.fullmatch(r"[0-9]{4}/[0-9]{2}", text):
        raise ShapeError(f"invalid tax period {text!r}")
    if int(text[-2:]) != (int(text[:4]) + 1) % 100:
        raise ShapeError(f"invalid tax period {text!r}")
    return text


def get_first(mapping: View, *names: str) -> Value:
    """Read historical aliases, rejecting contradictory duplicate aliases."""
    present = [mapping[name] for name in names if name in mapping]
    if not present:
        raise ShapeError(f"none of {names} present in keys {sorted(mapping)}")
    if any(item != present[0] for item in present[1:]):
        raise ShapeError(f"conflicting aliases {names}")
    return present[0]


def _extra(mapping: View, known: set[str]) -> View:
    return {key: value for key, value in mapping.items() if key not in known}


def _unique(target: View, key: str, value: Value) -> None:
    if key in target:
        raise ShapeError(f"duplicate report identity {key!r}")
    target[key] = value


def view(report: Value) -> View:
    """Retain complete annual data and attribution by (rule, acquisition date).

    Known match values aggregate only within the same attribution identity;
    leg counts remain available as an opt-in historical comparison bucket.
    Missing financial fields stay absent, so they cannot equal a numeric zero.
    """
    root = _object(report, "report")
    years: View = {}
    disposals: View = {}
    holdings: View = {}
    for raw_year in _array(root["tax_years"], "tax_years"):
        year = _object(raw_year, "year")
        period = _period(year["period"])
        count = dec(year["disposal_count"])
        if count < 0 or count != count.to_integral_value():
            raise ShapeError("disposal_count must be a nonnegative integer")
        summary = _extra(
            year, {"period", "disposals"} | YEAR_MONEY | {"disposal_count"}
        )
        summary["disposal_count"] = int(count)
        for field in YEAR_MONEY:
            if field in year:
                summary[field] = dec(year[field])
        _unique(years, period, summary)
        for raw_disposal in _array(year["disposals"], "disposals"):
            disposal = _object(raw_disposal, "disposal")
            day = _date(disposal["date"])
            ticker = _text(disposal["ticker"], "ticker")
            key = f"{period}|{day}|{ticker}"
            entry: View = {
                "other": _extra(
                    disposal,
                    {
                        "date",
                        "ticker",
                        "quantity",
                        "qty",
                        "gross_proceeds",
                        "proceeds",
                        "matches",
                        "legs",
                        "rounding_adjustment",
                    },
                )
            }
            entry.update(
                {
                    "quantity": dec(get_first(disposal, "quantity", "qty")),
                    "gross_proceeds": dec(disposal["gross_proceeds"]),
                    "proceeds": dec(disposal["proceeds"]),
                }
            )
            if "rounding_adjustment" in disposal:
                entry["rounding_adjustment"] = dec(disposal["rounding_adjustment"])
            elif "matches" in disposal and "quantity" in disposal:
                # Only the current report schema promises this optional zero.
                entry["rounding_adjustment"] = Decimal(0)
            groups: dict[str, View] = {}
            for raw_match in _array(get_first(disposal, "matches", "legs"), "matches"):
                match = _object(raw_match, "match")
                rule = _text(match["rule"], "rule")
                if rule not in RULES:
                    raise ShapeError(f"unknown match rule {rule!r}")
                if rule in DATED_RULES:
                    acquired = _date(get_first(match, "acquisition_date", "acq_date"))
                else:
                    acquired_value = (
                        get_first(match, "acquisition_date", "acq_date")
                        if "acquisition_date" in match or "acq_date" in match
                        else None
                    )
                    if acquired_value is not None:
                        raise ShapeError("Section104 must not have an acquisition date")
                    acquired = ""
                group = groups.setdefault(
                    f"{rule}|{acquired}",
                    {
                        "qty": Decimal(0),
                        "cost": Decimal(0),
                        "gain": Decimal(0),
                        "legs": 0,
                    },
                )
                for field, aliases in (
                    ("qty", ("quantity", "qty")),
                    ("cost", ("allowable_cost", "cost")),
                    ("gain", ("gain_or_loss", "gain")),
                ):
                    group[field] = _sum(
                        (dec(group[field]), dec(get_first(match, *aliases)))
                    )
                group["legs"] = int(dec(group["legs"])) + 1
                extras = _extra(
                    match,
                    {
                        "rule",
                        "quantity",
                        "qty",
                        "allowable_cost",
                        "cost",
                        "gain_or_loss",
                        "gain",
                        "acquisition_date",
                        "acq_date",
                    },
                )
                if extras:
                    unknown = group.setdefault("unknown_legs", [])
                    if not isinstance(unknown, list):
                        raise ShapeError("unknown leg metadata must be an array")
                    unknown.append(extras)
            entry["rules"] = {key: value for key, value in groups.items()}
            _unique(disposals, key, entry)
    for raw_holding in _array(root["holdings"], "holdings"):
        holding = _object(raw_holding, "holding")
        ticker = _text(holding["ticker"], "ticker")
        entry = _extra(holding, {"ticker", "quantity", "qty", "total_cost", "cost"})
        entry.update(
            {
                "quantity": dec(get_first(holding, "quantity", "qty")),
                "total_cost": dec(get_first(holding, "total_cost", "cost")),
            }
        )
        _unique(holdings, ticker, entry)
    return {
        "years": years,
        "disposals": disposals,
        "holdings": holdings,
        "other": _extra(root, {"tax_years", "holdings", "transactions"}),
    }


def flatten(
    value: View | list[Value], prefix: str = "", *, index_arrays: bool = False
) -> View:
    flat: View = {}
    items = (
        value.items()
        if isinstance(value, dict)
        else ((str(index), item) for index, item in enumerate(value))
    )
    for key, item in items:
        escaped = key.replace("~", "~0").replace("/", "~1").replace(".", "~2")
        path = f"{prefix}.{escaped}" if prefix else escaped
        if isinstance(item, dict) and item:
            flat.update(flatten(item, path, index_arrays=index_arrays))
        elif index_arrays and isinstance(item, list) and item:
            flat.update(flatten(item, path, index_arrays=True))
        else:
            flat[path] = item
    return flat


def classify(path: str, old: Value, new: Value) -> str:
    parts = path.split(".")
    leaf = parts[-1]
    attribution = len(parts) == 5 and parts[0] == "disposals" and parts[2] == "rules"
    if attribution and leaf == "legs":
        return "leg-granularity"
    money = (
        len(parts) == 3
        and parts[0] in {"years", "disposals", "holdings"}
        and leaf in MONEY_LEAVES
    ) or (attribution and leaf in {"cost", "gain"})
    if (
        money
        and isinstance(old, Decimal)
        and isinstance(new, Decimal)
        and abs(old - new) <= ROUNDING_TOLERANCE
    ):
        return "rounding-policy"
    return "semantic"


def diff_views(old: View, new: View, *, index_arrays: bool = False) -> list[Difference]:
    """Compare the union of all keys, including unknown and empty structures."""
    result: list[Difference] = []
    before = flatten(old, index_arrays=index_arrays)
    after = flatten(new, index_arrays=index_arrays)
    for path in sorted(before.keys() | after.keys()):
        if path not in before:
            result.append(("semantic", path, "<absent>", after[path]))
        elif path not in after:
            result.append(("semantic", path, before[path], "<absent>"))
        elif before[path] != after[path]:
            result.append(
                (
                    classify(path, before[path], after[path]),
                    path,
                    before[path],
                    after[path],
                )
            )
    changed = {
        path.rsplit(".", 1)[0]
        for _, path, _, _ in result
        if path.rsplit(".", 1)[-1] in {"qty", "cost", "gain"}
    }
    return [
        (
            "semantic"
            if bucket == "leg-granularity" and path.rsplit(".", 1)[0] in changed
            else bucket,
            path,
            old_value,
            new_value,
        )
        for bucket, path, old_value, new_value in result
    ]


def fixtures(args_fixtures: list[str]) -> list[Path]:
    return (
        [Path(item).resolve() for item in args_fixtures]
        if args_fixtures
        else sorted(INPUTS.resolve().glob("*.cgt"))
    )


def safe_view(report: Value, label: str) -> tuple[View | None, str | None]:
    try:
        return view(report), None
    except (ShapeError, KeyError) as exc:
        return None, f"{label} report shape unrecognized: {exc}"


def run(cmd: list[str]) -> ProcessResult:
    """Run an already-resolved binary with isolated config and working directory."""
    with tempfile.TemporaryDirectory(prefix="cgt-equivalence-") as temporary:
        environment = dict(os.environ)
        environment["HOME"] = temporary
        environment["XDG_CONFIG_HOME"] = temporary
        return run_process(cmd, cwd=temporary, env=environment)


def _output(result: ProcessResult, label: str) -> Value:
    try:
        return decode_json(result.require_success())
    except (ValidationError, ShapeError, json.JSONDecodeError) as exc:
        raise ShapeError(f"{label}: {exc}\nstderr:\n{result.stderr}") from exc


def current_report(report: Value) -> View:
    # Compare the validated wire document, not its lossy normalized projection.
    decode_tool_report(report)
    return _object(report, "report")


def _print_diffs(differences: list[Difference], allowed: Sequence[str] = ()) -> int:
    accepted = 0
    for bucket, path, old, new in differences:
        marker = " ALLOWED" if bucket in allowed else ""
        print(f"  [{bucket}{marker}] {path}: {old} -> {new}")
        accepted += bucket in allowed
    return accepted


def mode_compare(args: argparse.Namespace) -> int:
    failures = compared = allowed_count = allowed_errors = 0
    totals: dict[str, int] = {}
    for fixture in fixtures(args.fixtures):
        old = run([args.old, "report", str(fixture), "--format", "json"])
        new = run([args.new, "report", str(fixture), "--format", "json"])
        failed = [
            item.returncode != 0 or item.error is not None or item.timed_out
            for item in (old, new)
        ]
        if any(failed):
            accepted = all(failed) and args.allow_both_error
            print(f"{'BOTH-ERROR ALLOWED' if accepted else 'ERROR'} {fixture.name}")
            for label, item in (("old", old), ("new", new)):
                if item.returncode != 0 or item.error is not None or item.timed_out:
                    try:
                        item.require_success()
                    except ValidationError as exc:
                        print(f"  {label}: {exc}")
            if accepted:
                allowed_errors += 1
            else:
                failures += 1
            continue
        try:
            old_view = view(_output(old, "old"))
            new_view = view(_output(new, "new"))
        except (ShapeError, KeyError) as exc:
            print(f"ERROR       {fixture.name}: {exc}")
            failures += 1
            continue
        compared += 1
        differences = diff_views(old_view, new_view)
        print(f"{'DIFFS' if differences else 'IDENTICAL'} {fixture.name}")
        accepted_count = _print_diffs(differences, args.allow)
        allowed_count += accepted_count
        failures += len(differences) - accepted_count
        for bucket, *_ in differences:
            totals[bucket] = totals.get(bucket, 0) + 1
    if not compared:
        print("ERROR       no fixtures were successfully compared")
        failures += 1
    print(
        f"\ncompared: {compared}; bucket totals: {totals or 'none'}; allowed differences: {allowed_count}; allowed both-error: {allowed_errors}"
    )
    return int(failures != 0)


def mode_parse(args: argparse.Namespace) -> int:
    failures = compared = allowed_errors = 0
    for fixture in fixtures(args.fixtures):
        old = run([args.old, "parse", str(fixture)])
        new = run([args.new, "parse", str(fixture)])
        try:
            old.require_success()
            new.require_success()
        except ValidationError:
            accepted = (
                args.allow_both_error and old.returncode != 0 and new.returncode != 0
            )
            print(f"{'BOTH-ERROR ALLOWED' if accepted else 'ERROR'} {fixture.name}")
            for result in (old, new):
                try:
                    result.require_success()
                except ValidationError as exc:
                    print(exc)
            if accepted:
                allowed_errors += 1
            else:
                failures += 1
            continue
        try:
            before = _output(old, "old parse")
            after = _output(new, "new parse")
        except ShapeError as exc:
            print(f"ERROR       {fixture.name}: {exc}")
            failures += 1
            continue
        compared += 1
        if before == after:
            print(f"IDENTICAL   {fixture.name}")
        else:
            print(f"MISMATCH    {fixture.name}: {before} -> {after}")
            failures += 1
    if not compared:
        print("ERROR       no fixtures were successfully compared")
        failures += 1
    print(f"\ncompared: {compared}; allowed both-error: {allowed_errors}")
    return int(failures != 0)


def mode_sweep(args: argparse.Namespace) -> int:
    stale = compared = 0
    selected = fixtures(args.fixtures)
    if not selected:
        print("ERROR       no fixtures discovered")
        return 1
    for fixture in selected:
        notes: list[str] = []
        golden_json = GOLDEN_JSON / f"{fixture.stem}.json"
        golden_plain = GOLDEN_PLAIN / f"{fixture.stem}.txt"
        result = run([args.old, "report", str(fixture.resolve()), "--format", "json"])
        try:
            live = current_report(_output(result, "report"))
        except ShapeError as exc:
            live = None
            notes.append(f"json ERROR {exc}")
        except ValidationError as exc:
            live = None
            notes.append(f"json ERROR report: {exc}\nstderr:\n{result.stderr}")
        try:
            golden = current_report(
                decode_json(golden_json.read_text(encoding="utf-8"))
            )
        except (
            OSError,
            UnicodeError,
            ShapeError,
            ValidationError,
            json.JSONDecodeError,
        ) as exc:
            golden = None
            notes.append(f"json golden ERROR {golden_json}: {exc}")
        if live is not None and golden is not None:
            differences = diff_views(golden, live, index_arrays=True)
            if differences:
                notes.append(f"json STALE ({len(differences)} differences)")
                notes.extend(
                    f"[{bucket}] {path}: {old} -> {new}"
                    for bucket, path, old, new in differences
                )
        plain = run([args.old, "report", str(fixture), "--format", "plain"])
        try:
            plain.require_success()
        except ValidationError as exc:
            notes.append(f"plain ERROR {exc}")
        try:
            expected_plain = golden_plain.read_bytes()
        except OSError as exc:
            notes.append(f"plain golden ERROR {golden_plain}: {exc}")
        else:
            if plain.returncode == 0 and not plain.error and not plain.timed_out:
                if plain.stdout_bytes != expected_plain:
                    notes.append(
                        f"plain STALE (byte diff): golden={expected_plain!r}; live={plain.stdout_bytes!r}"
                    )
        if notes:
            stale += 1
            print(f"STALE/GAP   {fixture.name}")
            for note in notes:
                print(f"  {note}")
        else:
            compared += 1
            print(f"MATCH       {fixture.name}")
    print(
        f"\n{compared} matching fixture(s); {stale} fixture(s) with staleness or gaps"
    )
    return int(stale != 0 or compared == 0)


def _binary(value: str) -> str:
    resolved = shutil.which(value)
    if resolved is None:
        raise ValidationError(
            f"Required executable not found or not executable: {value!r}"
        )
    return str(Path(resolved).resolve())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode", choices=["compare", "parse", "sweep"], default="compare"
    )
    parser.add_argument(
        "--old", required=True, help="reference binary (only binary in sweep)"
    )
    parser.add_argument("--new", help="candidate binary (compare/parse)")
    parser.add_argument(
        "--allow", nargs="*", default=[], choices=["rounding-policy", "leg-granularity"]
    )
    parser.add_argument("--allow-both-error", action="store_true")
    parser.add_argument(
        "--max-diffs",
        type=int,
        default=20,
        help="legacy option; all differences are always printed",
    )
    parser.add_argument("fixtures", nargs="*")
    args = parser.parse_args(argv)
    if args.mode in {"compare", "parse"} and not args.new:
        parser.error("--new is required for compare/parse modes")
    if args.mode != "compare" and args.allow:
        parser.error("--allow is only valid in compare mode")
    try:
        args.old = _binary(args.old)
        if args.new:
            args.new = _binary(args.new)
    except ValidationError as exc:
        print(f"ERROR       {exc}")
        return 1
    return {"compare": mode_compare, "parse": mode_parse, "sweep": mode_sweep}[
        args.mode
    ](args)


if __name__ == "__main__":
    sys.exit(main())
