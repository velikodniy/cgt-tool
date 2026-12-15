from .currency_converter import CurrencyConverter
from .current_price_fetcher import CurrentPriceFetcher
from .initial_prices import InitialPrices
from .isin_converter import IsinConverter
from .model import BrokerTransaction, CapitalGainsReport, HmrcTransactionLog
from .spin_off_handler import SpinOffHandler

class CapitalGainsCalculator:
    disposal_list: HmrcTransactionLog

    def __init__(self, tax_year: int, currency_converter: CurrencyConverter, isin_converter: IsinConverter, price_fetcher: CurrentPriceFetcher, spin_off_handler: SpinOffHandler, initial_prices: InitialPrices, interest_fund_tickers: list[str], balance_check: bool = True, calc_unrealized_gains: bool = False) -> None: ...
    def convert_to_hmrc_transactions(self, transactions: list[BrokerTransaction]) -> None: ...
    def calculate_capital_gain(self) -> CapitalGainsReport: ...
