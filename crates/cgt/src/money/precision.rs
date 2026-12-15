//! Conversions between finite decimal inputs and exact allocations.

use num_bigint::BigInt;
use num_rational::BigRational;
use num_traits::{Signed, ToPrimitive};
use rust_decimal::Decimal;

use super::exact_add;
use crate::CgtError;
use crate::format::round_money;

pub(crate) fn rational(value: Decimal) -> BigRational {
    BigRational::new(value.mantissa().into(), 10_i128.pow(value.scale()).into())
}

pub(crate) fn fits(value: &BigRational) -> bool {
    value.numer().abs() <= value.denom() * Decimal::MAX.mantissa()
}

/// Round once from an exact sterling amount, with ties away from zero.
pub(crate) fn pennies(value: &BigRational) -> BigInt {
    (value * BigInt::from(100)).round().to_integer()
}

/// Round once at the maximum precision the 96-bit mantissa supports.
/// Keep the input scale where it conveys the precision of a money amount.
pub(crate) fn decimal(value: &BigRational, min_scale: u32) -> Result<Decimal, CgtError> {
    let overflow = || CgtError::ArithmeticOverflow {
        operation: "decimal conversion".into(),
    };
    if !fits(value) {
        return Err(overflow());
    }
    let numerator = value.numer().abs();
    let denominator = value.denom();
    let max = BigInt::from(Decimal::MAX.mantissa());
    for scale in (0..=Decimal::MAX_SCALE).rev() {
        let scaled = &numerator * 10_i128.pow(scale);
        let mut mantissa = &scaled / denominator;
        if (&scaled % denominator) * 2_u8 >= *denominator {
            mantissa += 1_u8;
        }
        if mantissa <= max {
            let mut n = mantissa.to_i128().ok_or_else(overflow)?;
            if value.is_negative() {
                n = -n;
            }
            let mut result = Decimal::from_i128_with_scale(n, scale).normalize();
            if result.scale() < min_scale {
                result.rescale(min_scale);
            }
            return Ok(result);
        }
    }
    Err(overflow())
}

/// Decimal legs may have different scales. Use a wider sum only when the
/// exact intermediate result needs more than 96 bits.
#[derive(Default)]
pub(crate) struct MoneySum {
    total: Decimal,
    wide: Option<BigRational>,
}

impl MoneySum {
    pub(crate) fn add(&mut self, part: Decimal) -> Option<Decimal> {
        if self.wide.is_none()
            && let Some(next) = exact_add(self.total, part)
        {
            self.total = next;
            return Some(round_money(next));
        }
        let wide = self.wide.get_or_insert_with(|| rational(self.total));
        *wide += rational(part);
        if !fits(wide) {
            return None;
        }
        let mut scale = 2;
        let mut n = pennies(wide).to_i128()?;
        while n.abs() > Decimal::MAX.mantissa() && scale > 0 && n % 10 == 0 {
            n /= 10;
            scale -= 1;
        }
        Decimal::try_from_i128_with_scale(n, scale).ok()
    }
}
