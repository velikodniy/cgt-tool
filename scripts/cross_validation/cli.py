"""Run pinned independent comparisons and retain complete, replayable evidence."""

from __future__ import annotations

import argparse
import base64
import hashlib
import itertools
import json
import os
import platform
import random
import shlex
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from .adapters import (
    FIELD_GROUPS,
    ORACLE_VERSIONS,
    OracleRejected,
    capability_issues,
    decode_json,
    decode_oracle_report,
    decode_tool_report,
    oracle_command,
    oracle_environment,
)
from .comparison import (
    Expectation,
    apply_expectations,
    compare_reports,
    load_expectations,
    validate_invariants,
)
from .conversion import render_cgtcalc
from .generation import FAMILY_NAMES, GeneratedCase, generate_case
from .invariants import check_inputs, semantic_transform_report
from .models import (
    Capabilities,
    Finding,
    JsonValue,
    NormalizedReport,
    OracleIdentity,
    Reorganization,
    Transaction,
    ValidationError,
)
from .process import REPO, ProcessResult, resolve_cgt_tool, run_process
from .rates import load_rates, rates_for_dates
from .transactions import (
    decode_transactions,
    parse_transactions,
    render_transactions,
    transaction_wire,
)

CHECK_GROUPS = (*FIELD_GROUPS, "leg_money", "tax_policy")


@dataclass
class Counts:
    attempted: int = 0
    completed: int = 0
    unsupported: int = 0
    errors: int = 0
    expected: int = 0
    unexpected: int = 0


@dataclass
class CaseResult:
    label: str
    fixture: str
    input_sha256: str
    outcome: str = "FAIL"
    findings: list[Finding] = field(default_factory=list)
    capabilities: dict[str, Capabilities] = field(default_factory=dict)
    checks: dict[str, dict[str, Counts]] = field(default_factory=dict)
    reports: dict[str, NormalizedReport] = field(default_factory=dict)
    executions: dict[str, ProcessResult] = field(default_factory=dict)
    converted: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, JsonValue] = field(default_factory=dict)
    bundle_path: str | None = None
    replay_command: str | None = None
    canonical_transactions: tuple[Transaction, ...] = ()


@dataclass(frozen=True)
class RunContext:
    command: tuple[str, ...]
    oracles: Mapping[str, tuple[str, ...]]
    expectations: tuple[Expectation, ...]
    artifacts: Path
    rates_file: Path
    provenance: Mapping[str, JsonValue]


@dataclass(frozen=True)
class ReplayInput:
    path: Path
    metadata: Mapping[str, JsonValue]
    fixture: str
    oracles: tuple[str, ...]
    swift_oracle: Path | None


def json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValidationError("Cannot record a nonfinite Decimal")
        return str(value)
    if isinstance(value, (Path, date)):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            item.name: json_value(getattr(value, item.name)) for item in fields(value)
        }
    if isinstance(value, Mapping):
        return {
            str(key): json_value(item)
            for key, item in cast(Mapping[object, object], value).items()
        }
    if isinstance(value, (tuple, list, set, frozenset)):
        sequence = cast(
            Sequence[object],
            sorted(value) if isinstance(value, (set, frozenset)) else value,
        )
        return [json_value(item) for item in sequence]
    raise ValidationError(f"Cannot record value of type {type(value).__name__}")


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(json_value(value), indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_hash(path: Path) -> str:
    return sha256(path.read_bytes())


def _fixture_name(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO).as_posix()
    except ValueError:
        return str(path.resolve())


def _identity(name: str) -> OracleIdentity:
    return OracleIdentity(name, ORACLE_VERSIONS[name])


def execution_finding(
    case: CaseResult, name: str, reason: str, *, rejected: OracleRejected | None = None
) -> Finding:
    return Finding(
        case.input_sha256,
        _identity(name) if name in ORACLE_VERSIONS else OracleIdentity(name, "local"),
        "oracle_rejected" if rejected else "error",
        "/execution/error",
        None,
        {"code": rejected.code, "message": rejected.message} if rejected else reason,
        reason=reason,
    )


def isolated_process(
    command: Sequence[str], *, input_text: str | None = None, timeout: int = 120
) -> ProcessResult:
    with TemporaryDirectory(prefix="cgt-validation-") as directory:
        home = Path(directory) / "home"
        home.mkdir()
        return run_process(
            command,
            input_text=input_text,
            cwd=directory,
            env=oracle_environment(home),
            timeout=timeout,
        )


def _substantive(group: str, tool: NormalizedReport, oracle: NormalizedReport) -> bool:
    if group == "disposals":
        return bool(tool.disposals or oracle.disposals)
    if group == "matches":
        return any(
            disposal.matches
            for report in (tool, oracle)
            for disposal in report.disposals.values()
        )
    if group == "holdings":
        return bool(tool.holdings or oracle.holdings)
    if group == "income":
        return any(
            year.get(key, Decimal(0)) != 0
            for report in (tool, oracle)
            for year in report.years.values()
            for key in ("dividend_income", "dividend_tax_paid")
        )
    return False


def _finding_group(finding: Finding) -> str:
    if "/matches/" in finding.field:
        return "matches"
    if finding.field.startswith("/holdings/"):
        return "holdings"
    if "dividend_" in finding.field or "/income" in finding.field:
        return "income"
    return "disposals"


def _finish_counts(case: CaseResult, context: RunContext) -> None:
    tool = case.reports.get("cgt-tool")
    for name in context.oracles:
        oracle = case.reports.get(name)
        counts = {group: Counts(attempted=1) for group in CHECK_GROUPS}
        case.checks[name] = counts
        capabilities = case.capabilities.get(name)
        failures = [
            item
            for item in case.findings
            if item.oracle.name == name and item.kind in ("error", "oracle_rejected")
        ]
        for group, count in counts.items():
            if capabilities is not None and group not in capabilities.compared:
                count.unsupported = 1
            elif failures or tool is None or oracle is None:
                count.errors = 1
            elif _substantive(group, tool, oracle):
                count.completed = 1
        for finding in case.findings:
            if finding.oracle.name != name:
                continue
            count = counts[_finding_group(finding)]
            if finding.kind == "expected_difference":
                count.expected += 1
            elif finding.kind in (
                "difference",
                "oracle_rejected",
                "error",
                "stale_expectation",
            ):
                count.unexpected += 1


def replay_command(bundle: Path, context: RunContext) -> str:
    argv = [
        sys.executable,
        str(REPO / "scripts/cross-validate.py"),
        "--replay",
        str(bundle),
        "--oracles",
        *context.oracles,
    ]
    if "cgtcalc" in context.oracles:
        argv.extend(("--swift-oracle", context.oracles["cgtcalc"][0]))
    return shlex.join(argv)


def persist_case(case: CaseResult, data: bytes, context: RunContext) -> None:
    base = context.artifacts / "cases" / case.input_sha256
    base.mkdir(parents=True, exist_ok=True)
    input_path = base / "input.cgt"
    if input_path.exists() and input_path.read_bytes() != data:
        raise ValidationError(f"Conflicting saved input at {input_path}")
    input_path.write_bytes(data)
    manifest: dict[str, object] = {
        "schema_version": 1,
        "input_sha256": case.input_sha256,
        "fixture": case.fixture,
        "metadata": case.metadata,
        "oracle_versions": {name: ORACLE_VERSIONS[name] for name in context.oracles},
        "swift_oracle": context.oracles["cgtcalc"][0]
        if "cgtcalc" in context.oracles
        else None,
    }
    case.bundle_path = str(base)
    case.replay_command = None
    record = {
        "case": json_value(case),
        "run": dict(context.provenance),
        "manifest": manifest,
    }
    record_hash = sha256(
        json.dumps(json_value(record), sort_keys=True, allow_nan=False).encode("utf-8")
    )
    record_dir = base / "records" / record_hash
    record_dir.mkdir(parents=True, exist_ok=True)
    case.bundle_path = str(record_dir)
    case.replay_command = replay_command(record_dir, context)
    manifest["replay"] = case.replay_command
    manifest_path = base / "case.json"
    if manifest_path.exists():
        existing = decode_json(manifest_path.read_text(encoding="utf-8"))
        if (
            not isinstance(existing, dict)
            or existing.get("input_sha256") != case.input_sha256
        ):
            raise ValidationError(f"Conflicting saved case at {manifest_path}")
    else:
        write_json(manifest_path, manifest)
    # Each record remains independently replayable when the same input is
    # validated with a different oracle selection or bridge in another run.
    (record_dir / "input.cgt").write_bytes(data)
    write_json(record_dir / "case.json", manifest)
    write_json(
        record_dir / "result.json",
        {
            "case": json_value(case),
            "run": dict(context.provenance),
            "manifest": manifest,
        },
    )
    for name, converted in case.converted.items():
        (record_dir / f"{name}.input").write_text(converted, encoding="utf-8")
    for name, result in case.executions.items():
        (record_dir / f"{name}.stdout").write_text(result.stdout, encoding="utf-8")
        (record_dir / f"{name}.stderr").write_text(result.stderr, encoding="utf-8")


def _expected_map(
    metadata: Mapping[str, JsonValue], key: str
) -> dict[str, Decimal] | None:
    value = metadata.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValidationError(f"{key}: expected a decimal mapping")
    result: dict[str, Decimal] = {}
    for ticker, amount in value.items():
        if not isinstance(amount, str):
            raise ValidationError(f"{key}/{ticker}: expected a decimal string")
        try:
            number = Decimal(amount)
        except InvalidOperation as exc:
            raise ValidationError(f"{key}/{ticker}: invalid decimal amount") from exc
        if not number.is_finite():
            raise ValidationError(f"{key}/{ticker}: nonfinite expected amount")
        result[ticker] = number
    return result


def _expected_disposals(
    metadata: Mapping[str, JsonValue],
) -> dict[str, Mapping[str, Decimal]] | None:
    value = metadata.get("expected_disposals")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValidationError("expected_disposals: expected a mapping")
    return {key: _expected_map({"row": row}, "row") or {} for key, row in value.items()}


def check_metamorphic(
    case: CaseResult, transactions: Sequence[Transaction], context: RunContext
) -> None:
    tool = case.reports["cgt-tool"]
    # Same-day reorganizations can depend on the order in which they change
    # whole actual shares. Shuffle each such sequence as a unit.
    groups: list[list[Transaction]] = []
    reorganizations: dict[tuple[str, date], list[Transaction]] = {}
    for tx in transactions:
        if isinstance(tx, Reorganization):
            reorg_key = (tx.ticker, tx.date)
            if reorg_key in reorganizations:
                reorganizations[reorg_key].append(tx)
                continue
            reorganizations[reorg_key] = [tx]
            groups.append(reorganizations[reorg_key])
        else:
            groups.append([tx])
    random.Random(int(case.input_sha256, 16)).shuffle(groups)
    permuted = [tx for group in groups for tx in group]

    tickers = {tx.ticker for tx in transactions}
    candidates = (f"V{index}" for index in itertools.count())
    fresh_tickers = (ticker for ticker in candidates if ticker not in tickers)
    renaming = {ticker: next(fresh_tickers) for ticker in sorted(tickers)}
    renamed = [replace(tx, ticker=renaming[tx.ticker]) for tx in transactions]
    variants: tuple[
        tuple[str, Sequence[Transaction], Mapping[str, str] | None], ...
    ] = (
        ("permutation", permuted, None),
        ("ticker-renaming", renamed, {new: old for old, new in renaming.items()}),
    )
    for name, variant, inverse in variants:
        text = render_transactions(variant)
        case.converted[f"transform-{name}"] = text
        with TemporaryDirectory(prefix="cgt-transform-") as directory:
            path = Path(directory) / f"{name}.cgt"
            path.write_text(text, encoding="utf-8")
            result = isolated_process(
                [*context.command, "report", str(path), "--format", "json"]
            )
        case.executions[f"transform-{name}"] = result
        identity = OracleIdentity(f"cgt-tool:{name}", "local")
        try:
            transformed = decode_tool_report(
                decode_json(result.require_success()), identity, case.input_sha256
            )
            if inverse is not None:
                transformed = semantic_transform_report(transformed, inverse)
            case.findings.extend(
                item
                for item in compare_reports(tool, transformed)
                if item.kind != "unsupported"
            )
            case.findings.extend(validate_invariants(transformed))
            for period in tool.years.keys() | transformed.years.keys():
                old, new = tool.years.get(period), transformed.years.get(period)
                if old is None or new is None:
                    continue
                for key in ("exempt_amount", "taxable_gain"):
                    if old[key] != new[key]:
                        case.findings.append(
                            Finding(
                                case.input_sha256,
                                identity,
                                "difference",
                                f"/years/{period.replace('/', '~1')}/{key}",
                                json_value(old[key]),
                                json_value(new[key]),
                                reason="Metamorphic transformation changed annual policy values",
                            )
                        )
            if tool.warnings != transformed.warnings:
                case.findings.append(
                    Finding(
                        case.input_sha256,
                        identity,
                        "difference",
                        "/warnings",
                        json_value(tool.warnings),
                        json_value(transformed.warnings),
                        reason="Metamorphic transformation changed report warnings",
                    )
                )
        except ValidationError as exc:
            case.findings.append(execution_finding(case, identity.name, str(exc)))


def validate_case(
    path: Path,
    context: RunContext,
    *,
    metadata: Mapping[str, JsonValue] | None = None,
    expected_transactions: Sequence[Transaction] | None = None,
    fixture: str | None = None,
) -> CaseResult:
    path = path.resolve()
    case = CaseResult(
        str(path),
        fixture or _fixture_name(path),
        sha256(b""),
        metadata=dict(metadata or {}),
    )
    data = b""
    try:
        data = path.read_bytes()
        case.input_sha256 = sha256(data)
        transactions = parse_transactions(path, context.command)
        case.canonical_transactions = transactions
        if expected_transactions is None and "typed_transactions" in case.metadata:
            expected_transactions = decode_transactions(
                case.metadata["typed_transactions"]
            )
        if expected_transactions is not None and [
            transaction_wire(tx) for tx in transactions
        ] != [transaction_wire(tx) for tx in expected_transactions]:
            case.findings.append(
                Finding(
                    case.input_sha256,
                    OracleIdentity("cgt-tool", "local"),
                    "difference",
                    "/transactions",
                    json_value(transactions),
                    json_value(expected_transactions),
                    reason="Canonical parser disagrees with generated typed records",
                )
            )
        result = isolated_process(
            [*context.command, "report", str(path), "--format", "json"]
        )
        case.executions["cgt-tool"] = result
        tool = replace(
            decode_tool_report(decode_json(result.require_success())),
            input_sha256=case.input_sha256,
        )
        case.reports["cgt-tool"] = tool
        case.findings.extend(validate_invariants(tool))
        frozen_rates = load_rates(context.rates_file)
        rates_for_dates(transactions, frozen_rates)
        case.findings.extend(
            check_inputs(
                tool,
                expected_transactions
                if expected_transactions is not None
                else transactions,
                frozen_rates,
                expected_quantities=_expected_map(case.metadata, "expected_quantities"),
                expected_costs=_expected_map(case.metadata, "expected_costs"),
                expected_disposals=_expected_disposals(case.metadata),
            )
        )
        check_metamorphic(case, transactions, context)
        for name, command in context.oracles.items():
            issues = capability_issues(name, transactions)
            case.metadata[f"{name}_conversion_issues"] = json_value(issues)
            fatal = [issue for issue in issues if issue.fatal]
            if fatal:
                reason = "; ".join(
                    f"transaction {issue.index} {issue.action}: {issue.reason}"
                    for issue in fatal
                )
                case.capabilities[name] = Capabilities(
                    frozenset(), {group: reason for group in CHECK_GROUPS}
                )
                for group in CHECK_GROUPS:
                    case.findings.append(
                        Finding(
                            case.input_sha256,
                            _identity(name),
                            "unsupported",
                            f"/capabilities/{group}",
                            None,
                            None,
                            reason=reason,
                        )
                    )
                continue
            if name == "cgtcalc":
                converted = render_cgtcalc(transactions).text
                request = json.dumps({"input": converted})
            else:
                converted = json.dumps(
                    [transaction_wire(tx) for tx in transactions], indent=2
                )
                request = json.dumps(
                    {
                        "transactions": [transaction_wire(tx) for tx in transactions],
                        "rates_file": str(context.rates_file),
                    }
                )
            case.converted[name] = converted
            try:
                output = isolated_process(
                    command,
                    input_text=request,
                    timeout=60 if name == "cgtcalc" else 120,
                )
                case.executions[name] = output
                oracle = decode_oracle_report(
                    decode_json(output.require_success()),
                    _identity(name),
                    case.input_sha256,
                    transactions=transactions,
                )
                case.reports[name] = oracle
                case.capabilities[name] = oracle.capabilities
                case.findings.extend(compare_reports(tool, oracle))
            except OracleRejected as exc:
                case.findings.append(
                    execution_finding(case, name, str(exc), rejected=exc)
                )
            except (ValidationError, OSError) as exc:
                case.findings.append(execution_finding(case, name, str(exc)))
    except (ValidationError, OSError, UnicodeError) as exc:
        case.findings.append(execution_finding(case, "cgt-tool", str(exc)))
    case.findings = list(
        apply_expectations(
            case.findings,
            context.expectations,
            fixture=case.fixture,
            input_sha256=case.input_sha256,
            selected_oracles={name: ORACLE_VERSIONS[name] for name in context.oracles},
        )
    )
    _finish_counts(case, context)
    failing = any(
        item.kind in ("difference", "oracle_rejected", "error", "stale_expectation")
        for item in case.findings
    )
    case.outcome = (
        "FAIL"
        if failing
        else "PASS WITH COVERAGE GAPS"
        if any(item.kind == "unsupported" for item in case.findings)
        else "PASS"
    )
    if not any(
        count.completed for groups in case.checks.values() for count in groups.values()
    ):
        print(f"NO INDEPENDENT COMPARISON: {case.label}")
    if case.findings:
        try:
            persist_case(case, data, context)
        except (OSError, ValidationError) as exc:
            case.findings.append(
                execution_finding(
                    case, "harness", f"Cannot persist required case evidence: {exc}"
                )
            )
            case.outcome = "FAIL"
    return case


def summarize(
    cases: Sequence[CaseResult], names: Sequence[str]
) -> dict[str, dict[str, Counts]]:
    summary = {name: {group: Counts() for group in CHECK_GROUPS} for name in names}
    for case in cases:
        for name, groups in case.checks.items():
            for group, counts in groups.items():
                total = summary[name][group]
                for item in fields(Counts):
                    setattr(
                        total,
                        item.name,
                        getattr(total, item.name) + getattr(counts, item.name),
                    )
    return summary


def _provenance(
    command: Sequence[str],
    oracles: Mapping[str, Sequence[str]],
    rates_file: Path,
    expectations_file: Path | None = None,
) -> dict[str, JsonValue]:
    sources = sorted((REPO / "scripts/cross_validation").glob("*.py")) + sorted(
        (REPO / "scripts/adapters").glob("*.py")
    )
    source_hash = sha256(
        b"".join(
            path.relative_to(REPO).as_posix().encode() + b"\0" + path.read_bytes()
            for path in sources
        )
    )
    return {
        "python": platform.python_version(),
        "rust": run_process(["rustc", "--version"]).stdout.strip(),
        "swift": run_process(["swift", "--version"]).stdout.strip(),
        "tool_command": list(command),
        "tool_binary_sha256": _file_hash(Path(command[0])),
        "source_sha256": source_hash,
        "cargo_lock_sha256": _file_hash(REPO / "Cargo.lock"),
        "uv_lock_sha256": _file_hash(REPO / "uv.lock"),
        "fx_snapshot_sha256": _file_hash(rates_file),
        "expectations_sha256": _file_hash(
            expectations_file or REPO / "tests/reference/expected-discrepancies.json"
        ),
        "oracles": {
            name: {
                "version": ORACLE_VERSIONS[name],
                "command": list(argv),
                "binary_sha256": _file_hash(Path(argv[0])),
            }
            for name, argv in oracles.items()
        },
    }


def _preflight(oracles: Mapping[str, Sequence[str]]) -> None:
    for name, command in oracles.items():
        result = isolated_process([*command, "--identity"], timeout=60)
        decode_oracle_report(decode_json(result.require_success()), _identity(name))


def _replay(path: Path) -> ReplayInput:
    manifest = decode_json((path / "case.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValidationError("Replay manifest must be a schema_version 1 object")
    versions = manifest.get("oracle_versions")
    if (
        not isinstance(versions, dict)
        or not versions
        or any(
            not isinstance(version, str) or version != ORACLE_VERSIONS.get(name)
            for name, version in versions.items()
        )
    ):
        raise ValidationError("Replay pinned adapter identities differ")
    input_path = path / "input.cgt"
    if manifest.get("input_sha256") != _file_hash(input_path):
        raise ValidationError("Replay input SHA-256 mismatch")
    metadata = manifest.get("metadata")
    fixture = manifest.get("fixture")
    swift = manifest.get("swift_oracle")
    if not isinstance(metadata, dict) or not isinstance(fixture, str):
        raise ValidationError("Invalid replay metadata/fixture")
    if swift is not None and (
        not isinstance(swift, str) or not Path(swift).is_absolute()
    ):
        raise ValidationError("Replay Swift bridge must be an absolute path")
    return ReplayInput(
        input_path,
        cast(dict[str, JsonValue], metadata),
        fixture,
        tuple(versions),
        Path(swift) if isinstance(swift, str) else None,
    )


def validate_generated(
    generated: GeneratedCase, context: RunContext, *, companion_of: str | None = None
) -> list[CaseResult]:
    data = generated.text.encode("utf-8")
    digest = sha256(data)
    path = context.artifacts / "generated" / f"{digest}.cgt"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() != data:
        raise ValidationError(f"Conflicting generated input at {path}")
    path.write_bytes(data)
    metadata: dict[str, JsonValue] = {
        "seed": generated.seed,
        "index": generated.index,
        "generator_version": generated.version,
        "family": generated.family,
        "cycle": generated.index // 16,
        "typed_transactions": [transaction_wire(tx) for tx in generated.transactions],
        "expected_quantities": json_value(generated.expected_quantities),
        "expected_costs": json_value(generated.expected_costs),
        "expected_disposals": json_value(generated.expected_disposals),
    }
    if companion_of is not None:
        metadata["companion_of"] = companion_of
    result = validate_case(
        path,
        context,
        metadata=metadata,
        expected_transactions=generated.transactions,
        fixture=f"generated/v{generated.version}/{generated.seed}/{generated.index}/{generated.family}",
    )
    results = [result]
    for companion in generated.companions:
        results.extend(validate_generated(companion, context, companion_of=digest))
    return results


def _motif_completed(case: CaseResult, name: str, family: str) -> bool:
    group = "income" if family == "cash_income" else "disposals"
    if not case.checks[name][group].completed:
        return False
    tool, oracle = case.reports.get("cgt-tool"), case.reports.get(name)
    if tool is None or oracle is None:
        return False
    if family == "cash_income":
        return "2021/22" in tool.years and "2021/22" in oracle.years
    motif_tickers = {tx.ticker for tx in case.canonical_transactions} - {
        "R0",
        "R1",
        "R2",
    }
    return any(
        key in oracle.disposals and row.ticker in motif_tickers
        for key, row in tool.disposals.items()
    )


def check_generated_coverage(
    cases: Sequence[CaseResult],
    names: Sequence[str],
    cycles: Sequence[tuple[int, int]] = (),
) -> tuple[list[dict[str, JsonValue]], list[str]]:
    coverage: list[dict[str, JsonValue]] = []
    errors: list[str] = []
    for seed, cycle in cycles:
        for family in FAMILY_NAMES:
            selected = [
                case
                for case in cases
                if case.metadata.get("seed") == seed
                and case.metadata.get("cycle") == cycle
                and case.metadata.get("family") == family
                and "companion_of" not in case.metadata
            ]
            required_group = "income" if family == "cash_income" else "disposals"
            for name in names:
                entry: dict[str, JsonValue] = {
                    "seed": seed,
                    "cycle": cycle,
                    "family": family,
                    "oracle": name,
                }
                if not selected:
                    entry.update(
                        outcome="error", reason="Generated family was not executed"
                    )
                elif all(
                    name in case.capabilities
                    and required_group not in case.capabilities[name].compared
                    for case in selected
                ):
                    entry.update(
                        outcome="unsupported",
                        reason="; ".join(
                            sorted(
                                {
                                    reason
                                    for case in selected
                                    for reason in (
                                        case.capabilities[name].unavailable[
                                            required_group
                                        ],
                                    )
                                }
                            )
                        ),
                    )
                elif any(
                    _motif_completed(case, name, family)
                    and not any(
                        item.oracle.name == name
                        and item.kind in ("error", "oracle_rejected")
                        for item in case.findings
                    )
                    for case in selected
                ):
                    entry.update(
                        outcome="completed",
                        reason="Substantive applicable comparison completed",
                    )
                else:
                    entry.update(
                        outcome="error",
                        reason="No completed non-error applicable external comparison",
                    )
                if entry["outcome"] == "error":
                    errors.append(
                        f"Generated coverage: seed={seed} cycle={cycle} {family}/{name}: {entry['reason']}"
                    )
                coverage.append(entry)
    return coverage, errors


def print_case(case: CaseResult) -> None:
    print(f"{case.outcome}: {case.label} [{case.input_sha256}]")
    for item in case.findings:
        values = (
            f" tool={item.tool_value!r}, oracle={item.oracle_value!r}"
            if item.tool_value is not None or item.oracle_value is not None
            else ""
        )
        delta = f" delta={item.delta}" if item.delta is not None else ""
        expected = f" expectation={item.expectation_id}" if item.expectation_id else ""
        print(
            f"  {item.kind} ({item.oracle.name}@{item.oracle.version}) {item.field}:{values}{delta}{expected} {item.reason}"
        )
    if case.replay_command:
        print(f"  Replay: {case.replay_command}")


def _summary_text(summary: Mapping[str, Mapping[str, Counts]], outcome: str) -> str:
    lines = [
        f"## Validation: {outcome}",
        "",
        "| Oracle | Field group | Attempted | Completed | Unsupported | Errors | Expected | Unexpected |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, groups in summary.items():
        for group, count in groups.items():
            lines.append(
                f"| {name} | {group} | {count.attempted} | {count.completed} | {count.unsupported} | {count.errors} | {count.expected} | {count.unexpected} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--artifacts", type=Path, default=REPO / "target/validation")
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--expectations",
        type=Path,
        default=REPO / "tests/reference/expected-discrepancies.json",
    )
    parser.add_argument(
        "--oracles",
        nargs="+",
        choices=tuple(ORACLE_VERSIONS),
        default=None,
    )
    parser.add_argument("--swift-oracle", type=Path)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--generate", type=int)
    parser.add_argument("--seed", type=int, action="append")
    parser.add_argument("--case-index", type=int)
    args = parser.parse_args(argv)
    if args.generate is not None and args.generate <= 0:
        parser.error("--generate must be positive")
    if args.replay and (
        args.files
        or args.generate is not None
        or args.seed
        or args.case_index is not None
    ):
        parser.error("--replay is mutually exclusive with files and generation")
    if args.seed and args.generate is None:
        parser.error("--seed requires --generate")
    seeds = args.seed or [2119]
    if args.case_index is not None and (
        args.case_index < 0 or args.generate != 1 or len(seeds) != 1
    ):
        parser.error(
            "--case-index requires one seed, --generate 1, and a nonnegative index"
        )
    if not args.files and args.replay is None and args.generate is None:
        parser.error("Supply input files, --generate, or --replay")
    artifacts = args.artifacts.resolve()
    output_path = args.json.resolve() if args.json else artifacts / "results.json"
    names = list(dict.fromkeys(args.oracles or ORACLE_VERSIONS))
    cases: list[CaseResult] = []
    errors: list[str] = []
    provenance: dict[str, JsonValue] = {}
    try:
        artifacts.mkdir(parents=True, exist_ok=True)
        replay = _replay(args.replay.resolve()) if args.replay else None
        if replay is not None:
            if args.oracles is not None and set(args.oracles) != set(replay.oracles):
                raise ValidationError(
                    "Replay --oracles must match the saved oracle selection"
                )
            names = list(replay.oracles)
        swift_path = (
            args.swift_oracle.resolve()
            if args.swift_oracle
            else replay.swift_oracle
            if replay
            else None
        )
        command = resolve_cgt_tool()
        oracles = {name: tuple(oracle_command(name, swift_path)) for name in names}
        rates_file = (REPO / "tests/reference/hmrc-monthly.csv").resolve()
        provenance = _provenance(
            command, oracles, rates_file, args.expectations.resolve()
        )
        expectations = load_expectations(args.expectations.resolve())
        _preflight(oracles)
        context = RunContext(
            tuple(command), oracles, expectations, artifacts, rates_file, provenance
        )
        if replay is not None:
            cases.append(
                validate_case(
                    replay.path,
                    context,
                    metadata=replay.metadata,
                    fixture=replay.fixture,
                )
            )
        else:
            for path in args.files:
                cases.append(validate_case(path.resolve(), context))
            if args.generate is not None:
                for seed in seeds:
                    for offset in range(args.generate):
                        index = (
                            args.case_index if args.case_index is not None else offset
                        )
                        try:
                            generated = generate_case(seed, index)
                            cases.extend(validate_generated(generated, context))
                        except (ValidationError, OSError) as exc:
                            errors.append(f"Generator seed={seed} index={index}: {exc}")
        for case in cases:
            print_case(case)
    except (OSError, ValidationError, UnicodeError) as exc:
        errors.append(str(exc))
        print(f"ERROR: {exc}", file=sys.stderr)
    summary = summarize(cases, names)
    cycles = (
        [(seed, cycle) for seed in seeds for cycle in range((args.generate or 0) // 16)]
        if args.case_index is None
        else []
    )
    generated_coverage, coverage_errors = check_generated_coverage(cases, names, cycles)
    errors.extend(coverage_errors)
    requested_families = sorted(
        {str(case.metadata["family"]) for case in cases if "family" in case.metadata}
    )
    not_requested = (
        sorted(set(FAMILY_NAMES) - set(requested_families)) if args.generate else []
    )
    if not_requested:
        print(f"Generated families not requested: {', '.join(not_requested)}")
    for name, groups in summary.items():
        if not any(count.completed for count in groups.values()):
            errors.append(f"{name}: zero substantive independent coverage")
    failed = bool(errors) or any(case.outcome == "FAIL" for case in cases)
    gaps = any(case.outcome == "PASS WITH COVERAGE GAPS" for case in cases)
    outcome = "FAIL" if failed else "PASS WITH COVERAGE GAPS" if gaps else "PASS"
    report = {
        "schema_version": 1,
        "run": provenance,
        "cases": cases,
        "summary": summary,
        "errors": errors,
        "generated_coverage": generated_coverage,
        "families_not_requested": not_requested,
        "outcome": outcome,
    }
    try:
        write_json(
            artifacts / "manifest.json",
            {
                "schema_version": 1,
                "run": provenance,
                "inputs": [
                    {
                        "label": case.label,
                        "input_sha256": case.input_sha256,
                        "metadata": case.metadata,
                    }
                    for case in cases
                ],
            },
        )
        write_json(output_path, report)
        if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(step_summary).open("a", encoding="utf-8") as stream:
                stream.write(_summary_text(summary, outcome))
    except (OSError, ValidationError) as exc:
        print(f"ERROR writing required run evidence: {exc}", file=sys.stderr)
        return 1
    print(_summary_text(summary, outcome))
    for error in errors:
        print(f"ERROR: {error}")
    print(f"Results: {output_path}")
    return 1 if failed else 0
