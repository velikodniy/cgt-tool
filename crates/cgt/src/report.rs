//! Public CGT report model. Holdings retain exact quantities and costs.
//! Disposal and annual summaries apply the shared money rounding policy.

use chrono::NaiveDate;
use rust_decimal::Decimal;
use serde::ser::SerializeStruct;
use serde::{Serialize, Serializer};

use crate::CgtError;
use crate::format::round_money;
use crate::model::{TaxPeriod, Transaction};
use crate::money::exact_add;
use crate::money::precision::MoneySum;

/// Serialize a money [`Decimal`] as a 2dp string under the single rounding
/// policy. Decimals render as JSON strings (matching the currency convention),
/// so totals stay exact rather than passing through binary float.
fn serialize_money<S>(value: &Decimal, serializer: S) -> Result<S::Ok, S::Error>
where
    S: Serializer,
{
    serializer.serialize_str(&round_money(*value).to_string())
}

/// Serialize an exact decimal string for quantities and holding costs.
fn serialize_decimal<S>(value: &Decimal, serializer: S) -> Result<S::Ok, S::Error>
where
    S: Serializer,
{
    serializer.serialize_str(&value.to_string())
}

/// HMRC share matching rule for a disposal leg. Public wire enum, kept separate
/// from the engine's internal `value::LegRule` by design.
#[derive(Debug, Clone, Copy, PartialEq, Serialize)]
pub enum MatchRule {
    SameDay,
    BedAndBreakfast,
    Section104,
}

/// One matched leg of a disposal: a quantity matched under a single rule with
/// its allowable cost and resulting gain or loss.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MatchLeg {
    pub rule: MatchRule,
    #[serde(serialize_with = "serialize_decimal")]
    pub quantity: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub allowable_cost: Decimal,
    /// Cost per share sold, rounded to pence from the exact allocation.
    /// Neither reconciled quantity nor reported cost can recover this ratio.
    #[serde(skip)]
    pub unit_cost_pence: i128,
    #[serde(serialize_with = "serialize_money")]
    pub gain_or_loss: Decimal,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub acquisition_date: Option<NaiveDate>,
}

#[derive(Serialize)]
#[serde(transparent)]
struct MoneyField(#[serde(serialize_with = "serialize_money")] Decimal);

#[derive(Serialize)]
#[serde(transparent)]
struct ExactDecimal(#[serde(serialize_with = "serialize_decimal")] Decimal);

/// One disposal: all legs for a single merged sell event.
#[derive(Debug, Clone, PartialEq)]
pub struct Disposal {
    pub date: NaiveDate,
    pub ticker: String,
    pub quantity: Decimal,
    pub gross_proceeds: Decimal,
    pub proceeds: Decimal,
    pub legs: Vec<MatchLeg>,
}

/// Checked amounts for a disposal, shared by tax summaries and all renderers.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct DisposalTotals {
    pub allowable_cost: Decimal,
    pub gain: Decimal,
    pub sale_unit_price: Decimal,
    pub fees: Option<Decimal>,
    pub rounding_adjustment: Decimal,
}

impl Disposal {
    /// Round the complete disposal, not its individual legs.
    ///
    /// # Errors
    /// Returns an arithmetic error if the result cannot be represented.
    pub fn totals(&self) -> Result<DisposalTotals, CgtError> {
        self.project(|_, _, _| {})
    }

    /// Each match gets the difference between successive rounded totals.
    /// The caller can consume those amounts without copying every leg.
    pub(crate) fn project(
        &self,
        mut emit: impl FnMut(&MatchLeg, Decimal, Decimal),
    ) -> Result<DisposalTotals, CgtError> {
        let checked = |value: Option<Decimal>, field: &str| {
            value.ok_or_else(|| CgtError::ArithmeticOverflow {
                operation: format!("{field} of {} on {}", self.ticker, self.date),
            })
        };
        let difference = |left, right: Decimal, field| checked(exact_add(left, -right), field);
        let mut costs = MoneySum::default();
        let mut gains = MoneySum::default();
        let mut cost = Decimal::ZERO;
        let mut gain = Decimal::ZERO;
        for leg in &self.legs {
            let next_cost = checked(costs.add(leg.allowable_cost), "matched cost")?;
            let next_gain = checked(gains.add(leg.gain_or_loss), "matched result")?;
            let displayed_cost = difference(next_cost, cost, "displayed match cost")?;
            let displayed_gain = difference(next_gain, gain, "displayed match result")?;
            emit(leg, displayed_cost, displayed_gain);
            cost = next_cost;
            gain = next_gain;
        }
        let sale_unit_price = if self.quantity.is_zero() {
            Decimal::ZERO
        } else {
            checked(
                self.gross_proceeds.checked_div(self.quantity),
                "sale unit price",
            )?
        };
        let net = round_money(self.proceeds);
        let fees = if difference(self.gross_proceeds, self.proceeds, "sale fees")? > Decimal::ZERO {
            Some(difference(
                round_money(self.gross_proceeds),
                net,
                "displayed sale fees",
            )?)
        } else {
            None
        };
        let independent = difference(net, cost, "net proceeds less cost")?;
        Ok(DisposalTotals {
            allowable_cost: cost,
            gain,
            sale_unit_price,
            fees,
            rounding_adjustment: difference(gain, independent, "rounding adjustment")?,
        })
    }
}

impl Serialize for Disposal {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        let mut matches = Vec::with_capacity(self.legs.len());
        let totals = self
            .project(|leg, allowable_cost, gain_or_loss| {
                matches.push(MatchLeg {
                    allowable_cost,
                    gain_or_loss,
                    ..leg.clone()
                });
            })
            .map_err(serde::ser::Error::custom)?;
        let rounding_adjustment = totals.rounding_adjustment;
        let fields = if rounding_adjustment.is_zero() { 6 } else { 7 };
        let mut disposal = serializer.serialize_struct("Disposal", fields)?;
        disposal.serialize_field("date", &self.date)?;
        disposal.serialize_field("ticker", &self.ticker)?;
        disposal.serialize_field("quantity", &ExactDecimal(self.quantity))?;
        disposal.serialize_field("gross_proceeds", &MoneyField(self.gross_proceeds))?;
        disposal.serialize_field("proceeds", &MoneyField(self.proceeds))?;
        disposal.serialize_field("matches", &matches)?;
        if !rounding_adjustment.is_zero() {
            disposal.serialize_field("rounding_adjustment", &MoneyField(rounding_adjustment))?;
        }
        disposal.end()
    }
}

/// Final Section 104 pool state for a ticker after the whole replay.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Holding {
    pub ticker: String,
    #[serde(serialize_with = "serialize_decimal")]
    pub quantity: Decimal,
    #[serde(serialize_with = "serialize_decimal")]
    pub total_cost: Decimal,
}

/// Per-tax-year summary of disposals and dividend income.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct TaxYearSummary {
    pub period: TaxPeriod,
    pub disposals: Vec<Disposal>,
    pub disposal_count: usize,
    #[serde(serialize_with = "serialize_money")]
    pub total_gain: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub total_loss: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub net_gain: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub gross_proceeds: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub total_allowable_cost: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub exempt_amount: Decimal,
    #[serde(serialize_with = "serialize_money")]
    /// Gain after same-year losses and exemption, before earlier losses or other reliefs.
    pub taxable_gain: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub dividend_income: Decimal,
    #[serde(serialize_with = "serialize_money")]
    pub dividend_tax_paid: Decimal,
}

/// The complete CGT report: per-year summaries, final holdings, an optional
/// echo of the input transactions, and any non-fatal warnings.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct TaxReport {
    pub tax_years: Vec<TaxYearSummary>,
    pub holdings: Vec<Holding>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub transactions: Option<Vec<Transaction>>,
    /// Non-fatal diagnostics (e.g. a tax year with no configured exemption).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub warnings: Vec<String>,
}

impl TaxReport {
    /// Active holdings (positive quantity), sorted by ticker — the set both
    /// renderers display.
    pub fn active_holdings(&self) -> Vec<&Holding> {
        let mut active: Vec<&Holding> = self
            .holdings
            .iter()
            .filter(|h| h.quantity > Decimal::ZERO)
            .collect();
        active.sort_by(|a, b| a.ticker.cmp(&b.ticker));
        active
    }
}

#[cfg(test)]
mod tests {
    use chrono::NaiveDate;
    use rust_decimal_macros::dec;
    use serde_json::Value;

    use super::{Disposal, Holding, MatchLeg, MatchRule, TaxPeriod, TaxReport, TaxYearSummary};

    fn sample_report() -> TaxReport {
        TaxReport {
            tax_years: vec![TaxYearSummary {
                period: TaxPeriod::new(2023).expect("valid tax year"),
                disposals: vec![Disposal {
                    date: NaiveDate::from_ymd_opt(2023, 9, 1).expect("valid date"),
                    ticker: "FOOBAR".to_string(),
                    quantity: dec!(10),
                    gross_proceeds: dec!(100.005),
                    proceeds: dec!(95.50),
                    legs: vec![MatchLeg {
                        rule: MatchRule::SameDay,
                        quantity: dec!(10),
                        allowable_cost: dec!(54.065),
                        unit_cost_pence: 541,
                        gain_or_loss: dec!(-19.855),
                        acquisition_date: Some(
                            NaiveDate::from_ymd_opt(2023, 9, 1).expect("valid date"),
                        ),
                    }],
                }],
                disposal_count: 1,
                total_gain: dec!(0),
                total_loss: dec!(19.855),
                net_gain: dec!(-19.855),
                gross_proceeds: dec!(100.005),
                total_allowable_cost: dec!(54.065),
                exempt_amount: dec!(11700),
                taxable_gain: dec!(0),
                dividend_income: dec!(0),
                dividend_tax_paid: dec!(0),
            }],
            holdings: vec![Holding {
                ticker: "FOOBAR".to_string(),
                quantity: dec!(6),
                total_cost: dec!(1774.005),
            }],
            transactions: None,
            warnings: Vec::new(),
        }
    }

    #[test]
    fn money_serializes_2dp_with_midpoint_away_from_zero() {
        let json = serde_json::to_value(sample_report()).expect("serializes");
        let leg = &json["tax_years"][0]["disposals"][0]["matches"][0];

        // .xx5 midpoints round away from zero, not to even.
        assert_eq!(leg["allowable_cost"], Value::from("54.07"));
        assert_eq!(leg["gain_or_loss"], Value::from("-19.86"));
        let disposal = &json["tax_years"][0]["disposals"][0];
        assert_eq!(disposal["gross_proceeds"], Value::from("100.01"));
    }

    #[test]
    fn field_names_and_rule_strings_match_the_wire_schema() {
        let json = serde_json::to_value(sample_report()).expect("serializes");
        let year = &json["tax_years"][0];

        // Year emits both harness-read leaves and renderer-only extras.
        for key in [
            "period",
            "disposals",
            "disposal_count",
            "total_gain",
            "total_loss",
            "net_gain",
            "gross_proceeds",
            "total_allowable_cost",
            "exempt_amount",
            "taxable_gain",
            "dividend_income",
            "dividend_tax_paid",
        ] {
            assert!(year.get(key).is_some(), "year missing {key}");
        }
        assert_eq!(year["period"], Value::from("2023/24"));
        assert_eq!(year["disposal_count"], Value::from(1));

        let disposal = &year["disposals"][0];
        for key in [
            "date",
            "ticker",
            "quantity",
            "gross_proceeds",
            "proceeds",
            "matches",
        ] {
            assert!(disposal.get(key).is_some(), "disposal missing {key}");
        }
        // Quantities are exact, never rounded.
        assert_eq!(disposal["quantity"], Value::from("10"));

        let leg = &disposal["matches"][0];
        assert_eq!(leg["rule"], Value::from("SameDay"));
        assert_eq!(leg["acquisition_date"], Value::from("2023-09-01"));

        let holding = &json["holdings"][0];
        for key in ["ticker", "quantity", "total_cost"] {
            assert!(holding.get(key).is_some(), "holding missing {key}");
        }
        assert_eq!(holding["total_cost"], Value::from("1774.005"));

        // The input echo is skipped when absent.
        assert!(json.get("transactions").is_none());
    }

    #[test]
    fn acquisition_date_is_skipped_when_absent() {
        let mut report = sample_report();
        report.tax_years[0].disposals[0].legs[0].acquisition_date = None;
        let json = serde_json::to_value(report).expect("serializes");
        let leg = &json["tax_years"][0]["disposals"][0]["matches"][0];
        assert!(leg.get("acquisition_date").is_none());
    }

    #[test]
    fn match_rule_strings_are_exact() {
        assert_eq!(
            serde_json::to_value(MatchRule::BedAndBreakfast).expect("serializes"),
            Value::from("BedAndBreakfast")
        );
        assert_eq!(
            serde_json::to_value(MatchRule::Section104).expect("serializes"),
            Value::from("Section104")
        );
    }
}
