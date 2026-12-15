use cgt::{Config, calculate};
use rust_decimal_macros::dec;

#[test]
fn full_capital_return_equals_exact_purchase_cost() -> Result<(), Box<dyn std::error::Error>> {
    let transactions =
        cgt::dsl::parse(include_str!("../../../tests/inputs/ExactCapitalReturn.cgt"))?;
    let report = calculate(&transactions, None, None, &Config::embedded()?)?;
    assert_eq!(report.holdings[0].quantity, dec!(3));
    assert_eq!(report.holdings[0].total_cost, dec!(0));
    Ok(())
}

#[test]
fn same_day_aggregation_preserves_the_half_penny_boundary() -> Result<(), Box<dyn std::error::Error>>
{
    let transactions = cgt::dsl::parse(include_str!("../../../tests/inputs/ExactMergedCost.cgt"))?;
    let report = calculate(&transactions, None, None, &Config::embedded()?)?;
    assert_eq!(
        report.tax_years[0].disposals[0].totals()?.allowable_cost,
        dec!(7.01)
    );
    assert_eq!(report.holdings[0].quantity, dec!(0));
    assert_eq!(report.holdings[0].total_cost, dec!(0));
    Ok(())
}

#[test]
fn exact_partial_cost_does_not_fall_below_half_a_penny() -> Result<(), Box<dyn std::error::Error>> {
    let transactions = cgt::dsl::parse(
        "2024-01-01 BUY ABC 7 @ 1.005\n\
         2024-03-01 SELL ABC 1 @ 2\n",
    )?;
    let report = calculate(&transactions, None, None, &Config::embedded()?)?;
    assert_eq!(
        report.tax_years[0].disposals[0].legs[0]
            .allowable_cost
            .round_dp_with_strategy(2, rust_decimal::RoundingStrategy::MidpointAwayFromZero),
        dec!(1.01)
    );
    assert_eq!(report.holdings[0].total_cost, dec!(6.03));
    Ok(())
}

#[test]
fn excess_return_fees_cannot_create_a_basis_without_shares()
-> Result<(), Box<dyn std::error::Error>> {
    let config = Config::embedded()?;
    for history in [
        "",
        "2024-01-01 BUY ABC 1 @ 10\n2024-03-01 SELL ABC 1 @ 11\n",
    ] {
        let adjusted = format!("{history}2024-04-01 CAPRETURN ABC 1 TOTAL 1 FEES 2\n");
        let repurchase = cgt::dsl::parse(&format!("{adjusted}2024-04-02 BUY ABC 1 @ 10\n"))?;
        let report = calculate(&repurchase, None, None, &config)?;
        assert_eq!(report.holdings[0].total_cost, dec!(10));

        let positive = cgt::dsl::parse(&format!("{adjusted}2024-04-02 CAPRETURN ABC 1 TOTAL 1\n"))?;
        assert!(matches!(
            calculate(&positive, None, None, &config),
            Err(cgt::CgtError::CapitalReturnExceedsBasis { basis, .. }) if basis.is_zero()
        ));
    }
    let held =
        cgt::dsl::parse("2024-01-01 BUY ABC 1 @ 10\n2024-04-01 CAPRETURN ABC 1 TOTAL 1 FEES 2\n")?;
    assert_eq!(
        calculate(&held, None, None, &config)?.holdings[0].total_cost,
        dec!(11)
    );
    Ok(())
}

#[test]
fn recurring_pool_balance_preserves_later_half_penny() -> Result<(), Box<dyn std::error::Error>> {
    let transactions = cgt::dsl::parse(include_str!("../../../tests/renderers/carried-basis.cgt"))?;
    let report = calculate(&transactions, None, None, &Config::embedded()?)?;
    let year = &report.tax_years[0];
    let sale = &year.disposals[1];
    // 3/12 of £24.10, even after the first 8/12 were removed.
    assert_eq!(sale.legs[0].allowable_cost, dec!(6.025));
    assert_eq!(year.total_loss, dec!(0.10));
    let expected: serde_json::Value =
        serde_json::from_str(include_str!("../../../tests/renderers/carried-basis.json"))?;
    assert_eq!(serde_json::to_value(sale)?, expected);
    Ok(())
}

#[test]
fn recurring_costs_from_three_balances_round_once() -> Result<(), Box<dyn std::error::Error>> {
    let transactions = cgt::dsl::parse(
        "2024-01-01 BUY A 6 @ 1 FEES 0.01\n\
         2024-06-01 SELL A 3 @ 2\n\
         2024-06-02 BUY A 6 @ 1 FEES 0.01\n\
         2024-06-02 SELL A 5 @ 1\n\
         2024-06-03 BUY A 6 @ 1 FEES 0.01\n\
         2024-06-03 SELL A 5 @ 1\n",
    )?;
    let report = calculate(&transactions, None, None, &Config::embedded()?)?;
    let sale = &report.tax_years[0].disposals[0];
    // Three costs of £6.01 / 6 total exactly £3.005.
    let totals = sale.totals()?;
    assert_eq!(totals.allowable_cost, dec!(3.01));
    assert_eq!(totals.gain, dec!(3.00));
    Ok(())
}

#[test]
fn recurring_cost_just_below_a_half_penny_does_not_round_up()
-> Result<(), Box<dyn std::error::Error>> {
    let tx = cgt::dsl::parse(
        "2024-01-01 BUY A 3 @ 0 FEES 0.0149999999999999999999999999\n\
         2024-06-01 SELL A 1 @ 0\n",
    )?;
    let report = calculate(&tx, None, None, &Config::embedded()?)?;
    assert_eq!(report.tax_years[0].total_allowable_cost, dec!(0));
    assert_eq!(report.tax_years[0].total_loss, dec!(0));
    Ok(())
}

#[test]
fn convert_the_total_before_using_the_basis_or_rounding_proceeds()
-> Result<(), Box<dyn std::error::Error>> {
    let transactions =
        cgt::dsl::parse(include_str!("../../../tests/renderers/whole-trade-fx.cgt"))?;
    let report = calculate(
        &transactions,
        None,
        Some(&cgt::FxRates::bundled()),
        &Config::embedded()?,
    )?;
    // February 2024: $1.269 per pound. The capital return consumes £1 exactly.
    let sale = &report.tax_years[0].disposals[0];
    assert_eq!(sale.gross_proceeds, dec!(1.005));
    assert_eq!(sale.proceeds, dec!(0.995));
    assert_eq!(sale.legs[0].allowable_cost, dec!(0));
    let expected: serde_json::Value =
        serde_json::from_str(include_str!("../../../tests/renderers/whole-trade-fx.json"))?;
    assert_eq!(serde_json::to_value(sale)?, expected);
    Ok(())
}

#[test]
fn foreign_gross_can_exceed_the_decimal_limit_when_gbp_fits()
-> Result<(), Box<dyn std::error::Error>> {
    let tx = cgt::dsl::parse("2024-02-01 BUY ABC 2 @ 50000000000000000000000000000 USD\n")?;
    let report = calculate(
        &tx,
        None,
        Some(&cgt::FxRates::bundled()),
        &Config::embedded()?,
    )?;
    assert_eq!(
        report.holdings[0].total_cost,
        dec!(78802206461780929866036249015)
    );
    Ok(())
}
