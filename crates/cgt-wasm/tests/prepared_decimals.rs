use wasm_bindgen_test::wasm_bindgen_test;

#[wasm_bindgen_test]
fn prepared_decimals_preserve_exact_ratios_and_signed_pennies() -> Result<(), String> {
    let input = "\
        2024-05-01 BUY GAIN 1 @ 0\n\
        2024-05-01 BUY LOSS 1 @ 9007199254740992.98\n\
        2024-05-01 BUY PENNY 1 @ 0.02\n\
        2024-06-01 SELL GAIN 1 @ 9007199254740992.99\n\
        2024-06-01 SELL LOSS 1 @ 0\n\
        2024-06-01 SELL PENNY 1 @ 0\n\
        2024-05-01 BUY BELOW 200.00000000000000000000000001 @ 0 FEES 1\n\
        2024-05-01 BUY MIDPOINT 200 @ 0 FEES 1\n\
        2024-05-01 BUY TINY 0.0000000000000000000000000001 @ 1\n\
        2024-05-01 BUY FRACTION 0.015 @ 20\n\
        2024-05-01 BUY SMALL 0.0000001 @ 10000000";
    let display =
        cgt_wasm::calculate_display(input, Some(2024)).map_err(|error| format!("{error:?}"))?;
    let display: serde_json::Value =
        serde_json::from_str(&display).map_err(|error| error.to_string())?;
    let year = &display["tax_years"][0];
    assert_eq!(year["net_gain"], "-£0.01");
    let disposals = year["disposals"].as_array().ok_or("missing disposals")?;
    let loss = disposals
        .iter()
        .find(|row| row["ticker"] == "LOSS")
        .ok_or("missing LOSS")?;
    assert_eq!(loss["result"]["signed"], "-£9,007,199,254,740,992.98");
    let holdings = display["holdings"].as_array().ok_or("missing holdings")?;
    for (ticker, unit_cost) in [
        ("BELOW", "£0.00"),
        ("MIDPOINT", "£0.01"),
        ("TINY", "£1.00"),
        ("FRACTION", "£20.00"),
        ("SMALL", "£10,000,000.00"),
    ] {
        let row = holdings
            .iter()
            .find(|row| row["ticker"] == ticker)
            .ok_or_else(|| format!("missing {ticker} holding"))?;
        assert_eq!(row["unit_cost"]["money"], unit_cost);
    }
    Ok(())
}
