import json
from datetime import datetime
from uuid import UUID

from arthur_common.models.enums import TokenUsageScope
from arthur_common.models.response_schemas import TokenUsageResponse
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from starlette import status
from starlette.responses import Response

from config.currency_config import currency_config
from config.extra_features import extra_feature_config
from dependencies import get_application_config, get_db_session, get_org_scope, logger
from repositories.configuration_repository import ConfigurationRepository
from repositories.metrics_repository import MetricRepository
from repositories.rules_repository import RuleRepository
from repositories.tasks_repository import TaskRepository
from repositories.usage_repository import UsageRepository
from routers.route_handler import GenaiEngineRoute
from routers.v2 import multi_validator
from schemas.enums import PermissionLevelsEnum
from schemas.internal_schemas import ApplicationConfiguration, User
from schemas.request_schemas import ApplicationConfigurationUpdateRequest
from schemas.response_schemas import (
    ApplicationConfigurationResponse,
    DisplaySettingsResponse,
)
from utils.constants import GENAI_ENGINE_SCOPE_URL_ENV_VAR
from utils.currency_display import get_display_currency, get_display_rate
from utils.users import permission_checker
from utils.utils import get_env_var, public_endpoint

system_management_routes = APIRouter(
    prefix="/api/v2",
    route_class=GenaiEngineRoute,
)


@system_management_routes.get(
    "/usage/tokens",
    description="Get token usage.",
    response_model=list[TokenUsageResponse],
    tags=["Usage"],
)
@permission_checker(permissions=PermissionLevelsEnum.USAGE_READ.value)
def get_token_usage(
    start_time: datetime = Query(
        None,
        description="Inclusive start date in ISO8601 string format. Defaults to the beginning of the current day if not provided.",
    ),
    end_time: datetime = Query(
        None,
        description="Exclusive end date in ISO8601 string format. Defaults to the end of the current day if not provided.",
    ),
    group_by: list[TokenUsageScope] = Query(
        [TokenUsageScope.RULE_TYPE],
        description="Entities to group token counts on.",
    ),
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
    org_scope: UUID | None = Depends(get_org_scope),
) -> list[TokenUsageResponse]:
    try:
        usage_repo = UsageRepository(db_session)
        return usage_repo.get_tokens_usage(
            start_time=start_time,
            end_time=end_time,
            group_by=group_by,
            org_scope=org_scope,
        )
    finally:
        db_session.close()


@system_management_routes.get(
    "/display-settings",
    description="Get display settings (e.g. default currency for cost formatting).",
    response_model=DisplaySettingsResponse,
    tags=["Settings"],
)
@public_endpoint
def get_display_settings(
    application_config: ApplicationConfiguration = Depends(get_application_config),
) -> DisplaySettingsResponse:
    raw_scope_url = (
        get_env_var(GENAI_ENGINE_SCOPE_URL_ENV_VAR, none_on_missing=True) or None
    )
    scope_url = (
        raw_scope_url
        if raw_scope_url and raw_scope_url.startswith("https://")
        else None
    )
    currency = get_display_currency(application_config)
    usd_rate = get_display_rate(currency)
    return DisplaySettingsResponse(
        default_currency=currency,
        usd_exchange_rate=usd_rate.rate,
        exchange_rate_updated_at=usd_rate.updated_at,
        rate_status=usd_rate.status,
        chatbot_enabled=extra_feature_config.CHATBOT_ENABLED,
        scope_url=scope_url,
    )


@system_management_routes.get(
    "/configuration",
    description="Get application configuration settings.",
    response_model=ApplicationConfigurationResponse,
)
@permission_checker(permissions=PermissionLevelsEnum.APP_CONFIG_READ.value)
def get_configuration(
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> ApplicationConfigurationResponse:
    try:
        config_repo = ConfigurationRepository(db_session)
        config = config_repo.get_configurations()

        return config._to_response_model()
    finally:
        db_session.close()


@system_management_routes.post(
    "/configuration",
    description="Update application configuration settings.",
    response_model=ApplicationConfigurationResponse,
)
@permission_checker(permissions=PermissionLevelsEnum.APP_CONFIG_WRITE.value)
def update_configuration(
    body: ApplicationConfigurationUpdateRequest,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
    application_config: ApplicationConfiguration = Depends(get_application_config),
) -> ApplicationConfigurationResponse:
    try:
        if body.chat_task_id:
            tasks_repo = TaskRepository(
                db_session,
                RuleRepository(db_session),
                MetricRepository(db_session),
                application_config,
            )
            tasks_repo.get_db_task_by_id(body.chat_task_id)
        offered_currencies = currency_config.offered_currencies()
        if (
            body.default_currency is not None
            and body.default_currency not in offered_currencies
        ):
            raise HTTPException(
                status_code=400,
                detail="default_currency must be one of "
                + ", ".join(code.value for code in offered_currencies),
            )
        config_repo = ConfigurationRepository(db_session)

        new_config = config_repo.update_configurations(body)

        return new_config._to_response_model()
    finally:
        db_session.close()


@system_management_routes.post(
    "/csp_report",
    description="Receive CSP violation reports.",
    include_in_schema=False,
)
@public_endpoint
async def process_csp_report(request: Request) -> Response:
    try:
        body = await request.body()
        csp_report = json.loads(body.decode("utf-8"))
        logger.debug("Content Security Policy violation report received.")
        logger.debug(csp_report)
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except Exception as e:
        logger.error(f"Error processing Content Security Policy violation report: {e}")
        raise e
