//! PDF layout and export of prepared reports using embedded Typst.

use cgt::report::MatchRule;
use cgt::report_display::{DisplayedDisposal, DisplayedTaxYear, ReportDisplay, ResultKind};
use chrono::Local;
use thiserror::Error;
use typst::foundations::{Dict, IntoValue, Value};
use typst_as_lib::TypstEngine;
use typst_layout::PagedDocument;

static TEMPLATE: &str = include_str!("templates/report.typ");

// Roboto font (Apache 2.0 license; see fonts/LICENSE.txt).
static ROBOTO_REGULAR: &[u8] = include_bytes!("../fonts/Roboto-Regular.ttf");
static ROBOTO_BOLD: &[u8] = include_bytes!("../fonts/Roboto-Bold.ttf");

#[derive(Debug, Error)]
pub enum PdfError {
    #[error("PDF generation failed: Typst compilation failed: {0}")]
    TypstCompilation(String),

    #[error("PDF generation failed: PDF export failed: {0}")]
    PdfExport(String),
}

fn text(value: &str) -> Value {
    Value::Str(value.into())
}

fn optional_text(value: Option<&str>) -> Value {
    value.map(text).unwrap_or(Value::None)
}

fn record<const N: usize>(fields: [(&str, Value); N]) -> Dict {
    fields
        .into_iter()
        .map(|(name, value)| (name.into(), value))
        .collect()
}

fn records<T>(items: &[T], build: impl FnMut(&T) -> Dict) -> Value {
    Value::Array(items.iter().map(build).map(IntoValue::into_value).collect())
}

fn build_template_data(report: &ReportDisplay) -> Dict {
    let report = report.data();
    record([
        (
            "generation_date",
            Local::now().format("%d/%m/%Y").to_string().into_value(),
        ),
        ("tax_years", records(&report.tax_years, build_tax_year)),
        (
            "holdings",
            records(&report.holdings, |holding| {
                record([
                    ("ticker", text(&holding.ticker)),
                    ("quantity", text(&holding.quantity)),
                    ("unit_cost", text(&holding.unit_cost.money)),
                ])
            }),
        ),
        (
            "trades",
            records(&report.trades, |trade| {
                record([
                    ("date", text(&trade.date.uk)),
                    ("action", text(trade.action)),
                    ("ticker", text(&trade.ticker)),
                    ("quantity", text(&trade.quantity)),
                    ("price", text(&trade.price)),
                    ("fees", text(&trade.fees)),
                ])
            }),
        ),
        (
            "asset_events",
            records(&report.asset_events, |event| {
                record([
                    ("date", text(&event.date.uk)),
                    ("action", text(event.action)),
                    ("ticker", text(&event.ticker)),
                    ("amount", optional_text(event.amount.as_deref())),
                    ("value", optional_text(event.value.as_deref())),
                ])
            }),
        ),
        (
            "notes",
            records(&report.notes, |note| {
                record([("kind", text(note.kind.key())), ("text", text(note.text))])
            }),
        ),
    ])
}

fn build_tax_year(year: &DisplayedTaxYear) -> Dict {
    let dividend = year.dividend.as_ref().map(|dividend| {
        record([
            ("income", text(&dividend.income)),
            ("tax_paid", optional_text(dividend.tax_paid.as_deref())),
        ])
    });
    record([
        ("period", text(&year.period)),
        ("disposal_count", text(&year.disposal_count)),
        ("net_gain", text(&year.net_gain)),
        ("total_gain", text(&year.total_gain)),
        ("total_loss", text(&year.total_loss)),
        ("gross_proceeds", text(&year.gross_proceeds)),
        ("exempt_amount", text(&year.exempt_amount)),
        ("taxable_gain", text(&year.taxable_gain)),
        ("dividend", dividend.into_value()),
        ("disposals", records(&year.disposals, build_disposal)),
    ])
}

fn build_disposal(disposal: &DisplayedDisposal) -> Dict {
    let kind = match disposal.result.kind {
        ResultKind::Gain => "gain",
        ResultKind::Loss => "loss",
    };
    let result = record([
        ("kind", text(kind)),
        ("signed", text(&disposal.result.signed)),
        ("magnitude", text(&disposal.result.magnitude)),
    ]);
    record([
        ("ticker", text(&disposal.ticker)),
        ("date", text(&disposal.date.uk)),
        ("quantity", text(&disposal.quantity)),
        ("gross_proceeds", text(&disposal.gross_proceeds)),
        ("proceeds", text(&disposal.proceeds)),
        ("sale_unit_price", text(&disposal.sale_unit_price)),
        ("fees", optional_text(disposal.fees.as_deref())),
        ("allowable_cost", text(&disposal.allowable_cost)),
        ("result", result.into_value()),
        (
            "rounding_adjustment",
            optional_text(disposal.rounding_adjustment.as_deref()),
        ),
        (
            "matches",
            records(&disposal.matches, |leg| {
                let rule = match leg.rule {
                    MatchRule::SameDay => "SAME_DAY",
                    MatchRule::BedAndBreakfast => "BED_AND_BREAKFAST",
                    MatchRule::Section104 => "SECTION_104",
                };
                record([
                    ("rule", text(rule)),
                    ("quantity", text(&leg.quantity)),
                    ("unit_cost", text(&leg.unit_cost.money)),
                    (
                        "acquisition_date",
                        optional_text(leg.acquisition_date.as_ref().map(|date| date.uk.as_str())),
                    ),
                ])
            }),
        ),
    ])
}

/// Render a PDF from prepared display data.
///
/// # Errors
/// Returns [`PdfError`] if Typst compilation or PDF export fails.
pub fn render(report: &ReportDisplay) -> Result<Vec<u8>, PdfError> {
    let doc = compile(report)?;
    typst_pdf::pdf(&doc, &typst_pdf::PdfOptions::default())
        .map_err(|error| PdfError::PdfExport(format!("{error:?}")))
}

fn compile(report: &ReportDisplay) -> Result<PagedDocument, PdfError> {
    let engine = TypstEngine::builder()
        .main_file(TEMPLATE)
        .fonts([ROBOTO_REGULAR, ROBOTO_BOLD])
        .build();
    engine
        .compile_with_input(build_template_data(report))
        .output
        .map_err(|error| PdfError::TypstCompilation(error.to_string()))
}

#[cfg(test)]
mod tests {
    use super::{compile, render};
    use cgt::{Config, calculate};
    use std::path::{Path, PathBuf};
    use typst::layout::{Frame, FrameItem};

    fn append_frame_text(frame: &Frame, text: &mut String) {
        for (_, item) in frame.items() {
            match item {
                FrameItem::Text(item) => {
                    text.push_str(&item.text);
                    text.push(' ');
                }
                FrameItem::Group(item) => append_frame_text(&item.frame, text),
                _ => {}
            }
        }
    }

    fn rendered_text(dsl: &str) -> Result<String, Box<dyn std::error::Error>> {
        let transactions = cgt::dsl::parse(dsl)?;
        let config = Config::embedded()?;
        let report = calculate(&transactions, None, None, &config)?;
        let document = compile(&cgt::report_display::prepare(&report)?)?;
        let mut text = String::new();
        for page in document.pages() {
            append_frame_text(&page.frame, &mut text);
        }
        Ok(text.split_whitespace().collect::<Vec<_>>().join(" "))
    }

    #[test]
    fn rendered_quantities_and_unit_prices_keep_their_precision()
    -> Result<(), Box<dyn std::error::Error>> {
        let text = rendered_text(
            "2024-01-01 BUY TINY 0.0000001 @ 10000000\n\
             2024-06-01 SELL TINY 0.0000001 @ 20000000\n\
             2024-01-01 BUY UNIT 100 @ 1.001\n\
             2024-06-01 SELL UNIT 100 @ 1.005\n",
        )?;
        assert!(text.contains("0.0000001 shares"), "{text}");
        assert!(text.contains("100 × £1.005 = £100.50"), "{text}");
        assert!(text.contains("£1.001"), "{text}");
        Ok(())
    }

    #[test]
    fn rendered_disposal_explains_independent_rounding() -> Result<(), Box<dyn std::error::Error>> {
        let text = rendered_text(include_str!("../../../tests/inputs/DisposalRounding.cgt"))?;
        assert!(text.contains("Rounding adjustment"), "{text}");
        assert!(text.contains("£0.01"), "{text}");
        assert!(text.contains("£0.02"), "{text}");
        Ok(())
    }

    #[test]
    fn rendered_unit_costs_round_once_for_holdings_and_section_104()
    -> Result<(), Box<dyn std::error::Error>> {
        let text = rendered_text(
            "2024-01-01 BUY HOLD 200.00000000000000000000000001 @ 0.005\n\
             2024-01-01 BUY SOLD 200.00000000000000000000000001 @ 0.005\n\
             2024-06-01 SELL SOLD 200.00000000000000000000000001 @ 0.01\n\
             2024-01-01 BUY FRACTION 0.1 @ 100.005\n",
        )?;
        assert!(
            text.contains("Section 104: 200.00000000000000000000000001 shares @ £0.00"),
            "{text}"
        );
        assert!(
            text.contains("HOLD 200.00000000000000000000000001 £0.00"),
            "{text}"
        );
        assert!(text.contains("FRACTION 0.1 £100.01"), "{text}");
        Ok(())
    }

    #[test]
    fn rendered_money_keeps_pennies_above_float_precision() -> Result<(), Box<dyn std::error::Error>>
    {
        let text = rendered_text(
            "2024-01-01 BUY LARGE 1 @ 9007199254740992.01\n\
             2024-06-01 SELL LARGE 1 @ 9007199254740992.99\n\
             2024-06-01 DIVIDEND LARGE TOTAL 1.005\n",
        )?;
        assert!(text.contains("£9,007,199,254,740,992.99"), "{text}");
        assert!(text.contains("£0.98"), "{text}");
        assert!(text.contains("£1.01"), "{text}");
        Ok(())
    }

    #[test]
    fn rendered_summary_includes_dividend_income_and_tax() -> Result<(), Box<dyn std::error::Error>>
    {
        let text = rendered_text(
            "2024-01-01 BUY FUND 1 @ 1\n\
             2024-06-01 SELL FUND 1 @ 2\n\
             2024-06-01 DIVIDEND FUND TOTAL 100 TAX 15\n",
        )?;
        assert!(text.contains("Dividend income 2024/25: £100.00"), "{text}");
        assert!(text.contains("tax paid: £15.00"), "{text}");
        Ok(())
    }

    #[test]
    fn rendered_summary_includes_tax_without_dividend_income()
    -> Result<(), Box<dyn std::error::Error>> {
        let text = rendered_text("2024-06-01 DIVIDEND A TOTAL 0 TAX 1\n")?;
        assert!(text.contains("Dividend income 2024/25: £0.00"), "{text}");
        assert!(text.contains("tax paid: £1.00"), "{text}");
        Ok(())
    }

    #[test]
    fn rendered_years_keep_optional_income_and_disposals_separate()
    -> Result<(), Box<dyn std::error::Error>> {
        let text = rendered_text(
            "2023-06-01 DIVIDEND CASH TOTAL 11\n\
             2024-01-01 BUY FUND 1 @ 5\n\
             2024-06-01 SELL FUND 1 @ 3\n\
             2025-06-01 DIVIDEND CASH TOTAL 22 TAX 2\n",
        )?;
        let (summary, details) = text
            .split_once("Disposal Details")
            .ok_or("Missing disposal details")?;
        assert!(
            summary.contains(
                "Dividend income 2023/24: £11.00 Dividend income 2025/26: £22.00 (tax paid: £2.00)"
            ),
            "{text}"
        );
        let (details, _) = details.split_once("Holdings").ok_or("Missing holdings")?;
        assert!(
            details.contains(
                "Tax Year 2023/24 No disposals recorded for this period. Tax Year 2024/25"
            ),
            "{text}"
        );
        assert!(details.contains("LOSS £2.00"), "{text}");
        assert!(
            details.contains("Tax Year 2025/26 No disposals recorded for this period."),
            "{text}"
        );
        assert!(!details.contains("Net Proceeds"), "{text}");
        assert!(!details.contains("Rounding adjustment"), "{text}");
        Ok(())
    }

    #[test]
    fn rendered_sale_fees_reconcile_displayed_proceeds() -> Result<(), Box<dyn std::error::Error>> {
        let text = rendered_text(
            "2024-01-01 BUY FEE 1 @ 0.5\n\
             2024-06-01 SELL FEE 1 @ 1.004 FEES 0.005\n",
        )?;
        assert!(
            text.contains("Net Proceeds: £1.00 − £0.00 = £1.00"),
            "{text}"
        );
        Ok(())
    }

    #[test]
    fn rendered_notes_follow_shared_selection() -> Result<(), Box<dyn std::error::Error>> {
        for input in [
            "2024-01-01 BUY FUND 1 @ 1\n",
            "2024-06-01 DIVIDEND FUND TOTAL 42.5\n",
            "2024-01-01 BUY FUND 1 @ 1\n2024-06-01 SELL FUND 1 @ 2\n",
        ] {
            let report = calculate(&cgt::dsl::parse(input)?, None, None, &Config::embedded()?)?;
            let display = cgt::report_display::prepare(&report)?;
            let text = rendered_text(input)?;
            for note in &display.data().notes {
                assert!(text.contains(note.text), "{text}");
            }
            assert_eq!(text.contains("Notes:"), !display.data().notes.is_empty());
            assert_eq!(
                text.contains("Disposal count groups"),
                display
                    .data()
                    .notes
                    .iter()
                    .any(|note| note.kind == cgt::report_display::NoteKind::DisposalCount)
            );
            assert!(!text.contains("SA108 Box"), "{text}");
        }
        Ok(())
    }

    fn fixture(name: &str) -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..")
            .join("tests")
            .join("inputs")
            .join(format!("{name}.cgt"))
    }

    fn report_for(
        name: &str,
    ) -> Result<cgt::report_display::ReportDisplay, Box<dyn std::error::Error>> {
        let content = std::fs::read_to_string(fixture(name))?;
        let transactions = cgt::dsl::parse(&content)?;
        let fx = cgt::money::FxRates::bundled();
        let config = Config::embedded()?;
        let report = calculate(&transactions, None, Some(&fx), &config)?;
        Ok(cgt::report_display::prepare(&report)?)
    }

    fn fixture_names() -> std::io::Result<Vec<String>> {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/inputs");
        let mut names = Vec::new();
        for entry in std::fs::read_dir(dir)? {
            let path = entry?.path();
            if path.extension().is_some_and(|ext| ext == "cgt")
                && let Some(stem) = path.file_stem()
            {
                names.push(stem.to_string_lossy().into_owned());
            }
        }
        names.sort();
        Ok(names)
    }

    #[test]
    fn every_fixture_renders_a_valid_pdf() -> Result<(), Box<dyn std::error::Error>> {
        let names = fixture_names()?;
        assert!(names.len() >= 40, "fixture discovery found too few inputs");
        for name in &names {
            let pdf = render(&report_for(name)?)?;
            assert!(pdf.starts_with(b"%PDF-"), "{name}: output is not a PDF");
        }
        Ok(())
    }

    #[test]
    fn renders_a_substantive_pdf_for_a_complex_fixture() -> Result<(), Box<dyn std::error::Error>> {
        let pdf = render(&report_for("SyntheticComplex")?)?;
        assert!(pdf.len() > 1000, "PDF has substantive content");
        Ok(())
    }
}
