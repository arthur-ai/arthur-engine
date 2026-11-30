import pytest

from clients.currency.static_provider import StaticCurrencyRateProvider
from config.currency_config import CurrencyConfig


def _provider(**settings: object) -> StaticCurrencyRateProvider:
    return StaticCurrencyRateProvider(config=CurrencyConfig(_env_file=None, **settings))  # type: ignore[arg-type]


@pytest.mark.unit_tests
def test_static_provider_fetch_rates_returns_usd_and_default_currency():
    provider = _provider(DEFAULT_CURRENCY="EUR", CURRENCY_EXCHANGE_RATE=0.92)
    assert provider.fetch_rates("USD") == {"USD": 1.0, "EUR": 0.92}


@pytest.mark.unit_tests
def test_static_provider_fetch_rates_skips_default_when_usd():
    provider = _provider(DEFAULT_CURRENCY="USD", CURRENCY_EXCHANGE_RATE=1.0)
    assert provider.fetch_rates("USD") == {"USD": 1.0}


@pytest.mark.unit_tests
def test_static_provider_returns_every_rate_the_deployment_sets():
    provider = _provider(
        DEFAULT_CURRENCY="GBP",
        CURRENCY_EXCHANGE_RATE=0.79,
        USD_RATES={"EUR": 0.92, "JPY": 150.0},
    )
    assert provider.fetch_rates("USD") == {
        "USD": 1.0,
        "EUR": 0.92,
        "JPY": 150.0,
        "GBP": 0.79,
    }
