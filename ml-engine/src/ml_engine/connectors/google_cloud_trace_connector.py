import heapq
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from logging import Logger
from typing import Any, Iterator

import pandas as pd
from arthur_client.api_bindings import (
    AvailableDataset,
    ConnectorCheckOutcome,
    ConnectorCheckResult,
    ConnectorSpec,
    DataResultFilter,
    Dataset,
    DatasetLocator,
    DatasetLocatorField,
    PutAvailableDataset,
    PutAvailableDatasets,
)
from arthur_common.models.connectors import (
    GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD,
    GOOGLE_CONNECTOR_PROJECT_ID_FIELD,
    ConnectorPaginationOptions,
)
from arthur_common.tools.trace_builder import ProviderSpan, TraceBuilder
from google.api_core.exceptions import PermissionDenied, ResourceExhausted
from google.auth.credentials import Credentials
from google.cloud import trace_v1
from openinference.semconv.trace import SpanAttributes
from opentelemetry.semconv._incubating.attributes.cloud_attributes import (
    CLOUD_PLATFORM,
    CloudPlatformValues,
)
from opentelemetry.semconv._incubating.attributes.gen_ai_attributes import (
    GEN_AI_AGENT_NAME,
)

from connectors.connector import Connector
from connectors.connector_credentials import load_google_credentials
from connectors.gcp_trace_content import GoogleCloudTraceContentReader
from tools.gcp_agent_engine import (
    RESOURCE_ID_LABELS,
    agent_engine_key_of,
    parse_agent_engine_key,
    resource_id_of,
)

# Cloud Trace returns at most 100 traces a page in the COMPLETE view
CLOUD_TRACE_COMPLETE_PAGE_SIZE = 100
# A label value a Cloud Trace filter takes without quotes: a leading `-` would negate
# the term
PLAIN_FILTER_VALUE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")
# Labels Cloud Trace predefines for a span that failed
CLOUD_TRACE_ERROR_LABELS = ("/error/message", "/error/name")
# The labels naming the agent, by the OpenTelemetry GenAI and OpenInference conventions
AGENT_NAME_LABELS = (GEN_AI_AGENT_NAME, SpanAttributes.AGENT_NAME)
LIST_DATASETS_LOOKBACK = timedelta(days=7)
TEST_CONNECTION_LOOKBACK = timedelta(hours=1)


@dataclass
class TraceAgent:
    """An agent found in Cloud Trace: an Agent Runtime agent by its agent engine key, any
    other by its agent name."""

    locator: str
    name: str
    last_seen: datetime
    service_names: list[str] = field(default_factory=list)


class CloudTraceQuotaExceededError(Exception):
    def __init__(self, project_id: str) -> None:
        super().__init__(
            f"Cloud Trace read quota exhausted for GCP project {project_id}. "
            "Retry later, or request a higher Cloud Trace read quota for the project.",
        )


class GoogleCloudTraceConnector(Connector):
    """Reads an agent's traces from Google Cloud Trace through the v1 read API.

    A dataset is one agent, located by the gen_ai.agent.name or agent.name on its
    spans, or for an Agent Runtime agent by its agent engine key, since deployments can
    share an agent name. Traces are read, not copied: each read returns AGENTIC_TRACE_SCHEMA rows
    built from the spans Cloud Trace returns.
    """

    provider_project_field = GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD

    def __init__(self, connector_config: ConnectorSpec, logger: Logger):
        connector_fields = {f.key: f.value for f in connector_config.fields}
        self._setup(
            connector_fields[GOOGLE_CONNECTOR_PROJECT_ID_FIELD],
            connector_fields.get(GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD),
            load_google_credentials(connector_fields),
            logger,
        )

    @classmethod
    def for_project(
        cls,
        project_id: str,
        credentials: Credentials | None,
        logger: Logger,
    ) -> "GoogleCloudTraceConnector":
        """A connector reading every agent of a project, for a discovery scan."""
        connector = cls.__new__(cls)
        connector._setup(project_id, None, credentials, logger)
        return connector

    def _setup(
        self,
        project_id: str,
        agent_name: str | None,
        credentials: Credentials | None,
        logger: Logger,
    ) -> None:
        self.project_id = project_id
        self.agent_name = agent_name
        self.client = trace_v1.TraceServiceClient(credentials=credentials)
        self.content_reader = GoogleCloudTraceContentReader(
            self.project_id,
            credentials,
            logger,
        )
        self.trace_builder = TraceBuilder()
        self.logger = logger

    def read(
        self,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
    ) -> list[dict[str, Any]] | pd.DataFrame:
        """
        Reads the agent's traces between start and end time. If pagination is set, only
        that page of traces is read. Filters are not currently supported. Starts from
        end_time and works backward.
        """
        if not dataset.dataset_locator:
            raise ValueError(
                f"Dataset {dataset.id} has no dataset locator, cannot read from Cloud Trace.",
            )
        locator_fields = {f.key: f.value for f in dataset.dataset_locator.fields}
        agent_name = locator_fields[GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD]

        skip = 0
        limit = None
        if pagination_options:
            page, page_size = pagination_options.page_params
            skip = (page - 1) * page_size
            limit = page_size

        traces = self._list_agent_traces(
            start_time=start_time,
            end_time=end_time,
            page_size=CLOUD_TRACE_COMPLETE_PAGE_SIZE,
            agent_name=agent_name,
        )
        spans = []
        read_count = 0
        for index, trace in enumerate(traces):
            if index < skip:
                continue
            spans += [self.map_span(trace.trace_id, span) for span in trace.spans]
            read_count += 1
            if limit is not None and read_count >= limit:
                break

        self.content_reader.fill_content(spans)
        self.logger.info(
            f"Read {read_count} traces of agent {agent_name} from Cloud Trace",
        )
        return self.trace_builder.build_trace_rows(spans)

    def test_connection(self) -> ConnectorCheckResult:
        end_time = datetime.now(timezone.utc)
        try:
            next(
                self._list_traces(
                    view=trace_v1.ListTracesRequest.ViewType.MINIMAL,
                    start_time=end_time - TEST_CONNECTION_LOOKBACK,
                    end_time=end_time,
                    page_size=1,
                ),
                None,
            )
            # Reads a recent trace of the agent, and its prompts and responses
            trace = next(
                self._list_agent_traces(
                    start_time=end_time - LIST_DATASETS_LOOKBACK,
                    end_time=end_time,
                    page_size=1,
                    agent_name=self.agent_name,
                ),
                None,
            )
        except PermissionDenied as e:
            return self._failed_check(
                f"Could not read traces in GCP project {self.project_id}. The credentials "
                f"need the Cloud Trace User role (roles/cloudtrace.user). Error: {e}",
                e,
            )
        except Exception as e:
            return self._failed_check(
                f"Could not read traces in GCP project {self.project_id}. Error: {e}",
                e,
            )
        if self.agent_name and trace is None:
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason=(
                    f"No agent named {self.agent_name} found in GCP project "
                    f"{self.project_id} in the last 7 days."
                ),
            )
        if trace is not None:
            self.content_reader.fill_content(
                [self.map_span(trace.trace_id, span) for span in trace.spans],
            )
        if self.content_reader.problems:
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason=" ".join(self.content_reader.problems),
            )
        return ConnectorCheckResult(
            connection_check_outcome=ConnectorCheckOutcome.SUCCEEDED,
        )

    def list_datasets(self) -> PutAvailableDatasets:
        """Lists one dataset per agent that sent traces in the last 7 days."""
        end_time = datetime.now(timezone.utc)
        agents = self.list_agents(end_time - LIST_DATASETS_LOOKBACK, end_time)
        return PutAvailableDatasets(
            available_datasets=[
                PutAvailableDataset(
                    name=agent.name,
                    dataset_locator=DatasetLocator(
                        fields=[
                            DatasetLocatorField(
                                key=GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD,
                                value=agent.locator,
                            ),
                        ],
                    ),
                )
                for agent in agents
            ],
        )

    def list_agents(self, start_time: datetime, end_time: datetime) -> list[TraceAgent]:
        """The agents that sent traces in the window. The agent's name is not on the root
        span, so the traces are read whole."""
        agents: dict[str, TraceAgent] = {}
        unnamed: set[str] = set()
        traces = self._list_agent_traces(
            start_time=start_time,
            end_time=end_time,
            page_size=CLOUD_TRACE_COMPLETE_PAGE_SIZE,
        )
        for trace in traces:
            engines, names = self._find_agents_in_trace(
                [span.labels for span in trace.spans]
            )
            found = [(key, name, [key]) for key, name in engines.items()] + [
                (name, name, []) for name in names
            ]
            for locator, name, service_names in found:
                if locator in agents:
                    # Listed newest first, so the first trace of an agent is its latest
                    if name and locator in unnamed:
                        agents[locator].name = name
                        unnamed.discard(locator)
                    continue
                if name is None:
                    unnamed.add(locator)
                agents[locator] = TraceAgent(
                    locator=locator,
                    name=name or locator,
                    last_seen=self._trace_start(trace),
                    service_names=service_names,
                )
        return sorted(agents.values(), key=lambda agent: agent.locator)

    def extract_image(self, image_uri: str) -> str:
        return image_uri

    @staticmethod
    def map_span(trace_id: str, span: trace_v1.TraceSpan) -> ProviderSpan:
        """Maps a Cloud Trace v1 span to a provider span for the shared trace builder.

        Cloud Trace returns span attributes as string labels keyed by their attribute
        names; the trace builder converts and types them. Cloud Trace also adds labels of
        its own, keyed by paths (/http/route, g.co/agent), which are not span attributes;
        they are left out, after the error labels among them set the span's status.
        """
        labels = dict(span.labels)
        is_error = any(label in labels for label in CLOUD_TRACE_ERROR_LABELS)
        attributes = {key: value for key, value in labels.items() if "/" not in key}
        return ProviderSpan(
            trace_id=trace_id,
            span_id=format(span.span_id, "016x"),
            parent_span_id=(
                format(span.parent_span_id, "016x") if span.parent_span_id else None
            ),
            name=span.name or None,
            start_time=span.start_time,
            end_time=span.end_time,
            status_code="Error" if is_error else "Unset",
            attributes=attributes,
        )

    def _list_agent_traces(
        self,
        start_time: datetime,
        end_time: datetime,
        page_size: int,
        agent_name: str | None = None,
    ) -> Iterator[trace_v1.Trace]:
        """Yields traces of the agent (any agent if none given), newest first, each once.
        An agent engine key is matched by the resource id Agent Runtime puts on its
        spans, an agent name by either agent name label."""
        if agent_name is None:
            runtime = f"+{CLOUD_PLATFORM}:{_filter_value(CloudPlatformValues.GCP_AGENT_ENGINE.value)}"
            filters = [f"label:{label}" for label in AGENT_NAME_LABELS] + [
                f"{runtime} label:{label}" for label in RESOURCE_ID_LABELS
            ]
        else:
            filters = [
                f"+{label}:{_filter_value(agent_name)}" for label in AGENT_NAME_LABELS
            ]
            engine = parse_agent_engine_key(agent_name)
            if engine:
                filters += [
                    f"+{label}:{_filter_value(resource_id_of(*engine))}"
                    for label in RESOURCE_ID_LABELS
                ]
        # Cloud Trace filters can't match one label or another, so each is listed alone.
        listings = [
            self._list_traces(
                view=trace_v1.ListTracesRequest.ViewType.COMPLETE,
                start_time=start_time,
                end_time=end_time,
                page_size=page_size,
                trace_filter=trace_filter,
            )
            for trace_filter in filters
        ]
        seen = set()
        for trace in heapq.merge(*listings, key=self._trace_start, reverse=True):
            if trace.trace_id not in seen:
                seen.add(trace.trace_id)
                yield trace

    @staticmethod
    def _find_agents_in_trace(
        labels: list[Any],
    ) -> tuple[dict[str, str | None], list[str]]:
        """The agent engine keys of the Agent Runtime spans in a trace, each with the
        agent name on its spans, if any, and the agent names on its other spans."""
        engines: dict[str, str | None] = {}
        names: dict[str, None] = {}
        for span_labels in labels:
            name = next(
                (
                    span_labels[label]
                    for label in AGENT_NAME_LABELS
                    if span_labels.get(label)
                ),
                None,
            )
            key = None
            if (
                span_labels.get(CLOUD_PLATFORM)
                == CloudPlatformValues.GCP_AGENT_ENGINE.value
            ):
                key = next(
                    (
                        key
                        for label in RESOURCE_ID_LABELS
                        if (key := agent_engine_key_of(span_labels.get(label, "")))
                    ),
                    None,
                )
            if key is not None:
                if engines.get(key) is None:
                    engines[key] = name
            elif name is not None:
                names[name] = None
        runtime_names = set(engines.values())
        return engines, [name for name in names if name not in runtime_names]

    @staticmethod
    def _trace_start(trace: trace_v1.Trace) -> datetime:
        """The start of the trace's root span, the key Cloud Trace orders a listing by;
        a child's clock may be skewed before it. A trace whose root is not in the
        response starts at its earliest span."""
        spans = [span for span in trace.spans if not span.parent_span_id] or list(
            trace.spans
        )
        return min(
            (span.start_time for span in spans),
            default=datetime.min.replace(tzinfo=timezone.utc),
        )

    def _list_traces(
        self,
        view: int,
        start_time: datetime,
        end_time: datetime,
        page_size: int,
        trace_filter: str = "",
    ) -> Iterator[trace_v1.Trace]:
        """Yields traces newest first. Cloud Trace rate-limits reads per project; when
        the limit is hit the read stops with an error saying so."""
        request = trace_v1.ListTracesRequest(
            project_id=self.project_id,
            view=view,
            start_time=start_time,
            end_time=end_time,
            page_size=page_size,
            filter=trace_filter,
            order_by="start desc",
        )
        try:
            yield from self.client.list_traces(request=request)
        except ResourceExhausted as e:
            raise CloudTraceQuotaExceededError(self.project_id) from e

    def _failed_check(self, reason: str, error: Exception) -> ConnectorCheckResult:
        self.logger.error(reason, exc_info=error)
        return ConnectorCheckResult(
            connection_check_outcome=ConnectorCheckOutcome.FAILED,
            failure_reason=f"Couldn't connect: {reason}",
        )


def _filter_value(value: str) -> str:
    """A label value as one Cloud Trace filter term: a name of letters, digits, `_`, `.`
    and `-`, not starting with `-`, as it is; any other quoted, with its quotes and
    backslashes escaped, so a name holding a space or a quote is matched whole."""
    if PLAIN_FILTER_VALUE.fullmatch(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
