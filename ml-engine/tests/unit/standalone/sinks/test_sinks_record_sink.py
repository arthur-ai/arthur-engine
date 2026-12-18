"""The events every target is handed, and the record sink that sends them, through the
shared scan loop."""

import logging
from datetime import datetime, timezone
from typing import Any, Iterator, Optional, Sequence, get_args

import pytest
from arthur_client.api_bindings import DiscoverySourceConfigSpec
from arthur_common.models.agent_discovery_schemas import DiscoveryOutputRecord
from arthur_common.models.agent_governance_schemas import (
    AgentObservations,
    EndpointAgentCreationSource,
    SourceAddress,
)

from job_executors.discovery_scan import (
    AgentFrameworkRecord,
    CorroboratingRecord,
    DeviceCoverage,
    DiscoveryErrorCode,
    DiscoveryScanOutcome,
    FailedDiscoveryRecord,
    McpServerDetection,
    McpServerRecord,
    RecordClass,
    UnreadableDevice,
    run_source_scan,
)
from standalone.sinks import Destination
from standalone.sinks.common import (
    AGENT_FRAMEWORK_EVENT,
    DISCOVERED_AGENT_EVENT,
    EVENT_SCHEMA_VERSION,
    MCP_SERVER_EVENT,
    SCAN_OUTCOME_EVENT,
    RefusedEvent,
    SinkDeliveryError,
    scan_outcome_event,
)
from standalone.sinks.record_sink import StandaloneRecordSink

LOG = logging.getLogger("sinks-record-sink-test")
TOKEN = "hec-t0ken-value-0002"
OBSERVED_AT = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)
SOURCE_ID = "11111111-1111-1111-1111-111111111111"


def config() -> DiscoverySourceConfigSpec:
    return DiscoverySourceConfigSpec(
        discovery_source_id=SOURCE_ID,
        name="all-macs",
        vendor="jamf_pro",
        query="",
        query_language="none",
        lookback_window_seconds=86400,
    )


def record(external_id: str) -> DiscoveryOutputRecord:
    return DiscoveryOutputRecord(
        external_id=external_id,
        name=f"agent-{external_id}",
        last_seen=datetime(2026, 10, 7, 11, 0, tzinfo=timezone.utc),
    )


def outcome(**overrides: Any) -> DiscoveryScanOutcome:
    fields: dict[str, Any] = {
        "discovery_source_config_id": "cfg",
        "discovery_source_config_name": "all-macs",
        "discovery_source_id": SOURCE_ID,
        "vendor": "jamf_pro",
        "job_id": "local",
        "scan_id": None,
        "lookback_hours": 24,
    }
    return DiscoveryScanOutcome(**{**fields, **overrides})


class RecordingSink:
    """Implements `Sink`, failing the send at the given index, or refusing the given
    events one by one, if asked."""

    def __init__(
        self,
        fail_on_call: Optional[int] = None,
        refuse: Sequence[RefusedEvent] = (),
    ) -> None:
        self.sent: list[list[dict[str, Any]]] = []
        self._fail_on_call = fail_on_call
        self._refuse = refuse

    def send(self, events: Sequence[dict[str, Any]]) -> Sequence[RefusedEvent]:
        if self._fail_on_call == len(self.sent):
            raise SinkDeliveryError(f"refused (Splunk {TOKEN})")
        self.sent.append(list(events))
        return self._refuse

    def secrets(self) -> tuple[str, ...]:
        return (TOKEN,)

    def close(self) -> None:
        pass


def test_every_target_builds_its_own_sink() -> None:
    """Each entry in the list of targets owns how its sink is made."""
    union = get_args(Destination)[0]
    for target in get_args(union):
        assert "build_sink" in vars(target), target.__name__


def test_the_record_sink_sends_one_event_per_record() -> None:
    sink = RecordingSink()
    record_sink = StandaloneRecordSink(sink, "corp-macs", clock=lambda: OBSERVED_AT)

    result = record_sink.publish("", "", config(), [record("a"), record("b")])

    assert result.accepted == 2 and not result.failed
    (events,) = sink.sent
    assert [e["agent"]["external_id"] for e in events] == ["a", "b"]
    assert events[0]["event_type"] == DISCOVERED_AGENT_EVENT
    assert events[0]["schema_version"] == EVENT_SCHEMA_VERSION
    assert events[0]["observed_at"] == OBSERVED_AT.isoformat()
    assert events[0]["source"] == {
        "id": SOURCE_ID,
        "name": "corp-macs",
        "vendor": "jamf_pro",
        "config_name": "all-macs",
    }


def test_unset_record_columns_are_left_out_rather_than_sent_as_null() -> None:
    sink = RecordingSink()

    StandaloneRecordSink(sink, "s").publish("", "", config(), [record("a")])

    agent = sink.sent[0][0]["agent"]
    assert "tools" not in agent and "llm_models" not in agent


def test_an_event_the_destination_refuses_is_a_failed_record() -> None:
    """Reported by the agent it was, and the batch's other records still count."""
    sink = RecordingSink(
        refuse=[RefusedEvent(1, "document_parsing_exception", "field [agent.name]")],
    )

    result = StandaloneRecordSink(sink, "s").publish(
        "",
        "",
        config(),
        [record("a"), record("b"), record("c")],
    )

    assert result.accepted == 2
    assert result.failed == (
        FailedDiscoveryRecord(
            external_id="b",
            reason="document_parsing_exception",
            detail="field [agent.name]",
        ),
    )


def test_a_refused_record_does_not_stop_the_scan() -> None:
    """End to end through the shared scan loop: the refusal is on the outcome, the
    batches after it are still sent, and the scan succeeds."""
    scanned = outcome()
    sink = RecordingSink(refuse=[RefusedEvent(0, "document_parsing_exception", "x")])

    run_source_scan(
        config=config(),
        lookback_hours=24,
        workspace_id="",
        data_plane_id="",
        outcome=scanned,
        connector=TwoBatchConnector(),
        sink=StandaloneRecordSink(sink, "corp-macs"),
        logger=LOG,
        credentials={},
        source_fields={},
    )

    assert len(sink.sent) == 2
    assert scanned.error_code is None
    assert [f.external_id for f in scanned.failed_records] == ["a", "c"]
    assert scanned.records_published == 1


def test_an_empty_batch_sends_nothing() -> None:
    sink = RecordingSink()

    result = StandaloneRecordSink(sink, "s").publish("", "", config(), [])

    assert result.accepted == 0 and sink.sent == []


def test_a_corroboration_is_not_sent_as_an_agent_of_its_own() -> None:
    """A standalone destination has no task to join it to, and an event per record
    would report the agent once for each piece of its evidence."""
    corroboration = CorroboratingRecord(
        corroborates="a",
        external_id="a:binaries:~/.local/bin/a",
        name="agent-a",
        last_seen=datetime(2026, 10, 7, 11, 0, tzinfo=timezone.utc),
        creation_source=EndpointAgentCreationSource(
            vendor="jamf_pro",
            address=SourceAddress(instance="m1", resource_id="~/.local/bin/a"),
            observations=AgentObservations(),
        ),
    )
    sink = RecordingSink()

    result = StandaloneRecordSink(sink, "s").publish(
        "",
        "",
        config(),
        [record("a"), corroboration],
    )

    assert result.accepted == 1
    assert [e["agent"]["external_id"] for e in sink.sent[0]] == ["a"]


def test_a_refusal_names_the_agent_it_was_sent_for_around_a_corroboration() -> None:
    """A refusal's position is into the events sent, which leave the corroboration out,
    so the event at position 1 is agent "b" -- not the record at position 1 of the
    batch, which is the corroboration."""
    corroboration = CorroboratingRecord(
        corroborates="a",
        external_id="a:binaries:~/.local/bin/a",
        name="agent-a",
        last_seen=datetime(2026, 10, 7, 11, 0, tzinfo=timezone.utc),
        creation_source=EndpointAgentCreationSource(
            vendor="jamf_pro",
            address=SourceAddress(instance="m1", resource_id="~/.local/bin/a"),
            observations=AgentObservations(),
        ),
    )
    sink = RecordingSink(
        refuse=[RefusedEvent(1, "document_parsing_exception", "field [agent.name]")],
    )

    result = StandaloneRecordSink(sink, "s").publish(
        "",
        "",
        config(),
        [record("a"), corroboration, record("b")],
    )

    assert [f.external_id for f in result.failed] == ["b"]
    assert result.accepted == 1


def test_the_outcome_event_carries_the_logged_payload() -> None:
    finished = outcome(finished_at=OBSERVED_AT, records_published=3)

    emitted = scan_outcome_event(finished, "corp-macs")

    assert emitted["event_type"] == SCAN_OUTCOME_EVENT
    assert emitted["observed_at"] == OBSERVED_AT.isoformat()
    assert emitted["source"]["name"] == "corp-macs"
    assert emitted["outcome"] == finished.to_log_payload()


def test_the_outcome_event_lists_each_unreadable_device() -> None:
    """A machine the scan could not see reaches the destination by identity and reason,
    so it can be alerted on there as a finding."""
    coverage = DeviceCoverage(devices_read=2, devices_in_scope=2, devices_decoded=1)
    coverage.count_unreadable(
        "never-reported",
        UnreadableDevice(
            device_key="i-00000000000000001",
            name="build-1",
            location="123456789012/us-east-1",
            reason="never-reported",
            last_reported=None,
        ),
    )
    finished = outcome(finished_at=OBSERVED_AT, device_coverage=coverage)

    emitted = scan_outcome_event(finished, "corp-ec2")

    assert emitted["outcome"]["device_coverage"]["unreadable_devices"] == [
        {
            "device_key": "i-00000000000000001",
            "name": "build-1",
            "location": "123456789012/us-east-1",
            "reason": "never-reported",
            "last_reported": None,
        },
    ]
    assert emitted["outcome"]["device_coverage"]["unreadable_devices_truncated"] == 0
    assert emitted["outcome"]["device_coverage"]["devices_unreadable"] == 1


class TwoBatchConnector:
    def scan(self, *args: Any) -> Iterator[list[DiscoveryOutputRecord]]:
        yield [record("a"), record("b")]
        yield [record("c")]


def test_a_failed_delivery_fails_the_scan_as_a_publication_failure() -> None:
    """End to end through the shared scan loop: the first batch counts, the run fails
    with the publication code, and the destination's token is not in its error."""
    scanned = outcome()

    with pytest.raises(SinkDeliveryError):
        run_source_scan(
            config=config(),
            lookback_hours=24,
            workspace_id="",
            data_plane_id="",
            outcome=scanned,
            connector=TwoBatchConnector(),
            sink=StandaloneRecordSink(RecordingSink(fail_on_call=1), "corp-macs"),
            logger=LOG,
            credentials={},
            source_fields={},
        )

    assert scanned.records_published == 2
    assert scanned.error_code == DiscoveryErrorCode.PUBLICATION_FAILED
    assert scanned.error is not None and TOKEN not in scanned.error


def server(name: str) -> McpServerRecord:
    return McpServerRecord(
        external_id=f"litellm:gw:mcp_server:{name}",
        name=name,
        last_seen=datetime(2026, 10, 7, 11, 0, tzinfo=timezone.utc),
        detection=McpServerDetection.CALLED,
        used_by=["a"],
    )


def test_an_mcp_server_is_sent_as_its_own_event_type_and_counted_apart() -> None:
    """A destination alerting on a new agent must never see a server among them, and
    the count of agents must not grow with the servers they call."""
    sink = RecordingSink()

    result = StandaloneRecordSink(sink, "gw", clock=lambda: OBSERVED_AT).publish(
        "",
        "",
        config(),
        [record("a"), server("github"), record("b")],
    )

    assert (
        result.accepted,
        result.delivered.get(RecordClass.MCP_SERVER, 0),
        len(result.failed),
    ) == (2, 1, 0)
    agent_a, github, agent_b = sink.sent[0]
    assert [agent_a["event_type"], agent_b["event_type"]] == [
        DISCOVERED_AGENT_EVENT
    ] * 2
    assert github["event_type"] == MCP_SERVER_EVENT
    assert "agent" not in github
    assert github["mcp_server"] == {
        "external_id": "litellm:gw:mcp_server:github",
        "name": "github",
        "last_seen": "2026-10-07T11:00:00Z",
        "detection": "called",
        "used_by": ["a"],
    }
    assert github["source"] == agent_a["source"]


def test_a_refused_mcp_server_is_a_failed_record_and_not_a_delivered_one() -> None:
    sink = RecordingSink(
        refuse=[RefusedEvent(1, "document_parsing_exception", "field [mcp_server]")],
    )

    result = StandaloneRecordSink(sink, "gw").publish(
        "",
        "",
        config(),
        [record("a"), server("github"), server("jira")],
    )

    assert (result.accepted, result.delivered.get(RecordClass.MCP_SERVER, 0)) == (1, 1)
    assert [f.external_id for f in result.failed] == ["litellm:gw:mcp_server:github"]


def framework(name: str) -> AgentFrameworkRecord:
    return AgentFrameworkRecord(
        external_id=f"m1:{name}",
        name=name,
        last_seen=datetime(2026, 10, 7, 11, 0, tzinfo=timezone.utc),
        creation_source=EndpointAgentCreationSource(
            vendor="jamf_pro",
            address=SourceAddress(
                instance="m1",
                resource_kind="pip",
                resource_id=name,
            ),
            observations=AgentObservations(
                install_path="/Users/n/proj/.venv/lib/python3.12/site-packages",
                version="1.4.7",
            ),
        ),
    )


def test_an_agent_framework_is_sent_as_its_own_event_type_and_counted_apart() -> None:
    """Under its class's own name, with the evidence an agent's event carries."""
    sink = RecordingSink()

    result = StandaloneRecordSink(sink, "macs", clock=lambda: OBSERVED_AT).publish(
        "",
        "",
        config(),
        [record("a"), framework("langchain")],
    )

    assert (result.accepted, result.delivered) == (
        1,
        {RecordClass.AGENT_FRAMEWORK: 1},
    )
    agent_a, langchain = sink.sent[0]
    assert langchain["event_type"] == AGENT_FRAMEWORK_EVENT
    assert langchain["schema_version"] == EVENT_SCHEMA_VERSION
    assert set(langchain) - set(agent_a) == {"agent_framework"}
    assert langchain["agent_framework"]["external_id"] == "m1:langchain"
    source = langchain["agent_framework"]["creation_source"]
    assert source["address"]["resource_kind"] == "pip"
    assert source["observations"]["version"] == "1.4.7"
    assert "classification" not in source["observations"]


def test_a_scan_counts_its_mcp_servers_apart_from_its_agents() -> None:
    class Connector:
        REPORTS = frozenset({RecordClass.AGENT, RecordClass.MCP_SERVER})

        def scan(self, *args: Any) -> Iterator[Sequence[DiscoveryOutputRecord]]:
            yield [record("a"), server("github")]
            yield [server("jira")]

    result = outcome()
    run_source_scan(
        config=config(),
        lookback_hours=24,
        workspace_id="",
        data_plane_id="",
        outcome=result,
        connector=Connector(),
        sink=StandaloneRecordSink(RecordingSink(), "gw"),
        logger=LOG,
        credentials={},
        source_fields={},
    )

    payload = result.to_log_payload()
    assert payload["records_published"] == 1
    assert payload["mcp_servers_published"] == 2
    assert payload["agent_frameworks_published"] == 0
    assert payload["reports"] == ["agent", "mcp_server"]
    assert payload["succeeded"] is True
