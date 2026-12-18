import logging
import os
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Any, Generator, Optional
from uuid import UUID

from arthur_common.models.llm_model_providers import ModelProvider

# Disable tokenizers parallelism to avoid fork warnings in threaded environments
os.environ["TOKENIZERS_PARALLELISM"] = "false"

from arthur_common.models.enums import MetricType, RuleType
from cachetools import TTLCache
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, Query, Request
from psycopg2 import OperationalError as Psycopg2OperationalError
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from auth.api_key_validator_client import APIKeyValidatorClient
from config.config import Config
from config.database_config import DatabaseConfig
from db_models import Base
from metrics_engine import MetricsEngine
from repositories.configuration_repository import ConfigurationRepository
from repositories.metrics_repository import MetricRepository
from repositories.rules_repository import RuleRepository
from repositories.tasks_repository import TaskRepository
from schemas.enums import LLMMetadataSortField
from schemas.internal_schemas import ApplicationConfiguration, Task
from schemas.request_schemas import (
    LLMGetAllFilterRequest,
    LLMGetVersionsFilterRequest,
    TransformListFilterRequest,
)
from scorer import (
    BinaryPIIDataClassifier,
    BinaryPIIDataClassifierV1,
    BinaryPromptInjectionClassifier,
    HallucinationClaimsV2,
    KeywordScorer,
    RegexScorer,
    ResponseRelevanceScorer,
    SensitiveDataCustomExamples,
    ToolSelectionCorrectnessScorer,
    ToxicityScorer,
    UserQueryRelevanceScorer,
)
from scorer.score import ScorerClient
from utils.model_load import (
    CLAIM_CLASSIFIER_EMBEDDING_MODEL,
    PROMPT_INJECTION_MODEL,
    PROMPT_INJECTION_TOKENIZER,
    TOXICITY_MODEL,
    TOXICITY_TOKENIZER,
    USE_PII_MODEL_V2,
)
from utils.rds_iam_auth import use_rds_iam_auth
from utils.utils import seed_database

SINGLETON_GRADER_LLM = None
SINGLETON_INFERENCE_REPOSITORY = None
SINGLETON_DB_ENGINE = None
SINGLETON_SCORER_CLIENT: ScorerClient | None = None
SINGLETON_METRICS_ENGINE = None
API_KEY_CACHE: TTLCache[str, Any] | None = None
API_KEY_VALIDATOR_CLIENT = None

load_dotenv()


def load_env_vars() -> None:
    # Any rewriting / assertions should go in here
    pass


load_env_vars()

logger = logging.getLogger(__name__)


def get_db_config() -> DatabaseConfig:
    return DatabaseConfig(_env_file=os.environ.get("DATABASE_CONFIG_PATH", ".env"))  # type: ignore[call-arg]


def get_db_engine(db_config: DatabaseConfig | None = None) -> Engine:
    if db_config is None:
        db_config = get_db_config()
    global SINGLETON_DB_ENGINE
    if not SINGLETON_DB_ENGINE:
        engine = create_engine(
            **db_config.get_connection_params(),
        )
        # under IAM auth the URL has no password; each connection signs in with a fresh token
        if db_config.POSTGRES_IAM_AUTH_ENABLED and not db_config.TEST_DATABASE:
            use_rds_iam_auth(engine)
        SINGLETON_DB_ENGINE = engine
        if db_config.TEST_DATABASE:
            logger.info("Using in memory DB..")
            Base.metadata.create_all(engine)
            seed_session_class = sessionmaker(SINGLETON_DB_ENGINE)
            seed_session = seed_session_class()
            seed_database(seed_session)
            seed_session.close()

    return SINGLETON_DB_ENGINE


# Access singletons via these functions so test framework can override these via DI
def get_db_session() -> Generator[Session, None, None]:
    db_config = get_db_config()
    # Make unique session for each request thread
    session_maker = sessionmaker(get_db_engine(db_config))
    try:
        session = session_maker()
        yield session
    except (OperationalError, Psycopg2OperationalError):
        # Name the database by driver, host, port and name only. The connection URL carries
        # the credentials, so it must never reach a log line or a response.
        url = db_config.url
        target = URL.create(
            url.drivername,
            host=url.host,
            port=url.port,
            database=url.database,
        )
        logger.error(f"Error connecting to database: {target}")
        raise HTTPException(
            status_code=500,
            detail="Error connecting to database",
        ) from None
    finally:
        if session:
            session.close()


def get_application_config(
    session: Session = Depends(get_db_session),
) -> ApplicationConfiguration:
    config_repo = ConfigurationRepository(session)
    application_config = config_repo.get_configurations()

    return application_config


def get_scorer_client() -> ScorerClient:
    pii_data_classifier: BinaryPIIDataClassifier | BinaryPIIDataClassifierV1
    global SINGLETON_SCORER_CLIENT
    if not SINGLETON_SCORER_CLIENT:
        if USE_PII_MODEL_V2:
            pii_data_classifier = BinaryPIIDataClassifier()
        else:
            pii_data_classifier = BinaryPIIDataClassifierV1()

        SINGLETON_SCORER_CLIENT = ScorerClient(
            {
                RuleType.MODEL_HALLUCINATION_V2: HallucinationClaimsV2(
                    sentence_transformer=CLAIM_CLASSIFIER_EMBEDDING_MODEL,
                ),
                RuleType.MODEL_SENSITIVE_DATA: SensitiveDataCustomExamples(),
                RuleType.PROMPT_INJECTION: BinaryPromptInjectionClassifier(
                    model=PROMPT_INJECTION_MODEL,
                    tokenizer=PROMPT_INJECTION_TOKENIZER,
                ),
                RuleType.PII_DATA: pii_data_classifier,
                RuleType.KEYWORD: KeywordScorer(),
                RuleType.REGEX: RegexScorer(),
                RuleType.TOXICITY: ToxicityScorer(
                    toxicity_model=TOXICITY_MODEL,
                    toxicity_tokenizer=TOXICITY_TOKENIZER,
                    harmful_request_model=None,
                    harmful_request_tokenizer=None,
                ),
                MetricType.QUERY_RELEVANCE: UserQueryRelevanceScorer(),
                MetricType.RESPONSE_RELEVANCE: ResponseRelevanceScorer(),
                MetricType.TOOL_SELECTION: ToolSelectionCorrectnessScorer(),
            },
        )
    return SINGLETON_SCORER_CLIENT


def get_metrics_engine() -> MetricsEngine:
    global SINGLETON_METRICS_ENGINE
    if not SINGLETON_METRICS_ENGINE:
        scorer_client = get_scorer_client()
        SINGLETON_METRICS_ENGINE = MetricsEngine(scorer_client)
    return SINGLETON_METRICS_ENGINE


def get_api_key_cache() -> TTLCache[str, Any]:
    # Creating a 10-second cache, the elements will expire after 10 seconds. As this cache is not centralized for all
    # genai-engine instances, every instance will have it's own cache. We don't need to kick elements out of the cache when
    # someone deactivates a key, as in worst case it will only be in cache for 10 seconds, after that it will grab
    # the valid keys from db again.
    global API_KEY_CACHE
    if not API_KEY_CACHE:
        API_KEY_CACHE = TTLCache(maxsize=Config.max_api_key_limit(), ttl=10)
    return API_KEY_CACHE


def get_api_key_validator_client(
    api_key_cache: TTLCache[str, Any] = Depends(get_api_key_cache),
) -> APIKeyValidatorClient:
    global API_KEY_VALIDATOR_CLIENT
    if not API_KEY_VALIDATOR_CLIENT:
        API_KEY_VALIDATOR_CLIENT = APIKeyValidatorClient(api_key_cache)
    return API_KEY_VALIDATOR_CLIENT


def get_task_repository(
    db_session: Session,
    application_config: ApplicationConfiguration,
) -> TaskRepository:
    return TaskRepository(
        db_session,
        RuleRepository(db_session),
        MetricRepository(db_session),
        application_config,
    )


def get_org_scope(request: Request) -> Optional[UUID]:
    """Return the caller's org scope when authenticated, else None.

    None has two meanings and callers must distinguish them by pairing this
    dependency with the auth dependency:

    1. Authenticated admin (cross-org access). org_scope was explicitly
       set to None by MultiMethodValidator from api_key.org_id.
    2. Unauthenticated request. MultiMethodValidator never ran, so
       request.state.org_scope was never set.

    To distinguish case 2 from case 1, always combine this dependency with
    `Depends(multi_validator.validate_api_multi_auth)` on the same handler.
    Do NOT use this on a public route without an auth gate — None will be
    indistinguishable from "admin" and may grant cross-org access.
    """
    return getattr(request.state, "org_scope", None)


def get_validated_task(
    task_id: UUID,
    db_session: Session = Depends(get_db_session),
    application_config: ApplicationConfiguration = Depends(get_application_config),
    org_scope: UUID | None = Depends(get_org_scope),
) -> Task:
    """Dependency that validates the task exists and (for tenant callers) belongs to caller's org.

    Admin callers (org_scope is None) pass through and can resolve any task.
    Tenant callers receive a 404 if the task does not exist or belongs to a
    different org — 404 rather than 403 to prevent cross-org enumeration.
    """
    task_repo = get_task_repository(db_session, application_config)
    try:
        task = task_repo.get_task_by_id(str(task_id))
    except HTTPException as exc:
        # For tenant callers, normalize the "task does not exist" 404 body to
        # match the "task in another org" 404 below — otherwise the response
        # body differs between the two cases and acts as an enumeration oracle.
        if exc.status_code == 404 and org_scope is not None:
            raise HTTPException(
                status_code=404,
                detail="Task not found",
                headers={"full_stacktrace": "false"},
            )
        raise

    if org_scope is not None and str(task.org_id) != str(org_scope):
        raise HTTPException(
            status_code=404,
            detail="Task not found",
            headers={"full_stacktrace": "false"},
        )

    return task


def llm_get_versions_filter_parameters(
    model_provider: Optional[str] = Query(
        None,
        description="Filter by model provider (e.g., 'openai', 'anthropic', 'azure').",
    ),
    model_name: Optional[str] = Query(
        None,
        description="Filter by model name (e.g., 'gpt-4', 'claude-3-5-sonnet').",
    ),
    created_after: Optional[str] = Query(
        None,
        description="Inclusive start date for prompt creation in ISO8601 string format. Use local time (not UTC).",
    ),
    created_before: Optional[str] = Query(
        None,
        description="Exclusive end date for prompt creation in ISO8601 string format. Use local time (not UTC).",
    ),
    exclude_deleted: bool = Query(
        False,
        description="Whether to exclude deleted prompt versions from the results. Default is False.",
    ),
    min_version: Optional[int] = Query(
        None,
        ge=1,
        description="Minimum version number to filter on (inclusive).",
    ),
    max_version: Optional[int] = Query(
        None,
        ge=1,
        description="Maximum version number to filter on (inclusive).",
    ),
) -> LLMGetVersionsFilterRequest:
    """Create an LLMGetVersionsFilterRequest from query parameters."""
    return LLMGetVersionsFilterRequest(
        model_provider=ModelProvider(model_provider) if model_provider else None,
        model_name=model_name,
        created_after=datetime.fromisoformat(created_after) if created_after else None,
        created_before=(
            datetime.fromisoformat(created_before) if created_before else None
        ),
        exclude_deleted=exclude_deleted,
        min_version=min_version,
        max_version=max_version,
    )


LLMMetadataSortByParam = Annotated[
    LLMMetadataSortField,
    Query(
        description=(
            "Field to sort the metadata list by. 'name' (default) preserves the "
            "historical alphabetical ordering. 'latest_version_created_at' orders "
            "by the most recent version's creation timestamp so that pagination "
            "matches the 'last updated' display."
        ),
    ),
]


def llm_get_all_filter_parameters(
    llm_asset_names: Optional[list[str]] = Query(
        None,
        description="LLM asset names to filter on using partial matching. If provided, llm assets matching any of these name patterns will be returned",
    ),
    model_provider: Optional[str] = Query(
        None,
        description="Filter by model provider (e.g., 'openai', 'anthropic', 'azure').",
    ),
    model_name: Optional[str] = Query(
        None,
        description="Filter by model name (e.g., 'gpt-4', 'claude-3-5-sonnet').",
    ),
    created_after: Optional[str] = Query(
        None,
        description="Inclusive start date for prompt creation in ISO8601 string format. Use local time (not UTC).",
    ),
    created_before: Optional[str] = Query(
        None,
        description="Exclusive end date for prompt creation in ISO8601 string format. Use local time (not UTC).",
    ),
    tags: Optional[list[str]] = Query(
        None,
        description="List of tags to filter for items that have any matching tag across any version.",
    ),
) -> LLMGetAllFilterRequest:
    """Create a LLMGetAllFilterRequest from query parameters."""
    return LLMGetAllFilterRequest(
        llm_asset_names=llm_asset_names,
        model_provider=ModelProvider(model_provider) if model_provider else None,
        model_name=model_name,
        created_after=datetime.fromisoformat(created_after) if created_after else None,
        created_before=(
            datetime.fromisoformat(created_before) if created_before else None
        ),
        tags=tags,
    )


def transform_list_filter_parameters(
    name: Optional[str] = Query(
        None,
        description="Name of the transform to filter on using partial matching.",
    ),
    created_after: Optional[str] = Query(
        None,
        description="Inclusive start date for prompt creation in ISO8601 string format. Use local time (not UTC).",
    ),
    created_before: Optional[str] = Query(
        None,
        description="Exclusive end date for prompt creation in ISO8601 string format. Use local time (not UTC).",
    ),
) -> TransformListFilterRequest:
    """Create a LLMGetAllFilterRequest from query parameters."""
    return TransformListFilterRequest(
        name=name,
        created_after=datetime.fromisoformat(created_after) if created_after else None,
        created_before=(
            datetime.fromisoformat(created_before) if created_before else None
        ),
    )


@contextmanager
def db_session_context() -> Generator[Session, None, None]:
    """
    Context manager for database sessions using the FastAPI dependency.

    Reuses ``SINGLETON_DB_ENGINE`` when it's already been initialized — by
    tests via ``override_get_db_session`` or by an earlier prod request —
    so we don't re-construct ``DatabaseConfig`` (which would fail in tests
    where ``POSTGRES_*`` isn't set). Falls back to the full
    ``get_db_session`` path on cold start.

    Usage:
        with db_session_context() as session:
            # use session
    """
    if SINGLETON_DB_ENGINE is not None:
        session = sessionmaker(SINGLETON_DB_ENGINE)()
        try:
            yield session
        finally:
            session.close()
        return

    session_gen = get_db_session()
    session = next(session_gen)
    try:
        yield session
    finally:
        try:
            next(session_gen)
        except StopIteration:
            pass
