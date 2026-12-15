//! Phase 1 of the engine: quantity-only match planning over the normalized
//! event stream.
//!
//! Rules, in cascade order: pre-cascade holding verification (CG51590),
//! Same Day (TCGA92/S105(1)), Bed & Breakfast with same-day reservations
//! and split-ratio mapping (TCGA92/S106A), then Section 104. NO COSTS are
//! computed here; legs carry quantities and event references only.

use std::collections::HashMap;

use rust_decimal::Decimal;

use super::normalize::{Event, EventId, EventKind, EventStream, Trade};
use super::quantity::Quantity;
use crate::error::CgtError;

/// B&B window: acquisitions 1..=30 days after the disposal (CG51560).
const BNB_WINDOW_DAYS: i64 = 30;

/// Same-day matched quantity for one disposal, tied to its buy event.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct SameDayLeg {
    pub(crate) buy: EventId,
    pub(crate) quantity: Quantity,
}

/// Bed & Breakfast matched quantity for one disposal, tied to its buy event.
///
/// Two scales because SPLIT/UNSPLIT events between the sell and the buy
/// change the share denomination:
/// `quantity_at_buy_scale = quantity_at_sell_scale * cumulative_ratio`.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct BnbLeg {
    pub(crate) buy: EventId,
    pub(crate) acquisition_date: chrono::NaiveDate,
    /// Quantity in the disposal's share scale (before window splits).
    pub(crate) quantity_at_sell_scale: Quantity,
    /// Quantity in the acquisition's share scale (after window splits).
    pub(crate) quantity_at_buy_scale: Quantity,
}

/// Section 104 matched quantity for one disposal.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct Section104Leg {
    pub(crate) quantity: Quantity,
}

/// Quantity plan for one merged disposal. Rule priority is structural:
/// at most one Same Day leg, then B&B legs in chronological order, then
/// at most one Section 104 leg.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct DisposalPlan {
    pub(crate) sell: EventId,
    pub(crate) same_day: Option<SameDayLeg>,
    /// Chronological by construction (earliest window buy first).
    pub(crate) bed_and_breakfast: Vec<BnbLeg>,
    pub(crate) section_104: Option<Section104Leg>,
}

#[cfg(test)]
impl DisposalPlan {
    /// Total matched quantity at the disposal's share scale.
    pub(crate) fn matched_quantity(&self) -> Result<Decimal, CgtError> {
        let mut total = Quantity::default();
        if let Some(leg) = &self.same_day {
            total.add(&leg.quantity);
        }
        for leg in &self.bed_and_breakfast {
            total.add(&leg.quantity_at_sell_scale);
        }
        if let Some(leg) = &self.section_104 {
            total.add(&leg.quantity);
        }
        total.decimal()
    }
}

/// Chronological matches for valuation. Tests also inspect the reservation ledger.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct MatchPlan {
    /// One entry per merged sell event with non-zero quantity, chronological.
    pub(crate) disposals: Vec<DisposalPlan>,
    #[cfg(test)]
    /// Per merged buy event: total quantity (at the buy's share scale)
    /// reserved by B&B matches from earlier disposals.
    pub(crate) bnb_reservations: HashMap<EventId, Quantity>,
}

/// Build the quantity-only match plan for a normalized stream.
pub(crate) fn plan(stream: &EventStream) -> Result<MatchPlan, CgtError> {
    let mut planner = Planner::new(stream);
    for day in stream.events().chunk_by(|a, b| a.date == b.date) {
        planner.process_day(day)?;
    }
    Ok(MatchPlan {
        disposals: planner.disposals,
        #[cfg(test)]
        bnb_reservations: planner.bnb_reservations,
    })
}

struct DayBuy {
    buy: EventId,
    available: Quantity,
}

struct Planner<'s> {
    stream: &'s EventStream,
    /// Shares actually held, independent of future tax matches.
    holdings: HashMap<String, Quantity>,
    /// Per-ticker Section 104 pool quantity.
    pools: HashMap<String, Quantity>,
    /// Day ledger for the day in progress: per ticker, merged buy identity
    /// and quantity still available after B&B reservations and same-day consumption.
    day_available: HashMap<String, DayBuy>,
    /// B&B reservations against future merged buys (buy share scale).
    bnb_reservations: HashMap<EventId, Quantity>,
    disposals: Vec<DisposalPlan>,
}

impl<'s> Planner<'s> {
    fn new(stream: &'s EventStream) -> Self {
        Self {
            stream,
            holdings: HashMap::new(),
            pools: HashMap::new(),
            day_available: HashMap::new(),
            bnb_reservations: HashMap::new(),
            disposals: Vec::new(),
        }
    }

    /// Process one day: buys enter the day ledger, sells run the matching
    /// cascade, leftover buy quantity pools, SPLIT/UNSPLIT scale the pool
    /// LAST.
    fn process_day(&mut self, day: &[Event]) -> Result<(), CgtError> {
        self.day_available.clear();

        for event in day {
            if let EventKind::Buy(trade) = &event.kind {
                self.holdings
                    .entry(event.ticker.clone())
                    .or_default()
                    .add(&Quantity::from(trade.quantity));
                let reserved = self
                    .bnb_reservations
                    .get(&event.id)
                    .cloned()
                    .unwrap_or_default();
                if reserved > trade.quantity {
                    // Defensive: B&B never reserves more than a buy's quantity.
                    return Err(CgtError::BnbReservationExceedsBuy {
                        ticker: event.ticker.clone(),
                        date: event.date,
                    });
                }
                let mut available = Quantity::from(trade.quantity);
                available.subtract(&reserved);
                self.day_available.insert(
                    event.ticker.clone(),
                    DayBuy {
                        buy: event.id,
                        available,
                    },
                );
            }
        }

        for event in day {
            if let EventKind::Sell(trade) = &event.kind {
                self.process_sell(event, trade)?;
            }
        }

        for event in day {
            if let EventKind::Buy(_) = &event.kind {
                let leftover = self
                    .day_available
                    .remove(event.ticker.as_str())
                    .map(|buy| buy.available)
                    .unwrap_or_default();
                if leftover.is_positive() {
                    self.pools
                        .entry(event.ticker.clone())
                        .or_default()
                        .add(&leftover);
                }
            }
        }

        for event in day {
            match &event.kind {
                EventKind::Split { ratio } => {
                    if let Some(held) = self.holdings.get_mut(&event.ticker) {
                        *held = held.multiplied(&Quantity::from(*ratio));
                    }
                    if let Some(pool) = self.pools.get_mut(&event.ticker) {
                        *pool = pool.multiplied(&Quantity::from(*ratio));
                    }
                }
                EventKind::Unsplit { ratio } if *ratio != Decimal::ZERO => {
                    let ratio_quantity = Quantity::from(*ratio);
                    if let Some(held) = self.holdings.get_mut(&event.ticker) {
                        let consolidated = held.divided(&ratio_quantity).ok_or_else(|| {
                            CgtError::ArithmeticOverflow {
                                operation: "share consolidation".into(),
                            }
                        })?;
                        if !consolidated.is_integer() {
                            return Err(CgtError::UnsplitIndivisibleHolding {
                                ticker: event.ticker.clone(),
                                date: event.date,
                                holding: held.decimal()?,
                                ratio: *ratio,
                            });
                        }
                        *held = consolidated;
                    }
                    if let Some(pool) = self.pools.get_mut(&event.ticker) {
                        *pool = pool.divided(&ratio_quantity).ok_or_else(|| {
                            CgtError::ArithmeticOverflow {
                                operation: "tax pool consolidation".into(),
                            }
                        })?;
                    }
                }
                _ => {}
            }
        }

        Ok(())
    }

    fn process_sell(&mut self, sell: &Event, trade: &Trade) -> Result<(), CgtError> {
        // Zero-quantity disposals produce no legs and no disposal entry.
        if trade.quantity == Decimal::ZERO {
            return Ok(());
        }

        // Pre-cascade holding verification (CG51590):
        // the disposal must be covered by today's unconsumed buy quantity
        // plus the S104 pool. B&B never rescues an uncovered disposal.
        let ledger_held = self
            .day_available
            .get(sell.ticker.as_str())
            .map(|buy| buy.available.clone())
            .unwrap_or_default();
        let pool_held = self
            .pools
            .get(sell.ticker.as_str())
            .cloned()
            .unwrap_or_default();
        let mut total_held = ledger_held.clone();
        total_held.add(&pool_held);
        if total_held < trade.quantity {
            return Err(CgtError::DisposalExceedsHolding {
                ticker: sell.ticker.clone(),
                date: sell.date,
                attempted: trade.quantity,
                held: total_held.decimal()?,
                ledger: ledger_held.decimal()?,
                pool: pool_held.decimal()?,
            });
        }

        let held = self.holdings.entry(sell.ticker.clone()).or_default();
        if *held < trade.quantity {
            return Err(CgtError::UncoveredDisposal {
                ticker: sell.ticker.clone(),
                date: sell.date,
                attempted: trade.quantity,
                held: held.decimal()?,
            });
        }
        held.subtract(&Quantity::from(trade.quantity));

        let mut remaining = Quantity::from(trade.quantity);
        let mut disposal = DisposalPlan {
            sell: sell.id,
            same_day: None,
            bed_and_breakfast: Vec::new(),
            section_104: None,
        };

        // 1. Same Day (TCGA92/S105(1)).
        if let Some(buy) = self.day_available.get_mut(sell.ticker.as_str())
            && buy.available.is_positive()
        {
            let matched = remaining.clone().min(buy.available.clone());
            buy.available.subtract(&matched);
            remaining.subtract(&matched);
            disposal.same_day = Some(SameDayLeg {
                buy: buy.buy,
                quantity: matched,
            });
        }

        // 2. Bed & Breakfast (TCGA92/S106A).
        self.match_bed_and_breakfast(sell, &mut remaining, &mut disposal)?;

        // 3. Section 104 remainder.
        if remaining.is_positive()
            && let Some(pool) = self.pools.get_mut(sell.ticker.as_str())
            && pool.is_positive()
        {
            let matched = remaining.clone().min(pool.clone());
            pool.subtract(&matched);
            remaining.subtract(&matched);
            disposal.section_104 = Some(Section104Leg { quantity: matched });
        }

        // Post-cascade exhaustiveness errors. Defensive: the pre-cascade
        // check makes these unreachable.
        if remaining.is_positive() {
            if remaining == trade.quantity {
                return Err(CgtError::NoPriorAcquisitions {
                    ticker: sell.ticker.clone(),
                    date: sell.date,
                    attempted: trade.quantity,
                });
            }
            return Err(CgtError::DisposalPartiallyUnmatched {
                ticker: sell.ticker.clone(),
                date: sell.date,
                attempted: trade.quantity,
                matched: trade.quantity - remaining.decimal()?,
                unmatched: remaining.decimal()?,
            });
        }

        self.disposals.push(disposal);
        Ok(())
    }

    /// Match the remainder against acquisitions 1..=30 days after the sell,
    /// chronologically, tracking SPLIT/UNSPLIT scale changes across the
    /// window.
    fn match_bed_and_breakfast(
        &mut self,
        sell: &Event,
        remaining: &mut Quantity,
        disposal: &mut DisposalPlan,
    ) -> Result<(), CgtError> {
        let stream = self.stream;
        let mut cumulative_ratio_effect = Quantity::from(Decimal::ONE);

        for event in stream.after_for_ticker(sell) {
            if !remaining.is_positive() {
                break;
            }
            let days_diff = (event.date - sell.date).num_days();
            if days_diff <= 0 {
                // Same-day events are the Same Day rule's domain.
                continue;
            }
            if days_diff > BNB_WINDOW_DAYS {
                // Date-sorted stream: nothing later can be in the window.
                break;
            }
            match &event.kind {
                EventKind::Split { ratio } => {
                    cumulative_ratio_effect =
                        cumulative_ratio_effect.multiplied(&Quantity::from(*ratio));
                }
                EventKind::Unsplit { ratio } => {
                    if *ratio != Decimal::ZERO {
                        cumulative_ratio_effect = cumulative_ratio_effect
                            .divided(&Quantity::from(*ratio))
                            .ok_or(CgtError::ArithmeticOverflow {
                                operation: "split ratio conversion".into(),
                            })?;
                    }
                }
                EventKind::Buy(buy) => {
                    if cumulative_ratio_effect.is_zero() {
                        // A zero SPLIT ratio leaves nothing to map back to
                        // the sell's scale; validation rejects non-positive
                        // ratios, so this is unreachable for validated
                        // input. Skip to stay panic-free.
                        continue;
                    }
                    let available_at_buy_time = self.available_for_bnb(event, buy.quantity);
                    if !available_at_buy_time.is_positive() {
                        continue;
                    }
                    // Keep both share scales exact until the public decimal boundary.
                    let available_at_sell_time = available_at_buy_time
                        .divided(&cumulative_ratio_effect)
                        .ok_or(CgtError::ArithmeticOverflow {
                            operation: "split ratio conversion".into(),
                        })?;
                    let matched_at_sell = remaining.clone().min(available_at_sell_time);
                    let matched_at_buy = matched_at_sell.multiplied(&cumulative_ratio_effect);
                    remaining.subtract(&matched_at_sell);
                    self.bnb_reservations
                        .entry(event.id)
                        .or_default()
                        .add(&matched_at_buy);

                    disposal.bed_and_breakfast.push(BnbLeg {
                        buy: event.id,
                        acquisition_date: event.date,
                        quantity_at_sell_scale: matched_at_sell,
                        quantity_at_buy_scale: matched_at_buy,
                    });
                }
                _ => {}
            }
        }
        Ok(())
    }

    /// Quantity of a window buy available to B&B after earlier B&B
    /// reservations and the Same Day shield for the buy's date.
    fn available_for_bnb(&self, buy_event: &Event, buy_quantity: Decimal) -> Quantity {
        let already_reserved = self
            .bnb_reservations
            .get(&buy_event.id)
            .cloned()
            .unwrap_or_default();
        // Same Day priority over B&B (TCGA92/S106A(9), subject to S105(1)): the
        // buy-date's own same-day SELL claims min(same-day sell, same-day buy)
        // of that date's acquisitions before any earlier disposal's B&B can
        // reach them. The shield is a fixed quantity, identical for every
        // earlier disposal and never consumed by B&B, so the same-day match is
        // always satisfiable regardless of disposal count or partial use. The
        // min() also caps the reservation at the quantity actually acquired
        // (docs/spec.md: a same-day sell exceeding the acquisition reserves only
        // what was bought).
        let shield = self.stream.same_day_sold(buy_event).min(buy_quantity);
        let mut available = Quantity::from(buy_quantity);
        available.subtract(&Quantity::from(shield));
        available.subtract(&already_reserved);
        available.max(Quantity::default())
    }
}

#[cfg(test)]
mod tests {
    use chrono::NaiveDate;
    use rust_decimal::Decimal;
    use rust_decimal_macros::dec;

    use super::{MatchPlan, plan};
    use crate::engine::normalize::{EventId, EventKind, EventStream, normalize};
    use crate::engine::quantity::Quantity;
    use crate::error::CgtError;
    use crate::model::{Operation, Transaction};
    use crate::money::CurrencyAmount;

    fn stream_and_plan(input: &str) -> (EventStream, MatchPlan) {
        let transactions = crate::dsl::parse(input).expect("test DSL parses");
        let stream = normalize(&transactions, None).expect("test input normalizes");
        let match_plan = plan(&stream).expect("test input plans");
        (stream, match_plan)
    }

    fn plan_err(input: &str) -> CgtError {
        let transactions = crate::dsl::parse(input).expect("test DSL parses");
        let stream = normalize(&transactions, None).expect("test input normalizes");
        plan(&stream).expect_err("planning must fail")
    }

    fn sell_id(stream: &EventStream, date: &str, ticker: &str) -> EventId {
        stream
            .events()
            .iter()
            .find(|event| {
                event.date.to_string() == date
                    && event.ticker == ticker
                    && matches!(event.kind, EventKind::Sell(_))
            })
            .map(|event| event.id)
            .expect("sell event present")
    }

    fn buy_id(stream: &EventStream, date: &str, ticker: &str) -> EventId {
        stream
            .events()
            .iter()
            .find(|event| {
                event.date.to_string() == date
                    && event.ticker == ticker
                    && matches!(event.kind, EventKind::Buy(_))
            })
            .map(|event| event.id)
            .expect("buy event present")
    }

    #[test]
    fn smallest_same_day_sale_is_reserved_before_earlier_claims() {
        let (_, plan) = stream_and_plan(
            "2024-01-01 BUY ABC 8 @ 1\n\
             2024-02-01 SELL ABC 8 @ 2\n\
             2024-02-02 BUY ABC 8 @ 1\n\
             2024-02-02 SELL ABC 0.0000000000000000000000000001 @ 2\n",
        );
        let tiny = Quantity::from(dec!(0.0000000000000000000000000001));
        assert_eq!(
            plan.disposals[0]
                .section_104
                .as_ref()
                .map(|leg| &leg.quantity),
            Some(&tiny)
        );
        assert_eq!(
            plan.disposals[1].same_day.as_ref().map(|leg| &leg.quantity),
            Some(&tiny)
        );
    }

    #[test]
    fn pool_buy_then_later_sell_matches_section_104() {
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 10 @ 100.00 GBP\n\
             2024-06-01 SELL ABC 4 @ 120.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 1);
        let disposal = &match_plan.disposals[0];
        assert_eq!(disposal.sell, sell_id(&stream, "2024-06-01", "ABC"));
        assert!(disposal.same_day.is_none());
        assert_eq!(
            disposal
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(4)))
        );
        assert_eq!(disposal.matched_quantity().ok(), Some(dec!(4)));
        assert!(match_plan.bnb_reservations.is_empty());
    }

    #[test]
    fn same_day_takes_priority_then_pool_covers_remainder() {
        let (_, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-03-01 BUY ABC 5 @ 12.00 GBP\n\
             2024-03-01 SELL ABC 8 @ 13.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 1);
        let disposal = &match_plan.disposals[0];
        assert_eq!(
            disposal.same_day.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(5)))
        );
        assert_eq!(
            disposal
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(3)))
        );
    }

    #[test]
    fn interleaved_same_day_trades_plan_as_one_disposal() {
        let (_, match_plan) = stream_and_plan(
            "2024-03-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-03-01 SELL ABC 5 @ 11.00 GBP\n\
             2024-03-01 BUY ABC 20 @ 12.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 1);
        let disposal = &match_plan.disposals[0];
        assert_eq!(
            disposal.same_day.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(5)))
        );
        assert!(disposal.section_104.is_none());
    }

    #[test]
    fn same_day_legs_reference_merged_buys_for_each_ticker() {
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 100 @ 10.00 GBP\n\
             2024-01-01 BUY XYZ 100 @ 20.00 GBP\n\
             2024-03-01 SELL XYZ 7 @ 23.00 GBP\n\
             2024-03-01 BUY ABC 3 @ 11.00 GBP\n\
             2024-03-01 BUY XYZ 4 @ 21.00 GBP\n\
             2024-03-01 SELL ABC 12 @ 13.00 GBP\n\
             2024-03-01 BUY ABC 7 @ 12.00 GBP\n\
             2024-03-01 BUY XYZ 6 @ 22.00 GBP\n",
        );
        let associations: Vec<_> = match_plan
            .disposals
            .iter()
            .map(|disposal| {
                (
                    disposal.sell,
                    disposal
                        .same_day
                        .as_ref()
                        .map(|leg| (leg.buy, leg.quantity.clone())),
                )
            })
            .collect();
        assert_eq!(
            associations,
            vec![
                (
                    sell_id(&stream, "2024-03-01", "XYZ"),
                    Some((
                        buy_id(&stream, "2024-03-01", "XYZ"),
                        Quantity::from(dec!(7))
                    )),
                ),
                (
                    sell_id(&stream, "2024-03-01", "ABC"),
                    Some((
                        buy_id(&stream, "2024-03-01", "ABC"),
                        Quantity::from(dec!(10))
                    )),
                ),
            ]
        );
    }

    #[test]
    fn zero_holding_disposal_fails_before_cascade() {
        // CG51590: a later buy within 30 days does NOT rescue a disposal of
        // shares the taxpayer does not hold.
        let err = plan_err(
            "2024-02-01 SELL ABC 10 @ 5.00 GBP\n\
             2024-02-10 BUY ABC 10 @ 4.00 GBP\n",
        );
        assert!(matches!(
            err,
            CgtError::DisposalExceedsHolding {
                ref ticker,
                attempted,
                held,
                ledger,
                pool,
                ..
            } if ticker == "ABC"
                && attempted == dec!(10)
                && held == Decimal::ZERO
                && ledger == Decimal::ZERO
                && pool == Decimal::ZERO
        ));
    }

    #[test]
    fn oversell_against_partial_pool_reports_held_breakdown() {
        let err = plan_err(
            "2024-01-01 BUY ABC 5 @ 10.00 GBP\n\
             2024-06-01 SELL ABC 8 @ 12.00 GBP\n",
        );
        assert!(matches!(
            err,
            CgtError::DisposalExceedsHolding {
                attempted,
                held,
                ledger,
                pool,
                ..
            } if attempted == dec!(8)
                && held == dec!(5)
                && ledger == Decimal::ZERO
                && pool == dec!(5)
        ));
    }

    #[test]
    fn split_scales_pool_after_same_date_sell() {
        // Splits scale the pool after the day's trades, so a same-date
        // sell uses pre-split quantities.
        let (_, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-02-01 SPLIT ABC RATIO 2\n\
             2024-02-01 SELL ABC 5 @ 6.00 GBP\n\
             2024-06-01 SELL ABC 10 @ 6.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 2);
        // 1 Feb sells 5 from the pre-split pool of 10; the residue (5)
        // doubles to 10, which exactly covers the June sell.
        assert_eq!(
            match_plan.disposals[0]
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(5)))
        );
        assert_eq!(
            match_plan.disposals[1]
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(10)))
        );
    }

    #[test]
    fn unsplit_scales_pool_down() {
        let (_, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-02-01 UNSPLIT ABC RATIO 2\n\
             2024-06-01 SELL ABC 5 @ 30.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 1);
        assert_eq!(
            match_plan.disposals[0]
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(5)))
        );
    }

    #[test]
    fn capreturn_and_accumulation_are_quantity_neutral() {
        let (_, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-03-01 CAPRETURN ABC 10 TOTAL 20.00 GBP\n\
             2024-04-01 ACCUMULATION ABC 10 TOTAL 5.00 GBP\n\
             2024-06-01 SELL ABC 10 @ 12.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 1);
        assert_eq!(
            match_plan.disposals[0]
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(10)))
        );
    }

    #[test]
    fn zero_quantity_sell_produces_no_disposal() {
        // Not constructible via the DSL/validation path; built directly to
        // pin that zero-quantity sells produce no disposal entry.
        let transactions = vec![Transaction {
            date: NaiveDate::from_ymd_opt(2024, 1, 5).expect("valid date"),
            ticker: "ABC".to_string(),
            operation: Operation::Sell {
                amount: Decimal::ZERO,
                price: CurrencyAmount::default(),
                fees: CurrencyAmount::default(),
            },
            line: None,
        }];
        let stream = normalize(&transactions, None).expect("normalizes");
        let match_plan = plan(&stream).expect("plans without error");
        assert!(match_plan.disposals.is_empty());
    }

    #[test]
    fn bnb_matches_day_30_boundary_and_leaves_pool_untouched() {
        // 1 Jun -> 1 Jul is days_diff 30: inside the window (CG51560).
        // The August sell then drains the pool, proving B&B never touched it.
        let (stream, match_plan) = stream_and_plan(
            "2024-01-15 BUY ACME 100 @ 10.00 GBP\n\
             2024-06-01 SELL ACME 100 @ 15.00 GBP\n\
             2024-07-01 BUY ACME 100 @ 14.00 GBP\n\
             2024-08-15 SELL ACME 100 @ 16.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 2);
        let june = &match_plan.disposals[0];
        assert!(june.same_day.is_none());
        assert!(june.section_104.is_none());
        assert_eq!(june.bed_and_breakfast.len(), 1);
        let leg = &june.bed_and_breakfast[0];
        assert_eq!(leg.buy, buy_id(&stream, "2024-07-01", "ACME"));
        assert_eq!(leg.acquisition_date.to_string(), "2024-07-01");
        assert_eq!(leg.quantity_at_sell_scale, dec!(100));
        assert_eq!(leg.quantity_at_buy_scale, dec!(100));
        assert_eq!(
            match_plan
                .bnb_reservations
                .get(&buy_id(&stream, "2024-07-01", "ACME")),
            Some(&Quantity::from(dec!(100)))
        );
        let august = &match_plan.disposals[1];
        assert!(august.bed_and_breakfast.is_empty());
        assert_eq!(
            august.section_104.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(100)))
        );
    }

    #[test]
    fn bnb_window_excludes_day_31() {
        // 1 Jun -> 2 Jul is days_diff 31: outside the window, falls to S104.
        let (_, match_plan) = stream_and_plan(
            "2024-01-15 BUY ACME 100 @ 10.00 GBP\n\
             2024-06-01 SELL ACME 100 @ 15.00 GBP\n\
             2024-07-02 BUY ACME 100 @ 14.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 1);
        let disposal = &match_plan.disposals[0];
        assert!(disposal.bed_and_breakfast.is_empty());
        assert_eq!(
            disposal
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(100)))
        );
        assert!(match_plan.bnb_reservations.is_empty());
    }

    #[test]
    fn bnb_matches_chronologically_earliest_first() {
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 100 @ 10.00 GBP\n\
             2024-02-01 SELL ABC 50 @ 12.00 GBP\n\
             2024-02-05 BUY ABC 20 @ 11.00 GBP\n\
             2024-02-15 BUY ABC 40 @ 11.50 GBP\n",
        );
        let disposal = &match_plan.disposals[0];
        assert_eq!(disposal.bed_and_breakfast.len(), 2);
        assert_eq!(
            disposal.bed_and_breakfast[0].buy,
            buy_id(&stream, "2024-02-05", "ABC")
        );
        assert_eq!(
            disposal.bed_and_breakfast[0].quantity_at_sell_scale,
            dec!(20)
        );
        assert_eq!(
            disposal.bed_and_breakfast[1].buy,
            buy_id(&stream, "2024-02-15", "ABC")
        );
        assert_eq!(
            disposal.bed_and_breakfast[1].quantity_at_sell_scale,
            dec!(30)
        );
        assert!(disposal.section_104.is_none());
    }

    #[test]
    fn same_day_reservation_shields_future_buy_from_bnb() {
        // TCGA92/S106A(9): the 2 Feb same-day claim (30) is reserved before
        // the 1 Feb disposal may B&B-consume the 2 Feb buy of 50.
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY SNAP 100 @ 10.00 GBP\n\
             2024-02-01 SELL SNAP 60 @ 12.00 GBP\n\
             2024-02-02 BUY SNAP 50 @ 11.00 GBP\n\
             2024-02-02 SELL SNAP 30 @ 11.50 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 2);
        let feb1 = &match_plan.disposals[0];
        assert_eq!(feb1.bed_and_breakfast.len(), 1);
        assert_eq!(feb1.bed_and_breakfast[0].quantity_at_sell_scale, dec!(20));
        assert_eq!(
            feb1.section_104.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(40)))
        );
        let feb2 = &match_plan.disposals[1];
        assert_eq!(
            feb2.same_day.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(30)))
        );
        assert!(feb2.bed_and_breakfast.is_empty());
        assert!(feb2.section_104.is_none());
        assert_eq!(
            match_plan
                .bnb_reservations
                .get(&buy_id(&stream, "2024-02-02", "SNAP")),
            Some(&Quantity::from(dec!(20)))
        );
    }

    #[test]
    fn earlier_disposals_reserve_future_buys_before_later_disposals() {
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 100 @ 10.00 GBP\n\
             2024-02-01 SELL ABC 30 @ 12.00 GBP\n\
             2024-02-03 SELL ABC 30 @ 12.00 GBP\n\
             2024-02-10 BUY ABC 40 @ 11.00 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 2);
        let first = &match_plan.disposals[0];
        assert_eq!(first.bed_and_breakfast[0].quantity_at_sell_scale, dec!(30));
        assert!(first.section_104.is_none());
        let second = &match_plan.disposals[1];
        assert_eq!(second.bed_and_breakfast[0].quantity_at_sell_scale, dec!(10));
        assert_eq!(
            second.section_104.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(20)))
        );
        assert_eq!(
            match_plan
                .bnb_reservations
                .get(&buy_id(&stream, "2024-02-10", "ABC")),
            Some(&Quantity::from(dec!(40)))
        );
    }

    #[test]
    fn partial_first_use_does_not_strip_same_day_shield() {
        // F1 repro: an earlier disposal that only partially uses its B&B
        // reservation must not strip the Same Day shield protecting the
        // buy-date's own same-day SELL. shield(Feb10) = min(sell 30, buy 50) =
        // 30, leaving 20 of the Feb10 buy for B&B from the two earlier sells.
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 200 @ 10.00 GBP\n\
             2024-02-01 SELL ABC 5 @ 12.00 GBP\n\
             2024-02-03 SELL ABC 100 @ 12.00 GBP\n\
             2024-02-10 BUY ABC 50 @ 11.00 GBP\n\
             2024-02-10 SELL ABC 30 @ 11.50 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 3);

        let feb1 = &match_plan.disposals[0];
        assert_eq!(feb1.bed_and_breakfast.len(), 1);
        assert_eq!(feb1.bed_and_breakfast[0].quantity_at_sell_scale, dec!(5));
        assert!(feb1.section_104.is_none());

        let feb3 = &match_plan.disposals[1];
        assert_eq!(feb3.bed_and_breakfast.len(), 1);
        assert_eq!(feb3.bed_and_breakfast[0].quantity_at_sell_scale, dec!(15));
        assert_eq!(
            feb3.section_104.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(85)))
        );

        // The protected same-day SELL claims the full 30 against the Feb10 buy,
        // not the S104 pool (the bug matched it from the pool at average cost).
        let feb10 = &match_plan.disposals[2];
        assert_eq!(
            feb10.same_day.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(30)))
        );
        assert!(feb10.bed_and_breakfast.is_empty());
        assert!(feb10.section_104.is_none());

        assert_eq!(
            match_plan
                .bnb_reservations
                .get(&buy_id(&stream, "2024-02-10", "ABC")),
            Some(&Quantity::from(dec!(20)))
        );
    }

    #[test]
    fn same_day_buy_below_sell_caps_shield_at_buy() {
        // docs/spec.md: a same-day SELL exceeding the same-day acquisition
        // reserves only what was bought, so an earlier disposal's B&B sees
        // nothing of that buy. shield = min(sell 30, buy 20) = 20.
        let (_, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 100 @ 10.00 GBP\n\
             2024-02-01 SELL ABC 50 @ 12.00 GBP\n\
             2024-02-10 BUY ABC 20 @ 11.00 GBP\n\
             2024-02-10 SELL ABC 30 @ 11.50 GBP\n",
        );
        assert_eq!(match_plan.disposals.len(), 2);
        // The Feb10 buy of 20 is fully shielded, so Feb1 falls entirely to S104.
        let feb1 = &match_plan.disposals[0];
        assert!(feb1.bed_and_breakfast.is_empty());
        assert_eq!(
            feb1.section_104.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(50)))
        );
        // Feb10 same-day claims min(sell 30, buy 20) = 20; remaining 10 from S104.
        let feb10 = &match_plan.disposals[1];
        assert_eq!(
            feb10.same_day.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(20)))
        );
        assert_eq!(
            feb10.section_104.as_ref().map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(10)))
        );
    }

    #[test]
    fn split_in_window_maps_quantities_between_scales() {
        // SPLIT 2 between sell and buy: 8 post-split shares cover 4
        // pre-split shares (division-then-min shape).
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 20 @ 100.00 GBP\n\
             2024-02-01 SELL ABC 10 @ 120.00 GBP\n\
             2024-02-10 SPLIT ABC RATIO 2\n\
             2024-02-20 BUY ABC 8 @ 60.00 GBP\n",
        );
        let disposal = &match_plan.disposals[0];
        let leg = &disposal.bed_and_breakfast[0];
        assert_eq!(leg.quantity_at_sell_scale, dec!(4));
        assert_eq!(leg.quantity_at_buy_scale, dec!(8));
        assert_eq!(
            leg.quantity_at_buy_scale,
            leg.quantity_at_sell_scale
                .multiplied(&Quantity::from(dec!(2)))
        );
        assert_eq!(
            disposal
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(6)))
        );
        assert_eq!(
            match_plan
                .bnb_reservations
                .get(&buy_id(&stream, "2024-02-20", "ABC")),
            Some(&Quantity::from(dec!(8)))
        );
    }

    #[test]
    fn unsplit_in_window_maps_quantities_between_scales() {
        // UNSPLIT 2 between sell and buy: 4 post-unsplit shares cover 8
        // pre-unsplit shares.
        let (_, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 20 @ 10.00 GBP\n\
             2024-02-01 SELL ABC 10 @ 12.00 GBP\n\
             2024-02-10 UNSPLIT ABC RATIO 2\n\
             2024-02-20 BUY ABC 4 @ 25.00 GBP\n",
        );
        let disposal = &match_plan.disposals[0];
        let leg = &disposal.bed_and_breakfast[0];
        assert_eq!(leg.quantity_at_sell_scale, dec!(8));
        assert_eq!(leg.quantity_at_buy_scale, dec!(4));
        assert_eq!(
            disposal
                .section_104
                .as_ref()
                .map(|leg| leg.quantity.clone()),
            Some(Quantity::from(dec!(2)))
        );
    }

    #[test]
    fn unsplit_indivisible_holding_errors() {
        // 10 shares cannot consolidate 3-for-1 into whole shares (CG51746).
        let err = plan_err(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-06-01 UNSPLIT ABC RATIO 3\n",
        );
        assert!(matches!(
            err,
            CgtError::UnsplitIndivisibleHolding { ref ticker, .. } if ticker == "ABC"
        ));
    }

    #[test]
    fn unsplit_exact_holding_consolidates() {
        let (_, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 12 @ 10.00 GBP\n\
             2024-06-01 UNSPLIT ABC RATIO 3\n",
        );
        assert!(match_plan.disposals.is_empty());
    }

    #[test]
    fn capreturn_in_window_is_ignored_by_bnb() {
        let (stream, match_plan) = stream_and_plan(
            "2024-01-01 BUY ABC 10 @ 10.00 GBP\n\
             2024-02-01 SELL ABC 5 @ 12.00 GBP\n\
             2024-02-05 CAPRETURN ABC 5 TOTAL 10.00 GBP\n\
             2024-02-10 BUY ABC 5 @ 11.00 GBP\n",
        );
        let disposal = &match_plan.disposals[0];
        assert_eq!(disposal.bed_and_breakfast.len(), 1);
        assert_eq!(
            disposal.bed_and_breakfast[0].buy,
            buy_id(&stream, "2024-02-10", "ABC")
        );
        assert_eq!(
            disposal.bed_and_breakfast[0].quantity_at_sell_scale,
            dec!(5)
        );
    }
}
