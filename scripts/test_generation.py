"""Determinism, actual-share validity, and independent boundary algebra."""

import hashlib
import random
import unittest
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from cross_validation.generation import FAMILY_NAMES, GeneratedCase, generate_case
from cross_validation.models import (
    Accumulation,
    CapitalReturn,
    Dividend,
    Reorganization,
    Trade,
)
from cross_validation.transactions import (
    decode_transactions,
    render_transactions,
    transaction_wire,
)

ZERO = Decimal(0)


def motif_trades(case: GeneratedCase) -> list[Trade]:
    return sorted(
        (
            tx
            for tx in case.transactions
            if isinstance(tx, Trade) and tx.ticker not in ("R0", "R1", "R2")
        ),
        key=lambda tx: (tx.date, tx.action == "SELL", tx.index),
    )


def amount(trade: Trade) -> Decimal:
    return trade.amount * trade.price.amount + trade.fees.amount


def rounded(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class GenerationTests(unittest.TestCase):
    def test_exact_family_order_and_cycle(self) -> None:
        self.assertEqual(
            FAMILY_NAMES,
            (
                "pool",
                "same_day",
                "bb_1",
                "bb_29",
                "bb_30",
                "bb_31",
                "competing_claims",
                "tax_year",
                "fractional_rounding",
                "multiple_disposals",
                "cash_income",
                "split",
                "unsplit",
                "accumulation",
                "capital_return",
                "fx",
            ),
        )
        for index in range(48):
            self.assertEqual(
                generate_case(2119, index).family, FAMILY_NAMES[index % 16]
            )

    def test_deterministic_case_index_and_lossless_records(self) -> None:
        for seed in (2119, 51560, -17, 2**100):
            for index in (0, 7, 15, 46, 10_015):
                with self.subTest(seed=seed, index=index):
                    first = generate_case(seed, index)
                    generate_case(seed + 1, 2)  # No shared random state.
                    second = generate_case(seed, index)
                    self.assertEqual(first, second)
                    self.assertEqual(first.version, 2)
                    self.assertEqual(first.seed, seed)
                    self.assertEqual(first.index, index)
                    self.assertEqual(
                        first.text.encode("utf-8"), second.text.encode("utf-8")
                    )
                    self.assertEqual(
                        first.text, render_transactions(first.transactions)
                    )
                    self.assertEqual(
                        decode_transactions(
                            [transaction_wire(tx) for tx in first.transactions]
                        ),
                        first.transactions,
                    )
                    self.assertEqual(
                        [tx.index for tx in first.transactions],
                        list(range(len(first.transactions))),
                    )
        self.assertNotEqual(generate_case(2119, 0).text, generate_case(51560, 0).text)
        with self.assertRaises(ValueError):
            generate_case(2119, -1)

    def test_sha256_seed_and_varied_genuine_random_walk(self) -> None:
        signatures: set[tuple[tuple[str, str, Decimal], ...]] = set()
        counts: set[int] = set()
        ticker_counts: set[int] = set()
        has_fractional_price = False
        has_fractional_fee = False
        has_shuffle = False
        for seed in range(24):
            case = generate_case(seed, 0)
            walk = [
                tx
                for tx in case.transactions
                if isinstance(tx, Trade) and tx.ticker in ("R0", "R1", "R2")
            ]
            rng = random.Random(
                int.from_bytes(
                    hashlib.sha256(f"cgt-validation-v1:{seed}:0".encode()).digest(),
                    "big",
                )
            )
            expected_count = rng.randint(10, 40)
            expected_tickers = rng.randint(1, 3)
            self.assertEqual(len(walk), expected_count)
            self.assertEqual(len({tx.ticker for tx in walk}), expected_tickers)
            counts.add(len(walk))
            ticker_counts.add(expected_tickers)
            chronological = sorted(
                walk, key=lambda tx: (tx.date, tx.action == "SELL", tx.index)
            )
            available: dict[str, Decimal] = defaultdict(Decimal)
            for tx in chronological:
                self.assertGreaterEqual(tx.date, date(2023, 1, 1))
                self.assertLessEqual(tx.date, date(2024, 12, 31))
                self.assertGreater(tx.amount, ZERO)
                self.assertEqual(tx.amount * 4, (tx.amount * 4).to_integral_value())
                self.assertEqual(tx.price.currency, "GBP")
                self.assertEqual(tx.fees.currency, "GBP")
                self.assertGreaterEqual(tx.fees.amount, ZERO)
                self.assertLessEqual(tx.fees.amount, Decimal(1))
                self.assertEqual(
                    tx.fees.amount * 1000, (tx.fees.amount * 1000).to_integral_value()
                )
                self.assertEqual(
                    tx.price.amount * 10000,
                    (tx.price.amount * 10000).to_integral_value(),
                )
                self.assertLessEqual(tx.price.amount, Decimal(100))
                if tx.action == "BUY":
                    self.assertGreater(tx.price.amount, ZERO)
                    self.assertLessEqual(tx.amount, Decimal(100))
                    available[tx.ticker] += tx.amount
                else:
                    self.assertGreaterEqual(tx.price.amount, ZERO)
                    self.assertLessEqual(tx.amount, available[tx.ticker])
                    available[tx.ticker] -= tx.amount
                has_fractional_price |= (
                    tx.price.amount != tx.price.amount.to_integral_value()
                )
                has_fractional_fee |= (
                    tx.fees.amount != tx.fees.amount.to_integral_value()
                )
            has_shuffle |= [tx.date for tx in walk] != sorted(tx.date for tx in walk)
            signatures.add(
                tuple((tx.ticker, tx.action, tx.amount) for tx in chronological)
            )
        self.assertGreater(len(counts), 10)
        self.assertEqual(ticker_counts, {1, 2, 3})
        self.assertEqual(len(signatures), 24)
        self.assertTrue(has_fractional_price)
        self.assertTrue(has_fractional_fee)
        self.assertTrue(has_shuffle)

    def test_actual_share_ledger_for_all_families_and_event_variants(self) -> None:
        for seed in (2119, 51560, -11):
            for index in range(64):
                case = generate_case(seed, index)
                for history in (case, *case.companions):
                    with self.subTest(seed=seed, index=index, family=history.family):
                        holdings: dict[str, Decimal] = defaultdict(Decimal)
                        for tx in sorted(
                            history.transactions,
                            key=lambda tx: (tx.date, tx.action == "SELL", tx.index),
                        ):
                            if isinstance(tx, Trade):
                                holdings[tx.ticker] += (
                                    tx.amount if tx.action == "BUY" else -tx.amount
                                )
                            elif isinstance(tx, Reorganization):
                                if tx.action == "SPLIT":
                                    holdings[tx.ticker] *= tx.ratio
                                else:
                                    holdings[tx.ticker] /= tx.ratio
                                    self.assertEqual(
                                        holdings[tx.ticker],
                                        holdings[tx.ticker].to_integral_value(),
                                    )
                            else:
                                holdings.setdefault(tx.ticker, ZERO)
                                if (
                                    isinstance(tx, (Accumulation, CapitalReturn))
                                    and tx.amount
                                ):
                                    self.assertEqual(tx.amount, holdings[tx.ticker])
                            self.assertGreaterEqual(holdings[tx.ticker], ZERO)
                        self.assertEqual(dict(history.expected_quantities), holdings)

    def test_boundary_offsets_and_closed_form_pool_costs(self) -> None:
        for seed in (2119, 51560, 37):
            for index, offset in enumerate((None, 0, 1, 29, 30, 31)):
                case = generate_case(seed, index)
                trades = motif_trades(case)
                opening = next(tx for tx in trades if tx.action == "BUY")
                sale = next(tx for tx in trades if tx.action == "SELL")
                self.assertGreaterEqual((sale.date - opening.date).days, 60)
                basis = amount(opening)
                cost = basis * sale.amount / opening.amount
                remaining = basis - cost
                if offset is not None:
                    rebuy = next(
                        tx for tx in trades if tx.action == "BUY" and tx is not opening
                    )
                    self.assertEqual((rebuy.date - sale.date).days, offset)
                    if offset <= 30:
                        pooled = basis * (sale.amount - rebuy.amount) / opening.amount
                        cost = amount(rebuy) + pooled
                        remaining = basis - pooled
                    else:
                        remaining += amount(rebuy)
                expected = next(iter(case.expected_disposals.values()))
                self.assertEqual(expected["allowable_cost"], rounded(cost))
                self.assertEqual(
                    expected["gain_or_loss"],
                    rounded(sale.amount * sale.price.amount - sale.fees.amount - cost),
                )
                self.assertEqual(case.expected_costs["BOUNDARY"], remaining)

    def test_competing_acquisitions_reserve_same_day_first(self) -> None:
        case = generate_case(2119, 6)
        trades = motif_trades(case)
        opening = trades[0]
        sales = [tx for tx in trades if tx.action == "SELL"]
        lots = [tx for tx in trades if tx.action == "BUY" and tx.date == sales[1].date]
        self.assertEqual(len(lots), 2)
        self.assertGreater(sales[1].date, sales[0].date)
        self.assertLessEqual((sales[1].date - sales[0].date).days, 30)
        daily_half = sum((amount(tx) for tx in lots), ZERO) / 2
        values = list(case.expected_disposals.values())
        self.assertEqual(
            values[0]["allowable_cost"], rounded(daily_half + amount(opening) / 4)
        )
        self.assertEqual(values[1]["allowable_cost"], rounded(daily_half))
        self.assertEqual(case.expected_costs["CLAIMS"], amount(opening) * 3 / 4)

    def test_tax_year_leap_day_month_end_and_income_only_period(self) -> None:
        case = generate_case(2119, 7)
        days = {tx.date for tx in motif_trades(case)}
        self.assertTrue(
            {date(2024, 2, 29), date(2024, 4, 5), date(2024, 4, 6), date(2024, 4, 30)}
            <= days
        )
        self.assertEqual(
            {key.split("|")[0] for key in case.expected_disposals},
            {"2023/24", "2024/25"},
        )
        income = [
            tx
            for tx in generate_case(2119, 10).transactions
            if isinstance(tx, Dividend)
        ]
        historic = next(tx for tx in income if tx.date == date(2022, 4, 5))
        self.assertGreater(historic.total_value.amount, ZERO)
        self.assertGreater(historic.tax_paid.amount, ZERO)

    def test_half_penny_positive_negative_zero_and_multiple_disposals(self) -> None:
        for index in (8, 9):
            case = generate_case(2119, index)
            trades = motif_trades(case)
            gains: dict[str, Decimal] = {}
            for sale in (tx for tx in trades if tx.action == "SELL"):
                opening = next(
                    tx
                    for tx in trades
                    if tx.ticker == sale.ticker and tx.action == "BUY"
                )
                cost = amount(opening) * sale.amount / opening.amount
                raw = sale.amount * sale.price.amount - sale.fees.amount - cost
                gains[sale.ticker] = raw
                expected = next(
                    value
                    for key, value in case.expected_disposals.items()
                    if key.endswith(f"|{sale.ticker}") and sale.date.isoformat() in key
                )
                self.assertEqual(expected["gain_or_loss"], rounded(raw))
            self.assertEqual(
                [gains[f"ROUND{i}"] for i in range(3)],
                [Decimal("0.005"), Decimal("-0.005"), ZERO],
            )
            if index == 9:
                multiple = [
                    tx for tx in trades if tx.ticker == "MULTI" and tx.action == "SELL"
                ]
                self.assertEqual(len(multiple), 2)
                self.assertNotEqual(multiple[0].date, multiple[1].date)

    def test_reorganizations_inside_bb_window_keep_original_basis(self) -> None:
        for seed in range(12):
            for index in (11, 12):
                case = generate_case(seed, index)
                rows = sorted(
                    (tx for tx in case.transactions if tx.ticker == "REORG"),
                    key=lambda tx: tx.date,
                )
                opening, sale, event, rebuy = rows
                self.assertIsInstance(opening, Trade)
                self.assertIsInstance(sale, Trade)
                self.assertIsInstance(event, Reorganization)
                self.assertIsInstance(rebuy, Trade)
                assert isinstance(opening, Trade) and isinstance(sale, Trade)
                assert isinstance(event, Reorganization) and isinstance(rebuy, Trade)
                self.assertEqual((event.date - sale.date).days, 10)
                self.assertEqual((rebuy.date - sale.date).days, 20)
                self.assertIn(event.ratio, (Decimal(2), Decimal(4)))
                factor = event.ratio if event.action == "SPLIT" else 1 / event.ratio
                self.assertEqual(rebuy.amount, sale.amount * factor)
                self.assertEqual(
                    case.expected_quantities["REORG"], opening.amount * factor
                )
                self.assertEqual(case.expected_costs["REORG"], amount(opening))
                self.assertEqual(
                    next(iter(case.expected_disposals.values()))["allowable_cost"],
                    rounded(amount(rebuy)),
                )

    def test_value_event_variants_have_independent_closed_form_basis(self) -> None:
        for family_index in (13, 14):
            for cycle in range(4):
                case = generate_case(2119, family_index + cycle * 16)
                rows = [tx for tx in case.transactions if tx.ticker == "VALUE"]
                event = next(
                    tx
                    for tx in rows
                    if isinstance(tx, (Accumulation, CapitalReturn)) and tx.amount
                )
                opening = next(
                    tx
                    for tx in rows
                    if isinstance(tx, Trade) and tx.date == date(2024, 1, 1)
                )
                k = opening.amount / 40
                delta = 10 * k if isinstance(event, Accumulation) else -8 * k
                if cycle == 0:
                    expected_cost = (400 * k + delta) / 2
                    remaining = expected_cost
                    self.assertEqual(event.date, date(2024, 5, 1))
                elif cycle == 1:
                    expected_cost = 200 * k
                    remaining = 200 * k + delta
                else:
                    expected_cost = 220 * k
                    pool_sale = next(
                        tx
                        for tx in rows
                        if isinstance(tx, Trade) and tx.date == date(2024, 7, 1)
                    )
                    self.assertEqual(pool_sale.action, "SELL")
                    self.assertLess(pool_sale.date, event.date)
                    pool_sale_cost = pool_sale.amount * opening.price.amount
                    remaining = 300 * k - pool_sale_cost + delta
                    self.assertEqual(
                        case.expected_disposals["2024/25|2024-07-01|VALUE"][
                            "allowable_cost"
                        ],
                        rounded(pool_sale_cost),
                    )
                    rebuy = next(
                        tx
                        for tx in rows
                        if isinstance(tx, Trade)
                        and tx.action == "BUY"
                        and tx.date != opening.date
                    )
                    self.assertEqual(rebuy.date, date(2024, 6, 1 if cycle == 2 else 11))
                self.assertEqual(case.expected_costs["VALUE"], remaining)
                self.assertEqual(
                    case.expected_disposals["2024/25|2024-06-01|VALUE"][
                        "allowable_cost"
                    ],
                    rounded(expected_cost),
                )
                self.assertEqual(event.total_value.amount, 10 * k)
                if isinstance(event, CapitalReturn):
                    self.assertEqual(event.fees.amount, 2 * k)
                    self.assertLess(event.total_value.amount, amount(opening) / 10)
                else:
                    self.assertEqual(event.tax_paid.amount, 2 * k)
                    noops = [
                        tx
                        for tx in rows
                        if isinstance(tx, Accumulation) and not tx.amount
                    ]
                    self.assertEqual(len(noops), 1)
                    self.assertGreater(noops[0].total_value.amount, ZERO)

    def test_supported_fx_base_and_separate_mixed_fee_companion(self) -> None:
        case = generate_case(2119, 15)
        self.assertEqual(case.family, "fx")
        self.assertEqual(len(case.companions), 1)
        companion = case.companions[0]
        self.assertEqual(companion.family, "fx_mixed_fee")
        self.assertEqual(
            (companion.seed, companion.index, companion.version),
            (case.seed, case.index, case.version),
        )
        self.assertEqual(case.expected_quantities, companion.expected_quantities)
        changes = 0
        for original, mixed in zip(
            case.transactions, companion.transactions, strict=True
        ):
            if isinstance(original, Trade) and original.ticker == "FX":
                self.assertEqual(original.price.currency, "USD")
                self.assertEqual(original.fees.currency, "USD")
                self.assertGreater(original.fees.amount, ZERO)
                if original.action == "SELL":
                    assert isinstance(mixed, Trade)
                    self.assertEqual(mixed.price.currency, "USD")
                    self.assertEqual(mixed.fees.currency, "GBP")
                    self.assertEqual(mixed.fees.amount, original.fees.amount)
                    changes += 1
                    continue
            elif isinstance(original, Dividend):
                self.assertEqual(original.total_value.currency, "USD")
                self.assertEqual(original.tax_paid.currency, "USD")
            self.assertEqual(original, mixed)
        self.assertEqual(changes, 1)
        self.assertNotEqual(case.text, companion.text)
        self.assertFalse(companion.companions)
        self.assertFalse(case.expected_costs)
        self.assertFalse(case.expected_disposals)


if __name__ == "__main__":
    unittest.main()
