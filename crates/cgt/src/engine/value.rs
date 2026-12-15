//! Phase 2 of the engine: chronological replay over the event stream and the
//! quantity-only match plan, producing priced legs.
//!
//! Per-ticker pool {quantity, cost} evolves in day order. The canonical
//! intra-day order from normalization (value events, then buys, then sells,
//! then splits) is load-bearing: corporate actions adjust the held cost basis
//! at their own date and never earlier, so a disposal's allowable cost depends
//! only on events up to and including the disposal date.

use std::collections::HashMap;

use chrono::NaiveDate;
use num_rational::BigRational;
use rust_decimal::Decimal;

use super::normalize::{Event, EventId, EventKind, EventStream, Trade};
use super::plan::{DisposalPlan, MatchPlan};
use super::quantity::{MatchQuantities, Quantity};
use crate::error::CgtError;
use crate::money::checked;
use crate::money::precision::{decimal, fits, pennies, rational};

/// HMRC share matching rule for a priced leg.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum LegRule {
    SameDay,
    BedAndBreakfast,
    Section104,
}

/// A priced disposal leg.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct PricedLeg {
    pub(crate) rule: LegRule,
    pub(crate) quantity: Decimal,
    pub(crate) allowable_cost: Decimal,
    pub(crate) unit_cost_pence: i128,
    #[cfg(test)]
    pub(crate) gross_proceeds: Decimal,
    #[cfg(test)]
    pub(crate) net_proceeds: Decimal,
    pub(crate) gain_or_loss: Decimal,
    pub(crate) acquisition_date: Option<NaiveDate>,
}

/// A priced disposal: all legs for one merged sell event.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct PricedDisposal {
    pub(crate) date: NaiveDate,
    pub(crate) ticker: String,
    pub(crate) quantity: Decimal,
    pub(crate) gross_proceeds: Decimal,
    pub(crate) net_proceeds: Decimal,
    pub(crate) legs: Vec<PricedLeg>,
}

/// Final pool state for a ticker after the whole replay.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct Holding {
    pub(crate) ticker: String,
    pub(crate) quantity: Decimal,
    pub(crate) total_cost: Decimal,
}

/// Output of Phase 2.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct ValuedReport {
    pub(crate) disposals: Vec<PricedDisposal>,
    pub(crate) holdings: Vec<Holding>,
}

#[derive(Debug, Clone, Default)]
struct Pool {
    quantity: Quantity,
    cost: BigRational,
    // Decimal residue from earlier withdrawals, for the last published leg
    // only. This is never part of the tax basis.
    residue: Option<BigRational>,
    scale: u32,
}

impl Pool {
    fn adjust(&mut self, change: BigRational, scale: u32, operation: &str) -> Result<(), CgtError> {
        self.cost += change;
        self.scale = self.scale.max(scale);
        if !fits(&self.cost) {
            return Err(CgtError::ArithmeticOverflow {
                operation: operation.into(),
            });
        }
        Ok(())
    }

    /// Neither a partial allocation nor its remainder passes through a decimal.
    fn take(&mut self, quantity: &Quantity) -> Result<BigRational, CgtError> {
        if *quantity == self.quantity {
            self.quantity = Quantity::default();
            return Ok(std::mem::take(&mut self.cost));
        }
        let cost = quantity.proportion_of(&self.quantity, &self.cost)?;
        self.quantity.subtract(quantity);
        self.cost -= &cost;
        Ok(cost)
    }
}

/// Run the chronological replay, pricing every disposal in the plan.
pub(crate) fn value(stream: &EventStream, plan: &MatchPlan) -> Result<ValuedReport, CgtError> {
    let mut plans = plan.disposals.iter();

    let mut pools: HashMap<String, Pool> = HashMap::new();
    let mut buy_costs: HashMap<EventId, Pool> = stream
        .events()
        .iter()
        .filter_map(|event| {
            if let EventKind::Buy(trade) = &event.kind {
                Some(
                    checked(trade.gross.checked_add(trade.fees), "acquisition cost")
                        .map_err(|error| error.at_transaction(&event.ticker, event.date))
                        .map(|cost| {
                            (
                                event.id,
                                Pool {
                                    residue: None,
                                    quantity: Quantity::from(trade.quantity),
                                    cost: rational(cost),
                                    scale: cost.scale(),
                                },
                            )
                        }),
                )
            } else {
                None
            }
        })
        .collect::<Result<_, CgtError>>()?;
    // First-seen ticker order is irrelevant: holdings are sorted by ticker on
    // output, and every ticker that ever pooled is reported (including drained
    // pools at quantity zero).
    let mut disposals = Vec::with_capacity(plans.len());

    for day in stream.events().chunk_by(|a, b| a.date == b.date) {
        // The canonical order already groups value events first, then buys,
        // then sells, then splits. Walking the slice in order honours it.
        for event in day {
            match &event.kind {
                EventKind::Accumulation { quantity, .. } if quantity.is_zero() => {}
                EventKind::Accumulation { total_value, .. } => {
                    // Reinvested distribution raises held cost (TCGA92).
                    match pools.get_mut(&event.ticker) {
                        Some(pool) if pool.quantity.is_positive() => {
                            pool.adjust(
                                rational(*total_value),
                                total_value.scale(),
                                "accumulation basis",
                            )
                            .map_err(|error| error.at_transaction(&event.ticker, event.date))?;
                        }
                        // Crediting a non-held position: error, don't drop it.
                        _ if *total_value > Decimal::ZERO => {
                            return Err(CgtError::AccumulationWithoutHolding {
                                ticker: event.ticker.clone(),
                                date: event.date,
                            });
                        }
                        _ => {}
                    }
                }
                EventKind::CapitalReturn {
                    total_value, fees, ..
                } => {
                    // Drained pools remain in the report, but like absent pools
                    // they have no shares to carry a basis adjustment.
                    let net = checked(total_value.checked_sub(*fees), "capital return net amount")
                        .map_err(|error| error.at_transaction(&event.ticker, event.date))?;
                    let held = pools
                        .get_mut(&event.ticker)
                        .filter(|pool| pool.quantity.is_positive());
                    let amount = rational(net);
                    if held
                        .as_ref()
                        .map_or(net > Decimal::ZERO, |pool| amount > pool.cost)
                    {
                        let basis =
                            held.map_or(Ok(Decimal::ZERO), |pool| decimal(&pool.cost, pool.scale))?;
                        return Err(CgtError::CapitalReturnExceedsBasis {
                            ticker: event.ticker.clone(),
                            date: event.date,
                            net,
                            basis,
                        });
                    }
                    if let Some(pool) = held {
                        pool.adjust(-amount, net.scale(), "capital return basis")
                            .map_err(|error| error.at_transaction(&event.ticker, event.date))?;
                    }
                }
                EventKind::Buy(_) => {}
                EventKind::Sell(trade) => {
                    let disposal = plans
                        .next()
                        .filter(|disposal| disposal.sell == event.id)
                        .ok_or(CgtError::InconsistentMatchPlan)?;
                    disposals.push(
                        price_disposal(event, trade, disposal, &mut pools, &mut buy_costs)
                            .map_err(|error| error.at_transaction(&event.ticker, event.date))?,
                    );
                }
                EventKind::Dividend { .. } => {}
                EventKind::Split { ratio } => {
                    if let Some(pool) = pools.get_mut(&event.ticker) {
                        pool.quantity = pool.quantity.multiplied(&Quantity::from(*ratio));
                    }
                }
                EventKind::Unsplit { ratio } => {
                    if let Some(pool) = pools.get_mut(&event.ticker)
                        && *ratio != Decimal::ZERO
                    {
                        pool.quantity = pool.quantity.divided(&Quantity::from(*ratio)).ok_or(
                            CgtError::ArithmeticOverflow {
                                operation: "share consolidation".into(),
                            },
                        )?;
                    }
                }
            }
        }

        // Every matched part already debited its acquisition balance. Pool the
        // exact monetary remainder after the day's disposals.
        for event in day {
            if matches!(event.kind, EventKind::Buy(_))
                && let Some(residue) = buy_costs.remove(&event.id)
                && residue.quantity.is_positive()
            {
                let pool = pools.entry(event.ticker.clone()).or_default();
                pool.quantity.add(&residue.quantity);
                pool.adjust(residue.cost, residue.scale, "pooled acquisition cost")
                    .map_err(|error| error.at_transaction(&event.ticker, event.date))?;
            }
        }
    }

    if plans.next().is_some() {
        return Err(CgtError::InconsistentMatchPlan);
    }

    let mut holdings: Vec<Holding> = pools
        .into_iter()
        .map(|(ticker, pool)| {
            Ok(Holding {
                ticker,
                quantity: pool.quantity.decimal()?,
                total_cost: decimal(&pool.cost, pool.scale)?,
            })
        })
        .collect::<Result<_, CgtError>>()?;
    holdings.sort_by(|a, b| a.ticker.cmp(&b.ticker));

    Ok(ValuedReport {
        disposals,
        holdings,
    })
}

/// Project cumulative amounts, not independent fractions. Decimal residue
/// never feeds back into the pool or the gain calculation.
#[derive(Default)]
struct RunningAmount {
    exact: BigRational,
    published: BigRational,
}

impl RunningAmount {
    fn allocate(
        &mut self,
        part: &BigRational,
        scale: u32,
        residue: Option<BigRational>,
    ) -> Result<Decimal, CgtError> {
        self.exact += part;
        if !fits(&self.exact) {
            return Err(CgtError::ArithmeticOverflow {
                operation: "disposal allocation".into(),
            });
        }
        if let Some(residue) = residue {
            let remaining = decimal(&(part + residue), scale)?;
            let next = &self.published + rational(remaining);
            if pennies(&next) == pennies(&self.exact) {
                self.published = next;
                return Ok(remaining);
            }
        }
        let mut delta = decimal(&(&self.exact - &self.published), scale)?;
        let mut next = &self.published + rational(delta);
        if next != self.exact {
            // Nearest-decimal conversion can create a spurious half-penny or
            // put a true tie on the wrong side. Use the adjacent decimal then.
            let target = pennies(&self.exact);
            if pennies(&next) != target {
                delta.rescale(Decimal::MAX_SCALE);
                let step = Decimal::from_i128_with_scale(
                    if next < self.exact { 1 } else { -1 },
                    delta.scale(),
                );
                delta =
                    checked(delta.checked_add(step), "disposal rounding precision")?.normalize();
                next = &self.published + rational(delta);
                if pennies(&next) != target {
                    return Err(CgtError::ArithmeticOverflow {
                        operation: "disposal rounding precision".into(),
                    });
                }
            }
        }
        self.published = next;
        Ok(delta)
    }
}

/// Price every leg of one disposal. The plan's leg quantities drive pricing;
/// value never re-derives matching. Same-day and B&B legs leave the pool
/// untouched; only the Section 104 leg drains it.
fn price_disposal(
    sell: &Event,
    trade: &Trade,
    plan: &DisposalPlan,
    pools: &mut HashMap<String, Pool>,
    buy_costs: &mut HashMap<EventId, Pool>,
) -> Result<PricedDisposal, CgtError> {
    let sell_qty = trade.quantity;
    let total = Quantity::from(sell_qty);
    let proceeds = checked(trade.gross.checked_sub(trade.fees), "net disposal proceeds")?;
    let net = rational(proceeds);
    let mut quantities = MatchQuantities::default();
    let mut costs = RunningAmount::default();
    let mut gains = RunningAmount::default();
    let leg_count = usize::from(plan.same_day.is_some())
        + plan.bed_and_breakfast.len()
        + usize::from(plan.section_104.is_some());
    let mut legs = Vec::with_capacity(leg_count);
    let missing = || CgtError::NoPriorAcquisitions {
        ticker: sell.ticker.clone(),
        date: sell.date,
        attempted: sell_qty,
    };
    let mut price = |rule,
                     acquisition_date,
                     balance: &mut Pool,
                     bought: &Quantity,
                     sold: &Quantity|
     -> Result<(), CgtError> {
        let scale = if *bought == balance.quantity {
            balance.scale
        } else {
            0
        };
        let cost = balance.take(bought)?;
        let unit_cost_pence =
            sold.unit_cost_pence(&cost)
                .ok_or_else(|| CgtError::ArithmeticOverflow {
                    operation: format!("match unit cost of {} on {}", sell.ticker, sell.date),
                })?;
        let quantity = quantities.next(sold)?;
        let part = sold.proportion_of(&total, &net)?;
        let gain = &part - &cost;
        let residue = if balance.quantity.is_zero() {
            balance.residue.take()
        } else {
            None
        };
        let allowable_cost = costs.allocate(&cost, scale, residue)?;
        // Retain the balance's decimal scale on a full withdrawal. Partial
        // amounts have their own precision; the final leg takes the remainder.
        if balance.quantity.is_zero() {
            balance.scale = allowable_cost.scale();
        } else {
            let remainder = cost - rational(allowable_cost);
            if !num_traits::Zero::is_zero(&remainder) {
                *balance.residue.get_or_insert_with(BigRational::default) += remainder;
            }
        }
        let sale_scale = if legs.len() + 1 == leg_count {
            proceeds.scale()
        } else {
            0
        };
        legs.push(PricedLeg {
            rule,
            acquisition_date,
            quantity,
            allowable_cost,
            unit_cost_pence,
            gain_or_loss: gains.allocate(&gain, scale.max(sale_scale), None)?,
            #[cfg(test)]
            gross_proceeds: decimal(&sold.proportion_of(&total, &rational(trade.gross))?, 0)?,
            #[cfg(test)]
            net_proceeds: decimal(&part, 0)?,
        });
        Ok(())
    };

    // 1. Same Day (TCGA92/S105(1)): allocate the merged acquisition cost.
    if let Some(leg) = &plan.same_day {
        price(
            LegRule::SameDay,
            Some(sell.date),
            buy_costs.get_mut(&leg.buy).ok_or_else(missing)?,
            &leg.quantity,
            &leg.quantity,
        )?;
    }

    // 2. Bed & Breakfast (TCGA92/S106A): price off the raw merged target buy.
    //    A B&B-consumed share is never held at a later corporate action, so no
    //    cost offset applies here.
    for bnb in &plan.bed_and_breakfast {
        price(
            LegRule::BedAndBreakfast,
            Some(bnb.acquisition_date),
            buy_costs.get_mut(&bnb.buy).ok_or_else(missing)?,
            &bnb.quantity_at_buy_scale,
            &bnb.quantity_at_sell_scale,
        )?;
    }

    // 3. Section 104: allocate the pool cost at this date.
    if let Some(leg) = &plan.section_104 {
        price(
            LegRule::Section104,
            None,
            pools.get_mut(&sell.ticker).ok_or_else(missing)?,
            &leg.quantity,
            &leg.quantity,
        )?;
    }

    Ok(PricedDisposal {
        date: sell.date,
        ticker: sell.ticker.clone(),
        quantity: sell_qty,
        gross_proceeds: trade.gross,
        net_proceeds: proceeds,
        legs,
    })
}

#[cfg(test)]
mod tests {
    use rust_decimal_macros::dec;

    use chrono::NaiveDate;

    use super::{Holding, LegRule, PricedLeg, ValuedReport, value};
    use crate::engine::normalize::normalize;
    use crate::engine::plan::plan;
    use crate::error::CgtError;

    fn valued(input: &str) -> ValuedReport {
        let transactions = crate::dsl::parse(input).expect("test DSL parses");
        let stream = normalize(&transactions, None).expect("test input normalizes");
        let match_plan = plan(&stream).expect("test input plans");
        value(&stream, &match_plan).expect("test input values")
    }

    fn value_err(input: &str) -> CgtError {
        let transactions = crate::dsl::parse(input).expect("test DSL parses");
        let stream = normalize(&transactions, None).expect("test input normalizes");
        let match_plan = plan(&stream).expect("test input plans");
        value(&stream, &match_plan).expect_err("valuation must fail")
    }

    fn holding<'r>(report: &'r ValuedReport, ticker: &str) -> &'r Holding {
        report
            .holdings
            .iter()
            .find(|holding| holding.ticker == ticker)
            .expect("holding present")
    }

    fn leg<'r>(report: &'r ValuedReport, date: &str, rule: LegRule) -> &'r PricedLeg {
        let on = NaiveDate::parse_from_str(date, "%Y-%m-%d").expect("test date parses");
        report
            .disposals
            .iter()
            .filter(|disposal| disposal.date == on)
            .flat_map(|disposal| disposal.legs.iter())
            .find(|leg| leg.rule == rule)
            .expect("priced leg present")
    }

    #[test]
    fn buy_residue_grows_the_pool() {
        // A lone buy never matched by a disposal pools at its full unit cost
        // (qty*price + fees)/qty * qty = qty*price + fees.
        let report = valued("2024-01-01 BUY ABC 10 @ 10.00 GBP FEES 5.00 GBP\n");
        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(10));
        assert_eq!(pool.total_cost, dec!(105));
    }

    #[test]
    fn accumulation_raises_pool_cost() {
        // ACCUMULATION adds the reinvested distribution to the held cost.
        let report = valued(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-03-01 ACCUMULATION ABC 10 TOTAL 5.00 GBP\n",
        );
        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(10));
        assert_eq!(pool.total_cost, dec!(105));
    }

    #[test]
    fn capital_return_lowers_pool_cost() {
        // CAPRETURN net (total - fees) reduces the held cost basis.
        let report = valued(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-03-01 CAPRETURN ABC 10 TOTAL 20.00 GBP FEES 2.00 GBP\n",
        );
        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(10));
        assert_eq!(pool.total_cost, dec!(82));
    }

    #[test]
    fn same_date_split_and_accumulation_apply_deterministically() {
        // Canonical order applies the accumulation (cost) before the split
        // (quantity); the two commute.
        let report = valued(
            "2024-01-01 BUY ABC 100 @ 10.00 GBP\n\
             2024-06-01 SPLIT ABC RATIO 2\n\
             2024-06-01 ACCUMULATION ABC 100 TOTAL 50.00 GBP\n",
        );
        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(200));
        assert_eq!(pool.total_cost, dec!(1050));
    }

    #[test]
    fn capital_return_exceeding_basis_errors() {
        // net = 150 - 0 exceeds the pool cost of 100; S122(2) does not apply.
        let err = value_err(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-03-01 CAPRETURN ABC 10 TOTAL 150.00 GBP\n",
        );
        assert!(matches!(
            err,
            CgtError::CapitalReturnExceedsBasis {
                ref ticker,
                net,
                basis,
                ..
            } if ticker == "ABC" && net == dec!(150) && basis == dec!(100)
        ));
    }

    #[test]
    fn capital_return_after_full_disposal_errors() {
        // Pool drained to zero basis: the return is no longer silently dropped.
        let err = value_err(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-02-01 SELL ABC 10 @ 12.00 GBP\n\
             2024-03-01 CAPRETURN ABC 10 TOTAL 20.00 GBP\n",
        );
        assert!(matches!(
            err,
            CgtError::CapitalReturnExceedsBasis { basis, .. } if basis == dec!(0)
        ));
    }

    #[test]
    fn accumulation_without_holding_errors() {
        let err = value_err("2024-01-01 ACCUMULATION ABC 5 TOTAL 10.00 GBP\n");
        assert!(matches!(
            err,
            CgtError::AccumulationWithoutHolding { ref ticker, .. } if ticker == "ABC"
        ));
    }

    #[test]
    fn split_scales_quantity_not_cost() {
        // A SPLIT 2 doubles the pooled quantity and leaves the cost untouched.
        let report = valued(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-03-01 SPLIT ABC RATIO 2\n",
        );
        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(20));
        assert_eq!(pool.total_cost, dec!(100));
    }

    #[test]
    fn leg_rule_variants_are_distinct() {
        // The three HMRC matching rules are distinct discriminants.
        assert_ne!(LegRule::SameDay, LegRule::BedAndBreakfast);
        assert_ne!(LegRule::BedAndBreakfast, LegRule::Section104);
        assert_ne!(LegRule::SameDay, LegRule::Section104);
    }

    #[test]
    fn holdings_include_every_pooled_ticker_sorted() {
        // Every ticker that ever pooled is reported, ordered by ticker.
        let report = valued(
            "2024-01-01 BUY ZZZ 1 @ 5.00 GBP\n\
             2024-01-01 BUY ABC 2 @ 3.00 GBP\n\
             2024-01-01 BUY MMM 4 @ 1.00 GBP\n",
        );
        let tickers: Vec<&str> = report
            .holdings
            .iter()
            .map(|holding| holding.ticker.as_str())
            .collect();
        assert_eq!(tickers, ["ABC", "MMM", "ZZZ"]);
    }

    #[test]
    fn section_104_leg_prices_off_the_pool_average_and_drains_it() {
        // Pool unit cost (10*10 + 5)/10 = 10.5; 4 shares cost 4*10.5 = 42.
        // Drain leaves 6 shares at 105 - 42 = 63.
        let report = valued(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP FEES 5.00 GBP\n\
             2024-06-01 SELL ABC 4 @ 20.00 GBP FEES 2.00 GBP\n",
        );

        let s104 = leg(&report, "2024-06-01", LegRule::Section104);
        assert_eq!(s104.allowable_cost, dec!(42));
        assert_eq!(s104.gross_proceeds, dec!(80));
        assert_eq!(s104.net_proceeds, dec!(78));
        assert_eq!(s104.gain_or_loss, dec!(36));

        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(6));
        assert_eq!(pool.total_cost, dec!(63));
    }

    #[test]
    fn same_day_and_section_104_legs_price_independently() {
        // The 2024-06-01 buy (5 @ 12 = 60) is same-day with the sell; it prices
        // the 5-share same-day leg at 5*(60/5) = 60 and never touches the pool.
        // The remaining 3 shares match the 2024-01-01 pool at 100/10 = 10.
        let report = valued(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-06-01 BUY ABC 5 @ 12.00 GBP\n\
             2024-06-01 SELL ABC 8 @ 13.00 GBP\n",
        );

        let same_day = leg(&report, "2024-06-01", LegRule::SameDay);
        assert_eq!(same_day.allowable_cost, dec!(60));
        assert_eq!(same_day.gross_proceeds, dec!(65));
        assert_eq!(same_day.net_proceeds, dec!(65));
        assert_eq!(same_day.gain_or_loss, dec!(5));

        let s104 = leg(&report, "2024-06-01", LegRule::Section104);
        assert_eq!(s104.allowable_cost, dec!(30));
        assert_eq!(s104.gross_proceeds, dec!(39));
        assert_eq!(s104.net_proceeds, dec!(39));
        assert_eq!(s104.gain_or_loss, dec!(9));

        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(7));
        assert_eq!(pool.total_cost, dec!(70));
    }

    #[test]
    fn bed_and_breakfast_leg_ignores_a_later_capital_return() {
        // The B&B leg prices off the raw 2024-06-15 buy with no cost offset:
        // unit (30*14 + 3)/30 = 14.1, cost 30*14.1 = 423. The 2024-07-01
        // CAPRETURN reduces only the pool that holds the S104 residue, never
        // the already-priced B&B leg (TCGA92/S106A consumed shares are not held
        // at the event date).
        let report = valued(
            "2024-01-01 BUY DEF 50 @ 10.00 GBP\n\
             2024-06-01 SELL DEF 50 @ 15.00 GBP FEES 5.00 GBP\n\
             2024-06-15 BUY DEF 30 @ 14.00 GBP FEES 3.00 GBP\n\
             2024-07-01 CAPRETURN DEF 50 TOTAL 100.00 GBP FEES 0.00 GBP\n",
        );

        let bnb = leg(&report, "2024-06-01", LegRule::BedAndBreakfast);
        assert_eq!(bnb.allowable_cost, dec!(423));
        assert_eq!(bnb.gross_proceeds, dec!(450));
        assert_eq!(bnb.net_proceeds, dec!(447));
        assert_eq!(bnb.gain_or_loss, dec!(24));
        assert_eq!(
            bnb.acquisition_date,
            Some(NaiveDate::from_ymd_opt(2024, 6, 15).expect("valid date"))
        );

        let s104 = leg(&report, "2024-06-01", LegRule::Section104);
        assert_eq!(s104.allowable_cost, dec!(200));
        assert_eq!(s104.gross_proceeds, dec!(300));
        assert_eq!(s104.net_proceeds, dec!(298));
        assert_eq!(s104.gain_or_loss, dec!(98));

        // The CAPRETURN net (100 - 0) reduces only the pool: 300 - 100 = 200.
        let pool = holding(&report, "DEF");
        assert_eq!(pool.quantity, dec!(30));
        assert_eq!(pool.total_cost, dec!(200));
    }

    #[test]
    fn same_day_leg_ignores_a_later_capital_return() {
        // A same-day disposal's cost is fixed at the disposal date: it prices
        // off that day's buy (40 of 100 @ 10 = 400) and is never adjusted by a
        // corporate action months later. The CAPRETURN reduces only the pool
        // that holds the 60-share residue (600 - 50 = 550).
        let report = valued(
            "2024-01-15 BUY ABC 100 @ 10.00 GBP\n\
             2024-01-15 SELL ABC 40 @ 9.00 GBP\n\
             2024-06-15 CAPRETURN ABC 60 TOTAL 50.00 GBP FEES 0.00 GBP\n",
        );

        let same_day = leg(&report, "2024-01-15", LegRule::SameDay);
        assert_eq!(same_day.allowable_cost, dec!(400));
        assert_eq!(same_day.gross_proceeds, dec!(360));
        assert_eq!(same_day.net_proceeds, dec!(360));
        assert_eq!(same_day.gain_or_loss, dec!(-40));

        let pool = holding(&report, "ABC");
        assert_eq!(pool.quantity, dec!(60));
        assert_eq!(pool.total_cost, dec!(550));
    }

    #[test]
    fn bed_and_breakfast_leg_unaffected_by_later_corporate_actions() {
        // Shares matched under bed-and-breakfast leave the Section 104 holding
        // (CG51560), so a later capital distribution or accumulation adjusts the
        // pool of shares still held (TCGA92/S110(8)(d)), never the matched legs.
        // B&B 30 shares price off the raw buy (30*14+3)/30 = 14.1 -> 423; the
        // 2024-07-01 CAPRETURN(40) + ACCUMULATION(60) net +20 lands in the 30
        // pooled shares (300 - 40 + 60 = 320).
        let report = valued(
            "2024-01-01 BUY DEF 50 @ 10.00 GBP\n\
             2024-06-01 SELL DEF 50 @ 15.00 GBP FEES 5.00 GBP\n\
             2024-06-15 BUY DEF 30 @ 14.00 GBP FEES 3.00 GBP\n\
             2024-07-01 CAPRETURN DEF 20 TOTAL 40.00 GBP FEES 0.00 GBP\n\
             2024-07-01 ACCUMULATION DEF 20 TOTAL 60.00 GBP TAX 0.00 GBP\n",
        );

        let bnb = leg(&report, "2024-06-01", LegRule::BedAndBreakfast);
        assert_eq!(bnb.allowable_cost, dec!(423));
        assert_eq!(bnb.gain_or_loss, dec!(24));
        let s104 = leg(&report, "2024-06-01", LegRule::Section104);
        assert_eq!(s104.allowable_cost, dec!(200));

        let pool = holding(&report, "DEF");
        assert_eq!(pool.quantity, dec!(30));
        assert_eq!(pool.total_cost, dec!(320));
    }

    #[test]
    fn same_day_leg_unaffected_by_later_corporate_actions() {
        // Same-day-matched shares also leave the Section 104 holding (CG51560);
        // the 2024-07-01 CAPRETURN(50) + ACCUMULATION(80) net +30 adjusts only
        // the 90 pooled shares (900 - 50 + 80 = 930), not the same-day leg
        // (20 @ 12 = 240).
        let report = valued(
            "2024-01-01 BUY GHI 100 @ 10.00 GBP\n\
             2024-06-01 BUY GHI 20 @ 12.00 GBP\n\
             2024-06-01 SELL GHI 30 @ 13.00 GBP\n\
             2024-07-01 CAPRETURN GHI 90 TOTAL 50.00 GBP FEES 0.00 GBP\n\
             2024-07-01 ACCUMULATION GHI 90 TOTAL 80.00 GBP TAX 0.00 GBP\n",
        );

        let same_day = leg(&report, "2024-06-01", LegRule::SameDay);
        assert_eq!(same_day.allowable_cost, dec!(240));
        assert_eq!(same_day.gain_or_loss, dec!(20));
        let s104 = leg(&report, "2024-06-01", LegRule::Section104);
        assert_eq!(s104.allowable_cost, dec!(100));

        let pool = holding(&report, "GHI");
        assert_eq!(pool.quantity, dec!(90));
        assert_eq!(pool.total_cost, dec!(930));
    }
    #[test]
    fn multiple_disposals_preserve_the_complete_acquisition_cost() {
        let report = valued(
            "2024-01-01 BUY ABC 10 @ 10\n\
             2024-02-01 SELL ABC 1 @ 12\n\
             2024-02-02 SELL ABC 1 @ 12\n\
             2024-02-03 SELL ABC 1 @ 12\n\
             2024-02-10 BUY ABC 3 @ 10 FEES 0.01\n",
        );
        let allocated: rust_decimal::Decimal = report
            .disposals
            .iter()
            .flat_map(|disposal| disposal.legs.iter())
            .map(|leg| leg.allowable_cost)
            .sum();
        assert_eq!(allocated, dec!(30.01));
        assert_eq!(holding(&report, "ABC").total_cost, dec!(100));
    }
}
