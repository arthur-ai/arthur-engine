import logging
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    ClassVar,
    Iterable,
    Iterator,
    Mapping,
    Optional,
    Sequence,
)

import google.auth
from arthur_client.api_bindings import ConnectorType
from arthur_common.models.agent_governance_schemas import (
    AgentTraceSource,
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

from connectors.google_cloud_trace_connector import GoogleCloudTraceConnector
from connectors.trace_provider_connector import TraceAgent, TraceProviderConnector
from discovery.cloud.trace_provider import TraceProviderDiscoveryConnector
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
)
from tools.gcp_agent_engine import parse_agent_engine_key

VENDOR = "google_cloud_trace"
ALLOW_ADC_ENV_VAR = "ARTHUR_ENGINE_GOOGLE_CLOUD_TRACE_ALLOW_ADC"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
# Where an agent outside Agent Runtime is, since Cloud Trace is not regional
GLOBAL_LOCATION = "global"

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


class GoogleCloudTraceDiscoveryConnector(TraceProviderDiscoveryConnector):
    """Implements `job_executors.discovery_scan.DiscoverySourceConnector` and
    `ReportsDeniedScopes`.

    One record per agent with recent traces in each project. An Agent Runtime agent is
    reported by its agent engine key, which Vertex AI discovery also reports, so the two
    land on one task.
    """

    SENSITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset({SERVICE_ACCOUNT_KEY_FIELD})
    display_name = "Google Cloud Trace"
    vendor = VENDOR
    connector_type = ConnectorType.GOOGLE_CLOUD_TRACE
    runs_on = RunsOn.GCP
    secret_fields = {GOOGLE_CONNECTOR_CREDENTIALS_FIELD: SERVICE_ACCOUNT_KEY_FIELD}

    def __init__(
        self,
        trace_connector: TraceConnectorFactory = GoogleCloudTraceConnector.for_project,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        project_lister: ProjectLister = list_projects_under,
    ) -> None:
        super().__init__(clock)
        self._trace_connector = trace_connector
        self._project_lister = project_lister
        self._denied: list[DeniedScope] = []
        # Whether each project was found under a parent folder or org rather than named in the source
        self._listed: dict[str, bool] = {}

    def denied_scopes(self) -> Sequence[DeniedScope]:
        return tuple(self._denied)

    def _create_scope_connectors(
        self,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[tuple[str, TraceProviderConnector[Any]]]:
        scope = project_scope_from(source_fields, source="Google Cloud Trace source")
        google_credentials = service_account_credentials(
            credentials,
            source="Google Cloud Trace source",
            allow_adc_env_var=ALLOW_ADC_ENV_VAR,
            scopes=[CLOUD_PLATFORM_SCOPE],
        )
        try:
            self._listed = dict(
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
        for project in self._listed:
            yield project, self._trace_connector(project, google_credentials, logger)

    def _list_agents(
        self,
        scope: str,
        connector: TraceProviderConnector[Any],
        start_time: datetime,
        end_time: datetime,
        logger: logging.Logger,
    ) -> Optional[list[TraceAgent]]:
        try:
            return connector.list_agents(start_time, end_time)
        except RefreshError as e:
            mark_refused_credential(e)
            raise
        except PermissionDenied as e:
            if not self._listed.get(scope):
                setattr(e, "status_code", 403)
                raise
            self._denied.append(DeniedScope(f"projects/{scope}", DENIED_PERMISSION))
            logger.warning(
                "projects/%s: not read (%s): %s",
                scope,
                DENIED_PERMISSION,
                e,
            )
            return None

    @classmethod
    def build_connector_fields(cls, scope: str) -> dict[str, str]:
        return {GOOGLE_CONNECTOR_PROJECT_ID_FIELD: scope}

    def _build_external_id(self, scope: str, agent: TraceAgent) -> str:
        # An Agent Runtime agent's engine key already holds its project
        if parse_agent_engine_key(agent.locator):
            return agent.locator
        return f"{scope}/{agent.locator}"

    def _build_address(self, scope: str, agent: TraceAgent) -> SourceAddress:
        engine = parse_agent_engine_key(agent.locator)
        return SourceAddress(
            instance=scope,
            scope=engine[1] if engine else GLOBAL_LOCATION,
            resource_id=agent.locator,
        )


def cloud_trace_source(project_id: str, locator: str) -> AgentTraceSource:
    """Where an agent's traces are read in Cloud Trace, with the source's key as the
    connector's credentials."""
    return GoogleCloudTraceDiscoveryConnector.build_trace_source(project_id, locator)
