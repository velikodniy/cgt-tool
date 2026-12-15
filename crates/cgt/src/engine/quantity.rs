//! Exact share quantities across splits and partial matches.

use num_rational::BigRational;
use num_traits::{Signed, ToPrimitive, Zero};
use rust_decimal::Decimal;

use crate::error::CgtError;
use crate::money::exact_add;
use crate::money::precision::{decimal, fits, pennies, rational};

#[derive(Debug, Clone, Default, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) struct Quantity(BigRational);

impl From<Decimal> for Quantity {
    fn from(value: Decimal) -> Self {
        Self(rational(value))
    }
}

impl PartialEq<Decimal> for Quantity {
    fn eq(&self, other: &Decimal) -> bool {
        self == &Self::from(*other)
    }
}

impl PartialOrd<Decimal> for Quantity {
    fn partial_cmp(&self, other: &Decimal) -> Option<std::cmp::Ordering> {
        Some(self.cmp(&Self::from(*other)))
    }
}

impl Quantity {
    pub(crate) fn is_positive(&self) -> bool {
        self.0.is_positive()
    }

    pub(crate) fn is_zero(&self) -> bool {
        self.0.is_zero()
    }

    pub(crate) fn is_integer(&self) -> bool {
        self.0.is_integer()
    }

    pub(crate) fn add(&mut self, other: &Self) {
        self.0 += &other.0;
    }

    pub(crate) fn subtract(&mut self, other: &Self) {
        self.0 -= &other.0;
    }

    pub(crate) fn multiplied(&self, other: &Self) -> Self {
        Self(&self.0 * &other.0)
    }

    pub(crate) fn divided(&self, other: &Self) -> Option<Self> {
        if other.is_zero() {
            None
        } else {
            Some(Self(&self.0 / &other.0))
        }
    }

    /// Allocate a monetary total in this exact share proportion.
    pub(super) fn proportion_of(
        &self,
        total: &Self,
        amount: &BigRational,
    ) -> Result<BigRational, CgtError> {
        let share = self
            .divided(total)
            .ok_or_else(|| CgtError::ArithmeticOverflow {
                operation: "allocation with zero quantity".into(),
            })?;
        Ok(share.0 * amount)
    }

    /// Price one share in the seller's units, before any decimal reconciliation.
    pub(super) fn unit_cost_pence(&self, cost: &BigRational) -> Option<i128> {
        if self.is_zero() {
            return None;
        }
        let unit_cost = cost / &self.0;
        if !fits(&unit_cost) {
            return None;
        }
        pennies(&unit_cost).to_i128()
    }

    /// Convert only at a decimal API boundary, using midpoint-away-from-zero.
    pub(crate) fn decimal(&self) -> Result<Decimal, CgtError> {
        let value = decimal(&self.0, 0)?;
        if value.is_zero() && !self.is_zero() {
            return Err(CgtError::ArithmeticOverflow {
                operation: "share quantity below supported decimal precision".into(),
            });
        }
        Ok(value)
    }
}

/// Price with exact quantities, but publish differences between successive
/// decimal endpoints. Three equal thirds must still explain one whole sale.
#[derive(Default)]
pub(super) struct MatchQuantities {
    cumulative: Quantity,
    published: Decimal,
}

impl MatchQuantities {
    pub(super) fn next(&mut self, leg: &Quantity) -> Result<Decimal, CgtError> {
        // A rounding carry from the preceding leg must not rescue a quantity
        // too small to represent on its own.
        if !leg.is_integer() && leg.0.numer() * (2 * 10_i128.pow(28)) < *leg.0.denom() {
            return Err(CgtError::ArithmeticOverflow {
                operation: "share quantity below supported decimal precision".into(),
            });
        }
        self.cumulative.add(leg);
        let next = self.cumulative.decimal()?;
        let quantity = exact_add(next, -self.published)
            .filter(|value| *value > Decimal::ZERO)
            .ok_or_else(|| CgtError::ArithmeticOverflow {
                operation: "match quantity outside supported decimal precision".into(),
            })?;
        self.published = next;
        Ok(quantity.normalize())
    }
}
