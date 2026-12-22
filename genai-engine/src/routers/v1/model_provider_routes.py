import json
import logging

from arthur_common.models.llm_model_providers import ModelProvider
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from starlette.status import HTTP_201_CREATED, HTTP_204_NO_CONTENT

from config.config import Config
from dependencies import get_db_session
from repositories.model_provider_repository import ModelProviderRepository
from routers.route_handler import GenaiEngineRoute
from routers.v2 import multi_validator
from schemas.enums import PermissionLevelsEnum
from schemas.internal_schemas import (
    AwsBedrockCredentials,
    GCPServiceAccountCredentials,
    User,
)
from schemas.request_schemas import (
    PutDefaultModelProvider,
    PutModelProviderCredentials,
    PutModelProviderEvalDefaults,
    PutModelProviderWhitelist,
)
from schemas.response_schemas import (
    DefaultModelProvider,
    ModelProviderEvalDefaults,
    ModelProviderList,
    ModelProviderModelList,
    ModelProviderWhitelist,
    ModelReasoningOptions,
    ModelThinkingOptions,
)
from utils.judge_mode import judge_mode
from utils.reasoning_capabilities import resolve_reasoning_options
from utils.users import permission_checker

logger = logging.getLogger(__name__)

model_provider_routes = APIRouter(
    prefix="/api/v1",
    route_class=GenaiEngineRoute,
)


@model_provider_routes.put(
    "/model_providers/{provider}",
    summary="Set the configuration for a model provider.",
    description="Set the configuration for a model provider. Optionally upload GCP service account JSON credentials or bedrock credentials",
    status_code=HTTP_201_CREATED,
    responses={
        HTTP_201_CREATED: {"description": "Configuration set"},
    },
    tags=["Model Providers"],
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_WRITE.value)
async def set_model_provider(
    provider: ModelProvider,
    provider_credentials: PutModelProviderCredentials,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> Response:
    """Set the configuration for a model provider"""
    try:
        repo = ModelProviderRepository(db_session)
        repo.validate_model_provider_credentials(
            provider=provider,
            provider_credentials=provider_credentials,
        )

        # Extract vertex credentials if provided
        vertex_credentials = None
        if provider_credentials.credentials_file is not None:
            vertex_credentials = GCPServiceAccountCredentials.from_request_model(
                provider_credentials.credentials_file,
            )

        aws_bedrock_credentials = None
        if (
            provider_credentials.aws_access_key_id
            or provider_credentials.aws_secret_access_key
            or provider_credentials.aws_bedrock_runtime_endpoint
            or provider_credentials.aws_role_name
            or provider_credentials.aws_session_name
        ):
            aws_bedrock_credentials = (
                AwsBedrockCredentials.from_put_model_provider_credentials(
                    provider_credentials,
                )
            )

        repo.set_model_provider_credentials(
            provider=provider,
            api_key=provider_credentials.api_key,
            project_id=provider_credentials.project_id,
            region=provider_credentials.region,
            api_version=provider_credentials.api_version,
            api_base=provider_credentials.api_base,
            vertex_credentials=vertex_credentials,
            aws_bedrock_credentials=aws_bedrock_credentials,
        )
        return Response(status_code=HTTP_201_CREATED)
    except HTTPException:
        raise
    except (json.JSONDecodeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@model_provider_routes.delete(
    "/model_providers/{provider}",
    summary="Disables the configuration for a model provider.",
    description="Disables the configuration for a model provider",
    tags=["Model Providers"],
    status_code=HTTP_204_NO_CONTENT,
    responses={HTTP_204_NO_CONTENT: {"description": "Provider deleted."}},
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_WRITE.value)
def delete_model_provider(
    provider: ModelProvider,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> Response:
    """Set the configuration for a model provider"""
    try:
        repo = ModelProviderRepository(db_session)
        repo.delete_model_provider_credentials(
            provider=provider,
        )
        return Response(status_code=HTTP_204_NO_CONTENT)
    finally:
        db_session.close()


@model_provider_routes.get(
    "/model_providers",
    summary="List the model providers.",
    description="Shows all model providers and if they're enabled.",
    tags=["Model Providers"],
    response_model=ModelProviderList,
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_READ.value)
def get_model_providers(
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> ModelProviderList:
    """Set the configuration for a model provider"""
    try:
        repo = ModelProviderRepository(db_session)
        return ModelProviderList(providers=repo.list_model_providers())
    finally:
        db_session.close()


@model_provider_routes.get(
    "/model_providers/{provider}/available_models",
    summary="List the models available from a provider.",
    description="Returns a list of the names of all available models for a provider.",
    tags=["Model Providers"],
    response_model=ModelProviderModelList,
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_READ.value)
def get_model_providers_available_models(
    provider: ModelProvider,
    judge_capable: bool = Query(
        default=False,
        description="Only return models that can run as an LLM judge.",
    ),
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> ModelProviderModelList:
    """Set the configuration for a model provider"""
    try:
        repo = ModelProviderRepository(db_session)
        available_models = repo.list_models_for_provider(provider=provider)
        if judge_capable:
            available_models = [
                model
                for model in available_models
                if judge_mode(provider, model) is not None
            ]
        # UP-4461: tenant callers (org-scoped) see only whitelisted models.
        if current_user is not None and current_user.org_scope is not None:
            whitelist = set(Config.tenant_model_whitelist())
            filtered = [m for m in available_models if m in whitelist]
            if available_models and not filtered:
                logger.warning(
                    "Tenant model whitelist and the admin whitelist for provider %s "
                    "do not overlap; returning an empty model list to org %s.",
                    provider,
                    current_user.org_scope,
                )
            available_models = filtered
        return ModelProviderModelList(
            provider=provider,
            available_models=available_models,
        )
    finally:
        db_session.close()


@model_provider_routes.get(
    "/model_providers/{provider}/model_whitelist",
    summary="Get the curated model list for a provider.",
    description=(
        "Returns the admin-curated model list for a provider along with the provider's "
        "full catalog. A null whitelist means all models are exposed."
    ),
    tags=["Model Providers"],
    response_model=ModelProviderWhitelist,
)
@permission_checker(
    permissions=PermissionLevelsEnum.MODEL_PROVIDER_WHITELIST_READ.value,
)
def get_model_provider_whitelist(
    provider: ModelProvider,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> ModelProviderWhitelist:
    repo = ModelProviderRepository(db_session)
    return ModelProviderWhitelist(
        provider=provider,
        whitelist=repo.get_model_whitelist(provider),
        catalog=repo.list_catalog_models_for_provider(provider),
    )


@model_provider_routes.put(
    "/model_providers/{provider}/model_whitelist",
    summary="Set the curated model list for a provider.",
    description=(
        "Restricts which models appear in model pickers. Send null to expose all "
        "models. An empty list is rejected."
    ),
    tags=["Model Providers"],
    status_code=HTTP_204_NO_CONTENT,
    responses={HTTP_204_NO_CONTENT: {"description": "Whitelist updated."}},
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_WRITE.value)
def set_model_provider_whitelist(
    provider: ModelProvider,
    request: PutModelProviderWhitelist,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> Response:
    repo = ModelProviderRepository(db_session)

    if request.models is not None:
        if len(request.models) == 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    "model list cannot be empty. Send null to expose all models "
                    "for this provider."
                ),
            )
        catalog = set(repo.list_catalog_models_for_provider(provider))
        unknown = sorted(set(request.models) - catalog)
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"models not offered by provider {provider}: {', '.join(unknown)}"
                ),
            )

    repo.set_model_whitelist(provider, request.models)
    return Response(status_code=HTTP_204_NO_CONTENT)


@model_provider_routes.get(
    "/model_providers/{provider}/eval_defaults",
    summary="Get a provider's default reasoning settings for LLM evals.",
    description=(
        "Returns the reasoning_effort and thinking settings sent on LLM eval calls to "
        "this provider when the eval's own config sets neither. Null fields send "
        "nothing."
    ),
    tags=["Model Providers"],
    response_model=ModelProviderEvalDefaults,
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_READ.value)
def get_model_provider_eval_defaults(
    provider: ModelProvider,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> ModelProviderEvalDefaults:
    return ModelProviderRepository(db_session).get_eval_defaults(provider)


@model_provider_routes.put(
    "/model_providers/{provider}/eval_defaults",
    summary="Set a provider's default reasoning settings for LLM evals.",
    description=(
        "Sets the reasoning_effort and thinking settings sent on LLM eval calls to "
        "this provider when the eval's own config sets neither. An eval that sets "
        "either one gets neither default. A default is skipped for models that don't "
        "accept it, and thinking 'disabled' or reasoning_effort 'none' is skipped for "
        "models that always think (e.g. Claude Sonnet 5.5), where it would have no "
        "effect. Both defaults are skipped for models litellm doesn't know (e.g. Azure "
        "deployment names). Applies to LLM evals only, not to prompts. Send nulls to "
        "clear."
    ),
    tags=["Model Providers"],
    status_code=HTTP_204_NO_CONTENT,
    responses={HTTP_204_NO_CONTENT: {"description": "Eval defaults updated."}},
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_WRITE.value)
def set_model_provider_eval_defaults(
    provider: ModelProvider,
    request: PutModelProviderEvalDefaults,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> Response:
    ModelProviderRepository(db_session).set_eval_defaults(provider, request)
    return Response(status_code=HTTP_204_NO_CONTENT)


@model_provider_routes.get(
    "/model_providers/{provider}/reasoning_options",
    summary="Get the reasoning settings a model accepts.",
    description=(
        "Returns the reasoning_effort values and thinking types litellm accepts for a "
        "model, the same rule LLM eval saves are checked against. Null fields mean "
        "litellm doesn't know the model, and any value is sent as is."
    ),
    tags=["Model Providers"],
    response_model=ModelReasoningOptions,
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_READ.value)
def get_model_reasoning_options(
    provider: ModelProvider,
    model_name: str = Query(description="Name of the model, as the eval stores it"),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> ModelReasoningOptions:
    options = resolve_reasoning_options(provider, model_name)
    types = options.thinking_types
    return ModelReasoningOptions.model_validate(
        {
            "provider": provider,
            "model_name": model_name,
            "reasoning_efforts": options.reasoning_efforts,
            "thinking": ModelThinkingOptions.model_validate(
                {
                    "supported": options.thinking_supported,
                    "can_disable": None if types is None else "disabled" in types,
                    "types": types,
                },
            ),
        },
    )


@model_provider_routes.get(
    "/default_model_provider",
    summary="Get the default model provider and model.",
    description=(
        "Returns the provider and model used wherever no model is named: Arthur's "
        "own features, such as synthetic data and the chatbot. Evals keep the model "
        "they were saved with. Both are null when no default is set."
    ),
    tags=["Model Providers"],
    response_model=DefaultModelProvider,
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_READ.value)
def get_default_model_provider(
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> DefaultModelProvider:
    return ModelProviderRepository(db_session).get_default_model_provider()


@model_provider_routes.put(
    "/default_model_provider",
    summary="Set the default model provider and model.",
    description=(
        "Sets the provider and model used wherever no model is named. The provider "
        "must already be configured. Everything using the default picks up a change "
        "on its next call; a model picked for a feature always wins."
    ),
    tags=["Model Providers"],
    status_code=HTTP_204_NO_CONTENT,
    responses={HTTP_204_NO_CONTENT: {"description": "Default model provider set."}},
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_WRITE.value)
def set_default_model_provider(
    request: PutDefaultModelProvider,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> Response:
    ModelProviderRepository(db_session).set_default_model_provider(request)
    return Response(status_code=HTTP_204_NO_CONTENT)


@model_provider_routes.delete(
    "/default_model_provider",
    summary="Clear the default model provider and model.",
    description=(
        "Clears the default. Features that use the default fail with a "
        "'no default model provider' error until a default is set again."
    ),
    tags=["Model Providers"],
    status_code=HTTP_204_NO_CONTENT,
    responses={HTTP_204_NO_CONTENT: {"description": "Default model provider cleared."}},
)
@permission_checker(permissions=PermissionLevelsEnum.MODEL_PROVIDER_WRITE.value)
def clear_default_model_provider(
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> Response:
    ModelProviderRepository(db_session).clear_default_model_provider()
    return Response(status_code=HTTP_204_NO_CONTENT)
