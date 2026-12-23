import json
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from logging import Logger
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import genai_client.exceptions
import genai_client.rest
import pandas as pd
import requests
from arthur_client.api_bindings import (
    AvailableDataset,
    ConnectorCheckOutcome,
    ConnectorCheckResult,
    ConnectorSpec,
    ContinuousEvalResponse,
    DataResultFilter,
    Dataset,
    DatasetKind,
    DatasetLocator,
    DatasetLocatorField,
    Eval,
    PutAvailableDataset,
    PutAvailableDatasets,
    TraceTransformResponse,
)
from arthur_common.models.connectors import (
    SHIELD_CONNECTOR_API_KEY_FIELD,
    SHIELD_CONNECTOR_ENDPOINT_FIELD,
    SHIELD_DATASET_TASK_ID_FIELD,
    ConnectorPaginationOptions,
)
from arthur_common.models.enums import TraceViewLevel
from arthur_common.models.request_schemas import (
    AgentMetadata,
)
from arthur_common.models.request_schemas import (
    NewMetricRequest as ArthurCommonNewMetricRequest,
)
from arthur_common.models.request_schemas import NewRuleRequest
from arthur_common.models.response_schemas import (
    MetricResponse as ArthurCommonMetricResponse,
)
from arthur_common.models.response_schemas import RuleResponse, TaskResponse
from genai_client import AgentMetadata as GenaiAgentMetadata
from genai_client import (
    ApiClient,
    APIKeysApi,
    Configuration,
    ContinuousEvalsApi,
    InferencesApi,
    LLMEvalsApi,
    PaginationSortMethod,
    QueryInferencesResponse,
    SessionsApi,
    SpansApi,
    TasksApi,
    TraceListResponse,
    TracesApi,
    TransformsApi,
    UsersApi,
)
from genai_client.exceptions import (
    ForbiddenException,
    ServiceException,
    UnauthorizedException,
)
from genai_client.models import (
    ApiKeyResponse,
    APIKeysRolesEnum,
    InferenceOverviewRequest,
    LLMGetAllMetadataListResponse,
    NewApiKeyRequest,
    NewTaskRequest,
    RuleType,
    SearchTasksRequest,
    TraceOverviewRequest,
    UpdateRuleRequest,
)
from pydantic import ValidationError

from config.config import Config
from connectors.connector import Connector, ConnectorReadResult
from tools.agentic_filters import (
    SHIELD_SORT_FILTER,
    add_default_sort_filter,
    build_and_validate_agentic_filter_params,
    validate_filters,
)
from tools.api_client_type_converters import ShieldClientTypeConverter

# Engines without /inferences/overview get inference stats one request per task; bound the
# fan-out so a large engine doesn't open hundreds of requests at once.
MAX_TASK_STATS_WORKERS = 10
# (connect, read). The generated client defaults to no timeout, so one stalled stats request
# would hold up the whole listing.
TASK_STATS_TIMEOUT_SECONDS = (5.0, 10.0)
# connect, read: saving an eval or transform is one row in the engine's database
GENAI_JSON_TIMEOUT_SECONDS = (5.0, 60.0)
# Stats are best-effort: once this is spent, the remaining tasks list without them.
TASK_STATS_BUDGET_SECONDS = 60.0
# First engine release with POST /api/v2/inferences/overview; older engines get one inference query per task.
INFERENCE_OVERVIEW_MIN_ENGINE_VERSION = (2, 1, 1075)
# The trace list read as raw bytes on success; an error status still raises ApiException.
_RAW_TRACE_LIST: dict[str, Optional[str]] = {
    "200": "bytearray",
    "422": "HTTPValidationError",
}
# The trace overview endpoint requires a window; this one covers every trace.
TRACE_OVERVIEW_START = datetime(1970, 1, 1, tzinfo=timezone.utc)


class ShieldBaseConnector(Connector, ABC):
    def __init__(
        self,
        api_key: str,
        endpoint: str,
        connector_config: ConnectorSpec,
        logger: Logger,
    ) -> None:
        self.logger = logger
        self.connector_config = connector_config
        shield_api_config = Configuration(
            host=self._strip_and_validate_endpoint(endpoint),
            access_token=api_key,
        )
        self._genai_client = ApiClient(configuration=shield_api_config)
        self._inferences_client = InferencesApi(api_client=self._genai_client)
        self._tasks_client = TasksApi(api_client=self._genai_client)
        self._api_keys_client = APIKeysApi(api_client=self._genai_client)
        self._spans_client = SpansApi(api_client=self._genai_client)
        self._traces_client = TracesApi(api_client=self._genai_client)
        self._sessions_client = SessionsApi(api_client=self._genai_client)
        self._users_client = UsersApi(api_client=self._genai_client)
        self._evals_client = LLMEvalsApi(api_client=self._genai_client)
        self._cont_evals_client = ContinuousEvalsApi(api_client=self._genai_client)
        self._transforms_client = TransformsApi(api_client=self._genai_client)
        # list_datasets stats are best-effort; urllib3's default 3 retries would quadruple a stalled request
        self._stats_genai_client = ApiClient(
            configuration=Configuration(
                host=shield_api_config.host,
                access_token=api_key,
                retries=0,
            ),
        )
        self._stats_inferences_client = InferencesApi(
            api_client=self._stats_genai_client,
        )
        self._stats_traces_client = TracesApi(api_client=self._stats_genai_client)
        # set from the engine version on first use
        self._inference_overview_supported: bool | None = None

    @staticmethod
    def _strip_and_validate_endpoint(endpoint: str) -> str:
        endpoint_components = urlparse(endpoint)
        missing_components = []
        if not endpoint_components.scheme:
            missing_components.append("scheme")
        if not endpoint_components.hostname:
            missing_components.append("hostname")
        if missing_components:
            raise ValueError(
                f"Invalid endpoint: {endpoint}. Endpoint does not include {', '.join(missing_components)}.",
            )
        if endpoint_components.port:
            return f"{endpoint_components.scheme}://{endpoint_components.hostname}:{endpoint_components.port}"
        return f"{endpoint_components.scheme}://{endpoint_components.hostname}"

    def read(
        self,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
    ) -> list[dict[str, Any]] | pd.DataFrame:
        return self.read_with_total_count(
            dataset,
            start_time,
            end_time,
            filters,
            pagination_options,
        ).rows

    def read_with_total_count(
        self,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
        level: TraceViewLevel = TraceViewLevel.TRACE,
    ) -> ConnectorReadResult:
        """
        Reads data from the shield /api/v1/inferences/query endpoint. By default, will fetch all data between start/end
        matching the filters. If the pagination is set, it will only fetch that single page. Note that it
        may return less than page_size rows if there is not enough data in the query.
        Starts from end_time and works backward.

        The total count is the engine's trace count for agentic datasets. Inference queries send
        include_count=False, so their total count is None.
        """
        # Shield datasets are always time-series — static datasets are not supported
        if dataset.is_static:
            raise ValueError(
                "Static datasets are not supported by the Shield connector. "
                "Shield datasets must have a time dimension.",
            )

        if not dataset.dataset_locator:
            raise ValueError(
                f"Dataset {dataset.id} has no dataset locator, cannot read from Shield.",
            )

        if level != TraceViewLevel.TRACE:
            return self._read_trace_level(
                dataset,
                start_time,
                end_time,
                filters,
                pagination_options,
                level,
            )

        is_agentic = dataset.kind == DatasetKind.TRACES
        key = "traces" if is_agentic else "inferences"
        paginated_data: list[dict[str, Any]] = []
        total_count: int | None = None

        dataset_locator_fields = {
            f.key: f.value for f in dataset.dataset_locator.fields
        }

        params: dict[str, Any] = {
            "page_size": Config.genai_engine_max_page_size(),
        }

        filters = add_default_sort_filter(filters)
        filters = validate_filters(filters, is_agentic=is_agentic)
        params.update(**{f.field_name: f.value for f in filters})

        single_page_requested = pagination_options is not None

        if pagination_options:
            page, page_size = pagination_options.page_params
            params["page"] = page - 1
            params["page_size"] = page_size
        else:
            params["page"] = 0
            params["page_size"] = Config.genai_engine_max_page_size()

        page_size = params["page_size"]

        resp: Any = None

        while True:
            if is_agentic:
                try:
                    # Build and validate filter parameters directly
                    filter_params = build_and_validate_agentic_filter_params(
                        filters=filters or [],
                    )

                    self.logger.info(
                        f"Fetching page {params['page']} of traces with {len(filter_params)} filters",
                    )
                    # The raw body, parsed once below: a page of traces with spans can be
                    # hundreds of megabytes, and the client's own models would parse it twice.
                    raw = self._traces_client.list_traces_metadata_api_v1_traces_get_without_preload_content(
                        task_ids=[dataset_locator_fields[SHIELD_DATASET_TASK_ID_FIELD]],
                        # A locator may ask for trace metadata only, which is a fraction of the bytes.
                        include_spans=dataset_locator_fields.get(
                            "include_spans", "true"
                        )
                        != "false",
                        start_time=start_time,
                        end_time=end_time,
                        page=params["page"],
                        page_size=params["page_size"],
                        sort=params.get(SHIELD_SORT_FILTER),
                        include_experiment_traces=True,
                        **filter_params,  # Only the validated filter parameters
                    )
                    rest_response = genai_client.rest.RESTResponse(raw)
                    # The generated client's RESTResponse.read has no annotations.
                    rest_response.read()  # type: ignore[no-untyped-call]
                    # Raises the client's ApiException on an error status, as before.
                    resp = self._genai_client.response_deserialize(
                        response_data=rest_response,
                        response_types_map=_RAW_TRACE_LIST,
                    )

                except ValidationError as e:
                    self.logger.error(f"Trace query validation failed: {e}")
                    raise

            else:
                # use raw http info so we can load JSON directly to avoid API types
                self.logger.info(f"Fetching page {params['page']} of inferences")
                resp = self._inferences_client.query_inferences_api_v2_inferences_query_get_with_http_info(
                    # required params
                    task_ids=[dataset_locator_fields[SHIELD_DATASET_TASK_ID_FIELD]],
                    start_time=start_time,
                    end_time=end_time,
                    include_count=False,
                    page=params["page"],
                    page_size=params["page_size"],
                    # optional filters
                    conversation_id=params.get("conversation_id"),
                    inference_id=params.get("inference_id"),
                    user_id=params.get("user_id"),
                    rule_types=[
                        RuleType(rule_type)
                        for rule_type in params.get("rule_types", [])
                    ],
                    rule_statuses=params.get("rule_statuses"),
                    prompt_statuses=params.get("prompt_statuses"),
                    response_statuses=params.get("response_statuses"),
                    sort=params.get(SHIELD_SORT_FILTER),
                )
            self.logger.info(f"Read response code: {resp.status_code}")
            # load raw JSON response
            response_json = json.loads(resp.raw_data)
            paginated_data.extend(response_json[key])
            if is_agentic and total_count is None:
                total_count = response_json["count"]

            if single_page_requested:
                paginated_data = paginated_data[:page_size]
                break

            # if the request returned fewer items than asked for, we've reached the end
            if len(response_json[key]) < page_size:
                break

            params["page"] += 1

        return ConnectorReadResult(rows=paginated_data, total_count=total_count)

    def _read_trace_level(
        self,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None,
        pagination_options: ConnectorPaginationOptions | None,
        level: TraceViewLevel,
    ) -> ConnectorReadResult:
        """Reads the span, session or user list of the dataset's task, with the engine's total count."""
        if dataset.kind != DatasetKind.TRACES:
            raise ValueError(
                f"{level.value} level reads need a traces dataset, dataset {dataset.id} is {dataset.kind}",
            )

        filters = add_default_sort_filter(filters)
        filter_params = build_and_validate_agentic_filter_params(filters, level)
        sort = next(f.value for f in filters if f.field_name == SHIELD_SORT_FILTER)
        task_id = {f.key: f.value for f in dataset.dataset_locator.fields}[
            SHIELD_DATASET_TASK_ID_FIELD
        ]
        # annotated: the three list methods differ in signature, so mypy otherwise
        # joins them to an untyped function.
        # Every level includes experiment data, as the trace read does: the engine's
        # defaults differ per endpoint, so each flag is set explicitly.
        page_fetchers: dict[
            TraceViewLevel,
            tuple[Callable[..., Any], str, dict[str, bool]],
        ] = {
            TraceViewLevel.SPAN: (
                self._spans_client.list_spans_metadata_api_v1_traces_spans_get_with_http_info,
                "spans",
                {"include_experiment_traces": True},
            ),
            TraceViewLevel.SESSION: (
                self._sessions_client.list_sessions_metadata_api_v1_traces_sessions_get_with_http_info,
                "sessions",
                {"include_experiment_sessions": True},
            ),
            TraceViewLevel.USER: (
                self._users_client.list_users_metadata_api_v1_traces_users_get_with_http_info,
                "users",
                {"include_experiment_traces": True},
            ),
        }
        fetch_page, key, experiment_params = page_fetchers[level]

        if pagination_options:
            page, page_size = pagination_options.page_params
            page -= 1
        else:
            page, page_size = 0, Config.genai_engine_max_page_size()

        rows: list[dict[str, Any]] = []
        total_count: int | None = None
        while True:
            self.logger.info(
                f"Fetching page {page} of {key} with {len(filter_params)} filters",
            )
            resp = fetch_page(
                task_ids=[task_id],
                start_time=start_time,
                end_time=end_time,
                page=page,
                page_size=page_size,
                sort=sort,
                **experiment_params,
                **filter_params,
            )
            response_json = json.loads(resp.raw_data)
            page_rows = response_json[key]
            rows.extend(page_rows)
            if total_count is None:
                total_count = response_json["count"]
            # the engine pages before dropping spans it cannot convert, so a short or
            # even empty page does not mean the last one: stop once the pages cover
            # the engine's count
            if pagination_options or (page + 1) * page_size >= total_count:
                break
            page += 1

        return ConnectorReadResult(rows=rows, total_count=total_count)

    def test_connection(self) -> ConnectorCheckResult:
        try:
            self._inferences_client.query_inferences_api_v2_inferences_query_get(
                page_size=1,
                _request_timeout=1,
            )
        except (ForbiddenException, UnauthorizedException) as e:
            self.logger.error(
                f"Failed to connect to Shield, received response: {e.body}",
            )
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason="Bad Credentials",
            )
        except ServiceException as e:
            self.logger.error(
                f"Failed to connect to Shield, received 500 response: {e.body}",
            )
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason="Server Error",
            )
        # catch all
        # catch connection exceptions
        except Exception as e:
            self.logger.error(
                f"Failed to connect to {self._genai_client.configuration.host}",
                exc_info=e,
            )
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason=f"Could not connect to endpoint: {self._genai_client.configuration.host}",
            )

        return ConnectorCheckResult(
            connection_check_outcome=ConnectorCheckOutcome.SUCCEEDED,
        )

    def extract_image(self, image_uri: str) -> str:
        return image_uri

    def list_datasets(self) -> PutAvailableDatasets:
        page_size, page = 250, 0
        datasets: PutAvailableDatasets = PutAvailableDatasets(available_datasets=[])
        stats_deadline = time.monotonic() + TASK_STATS_BUDGET_SECONDS
        stats_failures: list[Exception] = []
        while True:
            resp = self._tasks_client.search_tasks_api_v2_tasks_search_post(
                search_tasks_request=SearchTasksRequest(
                    task_ids=[],
                    task_name="",
                ),
                page_size=page_size,
                page=page,
            )
            task_ids = [task.id for task in resp.tasks]
            trace_stats = self._trace_stats(task_ids, stats_deadline, stats_failures)
            inference_stats = self._inference_stats(
                task_ids,
                stats_deadline,
                stats_failures,
            )
            for task in resp.tasks:
                trace_count, last_trace_at = trace_stats.get(task.id, (None, None))
                inference_count, last_inference_at = inference_stats.get(
                    task.id,
                    (None, None),
                )
                activity = [t for t in (last_trace_at, last_inference_at) if t]
                last_activity_at = max(activity) if activity else None
                # Post-consolidation every task exposes both datasets:
                # trace/evals + inferences/guardrails, same task_id locator.
                # Both carry the task's stats.
                for name_suffix, kind in (
                    ("traces", DatasetKind.TRACES),
                    ("guardrails", DatasetKind.GUARDRAILS),
                ):
                    datasets.available_datasets.append(
                        PutAvailableDataset(
                            name=f"{task.name} - {name_suffix}",
                            dataset_locator=DatasetLocator(
                                fields=[
                                    DatasetLocatorField(
                                        key=SHIELD_DATASET_TASK_ID_FIELD,
                                        value=task.id,
                                    ),
                                ],
                            ),
                            kind=kind,
                            trace_count=trace_count,
                            inference_count=inference_count,
                            last_activity_at=last_activity_at,
                        ),
                    )

            if len(resp.tasks) != page_size:
                break

            page += 1

        if stats_failures:
            self.logger.warning(
                f"Listed datasets without some trace/inference stats: {len(stats_failures)} "
                "stats lookups failed or ran out of time",
                exc_info=stats_failures[0],
            )
        return datasets

    def _trace_stats(
        self,
        task_ids: list[str],
        deadline: float,
        failures: list[Exception],
    ) -> dict[str, tuple[int | None, datetime | None]]:
        """Trace count and latest trace end time per task, from one overview request. Tasks the
        engine doesn't return, and every task when the request fails, are left out."""
        if not task_ids:
            return {}
        if time.monotonic() >= deadline:
            failures.append(TimeoutError("trace stats skipped: stats budget spent"))
            return {}
        try:
            overview = self._stats_traces_client.get_traces_overview_api_v1_traces_overview_post(
                TraceOverviewRequest(
                    task_ids=task_ids,
                    start_time=TRACE_OVERVIEW_START,
                    end_time=datetime.now(timezone.utc),
                ),
                _request_timeout=TASK_STATS_TIMEOUT_SECONDS,
            )
        except Exception as e:
            failures.append(e)
            return {}
        stats: dict[str, tuple[int | None, datetime | None]] = {}
        for task_overview in overview.overviews:
            last_active = task_overview.last_active
            # engine trace timestamps are UTC
            if last_active is not None and last_active.tzinfo is None:
                last_active = last_active.replace(tzinfo=timezone.utc)
            stats[task_overview.task_id] = (task_overview.trace_count, last_active)
        return stats

    def _inference_stats(
        self,
        task_ids: list[str],
        deadline: float,
        failures: list[Exception],
    ) -> dict[str, tuple[int | None, datetime | None]]:
        """Inference count and latest inference time per task, from one overview request, or one
        request per task on engines without it. Tasks that fail or miss the deadline are left out.
        """
        if not task_ids:
            return {}
        if time.monotonic() >= deadline:
            failures.append(TimeoutError("inference stats skipped: stats budget spent"))
            return {}
        if not self._engine_has_inference_overview():
            return self._per_task_inference_stats(task_ids, deadline, failures)
        try:
            return self._batched_inference_stats(task_ids)
        except Exception as e:
            failures.append(e)
            return {}

    def _engine_has_inference_overview(self) -> bool:
        """Whether the engine's version ships /inferences/overview. Checked once per connector; an
        engine whose version can't be read gets the per-task path, which every version supports.
        """
        if self._inference_overview_supported is None:
            version = self._engine_version()
            self._inference_overview_supported = (
                version is not None and version >= INFERENCE_OVERVIEW_MIN_ENGINE_VERSION
            )
        return self._inference_overview_supported

    def _engine_version(self) -> tuple[int, ...] | None:
        # /health is excluded from the engine's OpenAPI schema, so the generated client has no method for it
        try:
            url = f"{self._stats_genai_client.configuration.host}/health"
            resp = self._stats_genai_client.call_api(
                "GET",
                url,
                _request_timeout=TASK_STATS_TIMEOUT_SECONDS,
            )
            if resp.status != 200:
                raise ValueError(f"/health returned {resp.status}")
            build_version = json.loads(resp.response.data)["build_version"]
            return tuple(int(part) for part in build_version.split("."))
        except Exception as e:
            self.logger.warning(
                "Couldn't read the engine version; fetching inference stats per task",
                exc_info=e,
            )
            return None

    def _batched_inference_stats(
        self,
        task_ids: list[str],
    ) -> dict[str, tuple[int | None, datetime | None]]:
        overview = self._stats_inferences_client.get_inferences_overview_api_v2_inferences_overview_post(
            InferenceOverviewRequest(task_ids=task_ids),
            _request_timeout=TASK_STATS_TIMEOUT_SECONDS,
        )
        return {
            task_overview.task_id: (
                task_overview.inference_count,
                task_overview.last_inference_at,
            )
            for task_overview in overview.overviews
        }

    def _per_task_inference_stats(
        self,
        task_ids: list[str],
        deadline: float,
        failures: list[Exception],
    ) -> dict[str, tuple[int | None, datetime | None]]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failures.append(TimeoutError("inference stats skipped: stats budget spent"))
            return {}
        executor = ThreadPoolExecutor(max_workers=MAX_TASK_STATS_WORKERS)
        futures = {
            executor.submit(self._task_inference_stats, task_id): task_id
            for task_id in task_ids
        }
        try:
            done, not_done = wait(futures, timeout=remaining)
        finally:
            # don't block on stragglers past the budget; each ends within its request timeout
            executor.shutdown(wait=False, cancel_futures=True)
        if not_done:
            failures.append(
                TimeoutError(
                    f"inference stats for {len(not_done)} tasks ran past the stats budget",
                ),
            )
        stats: dict[str, tuple[int | None, datetime | None]] = {}
        for future in done:
            try:
                stats[futures[future]] = future.result()
            except Exception as e:
                failures.append(e)
        return stats

    def _task_inference_stats(
        self,
        task_id: str,
    ) -> tuple[int | None, datetime | None]:
        """Number of inferences in the task and when the latest one was created."""
        inferences = (
            self._stats_inferences_client.query_inferences_api_v2_inferences_query_get(
                task_ids=[task_id],  # type: ignore[arg-type, unused-ignore]
                sort=PaginationSortMethod.DESC,
                page_size=1,
                include_count=True,
                _request_timeout=TASK_STATS_TIMEOUT_SECONDS,
            )
        )
        if not inferences.inferences:
            return inferences.count, None
        # engine serializes inference created_at as epoch milliseconds
        return inferences.count, datetime.fromtimestamp(
            inferences.inferences[0].created_at / 1000,
            tz=timezone.utc,
        )

    def create_task(
        self,
        name: str,
        agent_metadata: Optional[AgentMetadata] = None,
    ) -> TaskResponse:
        # Bridge arthur_common AgentMetadata to the genai_client generated type
        genai_agent_metadata = (
            GenaiAgentMetadata.from_dict(agent_metadata.model_dump())
            if agent_metadata
            else None
        )
        new_task_req = NewTaskRequest(
            name=name,
            agent_metadata=genai_agent_metadata,
        )
        resp = self._tasks_client.create_task_api_v2_tasks_post_with_http_info(
            new_task_request=new_task_req,
        )
        task_response = TaskResponse.model_validate_json(resp.raw_data)
        return task_response

    def read_task(self, task_id: str) -> TaskResponse:
        resp = self._tasks_client.get_task_api_v2_tasks_task_id_get_with_http_info(
            task_id=task_id,
        )
        return TaskResponse.model_validate_json(resp.raw_data)

    def delete_task(self, task_id: str) -> None:
        self._tasks_client.archive_task_api_v2_tasks_task_id_delete(task_id=task_id)

    def add_rule_to_task(self, task_id: str, new_rule: NewRuleRequest) -> RuleResponse:
        resp = self._tasks_client.create_task_rule_api_v2_tasks_task_id_rules_post_with_http_info(
            task_id=task_id,
            new_rule_request=ShieldClientTypeConverter.new_rule_request_api_to_shield_client(
                new_rule,
            ),
        )
        return RuleResponse.model_validate_json(resp.raw_data)

    def update_task_rule(
        self,
        task_id: str,
        rule_id: str,
        enabled: bool,
    ) -> TaskResponse:
        resp = self._tasks_client.update_task_rules_api_v2_tasks_task_id_rules_rule_id_patch_with_http_info(
            task_id=task_id,
            rule_id=rule_id,
            update_rule_request=UpdateRuleRequest(enabled=enabled),
        )
        return TaskResponse.model_validate_json(resp.raw_data)

    def enable_task_rule(self, task_id: str, rule_id: str) -> TaskResponse:
        return self.update_task_rule(task_id, rule_id, True)

    def disable_task_rule(self, task_id: str, rule_id: str) -> TaskResponse:
        return self.update_task_rule(task_id, rule_id, False)

    def delete_task_rule(self, task_id: str, rule_id: str) -> None:
        self._tasks_client.archive_task_rule_api_v2_tasks_task_id_rules_rule_id_delete(
            task_id=task_id,
            rule_id=rule_id,
        )

    def add_metric_to_task(
        self,
        task_id: str,
        new_metric: ArthurCommonNewMetricRequest,
    ) -> ArthurCommonMetricResponse:
        try:
            response = self._tasks_client.create_task_metric_api_v2_tasks_task_id_metrics_post_with_http_info(
                task_id=task_id,
                new_metric_request=ShieldClientTypeConverter.new_metric_request_api_to_shield_client(
                    new_metric,
                ),
            )
            return ArthurCommonMetricResponse.model_validate_json(response.raw_data)
        except Exception as e:
            self.logger.error(f"Failed to add metric to task {task_id}: {e}")
            raise

    def delete_task_metric(self, task_id: str, metric_id: str) -> None:
        try:
            self._tasks_client.archive_task_metric_api_v2_tasks_task_id_metrics_metric_id_delete(
                task_id=task_id,
                metric_id=metric_id,
            )
        except Exception as e:
            self.logger.error(
                f"Failed to delete metric {metric_id} from task {task_id}: {e}",
            )
            raise

    def create_task_validation_key(self, task_id: str) -> ApiKeyResponse:
        api_key_resp = self._api_keys_client.create_api_key_auth_api_keys_post(
            new_api_key_request=NewApiKeyRequest(
                description=f"Task Validation Key - {task_id}",
                roles=[APIKeysRolesEnum.VALIDATION_MINUS_USER],
            ),
        )
        return api_key_resp

    def delete_task_validation_key(self, api_key_id: str) -> None:
        try:
            self._api_keys_client.deactivate_api_key_auth_api_keys_deactivate_api_key_id_delete(
                api_key_id=api_key_id,
            )
        except (
            genai_client.exceptions.NotFoundException,
            genai_client.exceptions.BadRequestException,
        ):
            # delete is idempotent
            pass

    def read_llm_evals(
        self,
        task_id: str,
        page: int | None = None,
        page_size: int | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
    ) -> LLMGetAllMetadataListResponse:
        """
        Reads LLM evaluation definitions from the Shield API.

        Args:
            task_id: Task ID to query
            page: Page number for pagination (optional)
            page_size: Number of items per page (optional)
            created_after: Inclusive start date in ISO8601 format (optional)
            created_before: Exclusive end date in ISO8601 format (optional)

        Returns:
            LLMGetAllMetadataListResponse containing LLM eval metadata
        """
        return self._evals_client.get_all_llm_evals_api_v1_tasks_task_id_llm_evals_get(
            task_id=task_id,
            page=page,
            page_size=page_size,
            created_after=created_after,
            created_before=created_before,
        )

    def read_llm_eval_latest_version(
        self,
        task_id: str,
        eval_name: str,
    ) -> Eval:
        """
        Reads the latest version of a specific LLM evaluation from the Shield API.

        Args:
            task_id: Task ID to query
            eval_name: Name of the eval to retrieve

        Returns:
            Eval object for the latest version
        """
        resp = self._evals_client.get_llm_eval_api_v1_tasks_task_id_llm_evals_eval_name_versions_eval_version_get_with_http_info(
            task_id=task_id,
            eval_name=eval_name,
            eval_version="latest",
        )
        data = json.loads(resp.raw_data)
        return Eval.model_validate(data)

    def list_trace_metadata(
        self,
        task_ids: list[str],
        **kwargs: Any,
    ) -> TraceListResponse:
        """
        Lists trace metadata
        """
        if len(task_ids) == 0:
            raise ValueError("task_ids must not be empty")

        resp = (
            self._traces_client.list_traces_metadata_api_v1_traces_get_with_http_info(
                task_ids=task_ids,
                **kwargs,
            )
        )
        data = json.loads(resp.raw_data)
        return TraceListResponse.model_validate(data)

    def query_inferences(
        self,
        task_ids: list[str],
        **kwargs: Any,
    ) -> QueryInferencesResponse:
        """
        Queries inferences
        """
        if len(task_ids) == 0:
            raise ValueError("task_ids must not be empty")

        return self._inferences_client.query_inferences_api_v2_inferences_query_get(
            task_ids=task_ids,  # type: ignore[arg-type, unused-ignore]
            **kwargs,
        )

    def read_continuous_evals(
        self,
        task_id: str,
        page: int | None = None,
        page_size: int | None = None,
        name: str | None = None,
        llm_eval_name: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
    ) -> list[ContinuousEvalResponse]:
        """
        Reads continuous evaluation definitions from the Shield API.

        Args:
            task_id: Task ID to query
            page: Page number for pagination (optional)
            page_size: Number of items per page (optional)
            name: Name filter for continuous eval (optional)
            llm_eval_name: LLM eval name filter (optional)
            created_after: Inclusive start date in ISO8601 format (optional)
            created_before: Exclusive end date in ISO8601 format (optional)

        Returns:
            List of ContinuousEvalResponse objects
        """
        resp = self._cont_evals_client.list_continuous_evals_api_v1_tasks_task_id_continuous_evals_get_with_http_info(
            task_id=task_id,
            page=page,
            page_size=page_size,
            name=name,
            llm_eval_name=llm_eval_name,
            created_after=created_after,
            created_before=created_before,
        )
        data = json.loads(resp.raw_data)
        return [
            ContinuousEvalResponse.model_validate(eval_data)
            for eval_data in data.get("evals", [])
        ]

    def read_transforms(
        self,
        task_id: str,
        page: int | None = None,
        page_size: int | None = None,
        name: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
    ) -> list[TraceTransformResponse]:
        """
        Reads transform definitions from the Shield API.

        Args:
            task_id: Task ID to query
            page: Page number for pagination (optional)
            page_size: Number of items per page (optional)
            name: Name filter for transforms using partial matching (optional)
            created_after: Inclusive start date in ISO8601 format (optional)
            created_before: Exclusive end date in ISO8601 format (optional)

        Returns:
            List of TraceTransformResponse objects
        """
        resp = self._transforms_client.list_transforms_for_task_api_v1_tasks_task_id_traces_transforms_get_with_http_info(
            task_id=task_id,
            page=page,
            page_size=page_size,
            name=name,
            created_after=created_after,
            created_before=created_before,
        )
        data = json.loads(resp.raw_data)
        return [
            TraceTransformResponse.model_validate(transform_data)
            for transform_data in data.get("transforms", [])
        ]

    def genai_json(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """One GenAI Engine call by path, with this connector's host and key, its JSON
        body parsed. For routes whose request models the generated client gets wrong
        or does not have (the v2 ML eval route's config union, the default model);
        raises requests.HTTPError on a status of 400 or above."""
        config = self._genai_client.configuration
        resp = requests.request(
            method,
            f"{config.host}{path}",
            headers={"Authorization": f"Bearer {config.access_token}"},
            json=body,
            params=params,
            timeout=GENAI_JSON_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json() if resp.content else None

    @property
    @abstractmethod
    def shield_external_host(self) -> str:
        raise NotImplementedError


class ShieldConnector(ShieldBaseConnector):
    def __init__(self, connector_config: ConnectorSpec, logger: Logger) -> None:
        connector_fields = {f.key: f.value for f in connector_config.fields}
        api_key = connector_fields[SHIELD_CONNECTOR_API_KEY_FIELD]
        endpoint = connector_fields[SHIELD_CONNECTOR_ENDPOINT_FIELD]
        self._shield_external_host = endpoint

        super().__init__(
            api_key=api_key,
            endpoint=endpoint,
            connector_config=connector_config,
            logger=logger,
        )

    @property
    def shield_external_host(self) -> str:
        return str(self._shield_external_host)


class EngineInternalConnector(ShieldBaseConnector):
    def __init__(self, connector_config: ConnectorSpec, logger: Logger) -> None:
        api_key = Config.settings.GENAI_ENGINE_INTERNAL_API_KEY
        endpoint = Config.settings.GENAI_ENGINE_INTERNAL_HOST
        self._shield_external_host = Config.settings.GENAI_ENGINE_INTERNAL_INGRESS_HOST

        if not api_key or not endpoint or not self._shield_external_host:
            raise ValueError(
                "Cannot connect to Shield. Missing environment configurations for "
                "engine internal connection to the Shield API.",
            )

        super().__init__(
            api_key=api_key,
            endpoint=endpoint,
            connector_config=connector_config,
            logger=logger,
        )

    @property
    def shield_external_host(self) -> str:
        return str(self._shield_external_host)
