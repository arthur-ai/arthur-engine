from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from arthur_common.models.enums import RateStatus

from services.currency import CurrencyConversionService, UsdRate
from tests.unit.currency_settings import make_currency_config
from utils.currency_display import get_display_rate


@pytest.fixture(autouse=True)
def _unconfigured_currency_settings():
    with patch(
        "services.currency.currency_conversion_service.currency_config",
        make_currency_config(),
    ):
        yield


@pytest.mark.unit_tests
def test_usd_needs_no_rate_without_a_service() -> None:
    with patch(
        "utils.currency_display.get_currency_conversion_service",
        return_value=None,
    ):
        assert get_display_rate("USD") == UsdRate(
            rate=1.0, status=RateStatus.NOT_NEEDED
        )


@pytest.mark.unit_tests
def test_rate_comes_from_the_conversion_service() -> None:
    fetched_at = datetime.now(timezone.utc)
    service = CurrencyConversionService()
    service._rates = {"USD": 1.0, "EUR": 0.92}
    service._last_updated = fetched_at
    with patch(
        "utils.currency_display.get_currency_conversion_service",
        return_value=service,
    ):
        assert get_display_rate("EUR") == UsdRate(
            rate=0.92, updated_at=fetched_at, status=RateStatus.CURRENT
        )


@pytest.mark.unit_tests
def test_unavailable_when_there_is_no_rate() -> None:
    with patch(
        "utils.currency_display.get_currency_conversion_service",
        return_value=None,
    ):
        assert get_display_rate("EUR") == UsdRate(status=RateStatus.UNAVAILABLE)
    with patch(
        "utils.currency_display.get_currency_conversion_service",
        return_value=CurrencyConversionService(),
    ):
        assert get_display_rate("EUR") == UsdRate(status=RateStatus.UNAVAILABLE)


@pytest.mark.unit_tests
def test_rate_set_by_the_deployment_is_used_before_the_service_starts() -> None:
    config = make_currency_config(USD_RATES={"EUR": 0.9})
    with (
        patch(
            "utils.currency_display.get_currency_conversion_service",
            return_value=None,
        ),
        patch("services.currency.currency_conversion_service.currency_config", config),
    ):
        assert get_display_rate("EUR") == UsdRate(
            rate=0.9, status=RateStatus.CONFIGURED
        )
