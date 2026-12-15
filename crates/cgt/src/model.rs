//! Input data model: transactions, operations, and tax periods.

use chrono::{Datelike, NaiveDate};
use rust_decimal::Decimal;
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

use crate::error::CgtError;

// Re-export Currency and CurrencyAmount from the money module
pub use crate::money::{Currency, CurrencyAmount};

/// Return whether a ticker uses the shared DSL symbol syntax.
/// The first character is an ASCII letter or digit. Later characters can
/// also contain `.`, `/`, `-`, and `_`.
pub fn is_valid_ticker(ticker: &str) -> bool {
    let mut characters = ticker.chars();
    characters
        .next()
        .is_some_and(|character| character.is_ascii_alphanumeric())
        && characters.all(|character| {
            character.is_ascii_alphanumeric() || matches!(character, '.' | '/' | '-' | '_')
        })
}

/// Convert a valid ticker to its uppercase ASCII identity in place.
/// If the ticker is invalid, return `false` and leave it unchanged.
pub fn normalize_ticker(ticker: &mut str) -> bool {
    if !is_valid_ticker(ticker) {
        return false;
    }
    ticker.make_ascii_uppercase();
    true
}

/// Deserialize Operation with case-insensitive action names.
fn deserialize_operation_value(
    mut value: serde_json::Value,
) -> Result<Operation<CurrencyAmount>, String> {
    normalize_operation_action(&mut value)?;
    let operation: Operation<CurrencyAmount> =
        serde_json::from_value(value).map_err(|e| format!("invalid transaction: {e}"))?;
    Ok(operation)
}

fn normalize_operation_action(value: &mut serde_json::Value) -> Result<(), String> {
    let Some(action) = value.get_mut("action") else {
        return Err("invalid transaction: missing 'action' field".to_string());
    };
    let Some(action_str) = action.as_str() else {
        return Err("invalid transaction: 'action' must be a string".to_string());
    };
    let normalized = match action_str.to_uppercase().as_str() {
        "CAP_RETURN" => "CAPRETURN".to_string(),
        other => other.to_string(),
    };
    *action = serde_json::Value::String(normalized);
    Ok(())
}

/// A validated UK tax year identifier (April 6 to April 5).
///
/// Stores the start year internally and serializes to "YYYY/YY" format (e.g., "2023/24").
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct TaxPeriod(u16);

const MIN_TAX_YEAR: u16 = 1900;
const MAX_TAX_YEAR: u16 = 2100;

impl TaxPeriod {
    /// Create a new TaxPeriod from a start year.
    ///
    /// # Errors
    /// Returns `CgtError::InvalidTaxYear` if the year is outside the valid range.
    pub fn new(start_year: u16) -> Result<Self, CgtError> {
        if !(MIN_TAX_YEAR..=MAX_TAX_YEAR).contains(&start_year) {
            return Err(CgtError::InvalidTaxYear(start_year));
        }
        Ok(Self(start_year))
    }

    /// Derive the tax year from a date.
    ///
    /// UK tax year starts April 6, so:
    /// - 2024-03-15 → "2023/24" (before April 6)
    /// - 2024-04-10 → "2024/25" (on or after April 6)
    ///
    /// # Errors
    /// Returns `CgtError::InvalidTaxYear` if the derived year is outside the valid range.
    pub fn from_date(date: NaiveDate) -> Result<Self, CgtError> {
        // UK tax year starts on 6 April
        let tax_year_boundary = NaiveDate::from_ymd_opt(date.year(), 4, 6)
            .ok_or(CgtError::InvalidDateYear { year: date.year() })?;
        let start_year = if date < tax_year_boundary {
            date.year() - 1
        } else {
            date.year()
        };
        let start_year = u16::try_from(start_year)
            .map_err(|_| CgtError::InvalidDateYear { year: start_year })?;

        Self::new(start_year)
    }

    /// Get the start year of this tax period.
    pub fn start_year(&self) -> u16 {
        self.0
    }

    /// Get the end year of this tax period (always start_year + 1).
    pub fn end_year(&self) -> u16 {
        self.0 + 1
    }

    /// Get the start date of this tax year (April 6 of start year).
    pub fn start_date(&self) -> Option<NaiveDate> {
        NaiveDate::from_ymd_opt(self.0 as i32, 4, 6)
    }

    /// Get the end date of this tax year (April 5 of end year).
    pub fn end_date(&self) -> Option<NaiveDate> {
        NaiveDate::from_ymd_opt(self.end_year() as i32, 4, 5)
    }
}

impl std::fmt::Display for TaxPeriod {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let end_short = (self.0 + 1) % 100;
        write!(f, "{}/{:02}", self.0, end_short)
    }
}

impl Serialize for TaxPeriod {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: serde::Serializer,
    {
        let end_short = (self.0 + 1) % 100;
        serializer.serialize_str(&format!("{}/{:02}", self.0, end_short))
    }
}

impl<'de> Deserialize<'de> for TaxPeriod {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        let s = String::deserialize(deserializer)?;
        let parts: Vec<&str> = s.split('/').collect();
        if parts.len() != 2 {
            return Err(serde::de::Error::custom(format!(
                "invalid tax period format: expected 'YYYY/YY', got '{s}'"
            )));
        }
        let start: u16 = parts[0]
            .parse()
            .map_err(|_| serde::de::Error::custom(format!("invalid start year: '{}'", parts[0])))?;
        let end_short: u16 = parts[1]
            .parse()
            .map_err(|_| serde::de::Error::custom(format!("invalid end year: '{}'", parts[1])))?;

        let period = TaxPeriod::new(start).map_err(serde::de::Error::custom)?;
        let expected_end = period.end_year() % 100;
        if end_short != expected_end {
            return Err(serde::de::Error::custom(format!(
                "tax years must be consecutive: '{s}' should end with '{expected_end:02}', not '{end_short:02}'"
            )));
        }

        Ok(period)
    }
}

impl JsonSchema for TaxPeriod {
    fn schema_name() -> std::borrow::Cow<'static, str> {
        "TaxPeriod".into()
    }

    fn json_schema(generator: &mut schemars::SchemaGenerator) -> schemars::Schema {
        let mut schema = generator.subschema_for::<String>();
        schema.insert(
            "description".into(),
            "UK tax year in 'YYYY/YY' format (e.g., '2023/24')".into(),
        );
        schema.insert("pattern".into(), r"^\d{4}/\d{2}$".into());
        schema
    }
}

/// A transaction with amounts in their original currency.
/// Used for parsing and JSON I/O.
#[derive(Debug, Clone, Serialize, JsonSchema)]
pub struct Transaction {
    pub date: NaiveDate,
    pub ticker: String,
    #[serde(flatten)]
    pub operation: Operation<CurrencyAmount>,
    /// 1-based source line, when parsed from DSL text. Diagnostics only:
    /// not serialized and excluded from equality.
    #[serde(skip)]
    pub line: Option<usize>,
}

impl PartialEq for Transaction {
    fn eq(&self, other: &Self) -> bool {
        self.date == other.date && self.ticker == other.ticker && self.operation == other.operation
    }
}

impl<'de> Deserialize<'de> for Transaction {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        #[derive(Deserialize)]
        struct RawTransaction {
            date: NaiveDate,
            ticker: String,
            #[serde(flatten)]
            operation: serde_json::Value,
        }

        let raw = RawTransaction::deserialize(deserializer)?;
        let operation: Operation<CurrencyAmount> =
            deserialize_operation_value(raw.operation).map_err(serde::de::Error::custom)?;

        let mut transaction = Transaction {
            date: raw.date,
            ticker: raw.ticker,
            operation,
            line: None,
        };
        if let Some(error) = crate::validate::transaction_errors(&transaction)
            .into_iter()
            .next()
        {
            return Err(serde::de::Error::custom(error));
        }
        transaction.ticker.make_ascii_uppercase();
        Ok(transaction)
    }
}

/// A financial operation, generic over the monetary amount type.
///
/// - `Operation<CurrencyAmount>`: amounts in original currency (for I/O)
/// - `Operation<Decimal>`: amounts in GBP (for calculations)
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(tag = "action", rename_all = "SCREAMING_SNAKE_CASE")]
pub enum Operation<M: Default> {
    Buy {
        amount: Decimal,
        price: M,
        #[serde(default)]
        fees: M,
    },
    Sell {
        amount: Decimal,
        price: M,
        #[serde(default)]
        fees: M,
    },
    Dividend {
        total_value: M,
        #[serde(default)]
        tax_paid: M,
    },
    Accumulation {
        amount: Decimal,
        total_value: M,
        #[serde(default)]
        tax_paid: M,
    },
    #[serde(rename = "CAPRETURN")]
    CapReturn {
        amount: Decimal,
        total_value: M,
        #[serde(default)]
        fees: M,
    },
    Split {
        ratio: Decimal,
    },
    Unsplit {
        ratio: Decimal,
    },
}
