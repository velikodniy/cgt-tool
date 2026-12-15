//! Input normalization: GBP conversion, stable date sort, day grouping, and
//! true (date, ticker, side) trade aggregation into an indexed event stream.
//!
//! Same-day buys/sells of one ticker aggregate into ONE event per side,
//! regardless of how the input rows are interleaved: same-day trades form a
//! single acquisition and a single disposal (CG51560), and the holding
//! check downstream applies to the merged day total.

use std::collections::HashMap;

use chrono::{Datelike, NaiveDate};
use rust_decimal::Decimal;

use crate::error::CgtError;
use crate::model::{Operation, Transaction};
use crate::money::precision::{decimal, rational};
use crate::money::{CurrencyAmount, FxRates, checked, exact_add};

/// Position of an event in its [`EventStream`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub(crate) struct EventId(usize);

impl EventId {
    /// Index into the stream's event list. Only the tests inspect raw
    /// positions; the engine addresses events through the stream's indexes.
    #[cfg(test)]
    pub(crate) fn index(self) -> usize {
        self.0
    }
}

/// One side (buy or sell) of a day's trading in one ticker, aggregated.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct Trade {
    pub(crate) quantity: Decimal,
    /// Exact gross trade total in GBP.
    pub(crate) gross: Decimal,
    /// Total fees in GBP.
    pub(crate) fees: Decimal,
}

#[derive(Debug, Clone, PartialEq)]
pub(crate) enum EventKind {
    /// All buys of one ticker on one day.
    Buy(Trade),
    /// All sells of one ticker on one day.
    Sell(Trade),
    Split {
        ratio: Decimal,
    },
    Unsplit {
        ratio: Decimal,
    },
    /// Value-domain pass-through: no effect on quantity matching.
    Dividend {
        total_value: Decimal,
        tax_paid: Decimal,
    },
    /// Value-domain pass-through: no effect on quantity matching.
    Accumulation {
        quantity: Decimal,
        total_value: Decimal,
        tax_paid: Decimal,
    },
    /// Value-domain pass-through: no effect on quantity matching.
    CapitalReturn {
        quantity: Decimal,
        total_value: Decimal,
        fees: Decimal,
    },
}

#[derive(Debug, Clone, PartialEq)]
pub(crate) struct Event {
    pub(crate) id: EventId,
    pub(crate) date: NaiveDate,
    pub(crate) ticker: String,
    pub(crate) kind: EventKind,
}

/// Chronological, GBP-converted, aggregated event stream.
///
/// Canonical intra-day order: value events (CAPRETURN, ACCUMULATION,
/// DIVIDEND), then aggregated buys, then aggregated sells, then
/// SPLIT/UNSPLIT. Corporate-action cost adjustments therefore apply before
/// the day's trades, and splits scale quantities only after the day's
/// trades have matched. Relative input order is preserved within each
/// group (stable sort).
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct EventStream {
    events: Vec<Event>,
    events_by_ticker: HashMap<String, Vec<EventId>>,
    day_sells: HashMap<NaiveDate, HashMap<String, Decimal>>,
}

impl EventStream {
    fn new(events: Vec<Event>) -> Self {
        let mut events_by_ticker: HashMap<String, Vec<EventId>> = HashMap::new();
        let mut day_sells: HashMap<NaiveDate, HashMap<String, Decimal>> = HashMap::new();
        for event in &events {
            events_by_ticker
                .entry(event.ticker.clone())
                .or_default()
                .push(event.id);
            if let EventKind::Sell(trade) = &event.kind {
                // Normalization emits one sell per date and ticker.
                day_sells
                    .entry(event.date)
                    .or_default()
                    .insert(event.ticker.clone(), trade.quantity);
            }
        }
        Self {
            events,
            events_by_ticker,
            day_sells,
        }
    }

    pub(crate) fn events(&self) -> &[Event] {
        &self.events
    }

    /// Later events for the same ticker, preserving corporate-action order.
    pub(crate) fn after_for_ticker<'a>(
        &'a self,
        event: &Event,
    ) -> impl Iterator<Item = &'a Event> + use<'a> {
        let ids = self
            .events_by_ticker
            .get(&event.ticker)
            .map(Vec::as_slice)
            .unwrap_or_default();
        let start = ids.partition_point(|id| *id <= event.id);
        ids[start..].iter().filter_map(|id| self.get(*id))
    }

    /// Merged sell quantity for this event's date and ticker.
    pub(crate) fn same_day_sold(&self, event: &Event) -> Decimal {
        self.day_sells
            .get(&event.date)
            .and_then(|sells| sells.get(&event.ticker))
            .copied()
            .unwrap_or_default()
    }

    /// Event by its stable stream position.
    pub(crate) fn get(&self, id: EventId) -> Option<&Event> {
        self.events.get(id.0)
    }
}

struct RawEvent {
    date: NaiveDate,
    ticker: String,
    kind: EventKind,
}

/// Normalize parsed transactions into the engine's event stream.
pub(crate) fn normalize(
    transactions: &[Transaction],
    fx_rates: Option<&FxRates>,
) -> Result<EventStream, CgtError> {
    let mut raw = transactions
        .iter()
        .filter(|tx| {
            !matches!(&tx.operation, Operation::Accumulation { amount, .. } if amount.is_zero())
        })
        .map(|tx| {
            Ok(RawEvent {
                date: tx.date,
                ticker: tx.ticker.clone(),
                kind: kind_to_gbp(&tx.operation, tx.date, fx_rates)
                    .map_err(|error| error.at_transaction(&tx.ticker, tx.date))?,
            })
        })
        .collect::<Result<Vec<_>, CgtError>>()?;

    // Stable sort by date only: input order is preserved within a day.
    raw.sort_by_key(|event| event.date);

    let mut events = Vec::new();
    for day in raw.chunk_by(|a, b| a.date == b.date) {
        push_day(&mut events, day)?;
    }

    Ok(EventStream::new(events))
}

/// Convert one operation to GBP: every monetary field converts at the
/// transaction date; quantities and ratios pass through unchanged.
fn kind_to_gbp(
    operation: &Operation<CurrencyAmount>,
    date: NaiveDate,
    fx_rates: Option<&FxRates>,
) -> Result<EventKind, CgtError> {
    let trade = |quantity: Decimal,
                 price: &CurrencyAmount,
                 fees: &CurrencyAmount|
     -> Result<Trade, CgtError> {
        let gross = if price.is_gbp() {
            checked(quantity.checked_mul(price.amount), "trade gross total")?
        } else {
            let rates = require_rates(fx_rates, price, date)?;
            let rate = rates.units_per_gbp(price.currency, date)?;
            // Neither a recurring GBP unit price nor the foreign gross
            // has to fit in a decimal if the converted total does.
            decimal(
                &(rational(quantity) * rational(price.amount) / rational(rate)),
                0,
            )?
        };
        Ok(Trade {
            quantity,
            gross,
            fees: amount_to_gbp(fees, date, fx_rates)?,
        })
    };
    match operation {
        Operation::Buy {
            amount,
            price,
            fees,
        } => trade(*amount, price, fees).map(EventKind::Buy),
        Operation::Sell {
            amount,
            price,
            fees,
        } => trade(*amount, price, fees).map(EventKind::Sell),
        Operation::Dividend {
            total_value,
            tax_paid,
        } => Ok(EventKind::Dividend {
            total_value: amount_to_gbp(total_value, date, fx_rates)?,
            tax_paid: amount_to_gbp(tax_paid, date, fx_rates)?,
        }),
        Operation::Accumulation {
            amount,
            total_value,
            tax_paid,
        } => Ok(EventKind::Accumulation {
            quantity: *amount,
            total_value: amount_to_gbp(total_value, date, fx_rates)?,
            tax_paid: amount_to_gbp(tax_paid, date, fx_rates)?,
        }),
        Operation::CapReturn {
            amount,
            total_value,
            fees,
        } => Ok(EventKind::CapitalReturn {
            quantity: *amount,
            total_value: amount_to_gbp(total_value, date, fx_rates)?,
            fees: amount_to_gbp(fees, date, fx_rates)?,
        }),
        Operation::Split { ratio } => Ok(EventKind::Split { ratio: *ratio }),
        Operation::Unsplit { ratio } => Ok(EventKind::Unsplit { ratio: *ratio }),
    }
}

/// Convert an amount to GBP: GBP passes through without consulting the
/// rate provider; for non-GBP amounts missing rates produce a `MissingFxRate`
/// error naming the currency and transaction month.
fn amount_to_gbp(
    amount: &CurrencyAmount,
    date: NaiveDate,
    fx_rates: Option<&FxRates>,
) -> Result<Decimal, CgtError> {
    if amount.is_gbp() {
        return Ok(amount.amount);
    }
    Ok(amount.to_gbp(date, require_rates(fx_rates, amount, date)?)?)
}

fn require_rates<'a>(
    rates: Option<&'a FxRates>,
    amount: &CurrencyAmount,
    date: NaiveDate,
) -> Result<&'a FxRates, CgtError> {
    rates.ok_or_else(|| CgtError::MissingFxRate {
        currency: amount.code().to_string(),
        year: date.year(),
        month: date.month(),
    })
}

/// Aggregate one day's raw events and append them in canonical order.
fn push_day(events: &mut Vec<Event>, day: &[RawEvent]) -> Result<(), CgtError> {
    let Some(first) = day.first() else {
        return Ok(());
    };
    let date = first.date;

    let mut leading: Vec<(String, EventKind)> = Vec::new();
    let mut buys: Vec<(String, Trade)> = Vec::new();
    let mut sells: Vec<(String, Trade)> = Vec::new();
    let mut trailing: Vec<(String, EventKind)> = Vec::new();

    for event in day {
        match &event.kind {
            EventKind::Buy(trade) => merge_into(&mut buys, &event.ticker, trade)
                .map_err(|error| error.at_transaction(&event.ticker, date))?,
            EventKind::Sell(trade) => merge_into(&mut sells, &event.ticker, trade)
                .map_err(|error| error.at_transaction(&event.ticker, date))?,
            EventKind::Split { .. } | EventKind::Unsplit { .. } => {
                trailing.push((event.ticker.clone(), event.kind.clone()));
            }
            EventKind::Dividend { .. }
            | EventKind::Accumulation { .. }
            | EventKind::CapitalReturn { .. } => {
                leading.push((event.ticker.clone(), event.kind.clone()));
            }
        }
    }

    // Canonical value-event order (CAPRETURN, ACCUMULATION, DIVIDEND), so the
    // stream does not depend on input row order.
    leading.sort_by_key(|(_, kind)| value_event_rank(kind));
    for (ticker, kind) in leading {
        push_event(events, date, ticker, kind);
    }
    for (ticker, trade) in buys {
        push_event(events, date, ticker, EventKind::Buy(trade));
    }
    for (ticker, trade) in sells {
        push_event(events, date, ticker, EventKind::Sell(trade));
    }
    for (ticker, kind) in trailing {
        push_event(events, date, ticker, kind);
    }
    Ok(())
}

/// Canonical same-day order for value events (lower applies first).
fn value_event_rank(kind: &EventKind) -> u8 {
    match kind {
        EventKind::CapitalReturn { .. } => 0,
        EventKind::Accumulation { .. } => 1,
        EventKind::Dividend { .. } => 2,
        _ => 3,
    }
}

/// Fold a trade into its ticker's bucket, preserving first-occurrence order.
fn merge_into(
    side: &mut Vec<(String, Trade)>,
    ticker: &str,
    trade: &Trade,
) -> Result<(), CgtError> {
    match side
        .iter_mut()
        .find(|(existing, _)| existing.as_str() == ticker)
    {
        Some((_, existing)) => merge_trades(existing, trade)?,
        None => side.push((ticker.to_string(), trade.clone())),
    }
    Ok(())
}

/// Aggregate exact monetary totals without an intermediate unit price.
fn merge_trades(current: &mut Trade, next: &Trade) -> Result<(), CgtError> {
    current.gross = checked(
        current.gross.checked_add(next.gross),
        "same-day gross total",
    )?;
    current.quantity = checked(
        exact_add(current.quantity, next.quantity),
        "same-day quantity total",
    )?;
    current.fees = checked(current.fees.checked_add(next.fees), "same-day fee total")?;
    Ok(())
}

fn push_event(events: &mut Vec<Event>, date: NaiveDate, ticker: String, kind: EventKind) {
    let id = EventId(events.len());
    events.push(Event {
        id,
        date,
        ticker,
        kind,
    });
}

#[cfg(test)]
mod tests {
    use rust_decimal::Decimal;
    use rust_decimal_macros::dec;

    use super::{EventKind, EventStream, normalize};
    use crate::error::CgtError;
    use crate::money::{Currency, FxRates};

    fn stream(input: &str, fx_rates: Option<&FxRates>) -> EventStream {
        let transactions = crate::dsl::parse(input).expect("test DSL parses");
        normalize(&transactions, fx_rates).expect("test input normalizes")
    }

    fn usd_rates(year: i32, month: u32, units_per_gbp: Decimal) -> FxRates {
        FxRates::fixed([(Currency::USD, year, month, units_per_gbp)])
    }

    #[test]
    fn empty_input_yields_empty_stream() {
        let stream = stream("", None);
        assert!(stream.events().is_empty());
    }

    #[test]
    fn interleaved_same_day_trades_aggregate_per_side() {
        // Interleaved buy/sell/buy of one ticker on one day becomes ONE buy
        // event and ONE sell event, regardless of row adjacency.
        let stream = stream(
            "2024-03-01 BUY ABC 10 @ 10.00 GBP FEES 1.00 GBP\n\
             2024-03-01 SELL ABC 5 @ 11.00 GBP\n\
             2024-03-01 BUY ABC 20 @ 12.00 GBP FEES 2.00 GBP\n",
            None,
        );
        let events = stream.events();
        assert_eq!(events.len(), 2);
        for (position, event) in events.iter().enumerate() {
            assert_eq!(event.id.index(), position);
            assert_eq!(event.ticker, "ABC");
        }
        let EventKind::Buy(buy) = &events[0].kind else {
            panic!("first event must be the merged buy, got {:?}", events[0]);
        };
        assert_eq!(buy.quantity, dec!(30));
        assert_eq!(buy.gross, dec!(340));
        assert_eq!(buy.fees, dec!(3));
        let EventKind::Sell(sell) = &events[1].kind else {
            panic!("second event must be the merged sell, got {:?}", events[1]);
        };
        assert_eq!(sell.quantity, dec!(5));
        assert_eq!(sell.gross, dec!(55));
        assert_eq!(sell.fees, Decimal::ZERO);
    }

    #[test]
    fn three_way_merge_preserves_exact_totals() {
        // The gross total is the sum of all three acquisition amounts.
        let stream = stream(
            "2018-08-28 BUY GB00B41YBW71 10 @ 8 FEES 2\n\
             2018-10-28 SELL GB00B41YBW71 10 @ 7 FEES 12.5\n\
             2018-08-28 BUY GB00B41YBW71 10 @ 10 FEES 2\n\
             2018-10-28 SELL GB00B41YBW71 10 @ 9 FEES 2\n\
             2018-08-28 BUY GB00B41YBW71 10 @ 5 FEES 12.5\n",
            None,
        );
        let events = stream.events();
        assert_eq!(events.len(), 2);
        let EventKind::Buy(buy) = &events[0].kind else {
            panic!("expected merged buy first, got {:?}", events[0]);
        };
        assert_eq!(buy.quantity, dec!(30));
        assert_eq!(buy.gross, dec!(230));
        assert_eq!(buy.fees, dec!(16.5));
        let EventKind::Sell(sell) = &events[1].kind else {
            panic!("expected merged sell second, got {:?}", events[1]);
        };
        assert_eq!(sell.quantity, dec!(20));
        assert_eq!(sell.gross, dec!(160));
        assert_eq!(sell.fees, dec!(14.5));
    }

    #[test]
    fn stable_sort_and_canonical_intra_day_order() {
        let stream = stream(
            "2024-05-02 BUY ZZZ 1 @ 1.00 GBP\n\
             2024-05-01 UNSPLIT AAA RATIO 3\n\
             2024-05-01 SELL AAA 5 @ 2.00 GBP\n\
             2024-05-01 DIVIDEND AAA TOTAL 10 TAX 1\n\
             2024-05-01 BUY AAA 5 @ 2.00 GBP\n\
             2024-05-01 SPLIT AAA RATIO 2\n\
             2024-05-02 BUY AAA 1 @ 1.00 GBP\n",
            None,
        );
        let events = stream.events();
        assert_eq!(events.len(), 7);
        // Day 1: value events, buys, sells, then splits in input order.
        assert!(matches!(
            &events[0].kind,
            EventKind::Dividend { total_value, tax_paid }
                if *total_value == dec!(10) && *tax_paid == dec!(1)
        ));
        assert!(matches!(&events[1].kind, EventKind::Buy(_)));
        assert!(matches!(&events[2].kind, EventKind::Sell(_)));
        assert!(matches!(
            &events[3].kind,
            EventKind::Unsplit { ratio } if *ratio == dec!(3)
        ));
        assert!(matches!(
            &events[4].kind,
            EventKind::Split { ratio } if *ratio == dec!(2)
        ));
        // Day 2: stable sort keeps ZZZ (input line 1) before AAA.
        assert_eq!(events[5].ticker, "ZZZ");
        assert_eq!(events[6].ticker, "AAA");
        assert!(matches!(&events[5].kind, EventKind::Buy(_)));
        assert!(matches!(&events[6].kind, EventKind::Buy(_)));
    }

    #[test]
    fn value_events_pass_through_with_fx_conversion() {
        let rates = usd_rates(2024, 3, dec!(1.25));
        let stream = stream(
            "2024-03-15 DIVIDEND ABC TOTAL 100.00 USD TAX 10.00 USD\n\
             2024-03-15 ACCUMULATION ABC 7 TOTAL 50.00 USD TAX 2.50 USD\n\
             2024-03-15 CAPRETURN ABC 7 TOTAL 25.00 USD FEES 2.50 USD\n",
            Some(&rates),
        );
        // Emitted in canonical order (CAPRETURN, ACCUMULATION, DIVIDEND),
        // not the input order.
        let events = stream.events();
        assert_eq!(events.len(), 3);
        assert!(matches!(
            &events[0].kind,
            EventKind::CapitalReturn { quantity, total_value, fees }
                if *quantity == dec!(7) && *total_value == dec!(20) && *fees == dec!(2)
        ));
        assert!(matches!(
            &events[1].kind,
            EventKind::Accumulation { quantity, total_value, tax_paid }
                if *quantity == dec!(7) && *total_value == dec!(40) && *tax_paid == dec!(2)
        ));
        assert!(matches!(
            &events[2].kind,
            EventKind::Dividend { total_value, tax_paid }
                if *total_value == dec!(80) && *tax_paid == dec!(8)
        ));
    }

    #[test]
    fn value_event_order_is_independent_of_input_order() {
        let a = stream(
            "2024-03-15 ACCUMULATION ABC 7 TOTAL 50.00 GBP TAX 0\n\
             2024-03-15 CAPRETURN ABC 7 TOTAL 25.00 GBP FEES 0\n",
            None,
        );
        let b = stream(
            "2024-03-15 CAPRETURN ABC 7 TOTAL 25.00 GBP FEES 0\n\
             2024-03-15 ACCUMULATION ABC 7 TOTAL 50.00 GBP TAX 0\n",
            None,
        );
        assert_eq!(a.events(), b.events());
    }

    #[test]
    fn usd_trade_converts_at_monthly_rate() {
        let rates = usd_rates(2024, 3, dec!(1.25));
        let stream = stream(
            "2024-03-15 BUY ABC 10 @ 150.00 USD FEES 5.00 USD\n",
            Some(&rates),
        );
        let EventKind::Buy(buy) = &stream.events()[0].kind else {
            panic!("expected buy event");
        };
        assert_eq!(buy.quantity, dec!(10));
        assert_eq!(buy.gross, dec!(1200));
        assert_eq!(buy.fees, dec!(4));
    }

    #[test]
    fn gbp_amounts_bypass_fx_rates() {
        // GBP amounts do not require an FX rate provider.
        let stream = stream(
            "2024-03-15 BUY ABC 10 @ 150.00 GBP FEES 5.00 GBP\n\
             2024-03-16 DIVIDEND ABC TOTAL 10.00 GBP\n",
            None,
        );
        assert_eq!(stream.events().len(), 2);
    }

    #[test]
    fn missing_fx_rate_without_rates_names_currency_and_month() {
        let transactions =
            crate::dsl::parse("2024-03-15 BUY ABC 10 @ 150.00 USD\n").expect("parses");
        let err = normalize(&transactions, None).expect_err("must fail without rates");
        assert!(matches!(
            err,
            CgtError::MissingFxRate { ref currency, year: 2024, month: 3 } if currency == "USD"
        ));
    }

    #[test]
    fn missing_fx_rate_with_rates_missing_month_names_currency_and_month() {
        let rates = usd_rates(2024, 2, dec!(1.25));
        let transactions =
            crate::dsl::parse("2024-03-15 BUY ABC 10 @ 150.00 USD\n").expect("parses");
        let err = normalize(&transactions, Some(&rates)).expect_err("must fail for missing month");
        assert!(matches!(
            err,
            CgtError::MissingFxRate { ref currency, year: 2024, month: 3 } if currency == "USD"
        ));
    }
}
