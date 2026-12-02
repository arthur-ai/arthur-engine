from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from arthur_common.models.enums import RateStatus

from services.currency.currency_conversion_service import (
    CurrencyConversionService,
    UsdRate,
    get_currency_conversion_service,
    initialize_currency_conversion_service,
    shutdown_currency_conversion_service,
)
from tests.unit.currency_settings import make_currency_config


@pytest.fixture(autouse=True)
def _unconfigured_currency_settings():
    with patch(
        "services.currency.currency_conversion_service.currency_config",
        make_currency_config(),
    ):
        yield


@pytest.mark.unit_tests
def test_get_usd_rate_empty_cache_is_unavailable() -> None:
    service = CurrencyConversionService()
    assert service.get_usd_rate("EUR") == UsdRate(status=RateStatus.UNAVAILABLE)


@pytest.mark.unit_tests
def test_get_usd_rate_returns_rate_and_refresh_time() -> None:
    service = CurrencyConversionService()
    provider = MagicMock()
    provider.fetch_rates.return_value = {"EUR": 0.92}
    service._provider = provider
    service._refresh()

    rate = service.get_usd_rate("EUR")

    assert rate == UsdRate(
        rate=0.92, updated_at=service._last_updated, status=RateStatus.CURRENT
    )
    assert service.get_usd_rate("USD") == UsdRate(
        rate=1.0, status=RateStatus.NOT_NEEDED
    )


@pytest.mark.unit_tests
def test_get_usd_rate_unknown_currency_is_unavailable() -> None:
    service = CurrencyConversionService()
    service._rates = {"USD": 1.0, "EUR": 0.92}
    service._last_updated = datetime.now(timezone.utc)
    assert service.get_usd_rate("XYZ").status == RateStatus.UNAVAILABLE


@pytest.mark.unit_tests
def test_get_usd_rate_normalizes_currency_case() -> None:
    service = CurrencyConversionService()
    service._rates = {"USD": 1.0, "EUR": 0.92}
    service._last_updated = datetime.now(timezone.utc)
    assert service.get_usd_rate(" eur ").rate == 0.92


@pytest.mark.unit_tests
def test_refresh_updates_cache() -> None:
    service = CurrencyConversionService()
    provider = MagicMock()
    provider.fetch_rates.return_value = {"EUR": 0.92, "GBP": 0.79}
    service._provider = provider

    service._refresh()

    assert service._rates["USD"] == 1.0
    assert service._rates["EUR"] == 0.92
    assert service._rates["GBP"] == 0.79


@pytest.mark.unit_tests
def test_refresh_on_provider_error_keeps_cache_unchanged() -> None:
    service = CurrencyConversionService()
    service._rates = {"USD": 1.0, "EUR": 0.92}
    provider = MagicMock()
    provider.fetch_rates.side_effect = Exception("network error")
    service._provider = provider

    service._refresh()

    assert service._rates == {"USD": 1.0, "EUR": 0.92}


@pytest.mark.unit_tests
def test_has_rates_empty_cache() -> None:
    service = CurrencyConversionService()
    assert service.has_rates() is False
    service._rates = {"USD": 1.0, "EUR": 0.92}
    assert service.has_rates() is True


@pytest.mark.unit_tests
def test_load_rates_from_provider_populates_cache_without_thread() -> None:
    service = CurrencyConversionService()
    provider = MagicMock()
    provider.fetch_rates.return_value = {"USD": 1.0, "EUR": 0.92}
    service.load_rates_from_provider(provider)
    assert service.has_rates() is True
    assert service._rates["EUR"] == 0.92
    assert service.background_thread is None


@pytest.mark.unit_tests
def test_initialize_currency_conversion_service_static_uses_load_not_start() -> None:
    """Static provider loads rates once and does not start background thread or executor."""
    config = make_currency_config(
        CURRENCY_PROVIDER="static",
        CURRENCY_EXCHANGE_RATE=0.92,
        DEFAULT_CURRENCY="EUR",
    )

    try:
        with patch(
            "services.currency.currency_conversion_service.currency_config",
            config,
        ):
            initialize_currency_conversion_service()
        service = get_currency_conversion_service()
        assert service is not None
        assert service.background_thread is None
        assert service.has_rates()
        assert service._rates.get("EUR") == 0.92
    finally:
        shutdown_currency_conversion_service()
        assert get_currency_conversion_service() is None


def _fetched(service: CurrencyConversionService, age: timedelta) -> None:
    service._rates = {"USD": 1.0, "EUR": 0.92}
    service._last_updated = datetime.now(timezone.utc) - age


@pytest.mark.unit_tests
def test_rate_is_stale_after_a_failed_refresh() -> None:
    service = CurrencyConversionService()
    _fetched(service, timedelta(hours=1))
    provider = MagicMock()
    provider.fetch_rates.side_effect = Exception("network error")
    service._provider = provider

    service._refresh()

    assert service.get_usd_rate("EUR") == UsdRate(
        rate=0.92, updated_at=service._last_updated, status=RateStatus.STALE
    )


@pytest.mark.unit_tests
def test_rate_is_stale_once_a_day_old() -> None:
    service = CurrencyConversionService()
    _fetched(service, timedelta(hours=25))

    assert service.get_usd_rate("EUR").status == RateStatus.STALE


@pytest.mark.unit_tests
def test_rate_set_by_the_deployment_wins_over_the_fetched_one() -> None:
    service = CurrencyConversionService()
    _fetched(service, timedelta(hours=25))
    config = make_currency_config(USD_RATES={"EUR": 0.9})

    with patch("services.currency.currency_conversion_service.currency_config", config):
        assert service.get_usd_rate("EUR") == UsdRate(
            rate=0.9, status=RateStatus.CONFIGURED
        )


@pytest.mark.unit_tests
def test_usd_takes_no_configured_rate() -> None:
    with pytest.raises(ValueError, match="USD takes no rate"):
        make_currency_config(USD_RATES={"usd": 2.0})


@pytest.mark.unit_tests
def test_supported_currencies_limit_what_is_offered_and_always_include_usd() -> None:
    config = make_currency_config(SUPPORTED_CURRENCIES=["jpy", "EUR"])

    assert [code.value for code in config.offered_currencies()] == ["USD", "EUR", "JPY"]
    assert len(make_currency_config().offered_currencies()) == 30


@pytest.mark.unit_tests
def test_unsupported_codes_fail_the_settings() -> None:
    with pytest.raises(ValueError):
        make_currency_config(SUPPORTED_CURRENCIES=["EUR", "XYZ"])
