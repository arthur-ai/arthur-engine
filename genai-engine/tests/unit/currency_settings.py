from typing import Any

from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from config.currency_config import CurrencyConfig


class _ArgumentsOnlyCurrencyConfig(CurrencyConfig):
    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def make_currency_config(**settings: Any) -> CurrencyConfig:
    """Currency settings from these arguments alone. The machine's .env and CURRENCY_*
    variables are ignored: passing an empty value doesn't override them, because
    pydantic-settings merges dict settings across sources."""
    return _ArgumentsOnlyCurrencyConfig(**settings)
