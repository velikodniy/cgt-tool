#!/usr/bin/env python3
"""Exercise pinned real calculators against independently worked histories."""

import argparse
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from cross_validation.adapters import ORACLE_VERSIONS, oracle_command
from cross_validation.cli import (
    CaseResult,
    RunContext,
    _preflight,
    _provenance,
    print_case,
    summarize,
    validate_case,
    validate_generated,
    write_json,
)
from cross_validation.comparison import load_expectations
from cross_validation.generation import generate_case
from cross_validation.models import Trade, ValidationError
from cross_validation.process import REPO, resolve_cgt_tool

HISTORIES = {
    "fees": "2024-01-01 BUY CHECK 10 @ 10 FEES 1\n2024-06-01 SELL CHECK 4 @ 20 FEES 0.50\n",
    "bb30": "2024-01-01 BUY CHECK 10 @ 10\n2024-06-01 SELL CHECK 10 @ 20\n2024-07-01 BUY CHECK 10 @ 15\n",
    "bb31": "2024-01-01 BUY CHECK 10 @ 10\n2024-06-01 SELL CHECK 10 @ 20\n2024-07-02 BUY CHECK 10 @ 15\n",
    "rounding": "2024-01-01 BUY CHECK 1 @ 0.005\n2024-06-01 SELL CHECK 1 @ 0.01\n",
    "capital_return": "2024-01-01 BUY CHECK 10 @ 10\n2024-02-01 CAPRETURN CHECK 10 TOTAL 10 FEES 2\n2024-06-01 SELL CHECK 5 @ 20\n",
    "income": "2024-04-05 DIVIDEND CHECK TOTAL 10 TAX 2\n2024-04-06 DIVIDEND CHECK TOTAL 20 TAX 3\n",
}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationError(message)


def pennies(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def check_worked_case(name: str, case: CaseResult) -> None:
    required = (
        ("cgt-tool", "cgtcalc")
        if name == "capital_return"
        else ("cgt-tool", "cgt-calc")
        if name == "income"
        else ("cgt-tool", *ORACLE_VERSIONS)
    )
    for oracle in required:
        require(
            oracle in case.reports,
            f"{name}: missing required real report from {oracle}",
        )
        report = case.reports[oracle]
        if name == "income":
            for period, income, tax in (("2023/24", "10", "2"), ("2024/25", "20", "3")):
                require(
                    period in report.years,
                    f"{name}/{oracle}: missing income-only {period}",
                )
                require(
                    pennies(Decimal(report.years[period]["dividend_income"]))
                    == Decimal(income),
                    f"{name}/{oracle}: income differs for {period}",
                )
                require(
                    pennies(Decimal(report.years[period]["dividend_tax_paid"]))
                    == Decimal(tax),
                    f"{name}/{oracle}: tax differs for {period}",
                )
            continue
        require(
            len(report.disposals) == 1,
            f"{name}/{oracle}: expected one grouped disposal",
        )
        disposal = next(iter(report.disposals.values()))
        expected = {
            "fees": {
                "gross_proceeds": "80",
                "proceeds": "79.50",
                "allowable_cost": "40.40",
                "gain_or_loss": "39.10",
            },
            "bb30": {"allowable_cost": "150", "gain_or_loss": "50"},
            "bb31": {"allowable_cost": "100", "gain_or_loss": "100"},
            "rounding": {"allowable_cost": "0.01", "gain_or_loss": "0.01"},
            "capital_return": {"allowable_cost": "46", "gain_or_loss": "54"},
        }[name]
        for key, value in expected.items():
            require(
                pennies(getattr(disposal, key)) == Decimal(value),
                f"{name}/{oracle}: {key} expected {value}, got {getattr(disposal, key)}",
            )
        if name in ("bb30", "bb31"):
            rule = "BedAndBreakfast" if name == "bb30" else "Section104"
            require(
                sum(
                    (
                        match.quantity
                        for match in disposal.matches
                        if match.rule == rule
                    ),
                    Decimal(0),
                )
                == 10,
                f"{name}/{oracle}: wrong D+30/D+31 attribution",
            )
        if name == "rounding":
            if oracle == "cgt-tool":
                require(
                    disposal.rounding_adjustment == Decimal("0.01"),
                    "rounding: missing cgt-tool penny adjustment",
                )
        else:
            quantity, cost = {
                "fees": ("6", "60.60"),
                "bb30": ("10", "100"),
                "bb31": ("10", "150"),
                "capital_return": ("5", "46"),
            }[name]
            require(
                "CHECK" in report.holdings, f"{name}/{oracle}: missing final holding"
            )
            holding = report.holdings["CHECK"]
            require(
                holding.quantity == Decimal(quantity)
                and pennies(holding.total_cost) == Decimal(cost),
                f"{name}/{oracle}: wrong final pool",
            )
    if name == "capital_return":
        require(
            "cgt-calc" not in case.reports
            and bool(case.capabilities["cgt-calc"].unavailable),
            "capital return: Python must report unsupported, not a trade-only result",
        )
    if name == "income":
        require(
            "income" in case.capabilities["cgtcalc"].unavailable,
            "income: Swift must not fabricate an income match",
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--artifacts", type=Path, default=REPO / "target/validation-smoke"
    )
    args = parser.parse_args(argv)
    artifacts = args.artifacts.resolve()
    cases: list[CaseResult] = []
    errors: list[str] = []
    try:
        command = resolve_cgt_tool()
        oracles = {name: tuple(oracle_command(name)) for name in ORACLE_VERSIONS}
        rates_file = REPO / "tests/reference/hmrc-monthly.csv"
        provenance = _provenance(command, oracles, rates_file)
        context = RunContext(
            tuple(command),
            oracles,
            load_expectations(REPO / "tests/reference/expected-discrepancies.json"),
            artifacts,
            rates_file,
            provenance,
        )
        _preflight(oracles)
        with TemporaryDirectory(prefix="cgt-worked-smoke-") as directory:
            for name, text in HISTORIES.items():
                path = Path(directory) / f"{name}.cgt"
                path.write_text(text, encoding="utf-8")
                case = validate_case(path, context, fixture=f"smoke/{name}")
                cases.append(case)
                try:
                    check_worked_case(name, case)
                except ValidationError as exc:
                    errors.append(str(exc))
        fx_cases = validate_generated(generate_case(2119, 15), context)
        cases.extend(fx_cases)
        fx = fx_cases[0]
        require(
            fx.checks["cgt-calc"]["disposals"].completed > 0,
            "FX: required real Python comparison absent",
        )
        require(
            any(
                isinstance(tx, Trade) and tx.price.currency == "USD"
                for tx in fx.canonical_transactions
            ),
            "FX: original USD currency was erased",
        )
    except (OSError, ValidationError) as exc:
        errors.append(str(exc))
    for case in cases:
        print_case(case)
    failed = bool(errors) or any(case.outcome == "FAIL" for case in cases)
    write_json(
        artifacts / "results.json",
        {
            "schema_version": 1,
            "cases": cases,
            "errors": errors,
            "summary": summarize(cases, tuple(ORACLE_VERSIONS)),
            "outcome": "FAIL" if failed else "PASS WITH COVERAGE GAPS",
        },
    )
    for error in errors:
        print(f"ERROR: {error}")
    print(
        f"Real-calculator smoke: {'FAIL' if failed else 'PASS WITH COVERAGE GAPS'}; {artifacts / 'results.json'}"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
