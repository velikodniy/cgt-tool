mod amount;
mod fx;
pub(crate) mod precision;

pub use amount::{CurrencyAmount, FxConversionError};
pub use fx::FxRates;
pub use iso_currency::Currency;
use num_bigint::BigInt;
use rust_decimal::Decimal;

/// Checked addition may silently discard digits when reducing the scale.
pub(crate) fn exact_add(left: Decimal, right: Decimal) -> Option<Decimal> {
    let sum = left.checked_add(right)?;
    let scale = left.scale().max(right.scale());
    if sum.scale() >= scale {
        return Some(sum);
    }
    let scaled = |value: Decimal| {
        BigInt::from(value.mantissa()) * BigInt::from(10_u8).pow(scale - value.scale())
    };
    (scaled(sum) == scaled(left) + scaled(right)).then_some(sum)
}

/// Convert a checked decimal operation into a calculation error.
pub(crate) fn checked(
    value: Option<rust_decimal::Decimal>,
    operation: impl Into<String>,
) -> Result<rust_decimal::Decimal, crate::CgtError> {
    value.ok_or_else(|| crate::CgtError::ArithmeticOverflow {
        operation: operation.into(),
    })
}
