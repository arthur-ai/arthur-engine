from clients.currency.abc_currency_rate_provider import ABCCurrencyRateProvider
from config.currency_config import CurrencyConfig


class StaticCurrencyRateProvider(ABCCurrencyRateProvider):
    """
    Exchange rate provider that returns the rates the deployment sets
    (CURRENCY_USD_RATES, and CURRENCY_EXCHANGE_RATE for CURRENCY_DEFAULT_CURRENCY).
    For air-gapped environments; no network calls. Redeploy to update the rates.
    """

    def __init__(self, config: CurrencyConfig) -> None:
        self._config = config

    def fetch_rates(self, base_currency: str) -> dict[str, float]:
        rates: dict[str, float] = {"USD": 1.0}
        if base_currency.upper() != "USD":
            rates[base_currency.upper()] = 1.0
        rates.update(self._config.configured_usd_rates())
        return rates
