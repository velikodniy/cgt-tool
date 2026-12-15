#!/usr/bin/env python3
"""Convert cgt-tool DSL to GBP cgtcalc input, reporting every capability gap."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from cross_validation.conversion import render_cgtcalc
from cross_validation.models import ValidationError
from cross_validation.process import resolve_cgt_tool
from cross_validation.transactions import parse_transactions


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="cgt-tool DSL input file")
    args = parser.parse_args(argv)
    try:
        input_path = args.input.resolve()
        command = resolve_cgt_tool()
        result = render_cgtcalc(parse_transactions(input_path, command))
    except (ValidationError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    for issue in result.issues:
        label = "Unsupported" if issue.fatal else "Omitted"
        print(
            f"{label}: transaction {issue.index} {issue.action} "
            f"[{issue.group}]: {issue.reason}",
            file=sys.stderr,
        )
    if not result.supported:
        return 1
    sys.stdout.write(result.text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
