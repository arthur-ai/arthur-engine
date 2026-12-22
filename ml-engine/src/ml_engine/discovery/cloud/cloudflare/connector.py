import logging
from datetime import datetime, timezone
from typing import Any, Callable, ClassVar, Iterator, Mapping, Optional

from arthur_client.api_bindings import ConnectorType
from arthur_common.models.agent_governance_schemas import RunsOn, SourceAddress
from arthur_common.models.connectors import (
    CLOUDFLARE_CONNECTOR_ACCOUNT_ID_FIELD,
    CLOUDFLARE_CONNECTOR_API_TOKEN_FIELD,
)

from connectors.cloudflare_agents_connector import CloudflareAgentsConnector
from connectors.trace_provider_connector import TraceAgent, TraceProviderConnector
from discovery.cloud.trace_provider import TraceProviderDiscoveryConnector
from job_executors.discovery_scan import DiscoveryConfigurationError

VENDOR = "cloudflare"
# Cloudflare runs agents at the edge, not in a region
GLOBAL_SCOPE = "global"
ACCOUNT_ID_FIELD = "account_id"
API_TOKEN_FIELD = "api_token"

# (account id, API token, logger) -> the account's trace connector
TraceConnectorFactory = Callable[
    [str, str, logging.Logger],
    CloudflareAgentsConnector,
]


class CloudflareDiscoveryConnector(TraceProviderDiscoveryConnector):
    """Discovers agents from a Cloudflare account's agent traces."""

    SENSITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset({API_TOKEN_FIELD})
    display_name = "Cloudflare"
    vendor = VENDOR
    connector_type = ConnectorType.CLOUDFLARE_AGENTS
    runs_on = RunsOn.CLOUDFLARE
    secret_fields = {CLOUDFLARE_CONNECTOR_API_TOKEN_FIELD: API_TOKEN_FIELD}

    def __init__(
        self,
        trace_connector: TraceConnectorFactory = CloudflareAgentsConnector.create_connector_for_account,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        super().__init__(clock)
        self._trace_connector = trace_connector

    def _create_scope_connectors(
        self,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[tuple[str, TraceProviderConnector[Any]]]:
        account_id = (source_fields.get(ACCOUNT_ID_FIELD) or "").strip()
        api_token = credentials.get(API_TOKEN_FIELD)
        if not account_id or not api_token:
            raise DiscoveryConfigurationError(
                f"Cloudflare source needs '{ACCOUNT_ID_FIELD}' and '{API_TOKEN_FIELD}'.",
            )
        yield account_id, self._trace_connector(account_id, api_token, logger)

    @classmethod
    def build_connector_fields(cls, scope: str) -> dict[str, str]:
        return {CLOUDFLARE_CONNECTOR_ACCOUNT_ID_FIELD: scope}

    def _build_address(self, scope: str, agent: TraceAgent) -> SourceAddress:
        return SourceAddress(
            instance=scope,
            scope=GLOBAL_SCOPE,
            resource_id=agent.locator,
        )
