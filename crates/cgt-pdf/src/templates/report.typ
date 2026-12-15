// Capital Gains Tax Report Template
#let data = (
  generation_date: "",
  notes: (),
  tax_years: (),
  holdings: (),
  trades: (),
  asset_events: (),
) + sys.inputs

// Color palette - Minimal, professional grayscale
#let text-dark = rgb("#1F2328")
#let text-muted = rgb("#57606A")
#let border-color = rgb("#D0D7DE")
#let header-bg = rgb("#F6F8FA")
#let alt-row = rgb("#FAFBFC")
#let gain-green = rgb("#2F6F3E")
#let loss-red = rgb("#8A2D2D")

// Page setup with Roboto font
// "tnum": 1 enables Tabular Numbers (essential for financial data alignment)
#set page(
  paper: "a4",
  margin: (x: 1.4cm, y: 1.0cm),
  footer: align(right)[
    #context [
      #text(size: 7pt, fill: text-muted)[Page #counter(page).display("1")]
    ]
  ],
)
#set text(font: "Roboto", size: 9pt, fill: text-dark, features: ("tnum": 1))
#set par(leading: 0.35em)

// Headings
#show heading.where(level: 1): it => {
  v(0.4em)
  block(below: 0.3em, stroke: (bottom: 0.5pt + border-color), width: 100%, inset: (bottom: 0.2em))[
    #text(size: 11.5pt, weight: "bold", fill: text-dark)[#it.body]
  ]
}
#show heading.where(level: 2): it => {
  v(0.4em)
  block(stroke: (bottom: 0.5pt + border-color), width: 100%, inset: (bottom: 0.2em))[
    #text(size: 10pt, weight: "bold", fill: text-dark)[#it.body]
  ]
  v(0.2em)
}

#let note-marker(kind) = {
  let index = data.notes.position(note => note.kind == kind)
  if index != none { super(str(index + 1)) }
}

#let match-text(item) = {
  let qty = item.quantity
  if item.rule == "SAME_DAY" {
    "Same Day: " + qty + " shares"
  } else if item.rule == "BED_AND_BREAKFAST" {
    if item.acquisition_date != none {
      "B&B: " + qty + " shares from " + item.acquisition_date
    } else {
      "B&B: " + qty + " shares"
    }
  } else {
    "Section 104: " + qty + " shares @ " + item.unit_cost
  }
}

#let tax-year-header(label) = {
  block(stroke: (bottom: 0.5pt + border-color), width: 100%, inset: (bottom: 0.2em))[
    #text(size: 9.5pt, weight: "bold", fill: text-dark)[#label]
  ]
  v(0.15em)
}

// Header
#grid(
  columns: (1fr, auto),
  align: (left, right),
  [
    #text(size: 15pt, weight: "bold", fill: text-dark)[Capital Gains Tax Report]
  ],
  [
    #text(size: 8pt, fill: text-muted)[Generated: #data.generation_date]
  ]
)
#v(0.4em)

// Summary Section
= Summary

#table(
  columns: (1fr, 1fr, 1fr, 1fr, 1fr, 1fr, 1fr, 1fr),
  align: (left, right, right, right, right, right, right, right),
  stroke: (x: none, y: 0.5pt + border-color),
  inset: 3pt,
  fill: (_, row) => if row == 0 { header-bg } else if calc.odd(row) { alt-row } else { none },
  table.header(
    text(size: 8pt)[*Tax Year*],
    text(size: 8pt)[*Disposals*#note-marker("disposal_count")],
    stack(
      spacing: 1pt,
      text(size: 8pt)[*Gains*#note-marker("gains")],
      text(size: 7pt)[*(after losses)*],
    ),
    stack(
      spacing: 1pt,
      text(size: 8pt)[*Gains*#note-marker("gains")],
      text(size: 7pt)[*(before losses)*],
    ),
    text(size: 8pt)[*Losses*#note-marker("gains")],
    text(size: 8pt)[*Proceeds*#note-marker("proceeds")],
    text(size: 8pt)[*Exemption*],
    text(size: 8pt)[*Taxable gain*#note-marker("taxable_gain")],
  ),
  ..data.tax_years
    .map(year => (
      year.period,
      year.disposal_count,
      year.net_gain,
      year.total_gain,
      year.total_loss,
      year.gross_proceeds,
      year.exempt_amount,
      year.taxable_gain,
    ))
    .flatten()
)
#v(0.2em)
#for year in data.tax_years.filter(year => year.dividend != none) [
  Dividend income #year.period: #year.dividend.income
  #if year.dividend.tax_paid != none [(tax paid: #year.dividend.tax_paid)]
  #parbreak()
]
#if data.notes.len() > 0 [
  #block[
    #set text(size: 6pt, fill: text-muted)
    *Notes:*
    #enum(numbering: "1.", ..data.notes.map(note => note.text))
  ]
]

// Disposal Details Section
= Disposal Details

#for year in data.tax_years [
  #tax-year-header("Tax Year " + year.period)

  #if year.disposals.len() == 0 [
    #pad(left: 0.5em)[_No disposals recorded for this period._]
  ] else [
    #for (i, disposal) in year.disposals.enumerate() [
      #let is-last = i == year.disposals.len() - 1
      #let is-gain = disposal.result.kind == "gain"
      #let result-color = if is-gain { gain-green } else { loss-red }
      #let gain-text = if is-gain { "GAIN" } else { "LOSS" }

      #box(
        stroke: none,
        width: 100%,
        inset: (x: 4pt, y: 3pt)
      )[
        #grid(
          columns: (1fr, auto),
          align: (left, right),
          [
            #text(weight: "bold")[#(i + 1). #disposal.ticker]
            #h(0.6em)
            #text(fill: text-muted)[#disposal.quantity shares]
            #h(1em)
            #text(fill: text-muted)[Sold #disposal.date]
          ],
          [
            #text(weight: "bold", fill: result-color)[#gain-text #disposal.result.magnitude]
          ]
        )
        #v(0.25em)

        #grid(
          columns: (1fr, 1.35fr),
          gutter: 6pt,
          [
            #text(size: 7pt, weight: "bold", fill: text-muted)[COST BASIS]
            #v(0.05em)
            #block[
              #set text(size: 8pt)
              #for match in disposal.matches [
                #grid(
                  columns: (6pt, 1fr),
                  gutter: 0.4em,
                  align: (left, top),
                  [#text(fill: text-muted)[-]],
                  [#match-text(match)]
                )
              ]
            ]
          ],
          [
            #set align(right)
            #set text(size: 7.5pt)
            #text(size: 7pt, weight: "bold", fill: text-muted)[CALCULATION]
            #v(0.15em)

            #grid(
              columns: (auto, auto),
              gutter: 0.3em,
              align: (right, right),
              [Gross Proceeds:], [#disposal.quantity #sym.times #disposal.sale_unit_price = #disposal.gross_proceeds],
              ..if disposal.fees != none {
                ([Net Proceeds:], [#disposal.gross_proceeds #sym.minus #disposal.fees = #disposal.proceeds])
              } else { () },
              [Cost:], [#disposal.allowable_cost],
              ..if disposal.rounding_adjustment != none {
                ([Rounding adjustment:], [#disposal.rounding_adjustment])
              } else { () },
              line(length: 100%, stroke: 0.35pt + border-color), line(length: 100%, stroke: 0.35pt + border-color),
              [*Result:*], [#text(weight: "bold", fill: result-color)[#disposal.result.signed]]
            )
          ]
        )
      ]
      #if not is-last [
        #v(0.1em)
        #line(length: 100%, stroke: 0.35pt + border-color)
        #v(0.1em)
      ]
    ]
  ]
]

// Holdings Section
= Holdings

#if data.holdings.len() == 0 [
  _No remaining holdings._
] else [
  #table(
    columns: (2fr, 1fr, 1fr),
    align: (left, right, right),
    stroke: (x: none, y: 0.5pt + border-color),
    inset: 4pt,
    fill: (_, row) => if row == 0 { header-bg } else if calc.odd(row) { alt-row } else { none },
    table.header(
      [*Ticker*], [*Quantity*], [*Avg Cost*],
    ),
    ..data.holdings
      .map(row => (
        row.ticker,
        row.quantity,
        row.unit_cost,
      ))
      .flatten()
  )
]

// Transactions Section
= Transactions

#if data.trades.len() == 0 [
  _No transactions._
] else [
  #table(
    columns: (auto, auto, 1fr, auto, auto, auto),
    align: (left, left, left, right, right, right),
    stroke: (x: none, y: 0.5pt + border-color),
    inset: 3pt,
    fill: (_, row) => if row == 0 { header-bg } else if calc.odd(row) { alt-row } else { none },
    table.header(
      [*Date*], [*Type*], [*Ticker*], [*Qty*], [*Price*], [*Fees*],
    ),
    ..data.trades
      .map(row => (
        row.date,
        row.action,
        row.ticker,
        row.quantity,
        row.price,
        row.fees,
      ))
      .flatten()
  )
]

// Asset Events Section (if any)
#if data.asset_events.len() > 0 [
  == Asset Events

  #table(
    columns: (auto, auto, 1fr, auto, auto),
    align: (left, left, left, right, right),
    stroke: (x: none, y: 0.5pt + border-color),
    inset: 3pt,
    fill: (_, row) => if row == 0 { header-bg } else if calc.odd(row) { alt-row } else { none },
    table.header(
      [*Date*], [*Type*], [*Ticker*], [*Amount*], [*Value*],
    ),
    ..data.asset_events
      .map(row => (
        row.date,
        row.action,
        row.ticker,
        if row.amount == none { "-" } else { row.amount },
        if row.value == none { "-" } else { row.value },
      ))
      .flatten()
  )
]
