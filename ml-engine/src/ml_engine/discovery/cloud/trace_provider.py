import logging
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Any, Callable, ClassVar, Iterator, Mapping, Optional, Sequence

from arthur_client.api_bindings import ConnectorType, DiscoverySourceConfigSpec
from arthur_common.models.agent_discovery_schemas import DiscoveredAgentRecord
from arthur_common.models.agent_governance_schemas import (
    AgentObservations,
    AgentTraceSource,
    CloudAgentCreationSource,
    RunsOn,
    SourceAddress,
)

from connectors.trace_provider_connector import TraceAgent, TraceProviderConnector
from job_executors.discovery_scan import RecordClass

# The traces of the last week are read when the scan asks for less
MIN_LOOKBACK = timedelta(days=7)


class TraceProviderDiscoveryConnector(ABC):
    """Discovers agents from a trace provider's traces."""

    REPORTS: ClassVar[frozenset[RecordClass]] = frozenset({RecordClass.AGENT})
    # The source's name, as logs and errors say it
    display_name: ClassVar[str]
    vendor: ClassVar[str]
    connector_type: ClassVar[ConnectorType]
    runs_on: ClassVar[Optional[RunsOn]] = None
    # Connector field -> the source credential field that fills it
    secret_fields: ClassVar[dict[str, str]]

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock

    @abstractmethod
    def _create_scope_connectors(
        self,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[tuple[str, TraceProviderConnector[Any]]]:
        """Yields each scope with its trace connector."""

    @classmethod
    @abstractmethod
    def build_connector_fields(cls, scope: str) -> dict[str, str]:
        """Returns the trace connector's non-secret fields for `scope`."""

    @abstractmethod
    def _build_address(self, scope: str, agent: TraceAgent) -> SourceAddress:
        """Returns the agent's source address."""

    def _build_external_id(self, scope: str, agent: TraceAgent) -> str:
        return f"{scope}/{agent.locator}"

    def _list_agents(
        self,
        scope: str,
        connector: TraceProviderConnector[Any],
        start_time: datetime,
        end_time: datetime,
        logger: logging.Logger,
    ) -> Optional[list[TraceAgent]]:
        """Lists the scope's agents, or returns None to skip the scope."""
        return connector.list_agents(start_time, end_time)

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[DiscoveredAgentRecord]]:
        end_time = self._clock()
        start_time = end_time - max(timedelta(hours=lookback_hours), MIN_LOOKBACK)
        for scope, connector in self._create_scope_connectors(
            credentials,
            source_fields,
            logger,
        ):
            agents = self._list_agents(scope, connector, start_time, end_time, logger)
            if agents is None:
                continue
            logger.info(
                "%s scan found %s agent(s) in %s",
                self.display_name,
                len(agents),
                scope,
            )
            if agents:
                yield [self.build_agent_record(scope, agent) for agent in agents]

    @classmethod
    def build_trace_source(cls, scope: str, locator: str) -> AgentTraceSource:
        """Builds the trace source onboarding reads the agent's traces through."""
        return AgentTraceSource(
            connector_type=cls.connector_type.value,
            locator=locator,
            connector_fields=cls.build_connector_fields(scope),
            secret_fields=dict(cls.secret_fields),
        )

    def build_agent_record(
        self,
        scope: str,
        agent: TraceAgent,
    ) -> DiscoveredAgentRecord:
        """Builds the agent's discovered record."""
        return DiscoveredAgentRecord(
            external_id=self._build_external_id(scope, agent),
            name=agent.name,
            last_seen=agent.last_seen,
            runs_on=self.runs_on,
            creation_source=CloudAgentCreationSource(
                vendor=self.vendor,
                address=self._build_address(scope, agent),
                observations=AgentObservations(service_names=agent.service_names),
                trace_source=self.build_trace_source(scope, agent.locator),
            ),
        )
