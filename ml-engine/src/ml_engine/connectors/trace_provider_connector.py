from abc import abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from logging import Logger
from typing import Any, Generic, Iterator, TypeVar

import pandas as pd
from arthur_client.api_bindings import (
    AvailableDataset,
    ConnectorCheckOutcome,
    ConnectorCheckResult,
    DataResultFilter,
    Dataset,
    DatasetLocator,
    DatasetLocatorField,
    PutAvailableDataset,
    PutAvailableDatasets,
)
from arthur_common.models.connectors import ConnectorPaginationOptions
from arthur_common.tools.trace_builder import ProviderSpan, TraceBuilder

from connectors.connector import Connector

LIST_DATASETS_LOOKBACK = timedelta(days=7)

# A trace as the provider's API returns it
ProviderTrace = TypeVar("ProviderTrace")


@dataclass
class TraceAgent:
    """An agent found in a trace provider."""

    locator: str
    name: str
    last_seen: datetime
    service_names: list[str] = field(default_factory=list)


class TraceProviderConnector(Connector, Generic[ProviderTrace]):
    """Reads an agent's traces from a trace provider."""

    # The provider's name, as messages and logs say it
    provider_name: str
    # How many traces one listing request asks the provider for
    read_page_size: int
    agent_name: str | None
    logger: Logger
    trace_builder: TraceBuilder

    @property
    @abstractmethod
    def scope_description(self) -> str:
        """Names where the traces are read from, for messages."""

    @abstractmethod
    def _list_agent_traces(
        self,
        start_time: datetime,
        end_time: datetime,
        page_size: int,
        agent_name: str | None = None,
    ) -> Iterator[ProviderTrace]:
        """Yields the agent's traces newest first, or every agent's when none is given."""

    @abstractmethod
    def _map_trace(self, trace: ProviderTrace) -> list[ProviderSpan]:
        """Maps a trace's spans to provider spans."""

    @abstractmethod
    def list_agents(self, start_time: datetime, end_time: datetime) -> list[TraceAgent]:
        """Lists the agents with traces in the window."""

    @abstractmethod
    def _check_access(self, end_time: datetime) -> None:
        """Raises if the credentials can't read traces."""

    @abstractmethod
    def _describe_access_failure(self, error: Exception) -> str:
        """Returns the connection test's failure message for `error`."""

    def fill_content(self, spans: list[ProviderSpan]) -> None:
        """Fills in prompts and responses stored outside the spans."""

    def list_content_problems(self) -> list[str]:
        """Returns why prompts or responses couldn't be read."""
        return []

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
                f"Dataset {dataset.id} has no dataset locator, cannot read from "
                f"{self.provider_name}.",
            )
        locator_fields = {f.key: f.value for f in dataset.dataset_locator.fields}
        agent_name = locator_fields[self.provider_project_field]

        skip = 0
        limit = None
        if pagination_options:
            page, page_size = pagination_options.page_params
            skip = (page - 1) * page_size
            limit = page_size

        traces = self._list_agent_traces(
            start_time=start_time,
            end_time=end_time,
            page_size=self.read_page_size,
            agent_name=agent_name,
        )
        spans = []
        read_count = 0
        for index, trace in enumerate(traces):
            if index < skip:
                continue
            spans += self._map_trace(trace)
            read_count += 1
            if limit is not None and read_count >= limit:
                break

        self.fill_content(spans)
        self.logger.info(
            f"Read {read_count} traces of agent {agent_name} from {self.provider_name}",
        )
        return self.trace_builder.build_trace_rows(spans)

    def test_connection(self) -> ConnectorCheckResult:
        end_time = datetime.now(timezone.utc)
        try:
            self._check_access(end_time)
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
        except Exception as e:
            return self._build_failed_check(self._describe_access_failure(e), e)
        if self.agent_name and trace is None:
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason=(
                    f"No agent named {self.agent_name} found in "
                    f"{self.scope_description} in the last 7 days."
                ),
            )
        if trace is not None:
            self.fill_content(self._map_trace(trace))
        problems = self.list_content_problems()
        if problems:
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason=" ".join(problems),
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
                                key=self.provider_project_field,
                                value=agent.locator,
                            ),
                        ],
                    ),
                )
                for agent in agents
            ],
        )

    def extract_image(self, image_uri: str) -> str:
        return image_uri

    def _build_failed_check(
        self,
        reason: str,
        error: Exception,
    ) -> ConnectorCheckResult:
        self.logger.error(reason, exc_info=error)
        return ConnectorCheckResult(
            connection_check_outcome=ConnectorCheckOutcome.FAILED,
            failure_reason=f"Couldn't connect: {reason}",
        )
