"""What every sink target shares: the events it is handed and the API it implements.

EVERY EVENT IS SELF-DESCRIBING. A destination indexes events one at a time, so each
carries its type, a schema version, when it was observed and which source and config
produced it, alongside the record or outcome itself. The three builders below are the
whole event contract; a sink target only frames and delivers what it is given.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Protocol, Sequence

from arthur_client.api_bindings import DiscoverySourceConfigSpec
from arthur_common.models.agent_discovery_schemas import DiscoveryOutputRecord

from job_executors.discovery_scan import (
    DiscoveryScanOutcome,
    NonAgentRecord,
    RecordClass,
)

# Bumped when a field changes meaning or goes away; adding one does not.
EVENT_SCHEMA_VERSION = 1


def event_type(cls: RecordClass) -> str:
    """The event type a record of `cls` is sent as. The event holds the record under
    the class's own name, so `arthur.discovery.mcp_server` carries `mcp_server`."""
    return f"arthur.discovery.{cls.value}"


DISCOVERED_AGENT_EVENT = event_type(RecordClass.AGENT)
MCP_SERVER_EVENT = event_type(RecordClass.MCP_SERVER)
AGENT_FRAMEWORK_EVENT = event_type(RecordClass.AGENT_FRAMEWORK)
SCAN_OUTCOME_EVENT = "arthur.discovery.scan_outcome"

Event = dict[str, Any]


class SinkDeliveryError(Exception):
    """Events the destination did not take. The message carries no destination secret.

    A sink's error becomes the scan's, which is logged and sent on as its outcome event,
    and the scan loop scrubs only the *source's* credentials from it -- so a sink scrubs
    its own before raising.
    """

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class RefusedEvent:
    """One event the destination took the request for but would not keep.

    Final, as a `FailedDiscoveryRecord` is: the destination refused this event for what
    it holds -- a field its mapping cannot take, a pipeline that fails on it -- so a
    re-send is refused the same way, and the rest of the scan goes on without it.
    """

    # Where the event was in what `send` was handed.
    position: int
    # The destination's own name for the refusal, e.g. "document_parsing_exception".
    reason: str
    # Scrubbed of the destination's secrets by the sink that reports it.
    detail: str


class Sink(Protocol):
    """Delivers events to one destination. What a sink target implements.

    Built once when the engine starts and shared by every scan, so `send` must be safe
    to call from several scans' threads at once. Closed when the engine stops.
    """

    def send(self, events: Sequence[Event]) -> Sequence[RefusedEvent]:
        """Deliver every event, and return those the destination refused one by one.

        Raises `SinkDeliveryError` when a request itself fails: a refusal of the whole
        batch says nothing about any one event, and a destination that is down is the
        scan's failure, not its records'.
        """
        ...

    def secrets(self) -> tuple[str, ...]:
        """The destination's secrets, for the caller to scrub from its own logs."""
        ...

    def close(self) -> None: ...


def discovered_agent_event(
    record: DiscoveryOutputRecord,
    config: DiscoverySourceConfigSpec,
    source_name: str,
    observed_at: datetime,
) -> Event:
    """One discovered agent, as the destination receives it.

    `exclude_none` for the reason `GenAIEngineRecordSink` uses it: an optional column is
    absent when a source cannot supply it, so null would turn "this source does not see
    tools" into "this source saw no tools".
    """
    return {
        "event_type": DISCOVERED_AGENT_EVENT,
        "schema_version": EVENT_SCHEMA_VERSION,
        "observed_at": observed_at.isoformat(),
        "source": {
            "id": config.discovery_source_id,
            "name": source_name,
            "vendor": config.vendor,
            "config_name": config.name,
        },
        "agent": record.model_dump(mode="json", exclude_none=True),
    }


def non_agent_event(
    record: NonAgentRecord,
    config: DiscoverySourceConfigSpec,
    source_name: str,
    observed_at: datetime,
) -> Event:
    """One discovered MCP server, agent framework, or other thing that is not an agent.
    An event type per class, so a search for agents, or an alert on a new one, never
    counts one of these, and a destination can take a class it does not know yet
    without misreading it as one it does."""
    cls = record.RECORD_CLASS
    return {
        "event_type": event_type(cls),
        "schema_version": EVENT_SCHEMA_VERSION,
        "observed_at": observed_at.isoformat(),
        "source": {
            "id": config.discovery_source_id,
            "name": source_name,
            "vendor": config.vendor,
            "config_name": config.name,
        },
        cls.value: record.model_dump(mode="json", exclude_none=True),
    }


def scan_outcome_event(outcome: DiscoveryScanOutcome, source_name: str) -> Event:
    """How one scan ended, so a source that stops working is visible at the destination.

    The payload is the one already written to the log, error included: it was scrubbed
    of the source's credentials when it was recorded, and a delivery failure in it was
    scrubbed of the destination's by the sink that raised it.
    """
    observed_at = outcome.finished_at or datetime.now(timezone.utc)
    return {
        "event_type": SCAN_OUTCOME_EVENT,
        "schema_version": EVENT_SCHEMA_VERSION,
        "observed_at": observed_at.isoformat(),
        "source": {
            "id": outcome.discovery_source_id,
            "name": source_name,
            "vendor": outcome.vendor,
            "config_name": outcome.discovery_source_config_name,
        },
        "outcome": outcome.to_log_payload(),
    }
