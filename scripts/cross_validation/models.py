"""Immutable values shared by the validation boundaries."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal


class ValidationError(ValueError):
    """Invalid input or an invalid external schema at a validation boundary."""


type JsonValue = (
    str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
)


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str


@dataclass(frozen=True)
class Trade:
    date: date
    ticker: str
    index: int
    action: Literal["BUY", "SELL"]
    amount: Decimal
    price: Money
    fees: Money


@dataclass(frozen=True)
class Dividend:
    date: date
    ticker: str
    index: int
    action: Literal["DIVIDEND"]
    total_value: Money
    tax_paid: Money


@dataclass(frozen=True)
class Accumulation:
    date: date
    ticker: str
    index: int
    action: Literal["ACCUMULATION"]
    amount: Decimal
    total_value: Money
    tax_paid: Money


@dataclass(frozen=True)
class CapitalReturn:
    date: date
    ticker: str
    index: int
    action: Literal["CAPRETURN"]
    amount: Decimal
    total_value: Money
    fees: Money


@dataclass(frozen=True)
class Reorganization:
    date: date
    ticker: str
    index: int
    action: Literal["SPLIT", "UNSPLIT"]
    ratio: Decimal


type Transaction = Trade | Dividend | Accumulation | CapitalReturn | Reorganization


@dataclass(frozen=True)
class CapabilityIssue:
    index: int
    action: str
    group: str
    reason: str
    fatal: bool = True

    @property
    def message(self) -> str:
        return f"transaction {self.index} {self.action}: {self.reason}"


@dataclass(frozen=True)
class ConversionResult:
    text: str
    issues: tuple[CapabilityIssue, ...]

    @property
    def supported(self) -> bool:
        return not any(issue.fatal for issue in self.issues)


@dataclass(frozen=True)
class AdapterPreparation:
    issues: tuple[CapabilityIssue, ...]
    evidence: str | None = None
    request: str | None = None


@dataclass(frozen=True)
class OracleIdentity:
    name: str
    version: str


@dataclass(frozen=True)
class Capabilities:
    compared: frozenset[str]
    unavailable: Mapping[str, str]


@dataclass(frozen=True)
class Match:
    rule: str
    quantity: Decimal
    acquisition_date: date | None
    allowable_cost: Decimal | None = None
    gain_or_loss: Decimal | None = None

    @property
    def key(self) -> str:
        return f"{self.rule}|{self.acquisition_date.isoformat() if self.acquisition_date else ''}"


@dataclass(frozen=True)
class Disposal:
    date: date
    ticker: str
    period: str
    quantity: Decimal
    gross_proceeds: Decimal
    proceeds: Decimal
    allowable_cost: Decimal
    gain_or_loss: Decimal
    matches: tuple[Match, ...]
    rounding_adjustment: Decimal = Decimal(0)

    @property
    def key(self) -> str:
        return f"{self.period}|{self.date.isoformat()}|{self.ticker}"


@dataclass(frozen=True)
class Holding:
    ticker: str
    quantity: Decimal
    total_cost: Decimal


@dataclass(frozen=True)
class NormalizedReport:
    identity: OracleIdentity
    years: Mapping[str, Mapping[str, Decimal | int]]
    disposals: Mapping[str, Disposal]
    holdings: Mapping[str, Holding]
    capabilities: Capabilities
    warnings: tuple[str, ...] = ()
    input_sha256: str = ""


type FindingKind = Literal[
    "difference",
    "oracle_rejected",
    "unsupported",
    "precision_only",
    "error",
    "expected_difference",
    "stale_expectation",
]


@dataclass(frozen=True)
class Finding:
    input_sha256: str
    oracle: OracleIdentity
    kind: FindingKind
    field: str
    tool_value: JsonValue
    oracle_value: JsonValue
    delta: Decimal | None = None
    reason: str = ""
    expectation_id: str | None = None
    group: str | None = None


@dataclass(frozen=True)
class ComparisonResult:
    findings: tuple[Finding, ...]
    # Each group records the substantive identities observed on both sides:
    # disposal keys, tax periods, or holding tickers.
    observations: Mapping[str, tuple[str, ...]]
