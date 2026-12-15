use crate::error::ConvertError;
use chrono::NaiveDate;
use rust_decimal::Decimal;
use serde::Deserialize;
use std::collections::{HashMap, HashSet};

/// Equity awards retain every candidate until the deposit is resolved.
#[derive(Debug, Clone)]
pub struct AwardsData {
    by_symbol: HashMap<String, Vec<Award>>,
}

/// Fair market value and acquisition date from an award.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AwardLookup {
    pub fmv: Decimal,
    pub vest_date: NaiveDate,
}

#[derive(Debug, Clone)]
struct Award {
    id: usize,
    values: Vec<AwardValue>,
    deposit: Option<Deposit>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct AwardValue {
    pub(super) lookup: AwardLookup,
    pub(super) settlement: Option<Settlement>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct Settlement {
    pub(super) gross: Decimal,
    pub(super) net: Decimal,
    pub(super) withheld: Decimal,
    pub(super) sale_price: Option<Decimal>,
}

#[derive(Debug, Clone, Copy)]
struct Deposit {
    date: NaiveDate,
    quantity: Option<Decimal>,
}

impl AwardsData {
    fn candidates(&self, symbol: &str) -> &[Award] {
        self.by_symbol
            .get(symbol)
            .map(Vec::as_slice)
            .unwrap_or_default()
    }

    pub(super) fn resolve_acquisition(
        &self,
        date: NaiveDate,
        symbol: &str,
        quantity: Decimal,
        used_awards: &mut HashSet<usize>,
    ) -> Result<&AwardValue, ConvertError> {
        let awards = self.candidates(symbol);
        let has_deposit = awards
            .iter()
            .any(|award| award.deposit.is_some_and(|deposit| deposit.date == date));
        let missing = || ConvertError::MissingFairMarketValue {
            date: date.to_string(),
            symbol: symbol.to_string(),
        };
        let mut resolved = None;
        let mut unused_id = None;
        for award in awards {
            if has_deposit {
                let Some(deposit) = award.deposit.filter(|deposit| deposit.date == date) else {
                    continue;
                };
                if deposit.quantity.is_none_or(|amount| amount == quantity)
                    && award.values.is_empty()
                {
                    return Err(missing());
                }
            }
            for value in &award.values {
                let settlement_matches = value.settlement.is_some_and(|settlement| {
                    settlement.net == quantity || settlement.gross == quantity
                });
                let matches = if has_deposit {
                    award.deposit.is_some_and(|deposit| {
                        deposit.quantity.is_none_or(|amount| amount == quantity)
                    }) || settlement_matches
                } else {
                    within_lookback(date, value.lookup.vest_date)
                        && (value.settlement.is_none() || settlement_matches)
                };
                if !matches {
                    continue;
                }
                if resolved.is_some_and(|previous| previous != value) {
                    return Err(ConvertError::InvalidTransaction(format!(
                        "Ambiguous awards for {symbol} deposit of {quantity} shares on {date}"
                    )));
                }
                resolved = Some(value);
                if !used_awards.contains(&award.id) {
                    unused_id = Some(award.id);
                }
            }
        }
        let value = resolved.ok_or_else(missing)?;
        if value.settlement.is_some() {
            let id = unused_id.ok_or_else(|| {
                ConvertError::InvalidTransaction(format!(
                    "More deposits than matching awards for {symbol} on {date}"
                ))
            })?;
            used_awards.insert(id);
        }
        Ok(value)
    }

    /// Get the closest vest within seven days of the supplied date.
    /// When entries share a vest date, the last export entry wins.
    /// Conversion uses deposit reconciliation instead of this legacy lookup.
    pub fn get_fmv(&self, date: &NaiveDate, symbol: &str) -> Result<AwardLookup, ConvertError> {
        self.candidates(&symbol.to_ascii_uppercase())
            .iter()
            .rev()
            .flat_map(|award| award.values.iter().rev().map(|value| &value.lookup))
            .filter(|value| within_lookback(*date, value.vest_date))
            .min_by_key(|value| date.signed_duration_since(value.vest_date).num_days())
            .cloned()
            .ok_or_else(|| ConvertError::MissingFairMarketValue {
                date: date.to_string(),
                symbol: symbol.to_string(),
            })
    }
}

fn within_lookback(deposit_date: NaiveDate, vest_date: NaiveDate) -> bool {
    (0..=7).contains(&deposit_date.signed_duration_since(vest_date).num_days())
}

/// Schwab equity awards JSON structure
#[derive(Debug, Deserialize)]
struct AwardsJson {
    #[serde(rename = "Transactions")]
    transactions: Vec<AwardTransaction>,
}

#[derive(Debug, Deserialize)]
struct AwardTransaction {
    #[serde(rename = "Date")]
    date: String,
    #[serde(rename = "Action")]
    action: Option<String>,
    #[serde(rename = "Symbol")]
    symbol: String,
    #[serde(rename = "Quantity")]
    quantity: Option<String>,
    #[serde(rename = "TransactionDetails")]
    #[serde(default)]
    transaction_details: Vec<AwardTransactionDetails>,
}

#[derive(Debug, Deserialize)]
struct AwardTransactionDetails {
    #[serde(rename = "Details")]
    details: Option<AwardDetails>,
}

#[derive(Debug, Deserialize)]
struct AwardDetails {
    #[serde(rename = "FairMarketValuePrice")]
    fair_market_value_price: Option<String>,
    #[serde(rename = "VestDate")]
    vest_date: Option<String>,
    #[serde(rename = "VestFairMarketValue")]
    vest_fair_market_value: Option<String>,
    #[serde(rename = "NetSharesDeposited")]
    net_shares: Option<String>,
    #[serde(rename = "SharesSoldWithheldForTaxes")]
    withheld_shares: Option<String>,
    #[serde(rename = "SalePrice")]
    sale_price: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AwardAction {
    Vesting,
    NonVesting,
    Unknown,
}

fn classify_award_action(action: Option<&str>) -> AwardAction {
    match action.map(str::trim) {
        Some("Deposit") | Some("Lapse") | Some("Sale") | Some("Forced Quick Sell") => {
            AwardAction::Vesting
        }
        Some("Wire Transfer")
        | Some("Tax Withholding")
        | Some("Tax Reversal")
        | Some("Forced Disbursement") => AwardAction::NonVesting,
        Some(_) | None => AwardAction::Unknown,
    }
}

fn parse_award_date(date_str: &str) -> Result<NaiveDate, ConvertError> {
    NaiveDate::parse_from_str(date_str, "%m/%d/%Y")
        .map_err(|_| ConvertError::InvalidDate(date_str.to_string()))
}

fn extract_award_fmv(
    details: &AwardDetails,
    parent_date: NaiveDate,
) -> Result<Option<(AwardLookup, bool)>, ConvertError> {
    let vest_date = details
        .vest_date
        .as_deref()
        .map(parse_award_date)
        .transpose()?
        .unwrap_or(parent_date);
    let (price, preferred) = match details.vest_fair_market_value.as_deref() {
        Some(price) => (price, true),
        None => match details.fair_market_value_price.as_deref() {
            Some(price) => (price, false),
            None => return Ok(None),
        },
    };
    Ok(super::parse_dollar_amount(price)?.map(|fmv| (AwardLookup { fmv, vest_date }, preferred)))
}

fn extract_settlement(
    details: &AwardDetails,
    gross: Option<Decimal>,
    symbol: &str,
    date: NaiveDate,
) -> Result<Option<Settlement>, ConvertError> {
    let parse = |raw: Option<&str>| {
        raw.map(super::parse_dollar_amount)
            .transpose()
            .map(Option::flatten)
    };
    let (Some(gross), Some(net), Some(withheld)) = (
        gross,
        parse(details.net_shares.as_deref())?,
        parse(details.withheld_shares.as_deref())?,
    ) else {
        return Ok(None);
    };
    let sale_price = parse(details.sale_price.as_deref())?;
    if gross <= Decimal::ZERO
        || net < Decimal::ZERO
        || withheld < Decimal::ZERO
        || net.checked_add(withheld) != Some(gross)
        || sale_price.is_some_and(|price| price < Decimal::ZERO)
    {
        return Err(ConvertError::InvalidTransaction(format!(
            "Conflicting award share or sale data for {symbol} on {date}"
        )));
    }
    Ok(Some(Settlement {
        gross,
        net,
        withheld,
        sale_price,
    }))
}

/// Parse Schwab equity awards JSON
pub fn parse_awards_json(json_content: &str) -> Result<AwardsData, ConvertError> {
    let awards_json: AwardsJson = serde_json::from_str(json_content)?;

    let mut by_symbol: HashMap<String, Vec<Award>> = HashMap::new();

    for (id, award) in awards_json.transactions.into_iter().enumerate() {
        let parent_date = parse_award_date(&award.date)?;
        let action = award.action.as_deref().map(str::trim);
        let action_kind = classify_award_action(action);
        let is_deposit = matches!(action, Some("Deposit") | None);

        if award.transaction_details.is_empty() && !is_deposit {
            if action_kind != AwardAction::Vesting {
                continue;
            }

            let action_label = award
                .action
                .as_deref()
                .map(str::trim)
                .filter(|value| !value.is_empty())
                .unwrap_or("Unknown");
            return Err(ConvertError::InvalidTransaction(format!(
                "Award entry missing TransactionDetails for {} on {} (action: {})",
                award.symbol, award.date, action_label
            )));
        }
        let quantity = award
            .quantity
            .as_deref()
            .map(super::parse_dollar_amount)
            .transpose()?
            .flatten();
        let deposit = is_deposit.then_some(Deposit {
            date: parent_date,
            quantity,
        });
        let mut vest_values = Vec::new();
        let mut fallback_values = Vec::new();
        for details in award
            .transaction_details
            .iter()
            .filter_map(|detail| detail.details.as_ref())
        {
            if let Some((lookup, preferred)) = extract_award_fmv(details, parent_date)? {
                let settlement = extract_settlement(details, quantity, &award.symbol, parent_date)?;
                let value = AwardValue { lookup, settlement };
                if preferred {
                    vest_values.push(value);
                } else {
                    fallback_values.push(value);
                }
            }
        }
        let values = if vest_values.is_empty() {
            fallback_values
        } else {
            vest_values
        };
        if deposit.is_some() || !values.is_empty() {
            let symbol = super::normalize_symbol(award.symbol)?;
            by_symbol.entry(symbol).or_default().push(Award {
                id,
                values,
                deposit,
            });
        }
    }

    Ok(AwardsData { by_symbol })
}

#[cfg(test)]
mod tests {
    use super::*;
    use rust_decimal_macros::dec;

    #[test]
    fn test_parse_awards_json() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/25/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "$125.6445"}}
                    ]
                },
                {
                    "Date": "06/15/2023",
                    "Symbol": "BAR",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "340.50"}}
                    ]
                }
            ]
        }"#;

        let awards = parse_awards_json(json).unwrap();
        let date1 = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        let date2 = NaiveDate::from_ymd_opt(2023, 6, 15).unwrap();

        let lookup1 = awards.get_fmv(&date1, "XYZZ").unwrap();
        assert_eq!(lookup1.fmv, dec!(125.6445));
        assert_eq!(lookup1.vest_date, date1);

        let lookup2 = awards.get_fmv(&date2, "BAR").unwrap();
        assert_eq!(lookup2.fmv, dec!(340.50));
        assert_eq!(lookup2.vest_date, date2);
    }

    #[test]
    fn test_missing_fmv() {
        let json = r#"{"Transactions": []}"#;
        let awards = parse_awards_json(json).unwrap();

        let date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        let result = awards.get_fmv(&date, "XYZZ");

        let Err(ConvertError::MissingFairMarketValue { date, symbol }) = result else {
            unreachable!("Expected MissingFairMarketValue error");
        };
        assert_eq!(symbol, "XYZZ");
        assert!(date.contains("2023-04-25"));
    }

    #[test]
    fn test_json_duplicate_entries_last_wins() {
        let json = r#"{"Transactions": [
            {"Date": "04/25/2023", "Symbol": "XYZZ", "TransactionDetails": [{"Details": {"FairMarketValuePrice": "100.00"}}]},
            {"Date": "04/25/2023", "Symbol": "XYZZ", "TransactionDetails": [{"Details": {"FairMarketValuePrice": "125.00"}}]}
        ]}"#;

        let awards = parse_awards_json(json).unwrap();
        let date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        assert_eq!(awards.get_fmv(&date, "XYZZ").unwrap().fmv, dec!(125.00));
    }

    #[test]
    fn test_wire_transfer_with_empty_details_accepted() {
        let json = r#"{"Transactions": [
            {"Date": "04/25/2023", "Action": "Wire Transfer", "Symbol": "XYZZ", "TransactionDetails": []}
        ]}"#;

        let awards = parse_awards_json(json).unwrap();
        let date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        let result = awards.get_fmv(&date, "XYZZ");

        assert!(matches!(
            result,
            Err(ConvertError::MissingFairMarketValue { .. })
        ));
    }

    #[test]
    fn test_unknown_action_missing_transaction_details_is_ignored() {
        let json = r#"{"Transactions": [
            {"Date": "04/25/2023", "Action": "Mystery Action", "Symbol": "XYZZ", "TransactionDetails": []}
        ]}"#;

        let awards = parse_awards_json(json).unwrap();
        let date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        let result = awards.get_fmv(&date, "XYZZ");

        assert!(matches!(
            result,
            Err(ConvertError::MissingFairMarketValue { .. })
        ));
    }

    #[test]
    fn test_json_fmv_various_formats() {
        let json = r#"{"Transactions": [
            {"Date": "04/25/2023", "Symbol": "A", "TransactionDetails": [{"Details": {"FairMarketValuePrice": "$125.00"}}]},
            {"Date": "04/25/2023", "Symbol": "B", "TransactionDetails": [{"Details": {"FairMarketValuePrice": "125.00"}}]},
            {"Date": "04/25/2023", "Symbol": "C", "TransactionDetails": [{"Details": {"FairMarketValuePrice": "$125.6445"}}]},
            {"Date": "04/25/2023", "Symbol": "D", "TransactionDetails": [{"Details": {"FairMarketValuePrice": "0.50"}}]}
        ]}"#;

        let awards = parse_awards_json(json).unwrap();
        let date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();

        assert_eq!(awards.get_fmv(&date, "A").unwrap().fmv, dec!(125.00));
        assert_eq!(awards.get_fmv(&date, "B").unwrap().fmv, dec!(125.00));
        assert_eq!(awards.get_fmv(&date, "C").unwrap().fmv, dec!(125.6445));
        assert_eq!(awards.get_fmv(&date, "D").unwrap().fmv, dec!(0.50));
    }

    #[test]
    fn test_parse_awards_json_with_vest_fields() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/28/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"VestDate": "04/25/2023", "VestFairMarketValue": "$125.50"}}
                    ]
                }
            ]
        }"#;

        let awards = parse_awards_json(json).unwrap();
        let vest_date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();

        // Query directly by vest date (not settlement date) to verify vest field extraction
        let lookup = awards.get_fmv(&vest_date, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(125.50));
        assert_eq!(lookup.vest_date, vest_date);
    }

    #[test]
    fn test_vest_fields_stored_by_vest_date_not_parent_date() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/28/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"VestDate": "04/25/2023", "VestFairMarketValue": "$125.50"}}
                    ]
                }
            ]
        }"#;

        let awards = parse_awards_json(json).unwrap();
        let vest_date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();

        // FMV is stored under vest date, not parent date (04/28)
        let lookup = awards.get_fmv(&vest_date, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(125.50));

        // A query by the parent date (04/28) can still resolve via the 7-day lookback.
        // Use a date outside the lookback range to verify vest-date keyed storage.
        let outside_lookback = NaiveDate::from_ymd_opt(2023, 5, 5).unwrap();
        assert!(awards.get_fmv(&outside_lookback, "XYZZ").is_err());

        // But within lookback from vest date should work
        let within_lookback = NaiveDate::from_ymd_opt(2023, 5, 1).unwrap();
        let lookup2 = awards.get_fmv(&within_lookback, "XYZZ").unwrap();
        assert_eq!(lookup2.vest_date, vest_date);
    }

    #[test]
    fn test_missing_fmv_in_details_returns_missing_error() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/25/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {}}
                    ]
                }
            ]
        }"#;

        let awards = parse_awards_json(json).unwrap();
        let date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        let result = awards.get_fmv(&date, "XYZZ");

        assert!(matches!(
            result,
            Err(ConvertError::MissingFairMarketValue { .. })
        ));
    }

    #[test]
    fn test_multiple_vest_entries_all_inserted() {
        // Multiple TransactionDetails with different vest dates should all be inserted
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/28/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"VestDate": "04/20/2023", "VestFairMarketValue": "$100.00"}},
                        {"Details": {"VestDate": "04/25/2023", "VestFairMarketValue": "$125.50"}}
                    ]
                }
            ]
        }"#;

        let awards = parse_awards_json(json).unwrap();
        let date1 = NaiveDate::from_ymd_opt(2023, 4, 20).unwrap();
        let date2 = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();

        // Both vest entries should be accessible
        let lookup1 = awards.get_fmv(&date1, "XYZZ").unwrap();
        assert_eq!(lookup1.fmv, dec!(100.00));
        assert_eq!(lookup1.vest_date, date1);

        let lookup2 = awards.get_fmv(&date2, "XYZZ").unwrap();
        assert_eq!(lookup2.fmv, dec!(125.50));
        assert_eq!(lookup2.vest_date, date2);
    }

    #[test]
    fn test_fmv_lookback_boundary_7_days() {
        // Test exact boundary of 7-day lookback
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/20/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "125.00"}}
                    ]
                }
            ]
        }"#;
        let awards = parse_awards_json(json).unwrap();
        let vest_date = NaiveDate::from_ymd_opt(2023, 4, 20).unwrap();

        let day0 = NaiveDate::from_ymd_opt(2023, 4, 20).unwrap();
        let lookup = awards.get_fmv(&day0, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(125.00));
        assert_eq!(lookup.vest_date, vest_date);

        let day7 = NaiveDate::from_ymd_opt(2023, 4, 27).unwrap();
        let lookup = awards.get_fmv(&day7, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(125.00));
        assert_eq!(lookup.vest_date, vest_date);

        let day8 = NaiveDate::from_ymd_opt(2023, 4, 28).unwrap();
        assert!(awards.get_fmv(&day8, "XYZZ").is_err());
    }

    #[test]
    fn test_fmv_lookback_prefers_exact_match() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/20/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "120.00"}}
                    ]
                },
                {
                    "Date": "04/25/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "125.00"}}
                    ]
                }
            ]
        }"#;
        let awards = parse_awards_json(json).unwrap();

        let exact_date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        let lookup = awards.get_fmv(&exact_date, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(125.00));
        assert_eq!(lookup.vest_date, exact_date);
    }

    #[test]
    fn test_fmv_lookback_finds_closest() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/20/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "120.00"}}
                    ]
                },
                {
                    "Date": "04/23/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "123.00"}}
                    ]
                }
            ]
        }"#;
        let awards = parse_awards_json(json).unwrap();

        let query_date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        let expected_vest_date = NaiveDate::from_ymd_opt(2023, 4, 23).unwrap();
        let lookup = awards.get_fmv(&query_date, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(123.00));
        assert_eq!(lookup.vest_date, expected_vest_date);
    }

    #[test]
    fn test_fmv_case_insensitive_symbol() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "04/25/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "125.00"}}
                    ]
                }
            ]
        }"#;
        let awards = parse_awards_json(json).unwrap();

        let date = NaiveDate::from_ymd_opt(2023, 4, 25).unwrap();
        assert_eq!(awards.get_fmv(&date, "XYZZ").unwrap().fmv, dec!(125.00));
        assert_eq!(awards.get_fmv(&date, "xyzz").unwrap().fmv, dec!(125.00));
        assert_eq!(awards.get_fmv(&date, "Xyzz").unwrap().fmv, dec!(125.00));
        assert!(awards.get_fmv(&date, "UNKNOWN").is_err());
    }

    #[test]
    fn test_fmv_cross_month_lookback() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "03/28/2023",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "125.00"}}
                    ]
                }
            ]
        }"#;
        let awards = parse_awards_json(json).unwrap();

        let vest_date = NaiveDate::from_ymd_opt(2023, 3, 28).unwrap();
        let april_date = NaiveDate::from_ymd_opt(2023, 4, 3).unwrap();
        let lookup = awards.get_fmv(&april_date, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(125.00));
        assert_eq!(lookup.vest_date, vest_date);
    }

    #[test]
    fn test_fmv_cross_year_lookback() {
        let json = r#"{
            "Transactions": [
                {
                    "Date": "12/28/2022",
                    "Symbol": "XYZZ",
                    "TransactionDetails": [
                        {"Details": {"FairMarketValuePrice": "125.00"}}
                    ]
                }
            ]
        }"#;
        let awards = parse_awards_json(json).unwrap();

        let vest_date = NaiveDate::from_ymd_opt(2022, 12, 28).unwrap();
        let jan_date = NaiveDate::from_ymd_opt(2023, 1, 3).unwrap();
        let lookup = awards.get_fmv(&jan_date, "XYZZ").unwrap();
        assert_eq!(lookup.fmv, dec!(125.00));
        assert_eq!(lookup.vest_date, vest_date);
    }
}
