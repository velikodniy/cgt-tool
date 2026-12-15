# cgt-wasm

WebAssembly bindings for the UK Capital Gains Tax (CGT) calculator. This package enables privacy-preserving client-side tax calculations in web browsers and JavaScript/TypeScript environments.

## Features

- **Client-side computation**: All calculations run in the browser - your financial data never leaves your machine
- **JSON output**: Structured data for easy integration with web applications
- **Embedded FX rates**: HMRC monthly exchange rates bundled by `hmrc-rates` (no runtime dependencies)
- **TypeScript support**: Auto-generated type definitions for type-safe development
- **HMRC-compliant**: Implements official UK tax rules for share matching and calculations

## Installation

### From GitHub Releases (Recommended)

Download the `cgt-tool-wasm-<tag>.tgz` asset from the [latest GitHub release](https://github.com/velikodniy/cgt-tool/releases/latest).
Replace `TAG` below with the release tag in the downloaded filename.

```bash
# npm
npm install ./cgt-tool-wasm-TAG.tgz

# bun
bun add ./cgt-tool-wasm-TAG.tgz

# yarn
yarn add ./cgt-tool-wasm-TAG.tgz
```

### Local Build

```bash
# Install wasm-pack
cargo install wasm-pack

# Build the package
cd crates/cgt-wasm
wasm-pack build --target web

# The output will be in crates/cgt-wasm/pkg/
```

## Usage

### Browser (ES Modules)

Build the web target and serve `web/` as described in the [browser demo guide](../../web/README.md).
This example loads the same [transaction file](../../web/example.cgt) as the demo.

```html
<script type="module">
  import init, { calculate_tax, calculate_display } from './pkg/cgt_wasm.js';

  await init();
  const response = await fetch('./example.cgt');
  if (!response.ok) throw new Error(`Could not load the example: HTTP ${response.status}`);
  const dsl = await response.text();
  const { tax_years: [year] } = JSON.parse(calculate_tax(dsl, 2024));
  console.log(year.period, 'Taxable gain (GBP):', year.taxable_gain);
</script>
```

### Node.js (ES Modules)

The release archive installs the `cgt-wasm` package, built with `--target web`.
The browser loader fetches the binary by default. In Node.js, read the binary from disk and pass the bytes to `init`.
Run this example as an `.mjs` file in the repository root, or change the path to the [transaction file](../../web/example.cgt).

```javascript
import { readFile } from 'node:fs/promises';
import init, { calculate_tax, parse_transactions, validate_dsl } from 'cgt-wasm';

const binary = new URL('./cgt_wasm_bg.wasm', import.meta.resolve('cgt-wasm'));
await init({ module_or_path: await readFile(binary) });

const dsl = await readFile(new URL('./web/example.cgt', import.meta.url), 'utf8');
const validation = JSON.parse(validate_dsl(dsl));
if (!validation.is_valid) throw new Error(JSON.stringify(validation.errors));

const transactions = JSON.parse(parse_transactions(dsl));
const report = JSON.parse(calculate_tax(dsl, null));
console.log('Transactions:', transactions.length);
console.log(report.tax_years.map(({ period, taxable_gain }) => ({ period, taxable_gain })));
```

### Deno

For a local build, run this example from `web/` with `deno run --allow-read`.

```typescript
import init, { calculate_tax } from './pkg/cgt_wasm.js';

const binary = await Deno.readFile(new URL('./pkg/cgt_wasm_bg.wasm', import.meta.url));
await init({ module_or_path: binary });
const dsl = await Deno.readTextFile(new URL('./example.cgt', import.meta.url));
const report = JSON.parse(calculate_tax(dsl, 2024));
console.log(report.tax_years[0].taxable_gain);
```

## API Reference

### `calculate_tax(dsl: string, tax_year?: number | null): string`

Calculate gains, losses, and taxable gains from transaction DSL. The report does not calculate tax payable.

**Parameters:**

- `dsl`: Transaction DSL string (see DSL syntax below)
- `tax_year`: Optional tax year start (e.g., `2024` for 2024/25). If `null` or omitted, returns all years.

**Returns:** JSON string containing the tax report with structure:

```typescript
{
  tax_years: Array<{
    period: string,
    total_gain: string,
    total_loss: string,
    net_gain: string,
    taxable_gain: string,
    // ... more fields
  }>,
  holdings: Array<{
    ticker: string,
    quantity: string,
    total_cost: string
  }>
}
```

Holding quantities and total costs are exact decimal strings.
Use `calculate_display` to obtain prepared report text and exact-ratio unit costs.

### `calculate_display(dsl: string, tax_year?: number | null): string`

Calculate a prepared display document for a report renderer.
Its arguments match `calculate_tax`.
The JSON contains ready text for amounts, unit costs, dates, summaries, holdings, and transaction echoes.
It also contains selected sections, result classifications, and shared notes.
The calculation JSON remains separate.

In the browser example above, use the same `dsl` with `calculate_display`:

```javascript
// After initializing WASM and loading the example DSL:
const display = JSON.parse(calculate_display(dsl, 2024));
console.log(display.tax_years[0].net_gain);
console.log(display.holdings[0].unit_cost.money);
console.log(display.notes.map(note => note.text));
```

Render prepared strings as text, or escape them before inserting HTML.
Do not parse formatted money to derive other amounts.
Dates contain `iso` and `uk` representations.
Unit costs contain `money` and `compact` representations.
Disposal results contain `kind`, `signed`, and `magnitude` fields.
Optional `fees`, `rounding_adjustment`, and `dividend` fields resolve section selection in Rust.

### `parse_transactions(dsl: string): string`

Parse transaction DSL without performing calculations.

**Parameters:**

- `dsl`: Transaction DSL string

**Returns:** JSON array of parsed transactions

### `validate_dsl(dsl: string): string`

Validate transaction DSL and return errors/warnings.

**Parameters:**

- `dsl`: Transaction DSL string

Malformed DSL throws a parsing error.

**Returns:** JSON object for input that parses successfully:

```typescript
{
  is_valid: boolean,
  errors: Array<{
    line?: number,
    date: string,
    ticker: string,
    message: string
  }>,
  warnings: Array<{
    line?: number,
    date: string,
    ticker: string,
    message: string
  }>
}
```

## DSL Syntax

See the [behavioral specification](../../docs/spec.md#transaction-input) for the supported syntax.
The [browser example](../../web/example.cgt) shows trades, dividends, a stock split, and a capital return.

```text
# All records start with a date. Comments start with #.
2024-01-15 BUY AAPL 100 @ 150.00 USD FEES 10.00 USD
2024-05-01 SPLIT AAPL RATIO 4
2024-06-20 SELL AAPL 50 @ 45.00 USD FEES 8.00 USD
2024-09-10 DIVIDEND AAPL TOTAL 50.00 USD TAX 7.50 USD
2024-10-04 CAPRETURN AAPL 350 TOTAL 35.00 USD
```

Currency defaults to GBP if omitted. All foreign currency amounts are automatically converted to GBP using bundled HMRC monthly exchange rates.

## FX Rates

The HMRC monthly rate history from February 2014 through the latest `hmrc-rates` release is embedded in the WASM binary. No external API calls or additional downloads are required.

## Bundle Size

- **Uncompressed WASM**: ~4.9 MB
- **Gzipped**: ~614 KB
- **Brotli**: ~450 KB (estimated)

The binary includes embedded FX rate data. Most web servers automatically compress WASM files when serving.

## Browser Compatibility

Requires browsers with WebAssembly support:

- Chrome 57+
- Firefox 52+
- Safari 11+
- Edge 16+

## Examples

See [web/](../../web/) for a complete browser-based calculator with UI.

## License

AGPL-3.0 - See [LICENSE](../../LICENSE) for details

## Related

- [cgt-tool](https://github.com/velikodniy/cgt-tool) - Command-line version
- [Tax Rules Documentation](../../docs/tax-rules.md) - HMRC rules reference
