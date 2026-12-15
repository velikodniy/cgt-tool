use cgt_converter::BrokerConverter;
use cgt_converter::schwab::{SchwabConverter, SchwabInput};
use serde_json::json;

#[test]
fn overlapping_vests_keep_deposit_identity() -> Result<(), Box<dyn std::error::Error>> {
    let transactions = json!({"BrokerageTransactions": [
        {"Date":"01/17/2024","Action":"Stock Plan Activity","Symbol":"FOO","Quantity":"100"},
        {"Date":"01/19/2024","Action":"Stock Plan Activity","Symbol":"FOO","Quantity":"200"}
    ]});
    let awards = json!({"Transactions": [
        {"Date":"01/17/2024","Action":"Deposit","Symbol":"FOO","Quantity":"100",
         "TransactionDetails":[{"Details":{"VestDate":"01/15/2024","VestFairMarketValue":"$10.00"}}]},
        {"Date":"01/19/2024","Action":"Deposit","Symbol":"FOO","Quantity":"200",
         "TransactionDetails":[{"Details":{"VestDate":"01/17/2024","VestFairMarketValue":"$20.00"}}]}
    ]});
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: transactions.to_string(),
        awards_json: Some(awards.to_string()),
    })?;
    assert!(
        output
            .cgt_content
            .contains("2024-01-15 BUY FOO 100 @ 10.00 USD")
    );
    assert!(
        output
            .cgt_content
            .contains("2024-01-17 BUY FOO 200 @ 20.00 USD")
    );
    Ok(())
}

#[test]
fn vest_date_applies_to_legacy_price_field() -> Result<(), Box<dyn std::error::Error>> {
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: json!({"BrokerageTransactions": [
            {"Date":"01/17/2024","Action":"Stock Plan Activity","Symbol":"FOO","Quantity":"100"}
        ]})
        .to_string(),
        awards_json: Some(
            json!({"Transactions": [
                {"Date":"01/17/2024","Action":"Deposit","Symbol":"FOO","Quantity":"100",
                 "TransactionDetails":[{"Details":{"VestDate":"01/15/2024","FairMarketValuePrice":"$10.25"}}]}
            ]})
            .to_string(),
        ),
    })?;
    let rows = cgt::dsl::parse(&output.cgt_content)?;
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].date.to_string(), "2024-01-15");
    assert!(matches!(
        &rows[0].operation,
        cgt::Operation::Buy { price, .. } if price.amount == rust_decimal::Decimal::new(1025, 2)
    ));
    Ok(())
}

#[test]
fn unusable_linked_deposit_does_not_use_an_unrelated_vest() {
    let fallback = json!({
        "Date":"01/15/2024","Action":"Lapse","Symbol":"FOO",
        "TransactionDetails":[{"Details":{"FairMarketValuePrice":"$20.00"}}]
    });
    let transactions_json = json!({"BrokerageTransactions": [
        {"Date":"01/17/2024","Action":"Stock Plan Activity","Symbol":"FOO","Quantity":"100"}
    ]})
    .to_string();
    for (quantity, details) in [
        ("100", json!([])),
        ("100", json!([{"Details":{}}])),
        ("100", json!([{"Details":null}])),
        ("50", json!([{"Details":{"FairMarketValuePrice":"$10.00"}}])),
    ] {
        let result = SchwabConverter.convert(&SchwabInput {
            transactions_json: transactions_json.clone(),
            awards_json: Some(
                json!({"Transactions":[fallback, {
                    "Date":"01/17/2024","Action":"Deposit","Symbol":"FOO","Quantity":quantity,
                    "TransactionDetails":details
                }]})
                .to_string(),
            ),
        });
        assert!(matches!(
            result,
            Err(cgt_converter::ConvertError::MissingFairMarketValue { date, symbol })
                if date == "2024-01-17" && symbol == "FOO"
        ));
    }
}

#[test]
fn ambiguous_vest_lookback_is_rejected() {
    let transactions = json!({"BrokerageTransactions": [
        {"Date":"01/19/2024","Action":"Stock Plan Activity","Symbol":"FOO","Quantity":"100"}
    ]});
    let awards = json!({"Transactions": [
        {"Date":"01/15/2024","Action":"Lapse","Symbol":"FOO",
         "TransactionDetails":[{"Details":{"FairMarketValuePrice":"$10.00"}}]},
        {"Date":"01/17/2024","Action":"Lapse","Symbol":"FOO",
         "TransactionDetails":[{"Details":{"FairMarketValuePrice":"$20.00"}}]}
    ]});
    let result = SchwabConverter.convert(&SchwabInput {
        transactions_json: transactions.to_string(),
        awards_json: Some(awards.to_string()),
    });
    assert!(
        matches!(result, Err(cgt_converter::ConvertError::InvalidTransaction(message)) if message.contains("Ambiguous awards"))
    );
}

#[test]
fn dividend_corrections_preserve_signed_income() -> Result<(), Box<dyn std::error::Error>> {
    for amounts in [
        vec!["100.00", "-10.00"],
        vec!["-100.00", "100.00", "100.00"],
    ] {
        let expected: rust_decimal::Decimal = if amounts.len() == 2 {
            90.into()
        } else {
            100.into()
        };
        let rows: Vec<_> = amounts
            .into_iter()
            .map(|amount| {
                json!({
                    "Date":"07/15/2023", "Action":"Cash Dividend", "Symbol":"FOO", "Amount":amount
                })
            })
            .collect();
        let output = SchwabConverter.convert(&SchwabInput {
            transactions_json: json!({"BrokerageTransactions":rows}).to_string(),
            awards_json: None,
        })?;
        let transactions = cgt::dsl::parse(&output.cgt_content)?;
        let total: rust_decimal::Decimal = transactions
            .iter()
            .filter_map(|transaction| {
                if let cgt::model::Operation::Dividend { total_value, .. } = &transaction.operation
                {
                    Some(total_value.amount)
                } else {
                    None
                }
            })
            .sum();
        assert_eq!(total, expected);
    }
    Ok(())
}

#[test]
fn cancellation_keeps_the_corrected_fee() -> Result<(), Box<dyn std::error::Error>> {
    let rows: Vec<_> = [
        ("Sell", "1.00"),
        ("Cancel Sell", "10.00"),
        ("Sell", "10.00"),
    ]
    .into_iter()
    .map(|(action, fees)| {
        json!({
            "Date":"07/15/2023", "Action":action, "Symbol":"FOO", "Quantity":"100",
            "Price":"50.00", "Fees & Comm":fees
        })
    })
    .collect();
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: json!({"BrokerageTransactions":rows}).to_string(),
        awards_json: None,
    })?;
    assert_eq!(output.cgt_content.matches("SELL FOO").count(), 1);
    assert!(output.cgt_content.contains("FEES 1.00 USD"));
    Ok(())
}

#[test]
fn cancellation_without_fees_rejects_distinct_candidates() {
    let rows: Vec<_> = [
        ("Sell", Some("1.00")),
        ("Cancel Sell", None),
        ("Sell", Some("10.00")),
    ]
    .into_iter()
    .map(|(action, fees)| {
        json!({
            "Date":"07/15/2023", "Action":action, "Symbol":"FOO", "Quantity":"100",
            "Price":"50.00", "Fees & Comm":fees
        })
    })
    .collect();
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: json!({"BrokerageTransactions":rows}).to_string(),
        awards_json: None,
    });
    assert!(
        matches!(output, Err(cgt_converter::ConvertError::InvalidTransaction(message)) if message.contains("Ambiguous Cancel Sell"))
    );
}

#[test]
fn dividends_require_a_string_amount() {
    for amount in [json!(null), json!(100), json!(""), json!("--")] {
        let output = SchwabConverter.convert(&SchwabInput {
            transactions_json: json!({"BrokerageTransactions":[{
                "Date":"07/15/2023", "Action":"Cash Dividend", "Symbol":"FOO", "Amount":amount
            }]})
            .to_string(),
            awards_json: None,
        });
        assert!(matches!(
            output,
            Err(cgt_converter::ConvertError::InvalidTransaction(_))
        ));
    }
}

#[test]
fn withholding_credits_reduce_tax_and_unmatched_rows_are_reported()
-> Result<(), Box<dyn std::error::Error>> {
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: json!({"BrokerageTransactions":[
            {"Date":"07/15/2023", "Action":"Cash Dividend", "Symbol":"FOO", "Amount":"100.00"},
            {"Date":"07/15/2023", "Action":"NRA Withholding", "Symbol":"FOO", "Amount":"-15.00"},
            {"Date":"07/15/2023", "Action":"NRA Tax Adj", "Symbol":"FOO", "Amount":"5.00"},
            {"Date":"07/16/2023", "Action":"NRA Withholding", "Symbol":"FOO", "Amount":"-2.00"},
            {"Date":"07/17/2023", "Action":"NRA Withholding", "Symbol":"", "Amount":"-3.00"}
        ]})
        .to_string(),
        awards_json: None,
    })?;
    assert!(output.cgt_content.contains("TAX 10.00 USD"));
    assert_eq!(output.warnings.len(), 2);
    assert!(
        output
            .warnings
            .iter()
            .any(|warning| warning.contains("2023-07-16"))
    );
    assert!(
        output
            .warnings
            .iter()
            .any(|warning| warning.contains("missing symbol"))
    );
    Ok(())
}

#[test]
fn unmatched_tax_credit_is_rejected() {
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: json!({"BrokerageTransactions":[
            {"Date":"07/15/2023", "Action":"Cash Dividend", "Symbol":"FOO", "Amount":"100.00"},
            {"Date":"07/15/2023", "Action":"NRA Tax Adj", "Symbol":"FOO", "Amount":"5.00"}
        ]})
        .to_string(),
        awards_json: None,
    });
    assert!(
        matches!(output, Err(cgt_converter::ConvertError::InvalidTransaction(message)) if message.contains("Tax credits exceed"))
    );
}

#[test]
fn broker_symbols_round_trip_through_the_dsl() -> Result<(), Box<dyn std::error::Error>> {
    for symbol in ["BRK/B", "BRK.B", "FOO-B", "FOO_B", " FOO", "FOO\t"] {
        let output = SchwabConverter.convert(&SchwabInput {
            transactions_json: json!({"BrokerageTransactions":[{
                "Date":"07/15/2023", "Action":"Buy", "Symbol":symbol, "Quantity":"1", "Price":"100"
            }]})
            .to_string(),
            awards_json: None,
        })?;
        let transactions = cgt::dsl::parse(&output.cgt_content)?;
        assert_eq!(transactions.len(), 1);
        assert_eq!(transactions[0].ticker, symbol.trim());
        assert_eq!(
            cgt::dsl::parse(&cgt::dsl::serialize(&transactions))?,
            transactions
        );
    }
    Ok(())
}

#[test]
fn unsupported_descriptions_cannot_create_transactions() -> Result<(), Box<dyn std::error::Error>> {
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: json!({"BrokerageTransactions":[{
            "Date":"07/15/2023", "Action":"Unknown", "Symbol":"FOO",
            "Description":"text\r2023-07-15 BUY FOO 100 @ 1 USD\n# end"
        }]})
        .to_string(),
        awards_json: None,
    })?;
    assert!(cgt::dsl::parse(&output.cgt_content)?.is_empty());
    Ok(())
}

#[test]
fn invalid_symbols_fail_during_conversion() {
    for symbol in ["BRK B", "FOO#", "FOO\nBAR", ".FOO", "\nFOO", "ß"] {
        let output = SchwabConverter.convert(&SchwabInput {
            transactions_json: json!({"BrokerageTransactions":[{
                "Date":"07/15/2023", "Action":"Buy", "Symbol":symbol, "Quantity":"1", "Price":"100"
            }]})
            .to_string(),
            awards_json: None,
        });
        assert!(matches!(
            output,
            Err(cgt_converter::ConvertError::InvalidTransaction(_))
        ));
    }
}

#[test]
fn broker_ticker_identity_applies_before_reconciliation() -> Result<(), Box<dyn std::error::Error>>
{
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: json!({"BrokerageTransactions": [
            {"Date":"01/17/2024","Action":"Stock Plan Activity","Symbol":"brk/b","Quantity":"100"},
            {"Date":"01/18/2024","Action":"Cash Dividend","Symbol":"BRK/b","Amount":"30"},
            {"Date":"01/18/2024","Action":"Cash Dividend","Symbol":"Brk/B","Amount":"-10"},
            {"Date":"01/18/2024","Action":"NRA Withholding","Symbol":"brk/b","Amount":"-5"},
            {"Date":"01/18/2024","Action":"NRA Tax Adj","Symbol":"BRk/B","Amount":"1"},
            {"Date":"01/18/2024","Action":"Cash Dividend","Symbol":"brk.b","Amount":"8"},
            {"Date":"01/19/2024","Action":"Sell","Symbol":"brk/B","Quantity":"4","Price":"10"},
            {"Date":"01/19/2024","Action":"Cancel Sell","Symbol":"Brk/b","Quantity":"4","Price":"10"}
        ]})
        .to_string(),
        awards_json: Some(
            json!({"Transactions":[
                {"Date":"01/17/2024","Action":"Deposit","Symbol":" BrK/B ","Quantity":"100",
                 "TransactionDetails":[{"Details":{"VestDate":"01/15/2024","VestFairMarketValue":"10"}}]}
            ]})
            .to_string(),
        ),
    })?;
    assert!(output.warnings.is_empty());
    assert!(output.cgt_content.contains("2024-01-15 BUY BRK/B"));
    assert_eq!(
        cgt::dsl::parse(&output.cgt_content)?,
        cgt::dsl::parse(
            "2024-01-15 BUY BRK/B 100 @ 10 USD\n\
             2024-01-18 DIVIDEND BRK/B TOTAL 20 USD TAX 4 USD\n\
             2024-01-18 DIVIDEND BRK.B TOTAL 8 USD"
        )?
    );
    Ok(())
}

#[test]
fn broker_ticker_identity_rejects_unicode_in_awards_and_withholding() {
    let award = SchwabInput {
        transactions_json: json!({"BrokerageTransactions": [
            {"Date":"01/17/2024","Action":"Stock Plan Activity","Symbol":"SS","Quantity":"100"}
        ]})
        .to_string(),
        awards_json: Some(
            json!({"Transactions":[
                {"Date":"01/17/2024","Action":"Deposit","Symbol":"ß","Quantity":"100",
                 "TransactionDetails":[{"Details":{"FairMarketValuePrice":"10"}}]}
            ]})
            .to_string(),
        ),
    };
    let withholding = SchwabInput {
        transactions_json: json!({"BrokerageTransactions": [
            {"Date":"01/17/2024","Action":"Cash Dividend","Symbol":"SS","Amount":"100"},
            {"Date":"01/17/2024","Action":"NRA Withholding","Symbol":"ß","Amount":"-5"}
        ]})
        .to_string(),
        awards_json: None,
    };
    for input in [award, withholding] {
        assert!(matches!(
            SchwabConverter.convert(&input),
            Err(cgt_converter::ConvertError::InvalidTransaction(error))
                if error.contains("Invalid ticker symbol")
        ));
    }
}

#[test]
fn conflicting_award_values_remain_ambiguous_without_a_deposit() {
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json:json!({"BrokerageTransactions":[{
            "Date":"01/17/2024", "Action":"Stock Plan Activity", "Symbol":"FOO", "Quantity":"100"
        }]}).to_string(),
        awards_json:Some(json!({"Transactions":[
            {"Date":"01/15/2024", "Action":"Lapse", "Symbol":"FOO", "TransactionDetails":[{"Details":{"FairMarketValuePrice":"10"}}]},
            {"Date":"01/15/2024", "Action":"Lapse", "Symbol":"FOO", "TransactionDetails":[{"Details":{"FairMarketValuePrice":"20"}}]}
        ]}).to_string()),
    });
    assert!(
        matches!(output, Err(cgt_converter::ConvertError::InvalidTransaction(message)) if message.contains("Ambiguous awards"))
    );
}

#[test]
fn conversion_is_deterministic() -> Result<(), Box<dyn std::error::Error>> {
    let input = SchwabInput {
        transactions_json: json!({"BrokerageTransactions":[{
            "Date":"07/15/2023", "Action":"Buy", "Symbol":"FOO", "Quantity":"1", "Price":"100"
        }]})
        .to_string(),
        awards_json: None,
    };
    let first = SchwabConverter.convert(&input)?;
    let second = SchwabConverter.convert(&input)?;
    assert_eq!(first, second);
    assert!(!first.cgt_content.contains("# Converted:"));
    Ok(())
}

#[test]
fn schwab_sell_to_cover_exports_retain_the_net_shares() -> Result<(), Box<dyn std::error::Error>> {
    let output = SchwabConverter.convert(&SchwabInput {
        transactions_json: include_str!("../../../tests/schwab/synthetic-transactions.json").into(),
        awards_json: Some(include_str!("../../../tests/schwab/synthetic-awards.json").into()),
    })?;
    let transactions = cgt::dsl::parse(&output.cgt_content)?;
    let november_trades: Vec<_> = transactions
        .iter()
        .filter(|row| row.date.to_string().starts_with("2024-11"))
        .map(cgt::dsl::serialize_transaction)
        .collect();
    assert_eq!(
        november_trades,
        [
            "2024-11-15 BUY ACME 1300 @ 52.00 USD",
            "2024-11-18 SELL ACME 611 @ 51.90 USD FEES 0.26 USD"
        ]
    );
    let report = cgt::calculate(
        &transactions,
        None,
        Some(&cgt::FxRates::bundled()),
        &cgt::Config::embedded()?,
    )?;
    let [holding] = report.holdings.as_slice() else {
        return Err("expected one remaining holding".into());
    };
    assert_eq!(holding.ticker, "ACME");
    assert_eq!(holding.quantity, 4187.into());
    Ok(())
}

fn cover_award(gross: &str) -> serde_json::Value {
    json!({
        "Date":"11/15/2024", "Action":"Lapse", "Symbol":"FOO", "Quantity":gross,
        "TransactionDetails":[{"Details":{
            "FairMarketValuePrice":"52.00", "NetSharesDeposited":"689",
            "SharesSoldWithheldForTaxes":"611", "SalePrice":"51.90"
        }}]
    })
}

fn cover_deposit() -> serde_json::Value {
    json!({"Date":"11/18/2024", "Action":"Stock Plan Activity", "Symbol":"FOO", "Quantity":"689"})
}

fn cover_sale(action: &str, quantity: &str, price: &str) -> serde_json::Value {
    json!({
        "Date":"11/18/2024", "Action":action, "Symbol":"FOO", "Quantity":quantity,
        "Price":price, "Fees & Comm":"0.26"
    })
}

fn convert_cover(
    awards: Vec<serde_json::Value>,
    rows: Vec<serde_json::Value>,
) -> Result<cgt_converter::ConvertOutput, cgt_converter::ConvertError> {
    SchwabConverter.convert(&SchwabInput {
        awards_json: Some(json!({"Transactions":awards}).to_string()),
        transactions_json: json!({"BrokerageTransactions":rows}).to_string(),
    })
}

#[test]
fn schwab_sell_to_cover_leaves_unaccompanied_net_deposits_unchanged()
-> Result<(), Box<dyn std::error::Error>> {
    for rows in [
        vec![cover_deposit()],
        vec![
            cover_deposit(),
            cover_sale("Sell", "611", "51.90"),
            cover_sale("Cancel Sell", "611", "51.90"),
        ],
    ] {
        let output = convert_cover(vec![cover_award("1300")], rows)?;
        let transactions = cgt::dsl::parse(&output.cgt_content)?;
        let [transaction] = transactions.as_slice() else {
            return Err("expected only the standalone deposit".into());
        };
        assert!(
            matches!(transaction.operation, cgt::Operation::Buy { amount, .. } if amount == 689.into())
        );
        let report = cgt::calculate(
            &transactions,
            None,
            Some(&cgt::FxRates::bundled()),
            &cgt::Config::embedded()?,
        )?;
        assert_eq!(report.holdings[0].quantity, 689.into());
    }
    Ok(())
}

#[test]
fn schwab_sell_to_cover_consumes_each_live_sale_once() -> Result<(), Box<dyn std::error::Error>> {
    let output = convert_cover(
        vec![cover_award("1300"), cover_award("1300")],
        vec![
            cover_deposit(),
            cover_deposit(),
            cover_sale("Sell", "611", "51.90"),
            cover_sale("Sell", "611", "51.90"),
            cover_sale("Cancel Sell", "611", "51.90"),
        ],
    )?;
    let rows = cgt::dsl::parse(&output.cgt_content)?;
    let mut acquisitions: Vec<_> = rows
        .iter()
        .filter_map(|row| match row.operation {
            cgt::Operation::Buy { amount, .. } => Some(amount),
            _ => None,
        })
        .collect();
    acquisitions.sort();
    assert_eq!(acquisitions, [689.into(), 1300.into()]);
    Ok(())
}

#[test]
fn schwab_sell_to_cover_rejects_conflicting_evidence() {
    for (gross, quantity, price, message) in [
        (
            "1301",
            "611",
            "51.90",
            "Conflicting award share or sale data",
        ),
        ("1300", "612", "51.90", "Conflicting sell-to-cover evidence"),
        ("1300", "611", "51.95", "Conflicting sell-to-cover evidence"),
    ] {
        let result = convert_cover(
            vec![cover_award(gross)],
            vec![cover_deposit(), cover_sale("Sell", quantity, price)],
        );
        assert!(matches!(
            result,
            Err(cgt_converter::ConvertError::InvalidTransaction(error)) if error.contains(message)
        ));
    }
    let result = convert_cover(
        vec![cover_award("1300")],
        vec![
            cover_deposit(),
            cover_deposit(),
            cover_sale("Sell", "611", "51.90"),
        ],
    );
    assert!(matches!(
        result,
        Err(cgt_converter::ConvertError::InvalidTransaction(error))
            if error.contains("More deposits than matching awards")
    ));
}

#[test]
fn vest_lookback_uses_each_detail_date_and_stops_after_seven_days()
-> Result<(), Box<dyn std::error::Error>> {
    let awards = json!({"Transactions": [
        {"Date":"01/20/2024","Action":"Lapse","Symbol":"FOO","TransactionDetails":[
            {"Details":{"VestDate":"12/28/2023","VestFairMarketValue":"$125.6445"}},
            {"Details":{"VestDate":"01/18/2024","VestFairMarketValue":"0.50"}}
        ]},
        {"Date":"01/04/2024","Action":"Wire Transfer","Symbol":"FOO","TransactionDetails":[]},
        {"Date":"01/04/2024","Action":"Mystery Action","Symbol":"FOO","TransactionDetails":[]}
    ]});
    let convert_on = |date| {
        SchwabConverter.convert(&SchwabInput {
            transactions_json: json!({"BrokerageTransactions": [
                {"Date":date, "Action":"Stock Plan Activity", "Symbol":"FOO", "Quantity":"10"}
            ]})
            .to_string(),
            awards_json: Some(awards.to_string()),
        })
    };
    for (date, expected) in [
        ("01/04/2024", "2023-12-28 BUY FOO 10 @ 125.6445 USD"),
        ("01/18/2024", "2024-01-18 BUY FOO 10 @ 0.50 USD"),
    ] {
        assert_eq!(
            cgt::dsl::parse(&convert_on(date)?.cgt_content)?,
            cgt::dsl::parse(expected)?
        );
    }
    for (date, iso_date) in [("01/05/2024", "2024-01-05"), ("12/27/2023", "2023-12-27")] {
        assert!(matches!(
            convert_on(date),
            Err(cgt_converter::ConvertError::MissingFairMarketValue { date, symbol })
                if date == iso_date && symbol == "FOO"
        ));
    }
    Ok(())
}
