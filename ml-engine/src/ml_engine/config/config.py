import pathlib

from arthur_common.config.config import Config as arthur_common_config
from simple_settings import LazySettings

# get the current directory of this file
directory = pathlib.Path(__file__).parent.resolve()

# create settings object that reads from settings.yaml and takes overrides from env
# can also be overwritten via the CLI
# https://github.com/drgarcia1986/simple-settings
settings = LazySettings(f"{directory}/settings.yaml", ".environ")


class Config:
    settings = settings

    @classmethod
    def get_bool(
        cls,
        key: str,
        default: bool = False,
        fallback_keys: list[str] | None = None,
    ) -> bool:
        settings_dict = cls.settings.as_dict()
        for k in [key, *(fallback_keys or [])]:
            value = settings_dict.get(k)
            if value is None:
                continue
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.lower() in ["true", "1", "yes"]
            raise ValueError(f"Invalid value for {k}: {value}")
        return default

    @staticmethod
    def segmentation_col_count_limit() -> int:
        return arthur_common_config.convert_to_int(
            settings.SEGMENTATION_COL_COUNT_LIMIT,
            "SEGMENTATION_COL_COUNT_LIMIT",
        )

    @staticmethod
    def aggregation_timeout() -> int:
        return arthur_common_config.convert_to_int(
            settings.ML_ENGINE_AGGREGATION_TIMEOUT,
            "ML_ENGINE_AGGREGATION_TIMEOUT",
        )

    @staticmethod
    def genai_engine_max_page_size() -> int:
        return arthur_common_config.convert_to_int(
            settings.GENAI_ENGINE_MAX_PAGE_SIZE,
            "GENAI_ENGINE_MAX_PAGE_SIZE",
        )

    @staticmethod
    def trace_judge_calls_per_run() -> int:
        return arthur_common_config.convert_to_int(
            settings.TRACE_JUDGE_CALLS_PER_RUN,
            "TRACE_JUDGE_CALLS_PER_RUN",
        )
