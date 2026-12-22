from datetime import datetime, timedelta, timezone
from logging import Logger
from typing import Any, Iterator

import requests
from arthur_client.api_bindings import ConnectorSpec
from arthur_common.models.connectors import (
    CLOUDFLARE_CONNECTOR_ACCOUNT_ID_FIELD,
    CLOUDFLARE_CONNECTOR_API_TOKEN_FIELD,
    TRACE_PROVIDER_AGENT_NAME_FIELD,
)
from arthur_common.tools.trace_builder import ProviderSpan, TraceBuilder

from connectors.trace_provider_connector import TraceAgent, TraceProviderConnector
from tools.time_utils import convert_from_epoch_ms, convert_to_epoch_ms

CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
RETENTION = timedelta(days=7)  # Cloudflare keeps agent traces for seven days
TRACES_PAGE_SIZE = 50
EVENTS_PAGE_SIZE = 100
REQUEST_TIMEOUT_SECONDS = 30
TEST_CONNECTION_LOOKBACK = timedelta(hours=1)

# A trace summary as Cloudflare's Agent Traces API lists it
CloudflareTrace = dict[str, Any]


class CloudflareRateLimitedError(Exception):
    def __init__(self, account_id: str) -> None:
        super().__init__(
            f"Cloudflare rate-limited reads of agent traces for account {account_id}. "
            "Retry later.",
        )


class CloudflareAgentsConnector(TraceProviderConnector[CloudflareTrace]):
    """Reads an agent's traces from Cloudflare's Agent Traces API."""

    provider_project_field = TRACE_PROVIDER_AGENT_NAME_FIELD
    provider_name = "Cloudflare"
    read_page_size = TRACES_PAGE_SIZE

    def __init__(self, connector_config: ConnectorSpec, logger: Logger):
        connector_fields = {f.key: f.value for f in connector_config.fields}
        self._setup(
            connector_fields[CLOUDFLARE_CONNECTOR_ACCOUNT_ID_FIELD],
            connector_fields[CLOUDFLARE_CONNECTOR_API_TOKEN_FIELD],
            connector_fields.get(TRACE_PROVIDER_AGENT_NAME_FIELD),
            logger,
        )

    @classmethod
    def create_connector_for_account(
        cls,
        account_id: str,
        api_token: str,
        logger: Logger,
    ) -> "CloudflareAgentsConnector":
        """Builds a connector that reads every agent in an account."""
        connector = cls.__new__(cls)
        connector._setup(account_id, api_token, None, logger)
        return connector

    def _setup(
        self,
        account_id: str,
        api_token: str,
        agent_name: str | None,
        logger: Logger,
    ) -> None:
        self.account_id = account_id
        self.agent_name = agent_name
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {api_token}"
        self.trace_builder = TraceBuilder()
        self.logger = logger

    @property
    def scope_description(self) -> str:
        return f"Cloudflare account {self.account_id}"

    def _check_access(self, end_time: datetime) -> None:
        self._get(
            "traces",
            {
                "from": convert_to_epoch_ms(end_time - TEST_CONNECTION_LOOKBACK),
                "to": convert_to_epoch_ms(end_time),
                "per_page": 1,
            },
        )

    def _describe_access_failure(self, error: Exception) -> str:
        status = getattr(getattr(error, "response", None), "status_code", None)
        if status in (401, 403):
            return (
                f"Could not read agent traces in Cloudflare account {self.account_id}. "
                "The API token needs the Observability Read permission for the "
                f"account. Error: {error}"
            )
        return (
            f"Could not read agent traces in Cloudflare account {self.account_id}. "
            f"Error: {error}"
        )

    def list_agents(self, start_time: datetime, end_time: datetime) -> list[TraceAgent]:
        """Lists the agents with traces in the window."""
        agents: dict[str, TraceAgent] = {}
        for trace in self._list_agent_traces(start_time, end_time, TRACES_PAGE_SIZE):
            # Listed newest first, so the first trace of an agent is its latest
            for name in trace.get("agents") or []:
                if name not in agents:
                    agents[name] = TraceAgent(
                        locator=name,
                        name=name,
                        last_seen=convert_from_epoch_ms(
                            trace.get("lastActivityMs") or trace["traceStartMs"],
                        ),
                    )
        return sorted(agents.values(), key=lambda agent: agent.locator)

    def _list_agent_traces(
        self,
        start_time: datetime,
        end_time: datetime,
        page_size: int,
        agent_name: str | None = None,
    ) -> Iterator[CloudflareTrace]:
        params: dict[str, Any] = {
            "from": convert_to_epoch_ms(max(start_time, end_time - RETENTION)),
            "to": convert_to_epoch_ms(end_time),
            "per_page": page_size,
        }
        if agent_name is not None:
            params["agent"] = agent_name
        yield from self._iterate_pages("traces", params)

    def _map_trace(self, trace: CloudflareTrace) -> list[ProviderSpan]:
        events = self._iterate_pages(
            f"traces/{trace['traceId']}/events",
            {"per_page": EVENTS_PAGE_SIZE},
        )
        return [
            self.map_span(event)
            for event in events
            if (event.get("$metadata") or {}).get("spanId")
        ]

    @staticmethod
    def map_span(event: dict[str, Any]) -> ProviderSpan:
        """Maps a Cloudflare span event to a provider span."""
        metadata = event["$metadata"]
        source = event.get("source")
        attributes = (
            source.get("attributes", source) if isinstance(source, dict) else {}
        )
        is_error = str(metadata.get("spanStatus") or "").lower() == "error" or bool(
            metadata.get("error"),
        )
        return ProviderSpan(
            trace_id=metadata["traceId"],
            span_id=metadata["spanId"],
            parent_span_id=metadata.get("parentSpanId") or None,
            name=metadata.get("spanName") or None,
            start_time=parse_span_time(metadata, "startTimeNs", "startTime"),
            end_time=parse_span_time(metadata, "endTimeNs", "endTime"),
            status_code="Error" if is_error else "Unset",
            attributes=dict(attributes),
        )

    def _iterate_pages(
        self,
        path: str,
        params: dict[str, Any],
    ) -> Iterator[dict[str, Any]]:
        """Yields every item of a listing, following its cursor."""
        params = dict(params)
        while True:
            body = self._get(path, params)
            yield from body.get("result") or []
            cursor = ((body.get("result_info") or {}).get("cursors") or {}).get("after")
            if not cursor:
                return
            params["cursor"] = cursor

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        response = self.session.get(
            f"{CLOUDFLARE_API}/accounts/{self.account_id}/observability/agents/{path}",
            params=params,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 429:
            raise CloudflareRateLimitedError(self.account_id)
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        if body.get("success") is False:
            messages = "; ".join(e.get("message", "") for e in body.get("errors", []))
            raise ValueError(f"Cloudflare returned an error: {messages}")
        return body


def parse_span_time(metadata: dict[str, Any], ns_key: str, ms_key: str) -> datetime:
    """Converts a span time, preferring nanoseconds."""
    if metadata.get(ns_key):
        return datetime.fromtimestamp(int(metadata[ns_key]) / 1e9, tz=timezone.utc)
    return convert_from_epoch_ms(metadata[ms_key])
