use crate::error::ConvertError;
use chrono::NaiveDate;
use rust_decimal::Decimal;
use serde::Deserialize;
use std::collections::{HashMap, HashSet};

/// Equity awards retain every candidate until the deposit is resolved.
pub(super) struct AwardsData {
    by_symbol: HashMap<String, Vec<Award>>,
}

struct Award {
    id: usize,
    values: Vec<AwardValue>,
    deposit: Option<Deposit>,
}

#[derive(PartialEq, Eq)]
pub(super) struct AwardValue {
    pub(super) fmv: Decimal,
    pub(super) vest_date: NaiveDate,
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
                    within_lookback(date, value.vest_date)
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

fn extract_award_value(
    details: &AwardDetails,
    parent_date: NaiveDate,
    quantity: Option<Decimal>,
    symbol: &str,
) -> Result<Option<(AwardValue, bool)>, ConvertError> {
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
    let Some(fmv) = super::parse_dollar_amount(price)? else {
        return Ok(None);
    };
    let settlement = extract_settlement(details, quantity, symbol, parent_date)?;
    Ok(Some((
        AwardValue {
            fmv,
            vest_date,
            settlement,
        },
        preferred,
    )))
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
pub(super) fn parse_awards_json(json_content: &str) -> Result<AwardsData, ConvertError> {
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
            if let Some((value, preferred)) =
                extract_award_value(details, parent_date, quantity, &award.symbol)?
            {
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
