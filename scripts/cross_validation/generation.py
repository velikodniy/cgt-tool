"""Seeded valid histories and independent, closed-form motif expectations.

Uses Python 3.12's Random with a SHA-256-derived per-case seed.
Random-walk tickers never share a pool with a boundary motif. Expectations
come from actual-share bookkeeping and explicit motif algebra, not a parser
or a second implementation of the general tax matching algorithm.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType
from typing import Literal

from .models import (
    Accumulation,
    CapitalReturn,
    Dividend,
    Money,
    Reorganization,
    Trade,
    Transaction,
)
from .transactions import render_transactions

GENERATOR_VERSION = 2
FAMILY_NAMES = (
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
)
_ZERO = Decimal(0)
_PENNY = Decimal("0.01")


@dataclass(frozen=True)
class GeneratedCase:
    seed: int
    index: int
    version: int
    family: str
    transactions: tuple[Transaction, ...]
    text: str
    expected_quantities: Mapping[str, Decimal]
    expected_costs: Mapping[str, Decimal]
    expected_disposals: Mapping[str, Mapping[str, Decimal]]
    companions: tuple[GeneratedCase, ...] = ()


@dataclass(frozen=True)
class _Motif:
    transactions: tuple[Transaction, ...]
    costs: Mapping[str, Decimal]
    disposals: Mapping[str, Mapping[str, Decimal]]


def _money(value: Decimal | int, currency: str = "GBP") -> Money:
    return Money(Decimal(value), currency)


def _trade(
    day: date,
    ticker: str,
    action: Literal["BUY", "SELL"],
    quantity: Decimal | int,
    price: Decimal | int,
    fees: Decimal | int = 0,
    currency: str = "GBP",
) -> Trade:
    return Trade(
        day,
        ticker,
        0,
        action,
        Decimal(quantity),
        _money(price, currency),
        _money(fees, currency),
    )


def _pennies(value: Decimal) -> Decimal:
    return value.quantize(_PENNY, rounding=ROUND_HALF_UP)


def _disposal(sale: Trade, cost: Decimal) -> dict[str, Mapping[str, Decimal]]:
    start = sale.date.year - (sale.date < date(sale.date.year, 4, 6))
    key = f"{start}/{str(start + 1)[-2:]}|{sale.date.isoformat()}|{sale.ticker}"
    gross = sale.amount * sale.price.amount
    proceeds = gross - sale.fees.amount
    return {
        key: {
            "quantity": sale.amount,
            "gross_proceeds": _pennies(gross),
            "proceeds": _pennies(proceeds),
            "allowable_cost": _pennies(cost),
            "gain_or_loss": _pennies(proceeds - cost),
        }
    }


def _walk(rng: random.Random) -> tuple[Transaction, ...]:
    count = rng.randint(10, 40)
    ticker_count = rng.randint(1, 3)
    available = [0] * ticker_count
    first = date(2023, 1, 1)
    days = sorted(rng.randrange(731) for _ in range(count))
    rows: list[Transaction] = []
    for index, offset in enumerate(days):
        ticker_index = index if index < ticker_count else rng.randrange(ticker_count)
        buy = available[ticker_index] == 0 or rng.randrange(10) < 6
        if buy:
            units = rng.randint(1, 400)
            available[ticker_index] += units
            action: Literal["BUY", "SELL"] = "BUY"
        else:
            units = rng.randint(1, available[ticker_index])
            available[ticker_index] -= units
            action = "SELL"
        price = Decimal(rng.randint(1 if buy else 0, 1_000_000)) / 10_000
        fees = Decimal(rng.randint(0, 1_000)) / 1_000
        rows.append(
            _trade(
                first + timedelta(days=offset),
                f"R{ticker_index}",
                action,
                Decimal(units) / 4,
                price,
                fees,
            )
        )
    return tuple(rows)


def _boundary(rng: random.Random, family: str) -> _Motif:
    k = Decimal(rng.randint(1, 20))
    ticker = "BOUNDARY"
    opening = _trade(
        date(2024, 1, 1), ticker, "BUY", 40 * k, rng.randint(5, 15), k / 10
    )
    sale = _trade(date(2024, 6, 1), ticker, "SELL", 20 * k, rng.randint(16, 30), k / 5)
    opening_cost = opening.amount * opening.price.amount + opening.fees.amount
    rows: list[Transaction] = [opening, sale]
    cost = opening_cost / 2
    remaining_cost = opening_cost / 2
    if family != "pool":
        offset = 0 if family == "same_day" else int(family.removeprefix("bb_"))
        quantity = k * rng.choice((10, 20))
        rebuy = _trade(
            sale.date + timedelta(days=offset),
            ticker,
            "BUY",
            quantity,
            rng.randint(6, 25),
            k * Decimal("0.3"),
        )
        rows.append(rebuy)
        rebuy_cost = quantity * rebuy.price.amount + rebuy.fees.amount
        if offset <= 30:
            pooled_cost = opening_cost * (sale.amount - quantity) / opening.amount
            cost = rebuy_cost + pooled_cost
            remaining_cost = opening_cost - pooled_cost
        else:
            remaining_cost += rebuy_cost
    return _Motif(tuple(rows), {ticker: remaining_cost}, _disposal(sale, cost))


def _competing(rng: random.Random) -> _Motif:
    k = Decimal(rng.randint(1, 20))
    ticker = "CLAIMS"
    opening = _trade(date(2024, 1, 1), ticker, "BUY", 40 * k, rng.randint(5, 15), k / 5)
    earlier = _trade(
        date(2024, 6, 1), ticker, "SELL", 20 * k, rng.randint(20, 30), k / 10
    )
    later_day = date(2024, 6, 11)
    lots = (
        _trade(later_day, ticker, "BUY", 10 * k, rng.randint(7, 12), k / 10),
        _trade(later_day, ticker, "BUY", 10 * k, rng.randint(13, 18), k / 5),
    )
    later = _trade(later_day, ticker, "SELL", 10 * k, rng.randint(20, 30), k / 5)
    opening_cost = opening.amount * opening.price.amount + opening.fees.amount
    daily_cost = sum(
        (lot.amount * lot.price.amount + lot.fees.amount for lot in lots), _ZERO
    )
    disposals = _disposal(earlier, daily_cost / 2 + opening_cost / 4)
    disposals.update(_disposal(later, daily_cost / 2))
    return _Motif(
        (opening, earlier, *lots, later), {ticker: opening_cost * 3 / 4}, disposals
    )


def _tax_year(rng: random.Random) -> _Motif:
    k = Decimal(rng.randint(1, 20))
    ticker = "YEAR"
    opening = _trade(date(2024, 1, 1), ticker, "BUY", 40 * k, 10, k / 5)
    leap = _trade(date(2024, 2, 29), ticker, "BUY", 10 * k, rng.randint(8, 15), k / 10)
    sales = (
        _trade(date(2024, 4, 5), ticker, "SELL", 10 * k, rng.randint(16, 25), k / 10),
        _trade(date(2024, 4, 6), ticker, "SELL", 10 * k, rng.randint(16, 25), k / 5),
    )
    rebuy = _trade(date(2024, 4, 30), ticker, "BUY", 20 * k, rng.randint(8, 15), k / 5)
    cost = (rebuy.amount * rebuy.price.amount + rebuy.fees.amount) / 2
    basis = sum(
        (tx.amount * tx.price.amount + tx.fees.amount for tx in (opening, leap)), _ZERO
    )
    disposals = _disposal(sales[0], cost)
    disposals.update(_disposal(sales[1], cost))
    return _Motif((opening, leap, *sales, rebuy), {ticker: basis}, disposals)


def _rounding(rng: random.Random, family: str) -> _Motif:
    # Each isolated pool has a half-penny raw result. Round each complete
    # disposal independently, never multiply a previously rounded expectation.
    rows: list[Transaction] = []
    costs: dict[str, Decimal] = {}
    disposals: dict[str, Mapping[str, Decimal]] = {}
    scale = rng.randint(1, 20)
    for index, gain in enumerate((Decimal("0.005"), Decimal("-0.005"), _ZERO)):
        ticker = f"ROUND{index}"
        quantity = Decimal(scale) + Decimal("0.25")
        price = Decimal(rng.randint(2, 20)) / 10
        buy_fee = Decimal(rng.randint(1, 10)) / 1_000
        opening = _trade(date(2024, 1, 1), ticker, "BUY", quantity, price, buy_fee)
        # Equal prices make the raw result the difference between fees;
        # choose nonnegative sale fees for positive, negative and zero gains.
        buy_fee += Decimal("0.01")
        opening = replace(opening, fees=_money(buy_fee))
        sale_price = price + Decimal("0.1")
        sale_fee = quantity * Decimal("0.1") - buy_fee - gain
        day = date(2024, 6, 1) + timedelta(
            days=index * (40 if family == "multiple_disposals" else 2)
        )
        sale = _trade(day, ticker, "SELL", quantity, sale_price, sale_fee)
        basis = quantity * price + buy_fee
        rows.extend((opening, sale))
        costs[ticker] = _ZERO
        disposals.update(_disposal(sale, basis))
    if family == "multiple_disposals":
        # A second disposal of the same pool on a different date, with an
        # exact zero gain and a fractional quantity, tests keyed attribution.
        ticker = "MULTI"
        quantity = Decimal(scale) + Decimal("0.5")
        opening = _trade(date(2024, 1, 1), ticker, "BUY", quantity * 2, 2)
        first = _trade(date(2024, 6, 2), ticker, "SELL", quantity, 3, Decimal("0.125"))
        second = _trade(date(2024, 8, 2), ticker, "SELL", quantity, 2)
        rows.extend((opening, first, second))
        costs[ticker] = _ZERO
        disposals.update(_disposal(first, quantity * 2))
        disposals.update(_disposal(second, quantity * 2))
    return _Motif(tuple(rows), costs, disposals)


def _cash_income(rng: random.Random) -> _Motif:
    k = Decimal(rng.randint(1, 20))
    rows: tuple[Transaction, ...] = (
        Dividend(
            date(2022, 4, 5), "INCOME", 0, "DIVIDEND", _money(10 * k), _money(2 * k)
        ),
        Dividend(
            date(2024, 4, 6), "INCOME", 0, "DIVIDEND", _money(15 * k), _money(3 * k)
        ),
    )
    return _Motif(rows, {"INCOME": _ZERO}, {})


def _reorganization(rng: random.Random, family: str) -> _Motif:
    k = Decimal(rng.randint(1, 20))
    ratio = Decimal(rng.choice((2, 4)))
    ticker = "REORG"
    opening = _trade(date(2024, 1, 1), ticker, "BUY", 40 * k, 10)
    sale = _trade(date(2024, 6, 1), ticker, "SELL", 8 * k, 20, k / 10)
    action: Literal["SPLIT", "UNSPLIT"] = "SPLIT" if family == "split" else "UNSPLIT"
    event = Reorganization(date(2024, 6, 11), ticker, 0, action, ratio)
    rebuy_quantity = 8 * k * ratio if family == "split" else 8 * k / ratio
    rebuy = _trade(
        date(2024, 6, 21), ticker, "BUY", rebuy_quantity, rng.randint(6, 25), k / 5
    )
    cost = rebuy.amount * rebuy.price.amount + rebuy.fees.amount
    return _Motif(
        (opening, sale, event, rebuy), {ticker: 400 * k}, _disposal(sale, cost)
    )


def _value_event(rng: random.Random, family: str, cycle: int) -> _Motif:
    k = Decimal(rng.randint(1, 20))
    ticker = "VALUE"
    opening = _trade(date(2024, 1, 1), ticker, "BUY", 40 * k, 10)
    sale = _trade(date(2024, 6, 1), ticker, "SELL", 20 * k, 20)
    variant = cycle % 4
    rows: list[Transaction] = [opening, sale]
    # Place the distribution before or after disposal, including after a Same Day
    # or B&B match.
    # Same Day and B&B variants add a second disposal before the distribution.
    # The pinned Swift oracle otherwise applies the distribution to the earlier
    # acquisition match. The original histories remain exact weekly diagnostics.
    event_day = date(2024, 5, 1) if variant == 0 else date(2024, 7, 15)
    held = (40, 20, 25, 25)[variant] * k
    delta = (10 if family == "accumulation" else -8) * k
    if family == "accumulation":
        event: Transaction = Accumulation(
            event_day, ticker, 0, "ACCUMULATION", held, _money(10 * k), _money(2 * k)
        )
        rows.append(
            Accumulation(
                date(2024, 8, 1),
                ticker,
                0,
                "ACCUMULATION",
                _ZERO,
                _money(7 * k),
                _money(k),
            )
        )
    else:
        event = CapitalReturn(
            event_day, ticker, 0, "CAPRETURN", held, _money(10 * k), _money(2 * k)
        )
    rows.append(event)
    pool_sale = None
    if variant >= 2:
        rebuy_day = sale.date if variant == 2 else sale.date + timedelta(days=10)
        rebuy = _trade(rebuy_day, ticker, "BUY", 10 * k, 12)
        rows.append(rebuy)
        # Half of the sale is matched to the £120k rebuy, half to the
        # opening pool. That rebuy never enters the carried pool.
        cost = 120 * k + 100 * k
        pool_sale = _trade(date(2024, 7, 1), ticker, "SELL", 5 * k, 20)
        rows.append(pool_sale)
        remaining = 250 * k + delta
    elif variant == 0:
        cost = (400 * k + delta) / 2
        remaining = cost
    else:
        cost = 200 * k
        remaining = 200 * k + delta
    disposals = _disposal(sale, cost)
    if pool_sale is not None:
        disposals.update(_disposal(pool_sale, 50 * k))
    return _Motif(tuple(rows), {ticker: remaining}, disposals)


def _fx(rng: random.Random) -> _Motif:
    k = Decimal(rng.randint(1, 20))
    ticker = "FX"
    rows: tuple[Transaction, ...] = (
        _trade(
            date(2023, 11, 30), ticker, "BUY", 40 * k, rng.randint(8, 15), k / 10, "USD"
        ),
        _trade(
            date(2024, 4, 6), ticker, "SELL", 10 * k, rng.randint(18, 25), k / 5, "USD"
        ),
        Dividend(
            date(2024, 2, 29),
            ticker,
            0,
            "DIVIDEND",
            _money(10 * k, "USD"),
            _money(2 * k, "USD"),
        ),
        Dividend(
            date(2024, 4, 30),
            ticker,
            0,
            "DIVIDEND",
            _money(15 * k, "USD"),
            _money(3 * k, "USD"),
        ),
    )
    # FX monetary expectations belong to the independent snapshot-backed
    # input checks, not a GBP guess made by the generator.
    return _Motif(rows, {}, {})


def _actual_quantities(transactions: Sequence[Transaction]) -> Mapping[str, Decimal]:
    """Actual share ledger only: matching never changes actual ownership."""
    holdings: dict[str, Decimal] = {}
    for tx in sorted(
        transactions, key=lambda tx: (tx.date, tx.action == "SELL", tx.index)
    ):
        held = holdings.setdefault(tx.ticker, _ZERO)
        if isinstance(tx, Trade):
            held += tx.amount if tx.action == "BUY" else -tx.amount
        elif isinstance(tx, Reorganization):
            held = held * tx.ratio if tx.action == "SPLIT" else held / tx.ratio
            if tx.action == "UNSPLIT" and held != held.to_integral_value():
                raise ValueError("generator produced a fractional consolidation")
        elif isinstance(tx, (Accumulation, CapitalReturn)) and tx.amount:
            if tx.amount != held:
                raise ValueError(
                    "generator event quantity disagrees with actual holdings"
                )
        if held < 0:
            raise ValueError("generator produced an oversale")
        holdings[tx.ticker] = held
    return MappingProxyType(holdings)


def _case(
    seed: int,
    index: int,
    family: str,
    transactions: Sequence[Transaction],
    quantities: Mapping[str, Decimal],
    costs: Mapping[str, Decimal],
    disposals: Mapping[str, Mapping[str, Decimal]],
) -> GeneratedCase:
    records = tuple(
        replace(tx, index=position) for position, tx in enumerate(transactions)
    )
    return GeneratedCase(
        seed,
        index,
        GENERATOR_VERSION,
        family,
        records,
        render_transactions(records),
        quantities,
        MappingProxyType(dict(costs)),
        MappingProxyType(
            {key: MappingProxyType(dict(value)) for key, value in disposals.items()}
        ),
    )


def generate_case(seed: int, index: int) -> GeneratedCase:
    """Generate one indexed history without consulting cgt-tool or an oracle."""
    if index < 0:
        raise ValueError("case index must be nonnegative")
    # Keep the original random stream when a motif changes.
    digest = hashlib.sha256(f"cgt-validation-v1:{seed}:{index}".encode()).digest()
    rng = random.Random(int.from_bytes(digest, "big"))
    family = FAMILY_NAMES[index % len(FAMILY_NAMES)]
    walk = _walk(rng)
    if family in FAMILY_NAMES[:6]:
        motif = _boundary(rng, family)
    elif family == "competing_claims":
        motif = _competing(rng)
    elif family == "tax_year":
        motif = _tax_year(rng)
    elif family in ("fractional_rounding", "multiple_disposals"):
        motif = _rounding(rng, family)
    elif family == "cash_income":
        motif = _cash_income(rng)
    elif family in ("split", "unsplit"):
        motif = _reorganization(rng, family)
    elif family in ("accumulation", "capital_return"):
        motif = _value_event(rng, family, index // len(FAMILY_NAMES))
    else:
        motif = _fx(rng)
    rows = [*walk, *motif.transactions]
    quantities = _actual_quantities(rows)
    rng.shuffle(rows)
    case = _case(seed, index, family, rows, quantities, motif.costs, motif.disposals)
    if family == "fx":
        mixed: list[Transaction] = []
        for tx in case.transactions:
            if isinstance(tx, Trade) and tx.ticker == "FX" and tx.action == "SELL":
                tx = replace(tx, fees=Money(tx.fees.amount, "GBP"))
            mixed.append(tx)
        companion = _case(seed, index, "fx_mixed_fee", mixed, quantities, {}, {})
        case = replace(case, companions=(companion,))
    return case
