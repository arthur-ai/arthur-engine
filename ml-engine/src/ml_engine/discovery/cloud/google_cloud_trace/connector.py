import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, ClassVar, Iterable, Iterator, Mapping, Optional, Sequence

import google.auth
from arthur_client.api_bindings import ConnectorType, DiscoverySourceConfigSpec
from arthur_common.models.agent_discovery_schemas import DiscoveredAgentRecord
from arthur_common.models.agent_governance_schemas import (
    AgentObservations,
    AgentTraceSource,
    CloudAgentCreationSource,
    RunsOn,
    SourceAddress,
)
from arthur_common.models.connectors import (
    GOOGLE_CONNECTOR_CREDENTIALS_FIELD,
    GOOGLE_CONNECTOR_PROJECT_ID_FIELD,
)
from google.api_core.exceptions import PermissionDenied
from google.auth.credentials import Credentials
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.auth.transport.requests import AuthorizedSession

from connectors.google_cloud_trace_connector import (
    GoogleCloudTraceConnector,
    TraceAgent,
)
from discovery.gcp_credentials import (
    SERVICE_ACCOUNT_KEY_FIELD,
    mark_refused_credential,
    service_account_credentials,
)
from discovery.gcp_projects import (
    WalkStopped,
    project_roster,
    project_scope_from,
    projects_under,
    session_getter,
)
from job_executors.discovery_scan import (
    DENIED_PERMISSION,
    DeniedScope,
    DiscoveryConfigurationError,
    RecordClass,
)
from tools.gcp_agent_engine import parse_agent_engine_key

VENDOR = "google_cloud_trace"
ALLOW_ADC_ENV_VAR = "ARTHUR_ENGINE_GOOGLE_CLOUD_TRACE_ALLOW_ADC"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
# Where an agent outside Agent Runtime is, since Cloud Trace is not regional
GLOBAL_LOCATION = "global"
# The traces of the last week are read when the scan asks for less
MIN_LOOKBACK = timedelta(days=7)

# (project id, credentials or None for ADC, logger) -> the project's trace connector
TraceConnectorFactory = Callable[
    [str, Optional[Credentials], logging.Logger],
    GoogleCloudTraceConnector,
]

# (parent, excluded folder numbers, credentials or None for ADC) -> the IDs of the
# active projects under an organization or folder
ProjectLister = Callable[[str, Sequence[str], Optional[Credentials]], Iterable[str]]


def list_projects_under(
    parent: str,
    exclude_folders: Sequence[str],
    credentials: Optional[Credentials],
) -> Iterable[str]:
    """Resource Manager's walk of one parent; see `discovery.gcp_projects`."""
    if credentials is None:
        try:
            credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
        except DefaultCredentialsError as e:
            raise DiscoveryConfigurationError(
                f"Google Cloud Trace source has no '{SERVICE_ACCOUNT_KEY_FIELD}', and "
                f"this engine has no Application Default Credentials to use instead: {e}",
            ) from None
    session = AuthorizedSession(credentials)  # type: ignore[no-untyped-call]
    return projects_under(session_getter(session), parent, exclude_folders)


class GoogleCloudTraceDiscoveryConnector:
    """Implements `job_executors.discovery_scan.DiscoverySourceConnector` and
    `ReportsDeniedScopes`.

    One record per agent with recent traces in each project. An Agent Runtime agent is
    reported by its agent engine key, which Vertex AI discovery also reports, so the two
    land on one task.
    """

    SENSITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset({SERVICE_ACCOUNT_KEY_FIELD})
    REPORTS: ClassVar[frozenset[RecordClass]] = frozenset({RecordClass.AGENT})

    def __init__(
        self,
        trace_connector: TraceConnectorFactory = GoogleCloudTraceConnector.for_project,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        project_lister: ProjectLister = list_projects_under,
    ) -> None:
        self._trace_connector = trace_connector
        self._clock = clock
        self._project_lister = project_lister
        self._denied: list[DeniedScope] = []

    def denied_scopes(self) -> Sequence[DeniedScope]:
        return tuple(self._denied)

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[DiscoveredAgentRecord]]:
        scope = project_scope_from(source_fields, source="Google Cloud Trace source")
        google_credentials = service_account_credentials(
            credentials,
            source="Google Cloud Trace source",
            allow_adc_env_var=ALLOW_ADC_ENV_VAR,
            scopes=[CLOUD_PLATFORM_SCOPE],
        )
        try:
            projects = dict(
                project_roster(
                    scope,
                    lambda parent: self._project_lister(
                        parent,
                        scope.exclude_folder_ids,
                        google_credentials,
                    ),
                ).projects,
            )
        except WalkStopped:
            return
        except RefreshError as e:
            mark_refused_credential(e)
            raise
        end_time = self._clock()
        start_time = end_time - max(timedelta(hours=lookback_hours), MIN_LOOKBACK)
        for project, listed in projects.items():
            connector = self._trace_connector(project, google_credentials, logger)
            try:
                agents = connector.list_agents(start_time, end_time)
            except RefreshError as e:
                mark_refused_credential(e)
                raise
            except PermissionDenied as e:
                if not listed:
                    setattr(e, "status_code", 403)
                    raise
                self._denied.append(
                    DeniedScope(f"projects/{project}", DENIED_PERMISSION),
                )
                logger.warning(
                    "projects/%s: not read (%s): %s",
                    project,
                    DENIED_PERMISSION,
                    e,
                )
                continue
            logger.info(
                "Google Cloud Trace scan found %s agent(s) in %s",
                len(agents),
                project,
            )
            if agents:
                yield [record_for(project, agent) for agent in agents]


def cloud_trace_source(project_id: str, locator: str) -> AgentTraceSource:
    """Where an agent's traces are read in Cloud Trace, with the source's key as the
    connector's credentials."""
    return AgentTraceSource(
        connector_type=ConnectorType.GOOGLE_CLOUD_TRACE.value,
        locator=locator,
        connector_fields={GOOGLE_CONNECTOR_PROJECT_ID_FIELD: project_id},
        secret_fields={GOOGLE_CONNECTOR_CREDENTIALS_FIELD: SERVICE_ACCOUNT_KEY_FIELD},
    )


def record_for(project_id: str, agent: TraceAgent) -> DiscoveredAgentRecord:
    """The agent's record. Its address holds the project and the locator a Google Cloud
    Trace connector reads the agent's traces by."""
    engine = parse_agent_engine_key(agent.locator)
    return DiscoveredAgentRecord(
        external_id=agent.locator if engine else f"{project_id}/{agent.locator}",
        name=agent.name,
        last_seen=agent.last_seen,
        runs_on=RunsOn.GCP,
        creation_source=CloudAgentCreationSource(
            vendor=VENDOR,
            address=SourceAddress(
                instance=project_id,
                scope=engine[1] if engine else GLOBAL_LOCATION,
                resource_id=agent.locator,
            ),
            observations=AgentObservations(service_names=agent.service_names),
            trace_source=cloud_trace_source(project_id, agent.locator),
        ),
    )
