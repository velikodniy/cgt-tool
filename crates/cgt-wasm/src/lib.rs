use cgt::Config;
use cgt::money::FxRates;
use wasm_bindgen::prelude::*;

mod utils;
use utils::map_error;

/// Run the WASM start hook. The generated web loader runs it on initialization.
///
/// # Example
/// ```javascript
/// import init, { parse_transactions } from './pkg/cgt_wasm.js';
///
/// await init();
/// const result = parse_transactions("2024-01-15 BUY AAPL 10 @ 150.00 USD");
/// ```
#[wasm_bindgen(start)]
pub fn init() {
    #[cfg(feature = "console_error_panic_hook")]
    console_error_panic_hook::set_once();
}

/// Parse transaction DSL and return JSON representation of transactions.
///
/// # Arguments
/// * `dsl` - Transaction DSL string
///
/// # Returns
/// JSON array of parsed transactions
///
/// # Example
/// ```javascript
/// const dsl = `
///   2024-01-15 BUY AAPL 10 @ 150.00 USD
///   2024-06-20 SELL AAPL 5 @ 180.00 USD
/// `;
/// const transactions = JSON.parse(parse_transactions(dsl));
/// ```
#[wasm_bindgen]
pub fn parse_transactions(dsl: &str) -> Result<String, JsValue> {
    let transactions = cgt::dsl::parse(dsl).map_err(map_error)?;
    serde_json::to_string_pretty(&transactions).map_err(map_error)
}

/// Calculate tax report from transaction DSL and return JSON representation.
///
/// # Arguments
/// * `dsl` - Transaction DSL string
/// * `tax_year` - Optional tax year start (e.g., 2024 for 2024/25). If null, includes all years.
///
/// # Returns
/// JSON representation of the tax report with per-year gross_proceeds,
/// total_allowable_cost, exempt_amount, taxable_gain, and disposal details.
/// The report does not calculate tax payable.
///
/// # Example
/// ```javascript
/// const dsl = `
///   2024-01-15 BUY AAPL 10 @ 150.00 USD
///   2024-06-20 SELL AAPL 5 @ 180.00 USD
/// `;
/// const report = JSON.parse(calculate_tax(dsl, 2024));
/// console.log(report.tax_years[0].total_gain);
/// console.log(report.tax_years[0].exempt_amount);
/// console.log(report.tax_years[0].taxable_gain);
/// ```
#[wasm_bindgen]
pub fn calculate_tax(dsl: &str, tax_year: Option<i32>) -> Result<String, JsValue> {
    let report = calculate_report(dsl, tax_year)?;
    serde_json::to_string_pretty(&report).map_err(map_error)
}

/// Calculate a prepared display document for report renderers.
/// Money, unit costs, dates, section selection, and notes are resolved in Rust.
/// Use [`calculate_tax`] for calculation JSON with exact financial values.
#[wasm_bindgen]
pub fn calculate_display(dsl: &str, tax_year: Option<i32>) -> Result<String, JsValue> {
    let report = calculate_report(dsl, tax_year)?;
    let display = cgt::report_display::prepare(&report).map_err(map_error)?;
    serde_json::to_string_pretty(&display).map_err(map_error)
}

fn calculate_report(dsl: &str, tax_year: Option<i32>) -> Result<cgt::TaxReport, JsValue> {
    let transactions = cgt::dsl::parse(dsl).map_err(map_error)?;
    let fx = FxRates::bundled();
    let config = Config::embedded().map_err(map_error)?;
    cgt::calculate(&transactions, tax_year, Some(&fx), &config).map_err(map_error)
}

/// Validate transaction DSL and return validation result as JSON.
///
/// # Arguments
/// * `dsl` - Transaction DSL string
///
/// # Returns
/// JSON object with validation result including errors and warnings
/// Invalid DSL syntax throws a parsing error before validation.
///
/// # Example
/// ```javascript
/// const dsl = `2024-01-15 BUY AAPL 10 @ 150.00 USD`;
/// const result = JSON.parse(validate_dsl(dsl));
/// if (!result.is_valid) {
///   console.error("Validation errors:", result.errors);
/// }
/// if (result.warnings.length > 0) {
///   console.warn("Warnings:", result.warnings);
/// }
/// ```
#[wasm_bindgen]
pub fn validate_dsl(dsl: &str) -> Result<String, JsValue> {
    let transactions = cgt::dsl::parse(dsl).map_err(map_error)?;
    let result = cgt::validate(&transactions);
    serde_json::to_string_pretty(&result).map_err(map_error)
}
