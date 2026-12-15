from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum

class ActionType(Enum):
    BUY = 1
    SELL = 2
    DIVIDEND = 5
    DIVIDEND_TAX = 6

class RuleType(Enum):
    SECTION_104 = 1
    SAME_DAY = 2
    BED_AND_BREAKFAST = 3
    DIVIDEND = 5

@dataclass
class BrokerTransaction:
    date: date
    action: ActionType
    symbol: str | None
    description: str
    quantity: Decimal | None
    price: Decimal | None
    fees: Decimal
    amount: Decimal | None
    currency: str
    broker: str
    isin: str | None = None

@dataclass
class HmrcTransactionData:
    amount: Decimal
    fees: Decimal

HmrcTransactionLog = dict[date, dict[str, HmrcTransactionData]]

class Dividend:
    amount: Decimal
    tax_at_source: Decimal

class CalculationEntry:
    rule_type: RuleType
    quantity: Decimal
    fees: Decimal
    allowable_cost: Decimal
    bed_and_breakfast_date_index: date | None
    dividend: Dividend | None

class PortfolioEntry:
    symbol: str
    quantity: Decimal
    amount: Decimal

class CapitalGainsReport:
    tax_year: int
    portfolio: list[PortfolioEntry]
    calculation_log: dict[date, dict[str, list[CalculationEntry]]]
    calculation_log_yields: dict[date, dict[str, list[CalculationEntry]]]
