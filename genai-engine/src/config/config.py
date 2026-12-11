import os
import uuid
from logging import _nameToLevel as allowed_log_levels
from typing import Optional

from dotenv import load_dotenv

from utils import constants
from utils.utils import get_env_var

load_dotenv()


class Config:
    @classmethod
    def api_key(cls) -> str:
        return get_env_var(constants.GENAI_ENGINE_ADMIN_KEY_ENV_VAR) or ""

    @classmethod
    def max_api_key_limit(cls) -> int:
        max_api_key_limit = (
            get_env_var(constants.MAX_API_KEYS_ENV_VAR, default="100") or "100"
        )
        return int(max_api_key_limit)

    @classmethod
    def app_secret_key(cls) -> str:
        return get_env_var(
            constants.GENAI_ENGINE_APP_SECRET_KEY_ENV_VAR,
            none_on_missing=True,
        ) or str(uuid.uuid4())

    @classmethod
    def allow_admin_key_general_access(cls) -> bool:
        allow_admin_key_general_access: str | None = get_env_var(
            constants.ALLOW_ADMIN_KEY_GENERAL_ACCESS_ENV_VAR,
            none_on_missing=True,
        )
        if (
            not allow_admin_key_general_access
            or allow_admin_key_general_access.upper() != "ENABLED"
        ):
            return False
        return True

    @classmethod
    def demo_mode(cls) -> bool:
        demo_mode: str | None = get_env_var(
            constants.GENAI_ENGINE_DEMO_MODE_ENV_VAR,
            none_on_missing=True,
        )
        if not demo_mode or demo_mode.upper() != "ENABLED":
            return False
        return True

    # Default whitelist used when the env var is unset. Per UP-4461: tenant
    # callers see at most these two models across enabled providers.
    DEFAULT_TENANT_MODEL_WHITELIST: tuple[str, ...] = (
        "gpt-5.4-nano",
        "claude-haiku-4-5",
    )

    @classmethod
    def tenant_model_whitelist(cls) -> list[str]:
        raw = get_env_var(
            constants.GENAI_ENGINE_TENANT_MODEL_WHITELIST_ENV_VAR,
            none_on_missing=True,
        )
        if not raw:
            return list(cls.DEFAULT_TENANT_MODEL_WHITELIST)
        return [name.strip() for name in raw.split(",") if name.strip()]

    @classmethod
    def default_tenant_token_limit(cls) -> Optional[int]:
        # Lifetime token cap stamped onto new tenant orgs at signup time
        # (UP-4390). Returns None when the env var is unset, so token
        # limiting is opt-in per deployment — only deployments that set
        # this env var to a positive integer apply caps to new tenants.
        # Default / system orgs are never capped by signup.
        raw = get_env_var(
            constants.GENAI_ENGINE_DEFAULT_TENANT_TOKEN_LIMIT_ENV_VAR,
            none_on_missing=True,
        )
        if not raw:
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if value > 0 else None

    @classmethod
    def get_log_level(cls) -> str:
        log_level: str | None = get_env_var(
            constants.GENAI_ENGINE_LOG_LEVEL_ENV_VAR,
            none_on_missing=True,
        )
        if not log_level or log_level.upper() not in allowed_log_levels.keys():
            return "INFO"
        return log_level.upper()

    @classmethod
    def audit_log_enabled(cls) -> bool:
        audit_log_enabled = get_env_var(
            constants.AUDIT_LOG_ENABLED_ENV_VAR,
            default="true",
        )
        return audit_log_enabled.lower() == "true"

    @classmethod
    def audit_log_include_ai_activity(cls) -> bool:
        """Whether to append the engine's own model invocations to each audit entry.

        Opt-in (default off) so existing audit-log consumers keep receiving the V1
        event unless this is explicitly enabled. Only consulted when the base audit
        log is enabled.
        """
        include_ai_activity = get_env_var(
            constants.AUDIT_LOG_INCLUDE_AI_ACTIVITY_ENV_VAR,
            default="false",
        )
        return include_ai_activity.lower() == "true"

    @classmethod
    def onboarding_sub_agents_enabled(cls) -> bool:
        """Whether the onboarding analysis's agent may hand slices of the traces to
        helpers (`delegate`). Off by default; read when a run starts."""
        enabled = get_env_var(
            constants.GENAI_ENGINE_ONBOARDING_SUB_AGENTS_ENABLED_ENV_VAR,
            default="false",
        )
        return enabled.lower() == "true"

    @classmethod
    def audit_log_retention_days(cls) -> int:
        audit_log_retention_days = get_env_var(
            constants.AUDIT_LOG_RETENTION_DAYS_ENV_VAR,
            default="365",
        )
        return int(audit_log_retention_days)

    @classmethod
    def audit_log_dir(cls) -> str:
        override = get_env_var(
            constants.AUDIT_LOG_OVERRIDE_PATH_ENV_VAR,
            none_on_missing=True,
        )

        if override and override.strip().lower() != "null":
            return override.strip()

        return os.path.join(os.path.dirname(__file__), "..", "..", "audit_logs")
