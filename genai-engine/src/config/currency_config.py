"""Exchange rate settings, read once at startup. An invalid or empty value fails startup
instead of silently falling back to USD. See services/currency/README.md for each one.
"""

import os
from typing import Annotated, Literal, Optional

from arthur_common.models.enums import SupportedCurrency
from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

UsdRateValue = Annotated[float, Field(gt=0, allow_inf_nan=False)]


def _env(name: str) -> AliasChoices:
    # The doubled names are what these settings were read from before, by mistake.
    return AliasChoices(name, f"CURRENCY_{name}")


class CurrencyConfig(BaseSettings):
    """Configuration for the currency conversion service and rate providers."""

    CURRENCY_PROVIDER_BASE_URL: str = Field(
        default="https://api.frankfurter.dev",
        validation_alias=_env("CURRENCY_PROVIDER_BASE_URL"),
    )
    # Limits both the rates fetched and the currencies admins can pick; None offers all.
    SUPPORTED_CURRENCIES: Optional[list[SupportedCurrency]] = None
    DEFAULT_CURRENCY: SupportedCurrency = SupportedCurrency.USD
    CURRENCY_PROVIDER: Literal["frankfurter", "static"] = Field(
        default="frankfurter",
        validation_alias=_env("CURRENCY_PROVIDER"),
    )
    CURRENCY_EXCHANGE_RATE: Optional[UsdRateValue] = Field(
        default=None,
        validation_alias=_env("CURRENCY_EXCHANGE_RATE"),
    )
    USD_RATES: dict[SupportedCurrency, UsdRateValue] = Field(default_factory=dict)
    CURRENCY_PROVIDER_API_KEY: Optional[str] = Field(
        default=None,  # Optional; Frankfurter does not use it
        validation_alias=_env("CURRENCY_PROVIDER_API_KEY"),
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_prefix="CURRENCY_",
        populate_by_name=True,
    )

    @field_validator("DEFAULT_CURRENCY", mode="before")
    @classmethod
    def _normalize_default_currency(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("SUPPORTED_CURRENCIES", mode="before")
    @classmethod
    def _normalize_supported_currencies(cls, value: object) -> object:
        if isinstance(value, list):
            return [c.strip().upper() if isinstance(c, str) else c for c in value]
        return value

    @field_validator("USD_RATES", mode="before")
    @classmethod
    def _normalize_usd_rate_codes(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        rates = {str(code).strip().upper(): rate for code, rate in value.items()}
        if SupportedCurrency.USD.value in rates:
            raise ValueError("costs are already in USD, so USD takes no rate")
        return rates

    def offered_currencies(self) -> tuple[SupportedCurrency, ...]:
        """The currencies admins can pick: CURRENCY_SUPPORTED_CURRENCIES when set, which
        always includes USD, or every supported one."""
        if not self.SUPPORTED_CURRENCIES:
            return tuple(SupportedCurrency)
        offered = {SupportedCurrency.USD, *self.SUPPORTED_CURRENCIES}
        return tuple(code for code in SupportedCurrency if code in offered)

    def configured_usd_rates(self) -> dict[str, float]:
        """Rates the deployment sets, which win over fetched ones."""
        rates = {code.value: rate for code, rate in self.USD_RATES.items()}
        if (
            self.CURRENCY_EXCHANGE_RATE is not None
            and self.DEFAULT_CURRENCY != SupportedCurrency.USD
        ):
            rates.setdefault(self.DEFAULT_CURRENCY.value, self.CURRENCY_EXCHANGE_RATE)
        return rates


currency_config = CurrencyConfig(
    _env_file=os.environ.get("GENAI_ENGINE_CURRENCY_CONFIG_PATH", ".env"),  # type: ignore[call-arg]
)
