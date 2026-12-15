use cgt::model::is_valid_ticker;
use cgt::{CgtError, Config, Transaction, calculate, dsl, validate};
use rust_decimal::Decimal;

#[test]
fn ticker_policy_matches_the_parser() {
    for symbol in [
        "FOO", "brk/b", "BRK.B", "FOO-B", "FOO_B", "", ".FOO", "FOO B", "FOO#", "éFOO", "ß",
    ] {
        let parsed = cgt::dsl::parse(&format!("2024-01-01 BUY {symbol} 1 @ 10"));
        assert_eq!(parsed.is_ok(), is_valid_ticker(symbol), "{symbol}");
    }
}

#[test]
fn ticker_identity_is_shared_by_dsl_json_and_direct_calculation()
-> Result<(), Box<dyn std::error::Error>> {
    let parsed = dsl::parse(
        "2024-01-01 BUY brk/b 10 @ 10\n2024-01-01 BUY brk.b 5 @ 50\n2024-06-01 SELL bRk/B 3 @ 20",
    )?;
    let mut direct = parsed.clone();
    for (row, ticker) in direct.iter_mut().zip(["brk/b", "brk.b", "bRk/B"]) {
        row.ticker = ticker.to_owned();
    }
    assert!(validate(&direct).is_clean());
    let decoded: Vec<Transaction> = serde_json::from_value(serde_json::to_value(&direct)?)?;
    assert_eq!(parsed, decoded);
    let config = Config::embedded()?;
    for transactions in [&parsed, &decoded, &direct] {
        let report = calculate(transactions, None, None, &config)?;
        let quantities: Vec<_> = report
            .holdings
            .iter()
            .map(|holding| (holding.ticker.as_str(), holding.quantity))
            .collect();
        assert_eq!(
            quantities,
            [("BRK.B", Decimal::from(5)), ("BRK/B", Decimal::from(7))]
        );
        assert_eq!(report.transactions.as_deref(), Some(parsed.as_slice()));
        assert_eq!(report.tax_years[0].disposals[0].ticker, "BRK/B");
        assert_eq!(report.tax_years[0].total_gain, Decimal::from(30));
    }
    Ok(())
}

#[test]
fn ticker_identity_applies_to_split_conflicts() -> Result<(), Box<dyn std::error::Error>> {
    let mut transactions =
        dsl::parse("2024-01-01 BUY BRK.B 1 @ 10\n2024-01-01 SPLIT BRK/B RATIO 2")?;
    assert!(validate(&transactions).is_valid());
    transactions[0].ticker = "brk/B".to_owned();
    let validation = validate(&transactions);
    assert_eq!(validation.errors.len(), 1);
    assert!(validation.errors[0].message.contains("is ambiguous"));
    assert!(matches!(
        calculate(&transactions, None, None, &Config::embedded()?),
        Err(CgtError::Validation(_))
    ));
    Ok(())
}

#[test]
fn ticker_identity_rejects_unicode_before_case_conversion() -> Result<(), Box<dyn std::error::Error>>
{
    let [mut transaction]: [Transaction; 1] = dsl::parse("2024-01-01 BUY SS 1 @ 10")?
        .try_into()
        .map_err(|_| "expected one transaction")?;
    transaction.ticker = "ß".to_owned();
    let json = serde_json::to_value(&transaction)?;
    assert!(serde_json::from_value::<Transaction>(json).is_err());
    assert!(matches!(
        calculate(&[transaction], None, None, &Config::embedded()?),
        Err(CgtError::Validation(_))
    ));
    Ok(())
}
