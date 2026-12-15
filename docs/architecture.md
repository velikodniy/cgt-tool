# Architecture

This document explains the module boundaries and calculation pipeline for contributors.
The core library performs no file or network IO, so the CLI and WebAssembly bindings use the same engine.
The engine plans share matches before it calculates their costs.

Related documents: [behavioral specification](spec.md) and [tax rules](tax-rules.md).

## Crate boundaries

```mermaid
graph TD
    cgt-cli --> cgt
    cgt-cli --> cgt-pdf
    cgt-cli --> cgt-converter
    cgt-pdf --> cgt
    cgt-converter --> cgt
    cgt-wasm --> cgt
```

| Crate                                                 | Responsibility                                                                                                                                            |
| ----------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [`cgt`](../crates/cgt/src/lib.rs)                     | Money, foreign exchange, transaction parsing and serialization, validation, matching, the report model, shared display preparation, and plain-text output |
| [`cgt-cli`](../crates/cgt-cli/src/main.rs)            | File IO, configuration discovery, command handling, and output selection for `cgt-tool`                                                                   |
| [`cgt-converter`](../crates/cgt-converter/src/lib.rs) | Schwab exports to transaction text, with strings as input and output                                                                                      |
| [`cgt-pdf`](../crates/cgt-pdf/src/lib.rs)             | PDF output through embedded Typst and bundled fonts                                                                                                       |
| [`cgt-wasm`](../crates/cgt-wasm/src/lib.rs)           | Browser and Node.js bindings for the engine                                                                                                               |

Foreign exchange rates come from `hmrc-rates` at build time.
Library callers supply transaction data and configuration directly.
Keeping Typst in `cgt-pdf` excludes its engine and fonts from WebAssembly builds.

## Calculation pipeline

A match leg is a portion of a disposal assigned to one matching rule.
The pipeline separates share quantities from monetary values.
Each stage completes before the next stage starts:

1. The [parser](../crates/cgt/src/dsl/parse.rs) turns transaction text into typed records with source locations.
2. The [validator](../crates/cgt/src/validate.rs) rejects invalid fields and conflicts between records.
3. [Normalization](../crates/cgt/src/engine/normalize.rs) converts money to GBP and groups trades by date, ticker, and action.
4. The [planner](../crates/cgt/src/engine/plan.rs) assigns quantities to Same Day, Bed & Breakfast, and Section 104 matches.
5. [Valuation](../crates/cgt/src/engine/value.rs) assigns acquisition costs and the Section 104 cost at each disposal date.
6. [Report assembly](../crates/cgt/src/engine/report.rs) groups disposals and income by tax year and applies exemptions.

The planner scans events chronologically and looks ahead for acquisitions within 30 days.
It reserves quantities for Same Day matches before allocating shares to earlier disposals.
The plan identifies the normalized acquisition for each Same Day and Bed & Breakfast leg.
Indexes by ticker and by sale date support these lookups, with storage proportional to the event count.

The planner uses exact fractions for quantities and split ratios.
It tracks actual shares separately from the Section 104 tax pool.
Every sale reduces actual shares, including a sale whose tax cost comes from a later acquisition.
Conversion to public decimal values returns an error for unsupported magnitudes or share precision.

Valuation replays events chronologically.
Same Day and Bed & Breakfast legs use the acquisition identifiers from the plan to allocate their costs.
Section 104 legs use the pool cost at the disposal date.
Later capital returns and accumulation dividends adjust the carried-forward pool without changing earlier disposal costs.

Each acquisition and pool retains its unallocated quantity and cost.
Partial allocations receive a proportional amount, and the final allocation receives the complete remainder.
The same method allocates disposal proceeds and fees without losing residual amounts through rounded unit prices.

## Shared input and output models

One validator serves transaction construction, JSON deserialization, explicit validation, and calculation.
Rules for one record remain separate from conflicts between records.
The [grammar](../crates/cgt/src/dsl/grammar.pest) and [serializer](../crates/cgt/src/dsl/serialize.rs) define the transaction text format.

The converter retains signed amounts and source records until it reconciles corrections, cancellations, and withholding.
Award lookup retains all candidates and rejects ambiguous matches.
Resolved records use core transaction types and the core serializer.
Conversion does not read the clock, so identical inputs produce identical output.

Calculation JSON serializes [`TaxReport`](../crates/cgt/src/report.rs).
The model retains precise match values, and each disposal rounds its complete cost and gain once.
Serializers distinguish monetary totals from exact quantities and holding costs.

The [display module](../crates/cgt/src/report_display.rs) prepares one immutable document for plain text, PDF, and the browser.
It reuses disposal rounding and exact-ratio formatting to resolve amounts, unit costs, fees, dates, ordering, relevant sections, and notes.
Preparation returns an arithmetic error for unsupported values in reports that callers construct directly.
Exact sum and difference comparisons reject decimal operations that silently discard fractional digits.
Native renderers accept the prepared document and arrange their layouts.
The WASM `calculate_display` function serializes that document for the browser report action.
The separate `calculate_tax` function retains calculation JSON for the JSON view.
The specification defines the [public fields and rounding rules](spec.md#reports).

Library callers prepare the display once before choosing a renderer:

```rust
fn render_outputs(
    report: &cgt::TaxReport,
) -> Result<(String, Vec<u8>), Box<dyn std::error::Error>> {
    let display = cgt::report_display::prepare(report)?;
    let text = cgt::plain::render(&display);
    let pdf = cgt_pdf::render(&display)?;
    Ok((text, pdf))
}
```

## Testing and cross-validation

Golden files store expected output for fixed transaction inputs.
Tests compare parsed JSON values with [`tests/json/`](../tests/json/) and compare plain text byte-for-byte with [`tests/plain/`](../tests/plain/).
Additional tests cover input validation, exact arithmetic, PDF text, browser formatting, and WebAssembly behavior.
The specification links [representative inputs and focused tests](spec.md#test-references).

Never remove or modify tests without proving that their expectations are incorrect.
Derive each changed numerical expectation independently from its source transactions and the applicable tax rules.
A passing suite proves agreement with its expectations, not their independent correctness.

[`scripts/cross-validate.py`](../scripts/cross-validate.py) compares disposal money,
matching quantities and acquisition dates, annual totals, final holdings, and supported
cash income against pinned `cgt-calc` and `cgtcalc` adapters.
The function-oriented [`cross_validation`](../scripts/cross_validation/) package
separates typed schemas, captured processes, conversions, oracle translation,
comparison policy, generation, and reporting. The harness itself uses only the
Python standard library; oracle and quality-tool dependencies are locked separately.

Money is compared exactly after whole-disposal penny rounding, with no error
allowance. Quantities are compared exactly. The Swift adapter first converts
derived match and holding quantities to the public Rust decimal representation.
Splits, consolidations, and prorating purchases across lots can all produce
more digits than that representation supports. The adapter rounds cumulative
match quantities in matching order, then subtracts consecutive endpoints
without merging rules or acquisition dates. It rejects a nonzero quantity that
would round to zero.
Subpenny holding-cost differences remain visible as
`precision_only`; individual displayed-leg money is not an independent oracle field.
Exemptions and taxable gain are checked internally; external allowance and
carried-loss policies are explicitly listed as unavailable `tax_policy` comparisons.
Missing fields, missing years, malformed results, execution failures, and identity
drift fail closed. One calculator agreeing cannot override another disagreeing.
The pinned Python calculator cannot use trades dated before 1 January 2010.
It also cannot combine cash dividends in different currencies for the same ticker and date.

Every capability gap and discrepancy appears in text and JSON. An explicitly
unsupported history is not a completed comparison. Each selected oracle must
complete substantive checks; incomplete coverage is labeled `PASS WITH COVERAGE GAPS`.
Completed checks record observations compared on both sides, not just data present
in either report. The annual totals and cash income checks have separate coverage.
The only accepted discrepancies are exact, reviewed entries in
[`expected-discrepancies.json`](../tests/reference/expected-discrepancies.json),
bound to input hash, oracle revision, field, kind, and both values. Changed or
disappeared selected expectations fail. There are no basename or feature exemptions.

Seeded generated histories combine random valid trades with sixteen matching,
tax-year, rounding, income, corporate-action, and FX boundary families. Independent
input/report invariants, input permutation, and bijective ticker renaming also
check fixtures and generated histories. Generated files stay outside golden fixtures.
Permutation preserves the order of reorganizations for the same ticker and date.
Ticker renaming uses new identities disjoint from the original tickers and rejects
any ticker in the transformed report that is not one of those new identities.

Generated Same Day and Bed & Breakfast value-event cases include a pool sale after
the matched disposal and before the distribution. The randomized comparison still
checks both sales and the remaining pool. The weekly run also checks the
[four original seed 2119 histories](../tests/reference/value-event-diagnostics/)
separately against Swift. Only their exact reviewed discrepancies are accepted.

FX validation uses the committed monthly snapshot and provenance in
[`tests/reference/`](../tests/reference/); calculations cannot fetch live rates.

Runs retain complete JSON results and content-addressed replay bundles beneath
`target/validation` by default. Bundles contain financial inputs: keep local-user
artifacts private. CI inputs are repository fixtures and generated histories only.
Use `--replay <bundle-directory>` to rerun saved bytes without regeneration.
Replay restores the saved oracle selection before executable discovery, so a
Python-only bundle does not require Swift. Each result record preserves its own
selected pinned identities and resolved Swift bridge path; validating identical
input with another configuration cannot change an earlier record's replay.
Printed replay commands quote paths and select that record explicitly.

`CGT_TOOL_BIN` selects the binary under test. Otherwise, the newest repository-local
debug/release binary is selected, with a Cargo build fallback resolved before
isolating calculation HOME and working directories. `CGT_SWIFT_ORACLE_BIN` or
`--swift-oracle` selects a bridge whose reported pinned identity is still verified.
The runner reads the expected Swift revision from
[`Package.resolved`](../scripts/adapters/swift/Package.resolved).
`--oracles cgt-calc` explicitly selects only Python; both oracles are required by default.
The [cross-validation workflow](../.github/workflows/cross-validate.yml) contains
the pinned build, smoke, generated-history, and artifact commands.
PR/main/release validation uses seeds 2119 and 51560 with 32 cases each; weekly
validation adds the run ID as a seed and uses 256 cases per seed. Failed runs retain
findings and replay artifacts for 14 days. Ordinary Python quality/unit jobs need
neither installed oracle nor Swift. Both native and WASM release builds depend on
cross-validation of the selected release ref; diagnostic artifacts are excluded
from release downloads.

[`equivalence.py`](../scripts/equivalence.py) separately compares old/new binaries
or sweeps checked-in JSON/plain goldens. Sweeps compare complete numeric/structural
keys and actual plain-output bytes, failing on any mismatch or missing evidence.
Historical field aliases and explicit diagnostic `--allow` buckets apply only to
old/new comparisons, never to external-oracle validation.
