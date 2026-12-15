# Capital Gains Tax Tool

A CLI tool to calculate UK Capital Gains Tax for share disposals using HMRC Same Day, Bed & Breakfast, and Section 104 matching rules.

The main idea is a small, line-based DSL that describes your transactions (buys, sells, dividends, splits) in a consistent format. You can write it by hand, or convert broker exports into this intermediate format and then generate CGT reports from it. Everything runs locally; your data is not uploaded anywhere.

> [!WARNING]
> I am not an accountant or tax lawyer, and I do not provide consultations. Use this tool at your own risk.

> [!IMPORTANT]
> This is a 0.x project. The CLI, DSL, and outputs may change even though the calculations are carefully tested.

## Installation

### Homebrew (macOS & Linux)

```bash
brew tap velikodniy/tap
brew install cgt-tool
cgt-tool --version
```

### Pre-built binaries

Download the latest release for your platform from [GitHub Releases](https://github.com/velikodniy/cgt-tool/releases).

```bash
chmod +x cgt-tool-*
./cgt-tool-linux-x86_64 --help
```

### Build from source

Requires [Rust](https://rustup.rs/) 1.85+ (2024 edition):

```bash
cargo install --path crates/cgt-cli
```

## Quick start

Convert broker data (optional):

```bash
cgt-tool convert schwab transactions.json --output transactions.cgt
```

Or write a small `.cgt` file:

```text
2024-04-01 BUY AAPL 100 @ 150.00 USD FEES 5.00 USD
2024-06-20 SELL AAPL 50 @ 180.00 USD
```

Generate a report:

```bash
cgt-tool report transactions.cgt
```

Sample output:

```text
Tax year    Gain     Proceeds   Allowance   Taxable
2024/2025   £1,200   £7,200     £3,000      £0

SELL 50 AAPL on 20/06/2024 - GAIN £1,200
  Section 104: 50 shares @ £120.00
  Proceeds: £7,200 | Cost: £6,000 | Gain: £1,200
```

Output formats: plain text (default), PDF (`--format pdf`), JSON (`--format json`).

You can pass multiple `.cgt` files if your broker limits export ranges (e.g., Schwab exports max 4 years):

```bash
cgt-tool report part1.cgt part2.cgt --format pdf --output report.pdf
```

## What you need

- Your transactions: broker exports (preferred) or a hand-written `.cgt` file
- Full history for each holding (you need the buys before the sells; partial exports can produce incorrect gains)
- Fees/commissions where applicable (they affect the gain)
- For foreign assets: currency codes (otherwise values are treated as GBP)

## CLI overview

- `report`: calculate gains/losses and produce plain text, PDF, or JSON
- `convert`: convert supported broker exports into the `.cgt` DSL
- `parse`: parse/normalize `.cgt` and print JSON (debugging and scripting)

Run `cgt-tool --help` or `cgt-tool <subcommand> --help` for all options.

## Input format (quick reference)

One transaction per line. Keywords are uppercase, placeholders are `<angle brackets>`, optional parts are `[square brackets]`.

Tickers start with an ASCII letter or digit. Later characters can also include `.`, `/`, `-`, and `_`. Tickers become uppercase, but punctuation remains significant. For example, `BRK/B` and `BRK.B` identify separate assets.

```text
# Comment
2025-04-01 BUY AAPL 100 @ 150.00 FEES 5.00
2025-05-01 SELL AAPL 50 @ 160.00 FEES 5.00
```

<details>
<summary>Input format details</summary>

```text
BUY/SELL:    <date> BUY|SELL <ticker> <quantity> @ <price> [<currency>] [FEES <amount> [<currency>]]
DIVIDEND:       <date> DIVIDEND <ticker> TOTAL <value> [<currency>] [TAX <amount> [<currency>]]
ACCUMULATION:   <date> ACCUMULATION <ticker> <quantity> TOTAL <value> [<currency>] [TAX <amount> [<currency>]]
CAPRETURN:      <date> CAPRETURN <ticker> <quantity> TOTAL <value> [<currency>] [FEES <amount> [<currency>]]
SPLIT:       <date> SPLIT|UNSPLIT <ticker> RATIO <ratio>
```

</details>

## Currency and FX rates

- GBP is the default currency. Add ISO 4217 codes after amounts to use foreign currencies.
- The tool uses HMRC monthly exchange rates for UK tax calculations.
- Rates are provided by the [`hmrc-rates`](https://crates.io/crates/hmrc-rates)
  crate, compiled in at build time. Dependabot opens pull requests for new
  `hmrc-rates` versions; the standard CI workflow verifies them before review.

FX rates source: [UK Trade Tariff Exchange Rates](https://www.trade-tariff.service.gov.uk/exchange_rates)

## Broker conversion details

### Charles Schwab

Transactions export (JSON):

- Accounts -> Transaction History
- Pick -> Brokerage Accounts in the main drop-down
- Click the download icon (top right) -> choose JSON

Awards export (for RSUs / FMV):

- Follow the steps above, but in the main drop-down choose -> Equity Awards Center

Convert to `.cgt`:

```bash
cgt-tool convert schwab transactions.json --output transactions.cgt
```

Schwab limits downloads to 4 years. If you need 5+ years, export multiple chunks, convert each, and report them together. The chunks must not overlap (otherwise you will duplicate transactions).

```bash
cgt-tool convert schwab schwab_2019_2022.json --output schwab_2019_2022.cgt
cgt-tool convert schwab schwab_2023_2026.json --output schwab_2023_2026.cgt
cgt-tool report schwab_2019_2022.cgt schwab_2023_2026.cgt
```

Supported transaction types:

- Buy/Sell transactions
- RSU vesting (Stock Plan Activity) with `--awards` Fair Market Value data
- Dividends (Cash Dividend, Qualified Dividend, Short/Long Term Cap Gain)
- Dividend tax withholding (NRA Tax Adj, NRA Withholding)
- Date formats: `MM/DD/YYYY` and `as of MM/DD/YYYY`

Unsupported/skipped:

- Wire transfers (Wire Sent/Received)
- Interest payments (Credit Interest)
- Stock splits (requires manual ratio entry)
- Other non-CGT-relevant transactions

Conversion examples:

```bash
# Basic conversion (transactions only)
cgt-tool convert schwab transactions.json

# With RSU vesting data (requires equity awards file)
cgt-tool convert schwab transactions.json --awards awards.json

# Save to file instead of stdout
cgt-tool convert schwab transactions.json --output output.cgt
```

## Troubleshooting

- If numbers look wrong, check currency: amounts without a currency code are treated as GBP.
- UK tax years run 6 April to 5 April; use `--year` if you want to focus on a specific year.
- If you are missing buys (only have recent exports), your gains may be wrong because the matching rules require earlier acquisitions.

## Advanced

Embedded defaults for CGT exemption amounts live in `crates/cgt/data/config.toml`.
Override locations: `./config.toml` or `~/.config/cgt-tool/config.toml`.

### Parse subcommand (debugging / scripting)

`parse` reads `.cgt` and prints normalized JSON. It is useful for sanity-checking your input and piping into tools like `jq`.

```bash
cgt-tool parse transactions.cgt | jq
```

### WebAssembly (experimental)

For browser or Node.js usage (experimental). Download the `.tgz` from [GitHub Releases](https://github.com/velikodniy/cgt-tool/releases) and install:

```bash
npm install cgt-tool-wasm-<version>.tgz
```

See [`crates/cgt-wasm/README.md`](crates/cgt-wasm/README.md) and [`web/`](web/) for full docs and the demo.

## Tax rules

For detailed CGT matching rules, see [`docs/tax-rules.md`](docs/tax-rules.md).

The report applies same-year losses and the annual exemption. Its taxable gain excludes losses brought forward and other reliefs. The tool does not calculate the tax bill.

Use a separate input history for each owner and ownership capacity. The matching model assumes that the UK residence conditions for the 30-day rule apply. Include earlier acquisitions and transactions through 30 days after each reported sale.

`CAPRETURN` assumes that a reduction of the cost basis is the correct treatment. The tool does not assess the distribution against the small-distribution limits. See the [documented tax limits](docs/tax-rules.md#scope-and-assumptions).

## Development validation

Rust tests and golden reports are supplemented by pinned external calculators,
reproducible generated histories, accounting invariants, and Python quality checks.
External validation needs Python 3.12, uv, Rust, and macOS 15+ with Swift 6+.

```bash
uv sync --locked --group dev --group oracles
cargo build --locked --release -p cgt-cli
swift build --package-path scripts/adapters/swift -c release --disable-automatic-resolution
uv run --locked --group dev ruff check scripts
uv run --locked --group dev ruff format --check scripts
uv run --locked --group dev mypy
uv run --locked --group dev python -m unittest discover -s scripts -p 'test_*.py'
CGT_TOOL_BIN="$PWD/target/release/cgt-tool" uv run --locked --group oracles python scripts/oracle_smoke.py
CGT_TOOL_BIN="$PWD/target/release/cgt-tool" uv run --locked --group oracles python scripts/cross-validate.py tests/inputs/*.cgt --generate 32 --seed 2119 --seed 51560
```

One unexplained penny fails validation; an agreeing calculator cannot cancel
another's discrepancy. All findings and capability gaps remain visible in
`target/validation/results.json`. Replay a saved case with
`python scripts/cross-validate.py --replay <bundle-directory>` in the oracle environment.
Bundles contain the exact financial input and should not be shared unintentionally.
See [validation policy and evidence](docs/architecture.md#testing-and-cross-validation)
for comparison boundaries, exact reviewed exceptions, and the separate equivalence sweep.

## Acknowledgments

Tests and ideas reused from [cgtcalc](https://github.com/mattjgalloway/cgtcalc) made this project possible.
