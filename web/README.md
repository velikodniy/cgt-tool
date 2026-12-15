# CGT Calculator - WASM Demo

Web interface for the UK Capital Gains Tax calculator, compiled to WebAssembly.

## File Structure

```
web/
├── index.html      # HTML structure
├── styles.css      # Styling
├── app.mjs         # Browser actions and report rendering
├── example.cgt     # Example transactions used by Load Example and tests
└── pkg/            # WASM compiled files (symlink to crates/cgt-wasm/pkg)
    ├── cgt_wasm.js
    └── cgt_wasm_bg.wasm
```

## Development

### Build WASM Module

From the root of the repository:

```bash
wasm-pack build crates/cgt-wasm --target web
```

### Run Locally

From the repository root, serve the `web/` directory over HTTP:

```bash
# Using Python 3
python3 -m http.server 8000 --directory web

# Using Node.js
npx serve web --listen 8000
```

Then open http://localhost:8000 in your browser.

## Browser Requirements

- ES6 module support
- WebAssembly support
- BigInt support

## Report data

Report uses the WASM `calculate_display` function.
Rust prepares amounts, unit costs, relevant sections, and notes before the browser arranges the HTML.
Calculation JSON uses `calculate_tax` and retains the calculation report with exact holding costs.
Both formats show taxable gains, not tax payable.

## Tests

From the repository root, run the browser unit tests:

```bash
node --test web/*.test.mjs
```

To test against the same WASM target as the browser, build it and pass the package directory to Node.js:

```bash
wasm-pack build crates/cgt-wasm --target web --dev
CGT_WASM_TEST_PKG=web/pkg node --test web/app.test.mjs
```

The WASM test job runs the same assertions against the `--target nodejs` package.
