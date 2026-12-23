"""Helpers for resolving the display currency. Costs stay in USD in every API
response; clients convert them for display with the rate from get_display_rate."""

from __future__ import annotations

from typing import TYPE_CHECKING

from arthur_common.models.enums import RateStatus

from config.currency_config import currency_config
from services.currency import UsdRate, get_currency_conversion_service
from services.currency.currency_conversion_service import (
    resolve_rate_without_fetching,
)

if TYPE_CHECKING:
    from schemas.internal_schemas import ApplicationConfiguration


def get_display_currency(application_config: ApplicationConfiguration) -> str:
    """Return the display currency code (e.g. USD, EUR). App config > env, which defaults to USD."""
    raw = application_config.default_currency or currency_config.DEFAULT_CURRENCY.value
    return raw.strip().upper()


def get_display_rate(currency: str) -> UsdRate:
    """Return the rate from USD to the display currency and its status. Without a
    rate the status is unavailable, and clients show costs in USD."""
    service = get_currency_conversion_service()
    if service is not None:
        return service.get_usd_rate(currency)
    return resolve_rate_without_fetching(currency) or UsdRate(
        status=RateStatus.UNAVAILABLE
    )
