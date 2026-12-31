import uuid
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Union
from uuid import UUID

from arthur_common.models.common_schemas import VariableTemplateValue
from arthur_common.models.enums import RateStatus, SupportedCurrency
from arthur_common.models.llm_model_providers import (
    ModelProvider,
    OpenAIMessage,
    ReasoningEffortEnum,
)
from arthur_common.models.response_schemas import (
    SpanWithMetricsResponse,
    TokenCountCostSchema,
    TraceResponse,
)
from arthur_common.models.task_eval_schemas import (
    ContinuousEvalResponse as CommonContinuousEvalResponse,
)
from litellm.types.llms.anthropic import AnthropicThinkingParam
from litellm.types.utils import ChatCompletionMessageToolCall
from pydantic import BaseModel, Field
from pydantic_core import Url
from weaviate.collections.classes.grpc import (
    METADATA,
    HybridFusion,
    TargetVectorJoinType,
)
from weaviate.types import INCLUDE_VECTOR

from schemas.annotation_schemas import AgenticAnnotationResponse
from schemas.common_schemas import (
    ContinuousEvalSpanFilter,
    ContinuousEvalTraceFilterCondition,
)
from schemas.enums import (
    ConnectionCheckOutcome,
    ContinuousEvalRollupRule,
    ContinuousEvalScope,
    EvalKind,
    RagAPIKeyAuthenticationProviderEnum,
    RagProviderAuthenticationMethodEnum,
    RagProviderEnum,
    RagSearchKind,
    SpendEstimateUnavailableReason,
    TestRunStatus,
)
from schemas.transform_schemas import TraceTransformDefinition


class OrganizationResponse(BaseModel):
    id: UUID
    name: str


class MeResponse(BaseModel):
    user_id: str
    roles: list[str]
    org_scope: Optional[UUID] = None
    org: Optional[OrganizationResponse] = None


class DemoTaskSignupResponse(BaseModel):
    org_id: UUID
    task_id: str
    task_name: str
    api_key: str


class ApplicationConfigurationResponse(BaseModel):
    default_currency: Optional[str] = None
    max_llm_rules_per_task_count: int
    trace_retention_days: int
    allowed_trace_retention_days: tuple[int, ...] = ()
    supported_currencies: tuple[SupportedCurrency, ...] = Field(
        description="The codes default_currency accepts on this engine.",
    )


class DisplaySettingsResponse(BaseModel):
    """Public display settings (e.g. default currency for cost formatting)."""

    default_currency: str = "USD"
    usd_exchange_rate: Optional[float] = Field(
        default=None,
        description="Units of default_currency one USD buys. Multiply the USD costs "
        "in API responses by it to show them in default_currency. None when no rate "
        "is available; show costs in USD then.",
    )
    exchange_rate_updated_at: Optional[datetime] = Field(
        default=None,
        description="When usd_exchange_rate was fetched. None for USD, which needs no "
        "rate, and for a rate the deployment sets.",
    )
    rate_status: RateStatus = Field(
        default=RateStatus.NOT_NEEDED,
        description="Where usd_exchange_rate came from: not_needed for USD, configured "
        "when the deployment sets it, current or stale when fetched (stale while "
        "fetches fail or once it is a day old), unavailable when there is none.",
    )
    chatbot_enabled: bool = True
    scope_url: str | None = None


class HealthResponse(BaseModel):
    message: str
    build_version: Optional[str] = None


class DatasetResponse(BaseModel):
    id: UUID = Field(description="ID of the dataset.")
    task_id: str = Field(description="ID of the task the dataset belongs to.")
    name: str = Field(
        description="Name of the dataset.",
    )
    description: Optional[str] = Field(
        default=None,
        description="Description of the dataset.",
    )
    metadata: Optional[dict[Any, Any]] = Field(
        default=None,
        description="Any metadata to include that describes additional information about the dataset.",
    )
    created_at: int = Field(
        description="Timestamp representing the time of dataset creation in unix milliseconds.",
    )
    updated_at: int = Field(
        description="Timestamp representing the time of the last dataset update in unix milliseconds.",
    )
    latest_version_number: Optional[int] = Field(
        default=None,
        description="Version number representing the latest version of the dataset. If unset, no versions exist for the dataset yet.",
    )


class SearchDatasetsResponse(BaseModel):
    count: int = Field(
        description="The total number of datasets matching the parameters.",
    )
    datasets: list[DatasetResponse] = Field(
        description="List of datasets matching the search filters. Length is less than or equal to page_size parameter",
    )


class DatasetVersionRowColumnItemResponse(BaseModel):
    column_name: str = Field(description="Name of the column.")
    column_value: str = Field(description="Value of the column.")


class DatasetVersionRowResponse(BaseModel):
    id: UUID = Field(description="ID of the version field.")
    data: List[DatasetVersionRowColumnItemResponse] = Field(
        description="List of column names and values in the row.",
    )
    trace_id: Optional[str] = Field(
        default=None,
        description="ID of the trace this row was extracted from, if the row originated from a trace.",
    )
    created_at: int = Field(
        description="Timestamp representing the time of dataset row creation in unix milliseconds. May differ within "
        "a version if a row already existed in a past version of the dataset.",
    )


class DatasetVersionMetadataResponse(BaseModel):
    version_number: int = Field(description="Version number of the dataset version.")
    created_at: int = Field(
        description="Timestamp representing the time of dataset version creation in unix milliseconds.",
    )
    dataset_id: UUID = Field(description="ID of the dataset.")
    column_names: List[str] = Field(
        description="Names of all columns in the dataset version.",
    )


class DatasetVersionResponse(DatasetVersionMetadataResponse):
    rows: list[DatasetVersionRowResponse] = Field(
        description="list of rows in the dataset version.",
    )
    page: int = Field(description="The current page number for the included rows.")
    page_size: int = Field(description="The number of rows per page.")
    total_pages: int = Field(description="The total number of pages.")
    total_count: int = Field(
        description="The total number of rows in the dataset version.",
    )


class ListDatasetVersionsResponse(BaseModel):
    versions: List[DatasetVersionMetadataResponse] = Field(
        description="List of existing versions for the dataset.",
    )
    page: int = Field(description="The current page number for the included rows.")
    page_size: int = Field(description="The number of rows per page.")
    total_pages: int = Field(description="The total number of pages.")
    total_count: int = Field(
        description="The total number of rows in the dataset version.",
    )


class TraceMetadataResponse(TokenCountCostSchema):
    """Lightweight trace metadata for list operations"""

    trace_id: str = Field(description="ID of the trace")
    task_id: str = Field(description="Task ID this trace belongs to")
    user_id: Optional[str] = Field(None, description="User ID if available")
    session_id: Optional[str] = Field(None, description="Session ID if available")
    start_time: datetime = Field(description="Start time of the earliest span")
    end_time: datetime = Field(description="End time of the latest span")
    span_count: int = Field(description="Number of spans in this trace")
    ingest_bytes: Optional[int] = Field(
        None,
        description="OTLP payload bytes received for this trace's spans on the "
        "trace ingestion endpoints. Absent for traces ingested before it was "
        "recorded, or that didn't arrive through those endpoints.",
    )
    duration_ms: float = Field(description="Total trace duration in milliseconds")
    created_at: datetime = Field(description="When the trace was first created")
    updated_at: datetime = Field(description="When the trace was last updated")
    input_content: Optional[str] = Field(
        None,
        description="Root span input value from trace metadata",
    )
    output_content: Optional[str] = Field(
        None,
        description="Root span output value from trace metadata",
    )
    annotations: Optional[List[AgenticAnnotationResponse]] = Field(
        default=None,
        description="Annotations for the trace.",
    )
    spans: Optional[List[SpanWithMetricsResponse]] = Field(
        default=None,
        description="Flat list of spans in this trace (only populated when include_spans=true).",
    )


class SpanMetadataResponse(TokenCountCostSchema):
    """Lightweight span metadata for list operations"""

    id: str = Field(description="Internal database ID")
    trace_id: str = Field(description="ID of the parent trace")
    span_id: str = Field(description="OpenTelemetry span ID")
    parent_span_id: Optional[str] = Field(None, description="Parent span ID")
    span_kind: Optional[str] = Field(None, description="Type of span (LLM, TOOL, etc.)")
    span_name: Optional[str] = Field(None, description="Human-readable span name")
    start_time: datetime = Field(description="Span start time")
    end_time: datetime = Field(description="Span end time")
    duration_ms: float = Field(description="Span duration in milliseconds")
    task_id: Optional[str] = Field(None, description="Task ID this span belongs to")
    user_id: Optional[str] = Field(None, description="User ID if available")
    session_id: Optional[str] = Field(None, description="Session ID if available")
    status_code: str = Field(description="Status code (Unset, Error, Ok)")
    created_at: datetime = Field(description="When the span was created")
    updated_at: datetime = Field(description="When the span was updated")
    input_content: Optional[str] = Field(
        None,
        description="Span input value from raw_data.attributes.input.value",
    )
    output_content: Optional[str] = Field(
        None,
        description="Span output value from raw_data.attributes.output.value",
    )
    tool_name: Optional[str] = Field(
        None,
        description="The tool the span ran, from raw_data.attributes tool.name, else "
        "gen_ai.tool.name; null when neither names one",
    )
    status_message: Optional[str] = Field(
        None,
        description="Why the span failed: raw_data.status.message, else the message of "
        "its first exception event; null when it recorded neither",
    )
    # Note: Excludes raw_data, computed features, and metrics for performance


class SessionMetadataResponse(TokenCountCostSchema):
    """Session summary metadata"""

    session_id: str = Field(description="Session identifier")
    task_id: str = Field(description="Task ID this session belongs to")
    user_id: Optional[str] = Field(None, description="User ID if available")
    trace_ids: list[str] = Field(description="List of trace IDs in this session")
    trace_count: int = Field(description="Number of traces in this session")
    span_count: int = Field(description="Total number of spans in this session")
    earliest_start_time: datetime = Field(description="Start time of earliest trace")
    latest_end_time: datetime = Field(description="End time of latest trace")
    duration_ms: float = Field(description="Total session duration in milliseconds")


class TraceListResponse(BaseModel):
    """Response for trace list endpoint"""

    count: int = Field(description="Total number of traces matching filters")
    display_currency: Optional[str] = Field(
        default="USD",
        json_schema_extra={"deprecated": True},
        description="Always USD: cost fields are in USD. To show costs in the "
        "configured currency, convert them with the rate from /api/v2/display-settings.",
    )
    traces: list[TraceMetadataResponse] = Field(description="List of trace metadata")


class UnregisteredRootSpanGroup(BaseModel):
    """Group of root spans with the same span_name for unregistered traces"""

    span_name: str = Field(description="Name of the root span")
    count: int = Field(description="Number of root spans (and traces) in this group")


class UnregisteredRootSpansResponse(BaseModel):
    """Response for unregistered root spans endpoint"""

    groups: list[UnregisteredRootSpanGroup] = Field(
        description="List of grouped root spans, ordered by count descending",
    )
    total_count: int = Field(
        description="Total number of root spans (and traces) across all groups",
    )


class SpanListResponse(BaseModel):
    """Response for span list endpoint"""

    count: int = Field(description="Total number of spans matching filters")
    display_currency: Optional[str] = Field(
        default="USD",
        json_schema_extra={"deprecated": True},
        description="Always USD: cost fields are in USD. To show costs in the "
        "configured currency, convert them with the rate from /api/v2/display-settings.",
    )
    spans: list[SpanMetadataResponse] = Field(description="List of span metadata")


class SessionListResponse(BaseModel):
    """Response for session list endpoint"""

    count: int = Field(description="Total number of sessions matching filters")
    display_currency: Optional[str] = Field(
        default="USD",
        json_schema_extra={"deprecated": True},
        description="Always USD: cost fields are in USD. To show costs in the "
        "configured currency, convert them with the rate from /api/v2/display-settings.",
    )
    sessions: list[SessionMetadataResponse] = Field(
        description="List of session metadata",
    )


class SessionTracesResponse(BaseModel):
    """Response for session traces endpoint"""

    session_id: str = Field(description="Session identifier")
    count: int = Field(description="Number of traces in this session")
    display_currency: Optional[str] = Field(
        default="USD",
        json_schema_extra={"deprecated": True},
        description="Always USD: cost fields are in USD. To show costs in the "
        "configured currency, convert them with the rate from /api/v2/display-settings.",
    )
    traces: list[TraceResponse] = Field(description="List of full trace trees")


class TraceUserMetadataResponse(TokenCountCostSchema):
    """User summary metadata in trace context"""

    user_id: str = Field(description="User identifier")
    task_id: str = Field(description="Task ID this user belongs to")
    session_ids: list[str] = Field(description="List of session IDs for this user")
    session_count: int = Field(description="Number of sessions for this user")
    trace_ids: list[str] = Field(description="List of trace IDs for this user")
    trace_count: int = Field(description="Number of traces for this user")
    span_count: int = Field(description="Total number of spans for this user")
    earliest_start_time: datetime = Field(description="Start time of earliest trace")
    latest_end_time: datetime = Field(description="End time of latest trace")


class TraceUserListResponse(BaseModel):
    """Response for trace user list endpoint"""

    count: int = Field(description="Total number of users matching filters")
    display_currency: Optional[str] = Field(
        default="USD",
        json_schema_extra={"deprecated": True},
        description="Always USD: cost fields are in USD. To show costs in the "
        "configured currency, convert them with the rate from /api/v2/display-settings.",
    )
    users: list[TraceUserMetadataResponse] = Field(description="List of user metadata")


class AgenticPromptRunResponse(BaseModel):
    content: Optional[str] = None
    tool_calls: Optional[List[ChatCompletionMessageToolCall]] = None
    cost: str
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    cache_read_tokens: Optional[int] = Field(
        default=None,
        description="Prompt tokens the provider read from its prompt cache, "
        "when it reports them.",
    )
    cache_write_tokens: Optional[int] = Field(
        default=None,
        description="Prompt tokens the provider wrote to its prompt cache, "
        "when it reports them.",
    )


class ModelProviderResponse(BaseModel):
    provider: ModelProvider = Field(description="The model provider")
    enabled: bool = Field(
        description="Whether the provider is enabled with credentials",
    )


class ModelProviderList(BaseModel):
    providers: list[ModelProviderResponse] = Field(
        description="List of model providers",
    )


class ModelProviderModelList(BaseModel):
    provider: ModelProvider = Field(description="Provider of the models")
    available_models: List[str] = Field(
        description="Available models from the provider",
    )


class ModelProviderWhitelist(BaseModel):
    provider: ModelProvider = Field(description="Provider the whitelist applies to")
    whitelist: Optional[List[str]] = Field(
        description="Curated model list, or null when all models are exposed",
    )
    catalog: List[str] = Field(
        description="Every model the provider offers, ignoring the whitelist",
    )


class DefaultModelProvider(BaseModel):
    provider: Optional[ModelProvider] = Field(
        default=None,
        description="Provider used wherever no model is named, or null when unset",
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Model of that provider, or null when unset",
    )


class ModelProviderEvalDefaults(BaseModel):
    provider: ModelProvider = Field(description="Provider the defaults apply to")
    reasoning_effort: Optional[ReasoningEffortEnum] = Field(
        default=None,
        description=(
            "Reasoning effort sent on LLM eval calls whose eval config sets neither "
            "reasoning_effort nor thinking. Null sends nothing."
        ),
    )
    thinking: Optional[AnthropicThinkingParam] = Field(
        default=None,
        description=(
            "Thinking setting sent on LLM eval calls whose eval config sets neither "
            "reasoning_effort nor thinking. Null sends nothing."
        ),
    )


class ModelThinkingOptions(BaseModel):
    supported: Optional[bool] = Field(
        description="Whether the model takes a thinking setting. Null when litellm doesn't know the model.",
    )
    can_disable: Optional[bool] = Field(
        description=(
            "Whether thinking type 'disabled' turns thinking off. False for models "
            "that always think and for non-Claude models. Null when litellm doesn't "
            "know the model."
        ),
    )
    types: Optional[List[Literal["enabled", "adaptive", "disabled"]]] = Field(
        title="Thinking Types",
        description="Thinking types the model accepts. Null when litellm doesn't know the model.",
    )


class ModelReasoningOptions(BaseModel):
    provider: ModelProvider = Field(description="Provider of the model")
    model_name: str = Field(description="Model the options apply to")
    reasoning_efforts: Optional[List[ReasoningEffortEnum]] = Field(
        description=(
            "reasoning_effort values the model accepts; empty when it takes none. "
            "Null when litellm doesn't know the model, in which case any value is "
            "sent as is."
        ),
    )
    thinking: ModelThinkingOptions = Field(
        description="Thinking settings the model accepts",
    )


class ContinuousEvalResponse(CommonContinuousEvalResponse):
    """The continuous eval response, with its sample rate and trace filter.

    Extends the shared model only until `arthur_common` carries these fields on
    `ContinuousEvalResponse` itself, at which point this subclass goes. Named the
    same so the OpenAPI component, and the generated clients built from it, keep
    their name either way.
    """

    sample_rate: Optional[float] = Field(
        default=None,
        description="Fraction of traces evaluated, in (0, 1]. Null evaluates every trace.",
    )
    daily_cost_cap_usd: Optional[float] = Field(
        default=None,
        description="Most the eval may spend on judge calls per day. Once reached, new runs are skipped until midnight. Null means no cap.",
    )
    trace_filter: Optional[List[ContinuousEvalTraceFilterCondition]] = Field(
        default=None,
        description="Conditions a trace must meet to be judged. Null judges every sampled trace.",
    )
    scope: ContinuousEvalScope = Field(
        default=ContinuousEvalScope.TRACE,
        description="'trace': one run per trace. 'span': one run per matching span plus a per-trace rollup.",
    )
    span_filter: Optional[ContinuousEvalSpanFilter] = Field(
        default=None,
        description="Spans judged when scope is 'span'.",
    )
    max_spans_per_trace: int = Field(
        default=20,
        description="Most spans judged per trace when scope is 'span'.",
    )
    rollup_rule: Optional[ContinuousEvalRollupRule] = Field(
        default=None,
        description="How span verdicts decide the trace when scope is 'span'.",
    )


class ListContinuousEvalsResponse(BaseModel):
    evals: List[ContinuousEvalResponse] = Field(
        description="List of continuous evals.",
    )
    count: int = Field(description="Total number of evals")


class ApiKeyRagAuthenticationConfigResponse(BaseModel):
    authentication_method: Literal[
        RagProviderAuthenticationMethodEnum.API_KEY_AUTHENTICATION
    ] = RagProviderAuthenticationMethodEnum.API_KEY_AUTHENTICATION
    host_url: Url = Field(description="URL of host instance to authenticate with.")
    rag_provider: RagAPIKeyAuthenticationProviderEnum = Field(
        description="Name of RAG provider to authenticate with.",
    )


RagAuthenticationConfigResponseTypes = Union[ApiKeyRagAuthenticationConfigResponse]


class RagProviderConfigurationResponse(BaseModel):
    id: UUID = Field(description="Unique identifier of the RAG provider configuration.")
    task_id: str = Field(description="ID of parent task.")
    authentication_config: RagAuthenticationConfigResponseTypes = Field(
        description="Configuration of the authentication strategy.",
    )
    name: str = Field(description="Name of RAG provider configuration.")
    description: Optional[str] = Field(
        default=None,
        description="Description of RAG provider configuration.",
    )
    created_at: int = Field(
        description="Time the RAG provider configuration was created in unix milliseconds",
    )
    updated_at: int = Field(
        description="Time the RAG provider configuration was updated in unix milliseconds",
    )


class SearchRagProviderConfigurationsResponse(BaseModel):
    count: int = Field(
        description="The total number of RAG provider configurations matching the parameters.",
    )
    rag_provider_configurations: list[RagProviderConfigurationResponse] = Field(
        description="List of RAG provider configurations matching the search filters. Length is less than or equal to page_size parameter",
    )


class RagProviderCollectionResponse(BaseModel):
    identifier: str = Field(description="Unique identifier of the collection.")
    description: Optional[str] = Field(
        default=None,
        description="Description of the collection.",
    )


class SearchRagProviderCollectionsResponse(BaseModel):
    count: int = Field(
        description="The total number of RAG provider collections matching the parameters.",
    )
    rag_provider_collections: list[RagProviderCollectionResponse]


class ConnectionCheckResult(BaseModel):
    connection_check_outcome: ConnectionCheckOutcome = Field(
        description="Result of the connection check.",
    )
    failure_reason: Optional[str] = Field(
        default=None,
        description="Explainer of the connection check failure result.",
    )


class WeaviateQueryResultMetadata(BaseModel):
    """
    Metadata from weaviate for a vector object:
    https://weaviate-python-client.readthedocs.io/en/latest/weaviate.collections.classes.html#module-weaviate.collections.classes.internal
    """

    creation_time: Optional[datetime] = Field(
        default=None,
        description="Vector object creation time.",
    )
    last_update_time: Optional[datetime] = Field(
        default=None,
        description="Vector object last update time.",
    )
    distance: Optional[float] = Field(
        default=None,
        description="Raw distance metric used in the vector search. Lower values indicate closer vectors.",
    )
    certainty: Optional[float] = Field(
        default=None,
        description="Similarity score measure between 0 and 1. Higher values correspond to more similar reesults.",
    )
    score: Optional[float] = Field(
        default=None,
        description="Normalized relevance metric that ranks search results.",
    )
    explain_score: Optional[str] = Field(
        default=None,
        description="Explanation of how the score was calculated.",
    )
    is_consistent: Optional[bool] = Field(
        default=None,
        description="Indicates if the object is consistent across all replicates in a multi-node Weaviate cluster.",
    )


class WeaviateQueryResult(BaseModel):
    """Individual search result from Weaviate"""

    uuid: UUID = Field(description="Unique identifier of the result")
    metadata: Optional[WeaviateQueryResultMetadata] = Field(
        default=None,
        description="Search metadata including distance, score, etc.",
    )
    # left out references for now
    properties: Dict[str, Any] = Field(description="Properties of the result object")
    vector: Optional[Dict[str, Union[List[float], List[List[float]]]]] = Field(
        default=None,
        description="Vector representation",
    )


class WeaviateQueryResults(BaseModel):
    """Response from Weaviate similarity text search"""

    rag_provider: Literal[RagProviderEnum.WEAVIATE] = RagProviderEnum.WEAVIATE
    objects: List[WeaviateQueryResult] = Field(
        description="List of search result objects",
    )


RagProviderSimilarityTextSearchResponseTypes = Union[WeaviateQueryResults]


class RagProviderQueryResponse(BaseModel):
    response: RagProviderSimilarityTextSearchResponseTypes


class WeaviateSearchCommonSettingsResponse(BaseModel):
    collection_name: str = Field(
        description="Name of the vector collection used for the search.",
    )
    limit: Optional[int] = Field(
        default=None,
        description="Maximum number of objects to return.",
    )
    include_vector: Optional[INCLUDE_VECTOR] = Field(
        default=False,
        description="Boolean value whether to include vector embeddings in the response or can be used to specify the names of the vectors to include in the response if your collection uses named vectors. Will be included as a dictionary in the vector property in the response.",
    )
    offset: Optional[int] = Field(
        default=None,
        description="Skips first N results in similarity response. Useful for pagination.",
    )
    auto_limit: Optional[int] = Field(
        default=None,
        description="Automatically limit search results to groups of objects with similar distances, stopping after auto_limit number of significant jumps.",
    )
    return_metadata: Optional[METADATA] = Field(
        default=None,
        description="Specify metadata fields to return.",
    )
    return_properties: Optional[List[str]] = Field(
        default=None,
        description="Specify which properties to return for each object.",
    )


class WeaviateVectorSimilarityTextSearchSettingsConfigurationResponse(
    WeaviateSearchCommonSettingsResponse,
):
    rag_provider: Literal[RagProviderEnum.WEAVIATE] = RagProviderEnum.WEAVIATE
    search_kind: Literal[RagSearchKind.VECTOR_SIMILARITY_TEXT_SEARCH] = (
        RagSearchKind.VECTOR_SIMILARITY_TEXT_SEARCH
    )

    certainty: Optional[float] = Field(
        default=None,
        description="Minimum similarity score to return. Higher values correspond to more similar results. Only one of distance and certainty can be specified.",
        ge=0,
        le=1,
    )
    distance: Optional[float] = Field(
        default=None,
        description="Maximum allowed distance between the query and result vectors. Lower values corresponds to more similar results. Only one of distance and certainty can be specified.",
    )
    target_vector: Optional[TargetVectorJoinType] = Field(
        default=None,
        description="Specifies vector to use for similarity search when using named vectors.",
    )


class WeaviateKeywordSearchSettingsConfigurationResponse(
    WeaviateSearchCommonSettingsResponse,
):
    rag_provider: Literal[RagProviderEnum.WEAVIATE] = RagProviderEnum.WEAVIATE
    search_kind: Literal[RagSearchKind.KEYWORD_SEARCH] = RagSearchKind.KEYWORD_SEARCH

    minimum_match_or_operator: Optional[int] = Field(
        default=None,
        description="Minimum number of keywords that define a match. Objects returned will have to have at least this many matches.",
    )
    and_operator: Optional[bool] = Field(
        default=None,
        description="Search returns objects that contain all tokens in the search string. Cannot be used with minimum_match_or_operator",
    )


class WeaviateHybridSearchSettingsConfigurationResponse(
    WeaviateSearchCommonSettingsResponse,
):
    rag_provider: Literal[RagProviderEnum.WEAVIATE] = RagProviderEnum.WEAVIATE
    search_kind: Literal[RagSearchKind.HYBRID_SEARCH] = RagSearchKind.HYBRID_SEARCH

    alpha: float = Field(
        default=0.7,
        description="Balance between the relative weights of the keyword and vector search. 1 is pure vector search, 0 is pure keyword search.",
    )
    query_properties: Optional[list[str]] = Field(
        default=None,
        description="Apply keyword search to only a specified subset of object properties.",
    )
    fusion_type: Optional[HybridFusion] = Field(
        default=None,
        description="Set the fusion algorithm to use. Default is Relative Score Fusion.",
    )
    max_vector_distance: Optional[float] = Field(
        default=None,
        description="Maximum threshold for the vector search component.",
    )
    minimum_match_or_operator: Optional[int] = Field(
        default=None,
        description="Minimum number of keywords that define a match. Objects returned will have to have at least this many matches. Applies to keyword search only.",
    )
    and_operator: Optional[bool] = Field(
        default=None,
        description="Search returns objects that contain all tokens in the search string. Cannot be used with minimum_match_or_operator. Applies to keyword search only.",
    )
    target_vector: Optional[TargetVectorJoinType] = Field(
        default=None,
        description="Specifies vector to use for vector search when using named vectors.",
    )


RagSearchSettingConfigurationResponseTypes = Union[
    WeaviateHybridSearchSettingsConfigurationResponse,
    WeaviateVectorSimilarityTextSearchSettingsConfigurationResponse,
    WeaviateKeywordSearchSettingsConfigurationResponse,
]


class RagSearchSettingConfigurationVersionResponse(BaseModel):
    setting_configuration_id: UUID = Field(
        description="ID of the parent setting configuration.",
    )
    version_number: int = Field(
        description="Version number of the setting configuration.",
    )
    tags: Optional[list[str]] = Field(
        default=None,
        description="Optional list of tags configured for this version of the settings configuration.",
    )

    settings: Optional[RagSearchSettingConfigurationResponseTypes] = Field(
        default=None,
        description="Settings configuration for a search request to a RAG provider. None if version has been soft-deleted.",
    )
    created_at: int = Field(
        description="Time the RAG provider settings configuration version was created in unix milliseconds",
    )
    updated_at: int = Field(
        description="Time the RAG provider settings configuration version was updated in unix milliseconds",
    )
    deleted_at: Optional[int] = Field(
        default=None,
        description="Time the RAG provider settings configuration version was soft-deleted in unix milliseconds",
    )


class RagSearchSettingConfigurationResponse(BaseModel):
    id: UUID = Field(description="ID of the setting configuration.")
    task_id: str = Field(description="ID of the parent task.")
    rag_provider_id: Optional[uuid.UUID] = Field(
        default=None,
        description="ID of the rag provider to use with the settings. None if initial rag provider configuration was deleted.",
    )
    name: str = Field(description="Name of the setting configuration.")
    description: Optional[str] = Field(
        default=None,
        description="Description of the setting configuration.",
    )
    latest_version_number: int = Field(
        description="The latest version number of the settings configuration.",
    )
    latest_version: RagSearchSettingConfigurationVersionResponse = Field(
        description="The latest version of the settings configuration.",
    )
    all_possible_tags: Optional[list[str]] = Field(
        default=None,
        description="Set of all tags applied for any version of the settings configuration.",
    )
    created_at: int = Field(
        description="Time the RAG settings configuration was created in unix milliseconds.",
    )
    updated_at: int = Field(
        description="Time the RAG settings configuration was updated in unix milliseconds. Will be updated if a new version of the configuration was created.",
    )


class ListRagSearchSettingConfigurationsResponse(BaseModel):
    count: int = Field(
        description="The total number of RAG search setting configurations matching the parameters.",
    )
    rag_provider_setting_configurations: list[RagSearchSettingConfigurationResponse] = (
        Field(
            description="List of RAG search setting configurations matching the search filters. Length is less than or equal to page_size parameter",
        )
    )


class ListRagSearchSettingConfigurationVersionsResponse(BaseModel):
    count: int = Field(
        description="The total number of RAG search setting configuration versions matching the parameters.",
    )
    rag_provider_setting_configurations: list[
        RagSearchSettingConfigurationVersionResponse
    ] = Field(
        description="List of RAG search setting configuration versions matching the search filters. Length is less than or equal to page_size parameter",
    )


class AgenticPromptMetadataResponse(BaseModel):
    name: str = Field(description="Name of the prompt")
    versions: int = Field(description="Number of versions of the prompt")
    created_at: datetime = Field(description="Timestamp when the prompt was created")


class LLMGetAllMetadataResponse(BaseModel):
    name: str = Field(description="Name of the llm asset")
    eval_kind: EvalKind = Field(
        default=EvalKind.LLM_AS_A_JUDGE,
        description="Eval kind discriminator (e.g. 'llm_as_a_judge', 'pii', 'toxicity')",
    )
    versions: int = Field(description="Number of versions of the llm asset")
    tags: List[str] = Field(
        default_factory=list,
        description="List of tags for the llm asset",
    )
    created_at: datetime = Field(description="Timestamp when the llm asset was created")
    latest_version_created_at: datetime = Field(
        description="Timestamp when the last version of the llm asset was created",
    )
    deleted_versions: List[int] = Field(
        description="List of deleted versions of the llm asset",
    )


class LLMGetAllMetadataListResponse(BaseModel):
    llm_metadata: list[LLMGetAllMetadataResponse] = Field(
        description="List of llm asset metadata",
    )
    count: int = Field(description="Total number of llm assets matching filters")


class LLMVersionResponse(BaseModel):
    version: int = Field(description="Version number of the llm eval")
    eval_kind: EvalKind = Field(
        default=EvalKind.LLM_AS_A_JUDGE,
        description="Eval kind discriminator (e.g. 'llm_as_a_judge', 'pii', 'toxicity')",
    )
    created_at: datetime = Field(
        description="Timestamp when the llm eval version was created",
    )
    deleted_at: Optional[datetime] = Field(
        description="Timestamp when the llm eval version was deleted (None if not deleted)",
    )
    model_provider: Optional[ModelProvider] = Field(
        default=None,
        description="Model provider chosen for this version of the llm eval. None for ML evals.",
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Model name chosen for this version of the llm eval. None for ML evals.",
    )
    tags: List[str] = Field(
        default_factory=list,
        description="List of tags for the llm asset",
    )


class AgenticPromptVersionResponse(LLMVersionResponse):
    # A prompt may be saved without a model, as the 'empty' placeholder, so the list
    # of its versions has to be able to say so. The title keeps generated clients
    # from naming this inline anyOf "ModelProvider".
    model_provider: Optional[Union[ModelProvider, Literal["empty"]]] = Field(  # type: ignore[assignment]
        default=None,
        title="Agentic Prompt Version Model Provider",
        description="Model provider chosen for this version of the prompt. "
        "'empty' means no model was chosen and the default model is used.",
    )
    num_messages: int = Field(description="Number of messages in the prompt")
    num_tools: int = Field(description="Number of tools in the prompt")


class AgenticPromptVersionListResponse(BaseModel):
    versions: list[AgenticPromptVersionResponse] = Field(
        description="List of prompt version metadata",
    )
    count: int = Field(description="Total number of prompts matching filters")


class LLMEvalsVersionListResponse(BaseModel):
    versions: list[LLMVersionResponse] = Field(
        description="List of llm eval version metadata",
    )
    count: int = Field(description="Total number of llm evals matching filters")


class EvalRunResponse(BaseModel):
    reason: str = Field(
        ...,
        description="Explanation for how the llm arrived at this answer.",
    )
    score: int = Field(..., description="Score for this llm eval")
    cost: str = Field(..., description="Cost of this llm completion")
    label: Optional[str] = Field(
        default=None,
        description="Category of the result when the eval's instructions define categories.",
    )


class RenderedPromptResponse(BaseModel):
    messages: List[OpenAIMessage] = Field(
        description="List of chat messages in OpenAI format (e.g., [{'role': 'user', 'content': 'Hello'}])",
    )


class UnsavedPromptVariablesListResponse(BaseModel):
    variables: List[str] = Field(
        description="List of variables needed to run an unsaved prompt",
    )


class TransformVariableSpans(BaseModel):
    variable_name: str = Field(description="Name of the transform variable.")
    span_ids: list[str] = Field(
        description="IDs of the spans the value was read from, in tree order.",
    )


class TransformExtractionResponseList(BaseModel):
    variables: list[VariableTemplateValue] = Field(
        description="List of extracted variables.",
    )
    missing_variables: List[str] = Field(
        description="List of variable names that had missing values (no matching span or attribute path).",
    )
    missing_spans: list[str] = Field(
        description="List of matching spans for the variables.",
    )
    variable_spans: list[TransformVariableSpans] = Field(
        default_factory=list,
        description=(
            "For each variable, the ids of the spans its value was read from, in "
            "tree order. Empty when no span matched."
        ),
    )


class BulkAddTraceResult(BaseModel):
    trace_id: str = Field(description="ID of the trace this result refers to.")
    success: bool = Field(
        description="Whether a row was successfully produced for this trace.",
    )
    error: Optional[str] = Field(
        default=None,
        description="Error message when the trace could not be added (e.g. trace not found).",
    )


class BulkAddTracesToDatasetResponse(BaseModel):
    success_count: int = Field(
        description="Number of rows successfully written to the new dataset version.",
    )
    total: int = Field(description="Total number of trace IDs in the request.")
    results: list[BulkAddTraceResult] = Field(
        description="Per-trace results, in the order the trace IDs were provided.",
    )


class ContinuousEvalVariableMappingResponse(BaseModel):
    matching_variables: List[str] = Field(
        description="List of matching variables.",
    )
    transform_variables: List[str] = Field(
        description="List of transform variables.",
    )
    eval_variables: List[str] = Field(
        description="List of eval variables.",
    )


class ContinuousEvalTransformVariableMappingResponse(BaseModel):
    transform_variable: str
    eval_variable: str


class ContinuousEvalRerunResponse(BaseModel):
    run_id: UUID = Field(description="ID of the continuous eval run that was rerun.")
    trace_id: str = Field(description="ID of the trace that was rerun.")


class ContinuousEvalTestRunResponse(BaseModel):
    id: UUID = Field(description="ID of the test run.")
    continuous_eval_id: UUID = Field(
        description="ID of the continuous eval being tested.",
    )
    task_id: str = Field(description="ID of the parent task.")
    status: TestRunStatus = Field(description="Status of the test run.")
    total_count: int = Field(description="Total number of traces in the test run.")
    completed_count: int = Field(description="Number of completed test cases.")
    passed_count: int = Field(description="Number of test cases that passed.")
    failed_count: int = Field(description="Number of test cases that failed.")
    error_count: int = Field(description="Number of test cases that errored.")
    skipped_count: int = Field(description="Number of test cases that were skipped.")
    created_at: datetime = Field(description="When the test run was created.")
    updated_at: datetime = Field(description="When the test run was last updated.")


class ListContinuousEvalTestRunsResponse(BaseModel):
    test_runs: List[ContinuousEvalTestRunResponse] = Field(
        description="List of test runs.",
    )
    count: int = Field(description="Total number of test runs.")


# ============================================================================
# Synthetic Data Generation Response Schemas
# ============================================================================


class SyntheticDataRowResponse(BaseModel):
    """A single generated row with a temporary client-side ID for tracking."""

    id: str = Field(
        description="Temporary client-side ID for tracking this row during the session.",
    )
    data: List[DatasetVersionRowColumnItemResponse] = Field(
        description="List of column names and values in the generated row.",
    )


class SyntheticDataGenerationResponse(BaseModel):
    """Response for synthetic data generation (both initial and conversation)."""

    rows: List[SyntheticDataRowResponse] = Field(
        description="Full current state of all generated rows.",
    )
    assistant_message: OpenAIMessage = Field(
        description="The assistant's response message explaining what was done.",
    )
    rows_added: List[str] = Field(
        default_factory=list,
        description="IDs of newly added rows in this response.",
    )
    rows_modified: List[str] = Field(
        default_factory=list,
        description="IDs of rows that were modified in this response.",
    )
    rows_removed: List[str] = Field(
        default_factory=list,
        description="IDs of rows that were removed in this response.",
    )


class SyntheticDataPromptStatus(BaseModel):
    model_config = {"use_enum_values": True}

    # Distinct title for the same reason as AgenticPrompt.model_provider.
    model_provider: Union[ModelProvider, Literal["empty"]] = Field(
        ...,
        title="Synthetic Data Prompt Model Provider",
        description="Model provider stored in the SDG system prompt. "
        "The sentinel 'empty' indicates the prompt has not yet been configured.",
    )
    model_name: str = Field(
        ...,
        description="Model name stored in the SDG system prompt",
    )
    is_placeholder: bool = Field(
        ...,
        description="True when the prompt uses the empty placeholder model and no "
        "default model provider is set",
    )
    uses_default_model: bool = Field(
        default=False,
        description="True when the prompt uses the empty placeholder, so the model "
        "shown is the instance's default model provider",
    )


class DailyAgenticAnnotationStats(BaseModel):
    """Statistics for a single day of agentic annotations."""

    date: str = Field(description="Date in YYYY-MM-DD format")
    passed_count: int = Field(description="Count of annotations with score=1")
    failed_count: int = Field(description="Count of annotations with score=0")
    error_count: int = Field(description="Count of annotations with run_status='error'")
    skipped_count: int = Field(
        description="Count of annotations with run_status='skipped'",
    )
    total_cost: float = Field(description="Total cost for the day")
    total_count: int = Field(description="Total annotations for the day")
    pass_rate: Optional[float] = Field(
        default=None,
        description="passed_count / (passed_count + failed_count). Null with no passed or failed runs.",
    )
    group: Optional[str] = Field(
        default=None,
        description=(
            "With group_by: the attribute's value on these runs' traces, such as a prompt "
            "version. Null when not grouping or when the trace has no such attribute."
        ),
    )


class AgenticAnnotationAnalyticsResponse(BaseModel):
    """Response containing daily aggregated statistics."""

    stats: List[DailyAgenticAnnotationStats] = Field(
        description="Daily statistics ordered by date descending (then by group)",
    )
    count: int = Field(
        description="Number of rows: days, or day and group pairs with group_by",
    )


class ContinuousEvalDailySpendEstimate(BaseModel):
    """Projected daily cost of a continuous eval at the task's recent traffic.

    estimated_daily_cost = traces_per_day * sample_rate * judged_share * average_run_cost
    (* filter_match_share, when a trace filter was given)
    """

    window_days: int = Field(
        description="Number of trailing days the traffic and the average run cost are measured over.",
    )
    trace_count: int = Field(
        description="Traces the task received in the window, not counting agent experiment traces.",
    )
    traces_per_day: float = Field(description="trace_count divided by window_days.")
    sample_rate: float = Field(
        description="Fraction of traces the eval runs on. 1.0 when the eval has no sample rate set.",
    )
    run_count: int = Field(
        description="Live runs from the current evaluator that called the LLM (passed or failed) and have a cost, which the average is taken over.",
    )
    judged_share: float = Field(
        default=1.0,
        description="Share of finished runs that called the LLM rather than being skipped. Errored runs are left out. 1.0 with no finished runs.",
    )
    unpriced_run_count: int = Field(
        default=0,
        description="Runs that called the LLM but have no cost (a model without a price), left out of the average.",
    )
    priced_since: Optional[datetime] = Field(
        default=None,
        description="Set when the evaluator changed inside the window: the average only uses runs from this time on.",
    )
    average_run_cost: Optional[float] = Field(
        default=None,
        description="Mean cost of those runs. Null when there are none.",
    )
    estimated_daily_cost: Optional[float] = Field(
        default=None,
        description="Projected cost per day. Null when it cannot be estimated; unavailable_reason says why.",
    )
    unavailable_reason: Optional[SpendEstimateUnavailableReason] = Field(
        default=None,
        description="Set when estimated_daily_cost is null: no_traces when the task received no traces in the window, no_runs when the evaluator has no live runs in the window that called the LLM and have a recorded cost (unpriced_run_count counts the ones without).",
    )
    filter_match_share: Optional[float] = Field(
        default=None,
        description=(
            "Share of the task's recent traces that match the given trace filter, "
            "checked over up to filter_traces_checked of the latest traces in the "
            "window. Null when no trace filter was given."
        ),
    )
    filter_traces_checked: Optional[int] = Field(
        default=None,
        description="How many recent traces filter_match_share was measured on.",
    )
    spans_per_trace: Optional[float] = Field(
        default=None,
        description=(
            "Span scope only: judge calls per sampled trace, one per judged span. For "
            "an existing eval, its judged span runs per judged trace; for a new one, "
            "the average number of spans in the task's recent traces that match the "
            "span filter (capped at max_spans_per_trace), with traces the trace filter "
            "leaves out counted as 0. The estimate is multiplied by it."
        ),
    )


class ContinuousEvalSpendResponse(BaseModel):
    """Recent and projected spend of one continuous eval."""

    continuous_eval_id: UUID = Field(description="ID of the continuous eval.")
    last_24h_run_count: int = Field(
        description="Live runs created in the last 24 hours, in any status.",
    )
    last_24h_cost: float = Field(
        description="Total cost of the live runs created in the last 24 hours.",
    )
    estimate: ContinuousEvalDailySpendEstimate = Field(
        description="Projected daily cost at the current sample rate.",
    )
    spent_today: float = Field(
        description="Total cost of the live runs judged since midnight, counted against the daily cap.",
    )
    daily_cost_cap_usd: Optional[float] = Field(
        default=None,
        description="The eval's daily spend cap. Null means no cap.",
    )
    cap_reached: bool = Field(
        description="Whether today's spend has reached the cap, so new runs are skipped until midnight.",
    )


class TraceTransformVersionResponse(BaseModel):
    id: UUID = Field(description="ID of the version.")
    transform_id: UUID = Field(description="ID of the parent transform.")
    version_number: int = Field(description="Monotonically increasing version number.")
    definition: TraceTransformDefinition = Field(
        description="Snapshot of the transform definition at the time of this version.",
    )
    created_at: datetime = Field(description="Timestamp when this version was created.")


class ListTraceTransformVersionsResponse(BaseModel):
    versions: List[TraceTransformVersionResponse] = Field(
        description="List of versions for the transform, ordered by version_number descending.",
    )
    count: int = Field(description="Total number of versions.")


class TransformDependentRef(BaseModel):
    id: str = Field(description="ID of the dependent resource.")
    name: str = Field(description="Name of the dependent resource.")


class TransformDependents(BaseModel):
    continuous_evals: list[TransformDependentRef] = Field(
        default_factory=list,
        description="Continuous evals that reference this transform.",
    )
    agentic_experiments: list[TransformDependentRef] = Field(
        default_factory=list,
        description="Agentic experiments that reference this transform.",
    )
    agentic_notebooks: list[TransformDependentRef] = Field(
        default_factory=list,
        description="Agentic notebooks that reference this transform.",
    )

    @property
    def has_dependents(self) -> bool:
        return bool(
            self.continuous_evals or self.agentic_experiments or self.agentic_notebooks,
        )


class EngineConfigResponse(BaseModel):
    demo_mode: bool = Field(description="Whether the engine is running in demo mode.")


class TraceOverviewResponse(BaseModel):
    """Response for trace overview"""

    task_id: str = Field(description="Task ID")
    trace_count: int = Field(description="Number of traces")
    trace_token_count: int = Field(description="Total number of tokens in traces")
    trace_token_cost: float = Field(description="Total token cost across traces")
    eval_count: int = Field(description="Number of continuous-eval annotations")
    continuous_eval_success_rate: float = Field(
        description="Fraction of continuous-eval annotations that passed",
    )
    last_active: Optional[datetime] = Field(
        default=None,
        description="Most recent trace end time, or null if no traces in the window",
    )


class TraceOverviewListResponse(BaseModel):
    """Response for list of trace overviews"""

    overviews: list[TraceOverviewResponse] = Field(
        description="List of trace overviews",
    )
    count: int = Field(description="Total number of trace overviews")


class InferenceOverviewResponse(BaseModel):
    """Inference count and latest inference time for a task"""

    task_id: str = Field(description="Task ID")
    inference_count: int = Field(description="Number of inferences")
    last_inference_at: Optional[datetime] = Field(
        default=None,
        description="Creation time of the most recent inference, or null if the task has none",
    )


class InferenceOverviewListResponse(BaseModel):
    """Response for list of inference overviews"""

    overviews: list[InferenceOverviewResponse] = Field(
        description="One inference overview per requested task",
    )


class TraceTimeSeriesPoint(BaseModel):
    """Metrics for a single time bucket, one per Analyze-page chart series."""

    timestamp: datetime = Field(description="Inclusive start of the bucket")
    trace_count: int = Field(description="Number of traces in the bucket")
    trace_token_count: int = Field(description="Total tokens in the bucket")
    trace_token_cost: float = Field(description="Total token cost in the bucket")
    continuous_eval_success_rate: float = Field(
        description="Fraction of continuous-eval annotations that passed in the bucket",
    )


class TraceTimeSeriesResponse(BaseModel):
    """Response for time-bucketed trace metrics for a single task."""

    task_id: str = Field(description="Task ID")
    points: list[TraceTimeSeriesPoint] = Field(
        description="Time buckets ordered ascending by timestamp",
    )


class CertificateUploadResponse(BaseModel):
    certificate_id: str
    certificate_url: str
