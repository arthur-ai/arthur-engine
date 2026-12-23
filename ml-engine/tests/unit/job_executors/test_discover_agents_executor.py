import io
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Iterator, Mapping, Sequence
from unittest.mock import MagicMock, call

import pytest
import urllib3
from arthur_client.api_bindings import (
    ApiClient,
    DiscoverAgentsJobSpec,
    DiscoverySourceConfigSpec,
    DiscoverySourcesV1Api,
    FetchDiscoveredAgentsJobSpec,
    Job,
    PostJobBatch,
    PostJobKind,
)
from arthur_client.api_bindings.exceptions import ForbiddenException
from arthur_client.api_bindings.rest import RESTResponse
from arthur_common.models.agent_discovery_schemas import DiscoveryOutputRecord
from genai_client import EnrichedTaskResponse

from discovery import source_connectors
from job_executors.discover_agents_executor import (
    CHAINED_FETCH_SKEW,
    DiscoverAgentsExecutor,
)
from job_executors.discovery_scan import (
    AgentFrameworkRecord,
    DeniedScope,
    DiscoveryConfigurationError,
    DiscoveryPublishResult,
    DiscoveryScanOutcome,
    FailedDiscoveryRecord,
    McpServerDetection,
    McpServerRecord,
    NonAgentRecord,
    RecordClass,
    UnsupportedDiscoveryVendorError,
)
from job_executors.fetch_discovered_agents_executor import publish_enriched_tasks
from job_log_exporter import ExportContextedLogger, ScopeJobLogExporter
from log_redaction import redact_secrets, secret_values

WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"
DATA_PLANE_ID = "22222222-2222-2222-2222-222222222222"
CONFIG_ID = "33333333-3333-3333-3333-333333333333"
SOURCE_ID = "44444444-4444-4444-4444-444444444444"
SIBLING_CONFIG_ID = "55555555-5555-5555-5555-555555555555"
SCAN_ID = "66666666-6666-6666-6666-666666666666"
PROJECT_ID = "88888888-8888-8888-8888-888888888888"
FAKE_TOKEN = "shhh-this-is-a-fake-credential"


def _config(
    name: str = "splunk prod",
    vendor: str = "splunk_enterprise",
    lookback_window_seconds: int = 3600,
    source_fields: dict[str, str] | None = None,
) -> DiscoverySourceConfigSpec:
    return DiscoverySourceConfigSpec(
        discovery_source_id=SOURCE_ID,
        name=name,
        vendor=vendor,
        query="search index=agents",
        query_language="spl",
        lookback_window_seconds=lookback_window_seconds,
        source_fields=source_fields,
    )


def _spec(
    config: DiscoverySourceConfigSpec | None = None,
    config_id: str | None = CONFIG_ID,
    lookback_hours: int | None = 1,
    scan_id: str | None = SCAN_ID,
) -> DiscoverAgentsJobSpec:
    return DiscoverAgentsJobSpec(
        workspace_id=WORKSPACE_ID,
        data_plane_id=DATA_PLANE_ID,
        lookback_hours=lookback_hours,
        discovery_source_config_id=config_id,
        discovery_source_config=config,
        scan_id=scan_id,
    )


def _record(external_id: str) -> DiscoveryOutputRecord:
    return DiscoveryOutputRecord(
        external_id=external_id,
        name=f"agent-{external_id}",
        last_seen=datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc),
    )


def _job(job_id: str = "77777777-7777-7777-7777-777777777777") -> Job:
    job = MagicMock(spec=Job)
    job.id = job_id
    job.project_id = PROJECT_ID
    return job


class RecordingSink:
    """Accepts every record and remembers what it was given, in order."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []
        self.configs: list[str] = []

    def publish(
        self,
        workspace_id: str,
        data_plane_id: str,
        config: DiscoverySourceConfigSpec,
        records: Sequence[DiscoveryOutputRecord],
    ) -> DiscoveryPublishResult:
        self.batches.append([r.external_id for r in records])
        self.configs.append(config.name)
        return DiscoveryPublishResult(accepted=len(records))


class PartlyFailingSink(RecordingSink):
    """Resolves every record except the named ones, which it reports as failed."""

    def __init__(self, failing_external_ids: set[str]) -> None:
        super().__init__()
        self.failing_external_ids = failing_external_ids

    def publish(
        self,
        workspace_id: str,
        data_plane_id: str,
        config: DiscoverySourceConfigSpec,
        records: Sequence[DiscoveryOutputRecord],
    ) -> DiscoveryPublishResult:
        super().publish(workspace_id, data_plane_id, config, records)
        failed = [
            FailedDiscoveryRecord(
                external_id=r.external_id,
                reason="task_not_found",
                detail=f"Discovered record '{r.external_id}' resolved to task "
                "'missing-task', which does not exist",
            )
            for r in records
            if r.external_id in self.failing_external_ids
        ]
        return DiscoveryPublishResult(
            accepted=len(records) - len(failed),
            failed=failed,
        )


class RaisingSink(RecordingSink):
    """Accepts batches until the given one, then throws before it could report any."""

    def __init__(self, fail_on_batch: int) -> None:
        super().__init__()
        self.fail_on_batch = fail_on_batch

    def publish(
        self,
        workspace_id: str,
        data_plane_id: str,
        config: DiscoverySourceConfigSpec,
        records: Sequence[DiscoveryOutputRecord],
    ) -> DiscoveryPublishResult:
        if len(self.batches) + 1 == self.fail_on_batch:
            raise RuntimeError("platform rejected the batch")
        return super().publish(workspace_id, data_plane_id, config, records)


class FakeConnector:
    """Yields the given batches, then optionally throws."""

    def __init__(
        self,
        batches: list[list[DiscoveryOutputRecord]],
        raises: BaseException | None = None,
    ) -> None:
        self.batches = batches
        self.raises = raises
        self.calls: list[tuple[str, int]] = []
        self.credentials: list[dict[str, str | None]] = []
        self.loggers: list[logging.Logger] = []
        self.source_fields: list[dict[str, str]] = []

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, str | None],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[DiscoveryOutputRecord]]:
        self.calls.append((config.name, lookback_hours))
        self.credentials.append(dict(credentials))
        self.source_fields.append(dict(source_fields))
        self.loggers.append(logger)
        for batch in self.batches:
            yield batch
        if self.raises is not None:
            raise self.raises


CONFIGURED_SECRET = "cfg-fake-credential-value"


def _http_response(status: int, body: object) -> RESTResponse:
    """What the transport hands the generated client for one request."""
    return RESTResponse(
        urllib3.HTTPResponse(
            body=io.BytesIO(json.dumps(body).encode()),
            headers={"content-type": "application/json"},
            status=status,
            preload_content=False,
        ),
    )


def _credentials_client(
    credentials: dict[str, str | None] | None = None,
    source_fields: dict[str, str] | None = None,
    status: int = 200,
) -> DiscoverySourcesV1Api:
    """Stands in for the D-05 route, which returns the sensitive fields and only those,
    and for the source read that returns the non-sensitive ones.

    The credentials read goes through the real generated client over a stubbed
    transport rather than a mock of its return value, so a response the client cannot
    deserialize fails here instead of on the first real scan."""
    client = DiscoverySourcesV1Api(ApiClient())
    client.api_client.call_api = MagicMock(  # type: ignore[method-assign]
        return_value=_http_response(
            status,
            {"password": CONFIGURED_SECRET} if credentials is None else credentials,
        ),
    )
    source = MagicMock()
    source.fields = [
        SimpleNamespace(key=k, value=v)
        for k, v in (source_fields or {"base_url": "https://splunk.example"}).items()
    ]
    client.get_discovery_source = MagicMock(  # type: ignore[method-assign]
        return_value=source,
    )
    return client


def _executor(
    connector: FakeConnector | None = None,
    sink: RecordingSink | None = None,
    vendor: str = "splunk_enterprise",
    logger: logging.Logger | None = None,
    credentials_client: DiscoverySourcesV1Api | None = None,
    jobs_client: MagicMock | None = None,
    run_reporter: "RecordingReporter | None" = None,
) -> DiscoverAgentsExecutor:
    return DiscoverAgentsExecutor(
        agents_client=MagicMock(),
        logger=logger or logging.getLogger("test-discovery"),
        genai_engine_url="http://genai",
        genai_engine_api_key="key",
        discovery_sources_client=credentials_client or _credentials_client(),
        record_sink=sink or RecordingSink(),
        connectors={vendor: lambda: connector} if connector is not None else {},
        jobs_client=jobs_client or MagicMock(),
        run_reporter=run_reporter,
    )


def test_scan_publishes_every_batch_from_its_one_config() -> None:
    connector = FakeConnector([[_record("a"), _record("b")], [_record("c")]])
    sink = RecordingSink()

    _executor(connector, sink).execute(_job(), _spec(_config()))

    assert sink.batches == [["a", "b"], ["c"]]
    assert sink.configs == ["splunk prod", "splunk prod"]
    assert connector.calls == [("splunk prod", 1)]


def test_mid_scan_failure_keeps_already_published_records() -> None:
    """The acceptance criterion: partial results survive, and the job still fails."""
    connector = FakeConnector(
        [[_record("a")], [_record("b")]],
        raises=RuntimeError("source went away"),
    )
    sink = RecordingSink()

    with pytest.raises(RuntimeError, match="source went away"):
        _executor(connector, sink).execute(_job(), _spec(_config()))

    assert sink.batches == [["a"], ["b"]]


def test_failing_source_reports_its_contribution_and_its_failure() -> None:
    connector = FakeConnector(
        [[_record("a"), _record("b")]],
        raises=RuntimeError("boom"),
    )
    logger = logging.getLogger("test-discovery-outcome")
    records = _capture(logger)

    with pytest.raises(RuntimeError):
        _executor(connector, logger=logger).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["records_published"] == 2
    assert outcome["batches_published"] == 1
    assert outcome["error_count"] == 1
    assert outcome["error"] == "RuntimeError: boom"
    assert outcome["succeeded"] is False


def test_successful_scan_reports_a_clean_outcome() -> None:
    logger = logging.getLogger("test-discovery-outcome-ok")
    connector = FakeConnector([[_record("a")]])
    records = _capture(logger)

    _executor(connector, logger=logger).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is True
    assert outcome["error"] is None
    assert outcome["records_published"] == 1
    assert outcome["discovery_source_config_id"] == CONFIG_ID
    assert outcome["discovery_source_id"] == SOURCE_ID
    assert outcome["scan_id"] == SCAN_ID
    assert outcome["vendor"] == "splunk_enterprise"


def _server(external_id: str) -> McpServerRecord:
    return McpServerRecord(
        external_id=external_id,
        name=f"server-{external_id}",
        last_seen=datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc),
        detection=McpServerDetection.CONFIGURED,
    )


def _framework(external_id: str) -> AgentFrameworkRecord:
    return AgentFrameworkRecord(
        external_id=external_id,
        name=f"framework-{external_id}",
        last_seen=datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc),
    )


class ClassCountingSink(RecordingSink):
    """Delivers every record, counting all but the agents by class, as a standalone
    sink does."""

    def publish(
        self,
        workspace_id: str,
        data_plane_id: str,
        config: DiscoverySourceConfigSpec,
        records: Sequence[DiscoveryOutputRecord],
    ) -> DiscoveryPublishResult:
        super().publish(workspace_id, data_plane_id, config, records)
        delivered: dict[RecordClass, int] = {}
        for r in records:
            if isinstance(r, NonAgentRecord):
                delivered[r.RECORD_CLASS] = delivered.get(r.RECORD_CLASS, 0) + 1
        return DiscoveryPublishResult(
            accepted=len(records) - sum(delivered.values()),
            delivered=delivered,
        )


class InventoryConnector(FakeConnector):
    REPORTS = frozenset(
        {RecordClass.AGENT, RecordClass.AGENT_FRAMEWORK, RecordClass.MCP_SERVER},
    )


class AgentsOnlyConnector(FakeConnector):
    REPORTS = frozenset({RecordClass.AGENT})


def test_the_outcome_counts_each_class_apart_and_says_which_the_source_reports() -> (
    None
):
    logger = logging.getLogger("test-discovery-outcome-classes")
    records = _capture(logger)
    connector = InventoryConnector(
        [[_record("a"), _framework("f1"), _server("s1")], [_server("s2")]],
    )

    _executor(connector, ClassCountingSink(), logger=logger).execute(
        _job(),
        _spec(_config()),
    )

    outcome = _find_outcome(records)
    assert (
        outcome["records_published"],
        outcome["agent_frameworks_published"],
        outcome["mcp_servers_published"],
    ) == (1, 1, 2)
    assert outcome["reports"] == ["agent", "agent_framework", "mcp_server"]


def test_a_class_count_is_logged_as_0_rather_than_left_out() -> None:
    """Deckard dates a source's first MCP-capable scan by the field being there."""
    logger = logging.getLogger("test-discovery-outcome-zero")
    records = _capture(logger)

    _executor(AgentsOnlyConnector([[_record("a")]]), logger=logger).execute(
        _job(),
        _spec(_config()),
    )

    outcome = _find_outcome(records)
    assert (
        outcome["agent_frameworks_published"],
        outcome["mcp_servers_published"],
    ) == (
        0,
        0,
    )
    assert outcome["reports"] == ["agent"]


def test_a_connector_that_never_declared_reports_none() -> None:
    logger = logging.getLogger("test-discovery-outcome-undeclared")
    records = _capture(logger)

    _executor(FakeConnector([[_record("a")]]), logger=logger).execute(
        _job(),
        _spec(_config()),
    )

    assert _find_outcome(records)["reports"] is None


def test_a_class_the_connector_left_out_is_published_and_named_once() -> None:
    """The declaration is what is wrong, not the records: they go out, and the job log
    says the declaration needs fixing, once rather than per batch."""
    logger = logging.getLogger("test-discovery-outcome-left-out")
    records = _capture(logger)
    sink = ClassCountingSink()
    connector = AgentsOnlyConnector(
        [[_record("a"), _server("s1")], [_server("s2"), _framework("f1")]],
    )

    _executor(connector, sink, logger=logger).execute(_job(), _spec(_config()))

    assert sink.batches == [["a", "s1"], ["s2", "f1"]]
    warnings = [
        r.getMessage()
        for r in records
        if r.levelno == logging.WARNING and "REPORTS leaves out" in r.getMessage()
    ]
    assert len(warnings) == 2
    assert any("produced mcp_server records" in w for w in warnings)
    assert any("produced agent_framework records" in w for w in warnings)


def test_a_sources_failure_does_not_touch_a_sibling_config() -> None:
    """Two configs are two jobs, so one blowing up cannot reach the other.

    The executor is the shared piece, so the check that matters is that a failed run
    leaves nothing behind that changes the next one: the sibling scans its own config,
    with its own lookback, and publishes its own records.
    """
    sink = RecordingSink()
    failing = FakeConnector([[_record("a")]], raises=RuntimeError("splunk down"))

    with pytest.raises(RuntimeError):
        _executor(failing, sink).execute(_job(), _spec(_config()))

    sibling_config = DiscoverySourceConfigSpec(
        discovery_source_id=SOURCE_ID,
        name="bedrock us-east-1",
        vendor="aws_bedrock",
        query="",
        query_language="none",
        lookback_window_seconds=14400,
    )
    healthy = FakeConnector([[_record("z")]])
    sibling_spec = _spec(
        sibling_config,
        config_id=SIBLING_CONFIG_ID,
        lookback_hours=4,
    )

    _executor(healthy, sink, vendor="aws_bedrock").execute(_job(), sibling_spec)

    assert healthy.calls == [("bedrock us-east-1", 4)]
    assert sink.batches == [["a"], ["z"]]


def test_unregistered_vendor_fails_only_this_job() -> None:
    sink = RecordingSink()

    with pytest.raises(UnsupportedDiscoveryVendorError, match="jamf_pro"):
        _executor(sink=sink).execute(_job(), _spec(_config(vendor="jamf_pro")))

    assert sink.batches == []


def test_unregistered_vendor_still_reports_an_outcome() -> None:
    """A job that never reaches the vendor owes the Platform an outcome all the same."""
    logger = logging.getLogger("test-discovery-outcome-vendor")
    records = _capture(logger)

    with pytest.raises(UnsupportedDiscoveryVendorError):
        _executor(logger=logger).execute(_job(), _spec(_config(vendor="jamf_pro")))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["error_count"] == 1
    assert "jamf_pro" in outcome["error"]
    assert outcome["vendor"] == "jamf_pro"
    assert outcome["records_published"] == 0
    assert outcome["finished_at"] is not None


def test_missing_record_sink_still_reports_an_outcome() -> None:
    logger = logging.getLogger("test-discovery-outcome-sink")
    records = _capture(logger)
    executor = DiscoverAgentsExecutor(
        agents_client=MagicMock(),
        logger=logger,
        genai_engine_url="http://genai",
        genai_engine_api_key="key",
        record_sink=None,
        connectors={"splunk_enterprise": lambda: FakeConnector([[_record("a")]])},
    )

    with pytest.raises(RuntimeError, match="No discovery record sink"):
        executor.execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["error_count"] == 1
    assert outcome["error"].startswith("RuntimeError: No discovery record sink")
    assert outcome["records_published"] == 0
    assert outcome["finished_at"] is not None


def test_job_naming_a_config_it_does_not_carry_is_rejected() -> None:
    connector = FakeConnector([[_record("a")]])

    with pytest.raises(ValueError, match="no materialized config"):
        _executor(connector).execute(_job(), _spec(None))


def test_job_naming_a_config_it_does_not_carry_still_reports_an_outcome() -> None:
    """A dispatch bug is still a run, and a run the Platform never hears about is
    indistinguishable from one that was never enqueued."""
    logger = logging.getLogger("test-discovery-outcome-no-config")
    records = _capture(logger)

    with pytest.raises(ValueError):
        _executor(FakeConnector([]), logger=logger).execute(_job(), _spec(None))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["error_count"] == 1
    assert "no materialized config" in outcome["error"]
    assert outcome["finished_at"] is not None
    assert outcome["records_published"] == 0
    # The half the dispatcher did send, and nulls for the half it did not.
    assert outcome["discovery_source_config_id"] == CONFIG_ID
    assert outcome["scan_id"] == SCAN_ID
    assert outcome["discovery_source_config_name"] is None
    assert outcome["discovery_source_id"] is None
    assert outcome["vendor"] is None


def test_job_carrying_a_config_with_no_id_is_rejected() -> None:
    connector = FakeConnector([[_record("a")]])

    with pytest.raises(ValueError, match="no discovery_source_config_id"):
        _executor(connector).execute(_job(), _spec(_config(), config_id=None))


def test_job_carrying_a_config_with_no_id_still_reports_an_outcome() -> None:
    logger = logging.getLogger("test-discovery-outcome-no-id")
    records = _capture(logger)

    with pytest.raises(ValueError):
        _executor(FakeConnector([]), logger=logger).execute(
            _job(),
            _spec(_config(), config_id=None),
        )

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["error_count"] == 1
    assert "no discovery_source_config_id" in outcome["error"]
    assert outcome["finished_at"] is not None
    assert outcome["records_published"] == 0
    assert outcome["discovery_source_config_id"] is None
    assert outcome["discovery_source_config_name"] == "splunk prod"
    assert outcome["discovery_source_id"] == SOURCE_ID
    assert outcome["vendor"] == "splunk_enterprise"


def test_a_rejected_job_publishes_nothing() -> None:
    sink = RecordingSink()

    with pytest.raises(ValueError):
        _executor(FakeConnector([[_record("a")]]), sink).execute(_job(), _spec(None))

    assert sink.batches == []


def test_lookback_is_the_dispatched_window_not_the_configs() -> None:
    """D-06 already rounded the config's window into lookback_hours; that is what runs."""
    connector = FakeConnector([])

    _executor(connector).execute(
        _job(),
        _spec(_config(lookback_window_seconds=5400), lookback_hours=6),
    )

    assert connector.calls == [("splunk prod", 6)]


def test_job_carrying_no_lookback_is_rejected_rather_than_guessed() -> None:
    logger = logging.getLogger("test-discovery-outcome-no-lookback")
    records = _capture(logger)
    connector = FakeConnector([[_record("a")]])

    with pytest.raises(ValueError, match="no lookback_hours"):
        _executor(connector, logger=logger).execute(
            _job(),
            _spec(_config(), lookback_hours=None),
        )

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["lookback_hours"] is None
    assert connector.calls == []


def test_missing_credentials_client_still_reports_an_outcome() -> None:
    logger = logging.getLogger("test-discovery-outcome-no-client")
    records = _capture(logger)
    sink = RecordingSink()
    executor = DiscoverAgentsExecutor(
        agents_client=MagicMock(),
        logger=logger,
        genai_engine_url="http://genai",
        genai_engine_api_key="key",
        discovery_sources_client=None,
        record_sink=sink,
        connectors={"splunk_enterprise": lambda: FakeConnector([[_record("a")]])},
    )

    with pytest.raises(RuntimeError, match="No discovery sources client"):
        executor.execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["error"].startswith("RuntimeError: No discovery sources client")
    assert sink.batches == []


def test_records_that_fail_resolution_are_reported_without_failing_the_scan() -> None:
    """A mixed batch keeps both halves: the records that resolved count as the
    source's contribution, the one that did not is carried on the outcome for whoever
    configured the source, and the scan itself still succeeded."""
    logger = logging.getLogger("test-discovery-outcome-partial")
    records = _capture(logger)
    sink = PartlyFailingSink({"b"})
    connector = FakeConnector([[_record("a"), _record("b"), _record("c")]])

    _executor(connector, sink, logger=logger).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is True
    assert outcome["records_published"] == 2
    assert outcome["records_failed"] == 1
    assert outcome["failed_records"] == [
        {
            "external_id": "b",
            "reason": "task_not_found",
            "detail": "Discovered record 'b' resolved to task 'missing-task', "
            "which does not exist",
        },
    ]


def test_failed_records_accumulate_across_batches() -> None:
    logger = logging.getLogger("test-discovery-outcome-partial-batches")
    records = _capture(logger)
    sink = PartlyFailingSink({"a", "d"})
    connector = FakeConnector(
        [[_record("a"), _record("b")], [_record("c"), _record("d")]],
    )

    _executor(connector, sink, logger=logger).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["records_published"] == 2
    assert [r["external_id"] for r in outcome["failed_records"]] == ["a", "d"]


def test_a_clean_scan_reports_no_failed_records() -> None:
    logger = logging.getLogger("test-discovery-outcome-no-failures")
    records = _capture(logger)

    _executor(FakeConnector([[_record("a")]]), logger=logger).execute(
        _job(),
        _spec(_config()),
    )

    outcome = _find_outcome(records)
    assert outcome["records_failed"] == 0
    assert outcome["failed_records"] == []


def test_a_failing_publish_counts_only_the_batches_that_landed() -> None:
    """A batch whose publish raised never reported what it resolved, so it is not
    counted, while the batches before it still are."""
    logger = logging.getLogger("test-discovery-outcome-sink-raises")
    records = _capture(logger)
    sink = RaisingSink(fail_on_batch=2)
    connector = FakeConnector(
        [[_record("a"), _record("b")], [_record("c")], [_record("d")]],
    )

    with pytest.raises(RuntimeError, match="platform rejected the batch"):
        _executor(connector, sink, logger=logger).execute(_job(), _spec(_config()))

    assert sink.batches == [["a", "b"]]
    outcome = _find_outcome(records)
    assert outcome["batches_published"] == 1
    assert outcome["records_published"] == 2
    assert outcome["error"] == "RuntimeError: platform rejected the batch"
    assert outcome["succeeded"] is False


def test_a_killed_scan_is_not_reported_as_a_success() -> None:
    """Shutdown mid-scan skips `except Exception` but still runs the finally."""
    logger = logging.getLogger("test-discovery-outcome-killed")
    records = _capture(logger)
    connector = FakeConnector(
        [[_record("a"), _record("b")]],
        raises=KeyboardInterrupt(),
    )

    with pytest.raises(KeyboardInterrupt):
        _executor(connector, logger=logger).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["error"] == "KeyboardInterrupt: "
    assert outcome["error_count"] == 1
    assert outcome["records_published"] == 2


def test_every_scan_gets_its_own_connector() -> None:
    """Two jobs for the same vendor must not share per-scan state."""
    built: list[FakeConnector] = []

    def factory() -> FakeConnector:
        built.append(FakeConnector([[_record("a")]]))
        return built[-1]

    executor = _executor()
    executor.connectors = {"splunk_enterprise": factory}
    executor.execute(_job(), _spec(_config()))
    executor.execute(_job(), _spec(_config()))

    assert len(built) == 2
    assert all(len(connector.calls) == 1 for connector in built)


def _default_executor() -> DiscoverAgentsExecutor:
    return DiscoverAgentsExecutor(
        agents_client=MagicMock(),
        logger=logging.getLogger("test-discovery-registry"),
        genai_engine_url="http://genai",
        genai_engine_api_key="key",
    )


def test_an_executor_builds_the_connectors_it_resolves_against() -> None:
    """Nothing has to be imported first: initializing the executor is the registration."""
    assert _default_executor().connectors == source_connectors()


def test_executors_do_not_share_their_connectors() -> None:
    first, second = _default_executor(), _default_executor()

    # A vendor no connector registers, so this asserts the separation rather than which
    # connectors happen to ship.
    first.connectors["not_a_real_vendor"] = lambda: FakeConnector([])

    assert "not_a_real_vendor" not in second.connectors
    assert "not_a_real_vendor" not in source_connectors()


def test_empty_batches_are_not_published() -> None:
    connector = FakeConnector([[], [_record("a")], []])
    sink = RecordingSink()

    _executor(connector, sink).execute(_job(), _spec(_config()))

    assert sink.batches == [["a"]]


def test_configured_credentials_are_removed_exactly() -> None:
    """The control: the values D-05 handed this scan, whatever shape they turn up in.

    None of these messages is credential-shaped -- no header, no query parameter, no
    key name -- so nothing but exact removal can catch them.
    """
    secrets = secret_values({"password": CONFIGURED_SECRET, "username": "svc"})

    for message in (
        f"LoginFailed: rejected for user svc ({CONFIGURED_SECRET})",
        f"RuntimeError: retrying <Session cred={CONFIGURED_SECRET!r}>",
        f"KeyError: {{'password': '{CONFIGURED_SECRET}', 'host': 'splunk'}}",
    ):
        redacted = redact_secrets(message, secrets)
        assert CONFIGURED_SECRET not in redacted
        assert "[redacted]" in redacted


def test_a_secret_is_not_left_half_blanked_by_a_shorter_one() -> None:
    """Longest-first, or the tail of the longer secret survives as ordinary text."""
    redacted = redact_secrets(
        "failed with abcd1234-extended",
        secret_values({"short": "abcd1234", "long": "abcd1234-extended"}),
    )

    assert redacted == "failed with [redacted]"


def test_values_too_short_to_be_credentials_are_left_alone() -> None:
    """Scrubbing a two-character value would shred the message it is protecting."""
    assert redact_secrets(
        "ValueError: region eu is not valid",
        secret_values({"r": "eu"}),
    ) == ("ValueError: region eu is not valid")


@pytest.mark.parametrize(
    "message",
    [
        # An OAuth access token, minted from client_secret inside the scan.
        "HTTPError: 401 Authorization: Bearer drv-fake-access-token-value",
        # A Splunk session key: the scheme is not one anybody thought to enumerate.
        "HTTPError: 401 header Authorization: Splunk drv-fake-access-token-value",
        "KeyError: {'Authorization': 'Splunk drv-fake-access-token-value'}",
        "JWTError: rejected Bearer drv-fake-access-token-value",
        "HTTPError: 403 for https://s3.amazonaws.com/b/o"
        "?X-Amz-Signature=drv-fake-access-token-value&X-Amz-Date=2026",
    ],
)
def test_derived_credentials_are_caught_by_the_backstop(message: str) -> None:
    """Runtime-minted credentials are never in the scrub set, so patterns must hold.

    Passing no known_secrets is the point: these values were never handed to us.
    """
    redacted = redact_secrets(message)

    assert "drv-fake-access-token-value" not in redacted
    assert "[redacted]" in redacted


@pytest.mark.parametrize(
    "message",
    [
        "SyntaxError: Unexpected token: 'stats' at position 14",
        "JSONDecodeError: invalid token: expected ',' delimiter",
        "HTTPError: 500 for https://splunk.example.com/services/search"
        "?output_mode=json&count=100&earliest=-24h",
        "ConnectionError: auth: handshake timed out after 30s",
        "AuthError: token: expired at 2026-09-01T00:00:00Z",
        "Warning: cookie: SameSite=None requires Secure",
        "RuntimeError: boom",
    ],
)
def test_the_backstop_leaves_ordinary_error_prose_alone(message: str) -> None:
    """The diagnosis is the whole value of the message; over-redaction destroys it."""
    assert redact_secrets(message) == message


@pytest.mark.parametrize(
    "message",
    [
        "ConnectionError: splunk enterprise host unreachable",
        "ValueError: Basic configuration missing for connector",
        "TimeoutError: token refresh_endpoint timed out",
        "GET /x?design=modern&assignee=alice&monkey=1&keyword=agents&author=bob",
        "HTTPError: 400 for https://s3.amazonaws.com/b/o?signature_version=v4",
    ],
)
def test_the_backstop_leaves_scheme_words_and_lookalike_names_alone(
    message: str,
) -> None:
    """A scheme word followed by ordinary prose, and a parameter whose name merely
    contains a credential word, are not credentials."""
    assert redact_secrets(message) == message


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "HTTPError: 401 Authorization: Bearer abc12345 while GET "
            "https://splunk.example.com/services/search returned 401",
            "HTTPError: 401 Authorization: Bearer [redacted] while GET "
            "https://splunk.example.com/services/search returned 401",
        ),
        (
            "HTTPError: 401 Authorization: abc12345 while GET /services/search",
            "HTTPError: 401 Authorization: [redacted] while GET /services/search",
        ),
        (
            "GET /services/search?access_token=abc12345&count=100 returned 401",
            "GET /services/search?access_token=[redacted]&count=100 returned 401",
        ),
    ],
)
def test_the_backstop_takes_the_credential_and_not_the_rest_of_the_line(
    message: str,
    expected: str,
) -> None:
    """An SDK stringifying the request it failed on puts the credential mid-line;
    the URL and status after it are the diagnosis."""
    assert redact_secrets(message) == expected


def test_redacting_twice_changes_nothing() -> None:
    """The filter and the exporter both scrub, so a second pass must be a no-op."""
    message = (
        f"401 for {CONFIGURED_SECRET}; Authorization: Splunk drv-fake-access-token-value"
        " at /x?api_key=abc12345&count=1"
    )
    once = redact_secrets(message, (CONFIGURED_SECRET,))

    assert redact_secrets(once, (CONFIGURED_SECRET,)) == once


def test_the_scan_is_handed_the_credentials_it_authenticates_with() -> None:
    connector = FakeConnector([[_record("a")]])
    credentials = {"username": "svc", "password": CONFIGURED_SECRET}

    _executor(
        connector,
        credentials_client=_credentials_client(credentials),
    ).execute(_job(), _spec(_config()))

    assert connector.credentials == [credentials]


def test_the_scan_connects_where_the_job_says_without_reading_the_source() -> None:
    """The engine's account cannot read the discovery source -- that takes an
    organization-level role -- so the fields the Platform snapshotted into the job
    are the ones used, and the source is never fetched."""
    connector = FakeConnector([[_record("a")]])
    client = _credentials_client()

    _executor(connector, credentials_client=client).execute(
        _job(),
        _spec(_config(source_fields={"base_url": "https://jamf.example"})),
    )

    assert connector.source_fields == [{"base_url": "https://jamf.example"}]
    client.get_discovery_source.assert_not_called()  # type: ignore[attr-defined]


def test_a_job_dispatched_before_the_snapshot_reads_the_source() -> None:
    connector = FakeConnector([[_record("a")]])
    client = _credentials_client(source_fields={"base_url": "https://splunk.example"})

    _executor(connector, credentials_client=client).execute(_job(), _spec(_config()))

    assert connector.source_fields == [{"base_url": "https://splunk.example"}]
    client.get_discovery_source.assert_called_once_with(  # type: ignore[attr-defined]
        SOURCE_ID,
    )


def test_neither_kind_of_credential_reaches_the_job_log() -> None:
    """End to end: the outcome rides to the Platform as log text, so a vendor error
    carrying both a configured field and a token minted from it must leave neither."""
    logger = logging.getLogger("test-discovery-outcome-redaction")
    records = _capture(logger)
    connector = FakeConnector(
        [[_record("a")]],
        raises=RuntimeError(
            f"401 for user svc ({CONFIGURED_SECRET}); "
            "retried with Authorization: Splunk drv-fake-access-token-value",
        ),
    )

    with pytest.raises(RuntimeError):
        _executor(connector, logger=logger).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert CONFIGURED_SECRET not in outcome["error"]
    assert "drv-fake-access-token-value" not in outcome["error"]
    assert outcome["error"].startswith("RuntimeError: 401 for user svc")
    assert outcome["error_count"] == 1
    # Not just the outcome: every message this job emits is shipped.
    for secret in (CONFIGURED_SECRET, "drv-fake-access-token-value"):
        assert not any(secret in record.getMessage() for record in records)


def test_neither_kind_of_credential_reaches_the_platform() -> None:
    """Through the real exporter, as JobExecutor wires it.

    The scan no longer logs with `exc_info`: the exporter formats that itself and posts
    the result unredacted, so the traceback is redacted and carried in the message
    instead. The escaping exception still reaches JobExecutor's own handler, which does
    log with `exc_info` -- so its `args` are redacted in place before it is re-raised.
    """
    derived = "drv-fake-access-token-value"
    logger = logging.getLogger("test-discovery-exporter-redaction")
    logger.setLevel(logging.INFO)
    stdout_records = _capture(logger)
    jobs_client = MagicMock()
    exporter = ScopeJobLogExporter(
        job_id="job",
        job_run_id="run",
        jobs_client=jobs_client,
    )
    connector = FakeConnector(
        [[_record("a")]],
        raises=RuntimeError(
            f"401 for user svc ({CONFIGURED_SECRET}); "
            f"retried with Authorization: Splunk {derived}",
        ),
    )

    with ExportContextedLogger(logger, exporter):
        try:
            _executor(connector, logger=logger).execute(_job(), _spec(_config()))
        except RuntimeError as e:
            # JobExecutor.execute's own handler.
            logger.error("Error executing job", exc_info=e)

    shipped = [
        log.log
        for posted in jobs_client.post_job_logs.call_args_list
        for log in posted.args[2].logs
    ] + [
        error.error
        for posted in jobs_client.post_job_errors.call_args_list
        for error in posted.kwargs["job_errors"].errors
    ]
    assert jobs_client.post_job_errors.call_count >= 1
    # The diagnosis survives: the message, and the traceback now carried inside it.
    assert any("401 for user svc" in text for text in shipped)
    assert any("Traceback (most recent call last)" in text for text in shipped)
    formatter = logging.Formatter()
    printed = [formatter.format(record) for record in stdout_records]
    for secret in (CONFIGURED_SECRET, derived):
        assert not any(secret in text for text in shipped)
        assert not any(secret in text for text in printed)
    # The filter is the job's, and leaves with it.
    assert logger.filters == []
    assert jobs_client.post_job_logs.call_args_list[0] != call()


def test_a_credentials_fetch_failure_still_reports_an_outcome() -> None:
    logger = logging.getLogger("test-discovery-outcome-creds")
    records = _capture(logger)
    client = _credentials_client()
    client.api_client.call_api.side_effect = RuntimeError(  # type: ignore[attr-defined]
        "credentials unavailable",
    )
    sink = RecordingSink()

    with pytest.raises(RuntimeError, match="credentials unavailable"):
        _executor(
            FakeConnector([[_record("a")]]),
            sink,
            logger=logger,
            credentials_client=client,
        ).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["error_count"] == 1
    assert outcome["records_published"] == 0
    assert outcome["finished_at"] is not None
    assert sink.batches == []


def test_a_denied_credentials_read_still_fails_the_run() -> None:
    """Decoding the raw response must not swallow an error status: the route answers
    403 to an engine that is not assigned the config, and that has to fail the run."""
    logger = logging.getLogger("test-discovery-outcome-creds-denied")
    records = _capture(logger)
    sink = RecordingSink()

    with pytest.raises(ForbiddenException):
        _executor(
            FakeConnector([[_record("a")]]),
            sink,
            logger=logger,
            credentials_client=_credentials_client(
                {"detail": "Discovery credential access denied."},
                status=403,
            ),
        ).execute(_job(), _spec(_config()))

    outcome = _find_outcome(records)
    assert outcome["succeeded"] is False
    assert outcome["records_published"] == 0
    assert sink.batches == []


OTEL_SOURCE = {
    "type": "OTEL",
    "service_names": ["checkout-agent"],
    "vendor": None,
    "address": None,
    "observations": {},
}
PII_CONFIG = {
    "disabled_pii_entities": ["EMAIL_ADDRESS"],
    "confidence_threshold": 0.5,
    "allow_list": ["arthur.ai"],
}


def _rule(rule_type: str, config: dict[str, object] | None) -> dict[str, object]:
    return {
        "id": f"rule-{rule_type}",
        "name": rule_type,
        "type": rule_type,
        "apply_to_prompt": True,
        "apply_to_response": False,
        "scope": "task",
        "created_at": 0,
        "updated_at": 0,
        "config": config,
    }


def _enriched_task(
    task_id: str,
    rules: list[dict[str, object]] | None = None,
    is_autocreated: bool = True,
    creation_source: dict[str, object] | None = OTEL_SOURCE,
    provenance: dict[str, object] | None = None,
) -> EnrichedTaskResponse:
    """A task as GenAI Engine's enriched-tasks route returns it, through genai_client."""
    return EnrichedTaskResponse.from_dict(
        {
            "id": task_id,
            "name": task_id,
            "created_at": "2026-09-25T00:00:00Z",
            "updated_at": "2026-09-25T00:00:00Z",
            "is_autocreated": is_autocreated,
            "creation_source": creation_source,
            "provenance": provenance,
            "rules": rules or [],
        },
    )


def _published_agents(tasks: list[EnrichedTaskResponse]) -> list[dict[str, object]]:
    """The agents a fetch with no source evidence PUTs, as the request body carries them."""
    agents_client = MagicMock()
    agents_client.put_agents.return_value.agents = []
    publish_enriched_tasks(
        agents_client,
        logging.getLogger("test-agents-sync"),
        WORKSPACE_ID,
        DATA_PLANE_ID,
        tasks,
    )
    if not agents_client.put_agents.called:
        return []
    body = agents_client.put_agents.call_args.kwargs["put_agents"].to_dict()
    return list(body["agents"])


def test_the_agents_sync_sends_each_rule_config_as_its_rule_type() -> None:
    """Both generated clients decode a PII config as ToxicityConfig, which serializes
    it back with a `threshold` no platform config type accepts -- and one such rule
    got the whole PUT refused, so no agent reached the Platform."""
    [agent] = _published_agents(
        [
            _enriched_task(
                "t1",
                rules=[
                    _rule("PIIDataRule", PII_CONFIG),
                    _rule("ToxicityRule", {"threshold": 0.7}),
                    _rule("RegexRule", {"regex_patterns": ["\\d{3}-\\d{4}"]}),
                    _rule("PromptInjectionRule", None),
                ],
            ),
        ],
    )

    configs = {rule["type"]: rule.get("config") for rule in agent["rules"]}
    assert configs == {
        "PIIDataRule": PII_CONFIG,
        "ToxicityRule": {"threshold": 0.7},
        "RegexRule": {"regex_patterns": ["\\d{3}-\\d{4}"]},
        "PromptInjectionRule": None,
    }


def test_a_task_without_a_creation_source_is_sent_as_manual_only_if_made_by_hand() -> (
    None
):
    """The Agents API refuses an agent that names no source (D-03), and one refused
    agent fails the whole PUT, so an auto-created task nobody recorded a source for
    is left out rather than sent -- and never guessed at."""
    agents = _published_agents(
        [
            _enriched_task("hand-made", is_autocreated=False, creation_source=None),
            _enriched_task("unattributed", is_autocreated=True, creation_source=None),
            _enriched_task("discovered"),
        ],
    )

    by_task = {agent["task_id"]: agent for agent in agents}
    assert set(by_task) == {"hand-made", "discovered"}
    assert by_task["hand-made"]["creation_source"] == {"type": "MANUAL"}
    assert by_task["discovered"]["creation_source"]["type"] == "OTEL"  # type: ignore[index]


def test_the_agents_sync_forwards_each_tasks_provenance() -> None:
    """The Platform reads `infrastructure` from `provenance.runs_on`, and without
    provenance falls back to the reporting engine's cloud -- so a Jamf record sent
    without it renders as running on AWS."""
    jamf_provenance = {
        "sources": [
            {
                "source_class": "endpoint",
                "source_id": None,
                "vendor": "jamf_pro",
                "address": {
                    "instance": "C02XK0ABCDEF",
                    "resource_kind": "app",
                    "resource_id": "claude-code",
                },
            },
        ],
        "runs_on": "endpoint",
        "platform": "darwin",
        "source_classes": ["endpoint"],
    }
    agents = _published_agents(
        [
            _enriched_task("jamf", provenance=jamf_provenance),
            _enriched_task("otel"),
        ],
    )

    by_task = {agent["task_id"]: agent for agent in agents}
    provenance = by_task["jamf"]["provenance"]
    assert provenance["runs_on"] == "endpoint"  # type: ignore[index]
    assert provenance["platform"] == "darwin"  # type: ignore[index]
    assert [s["vendor"] for s in provenance["sources"]] == ["jamf_pro"]  # type: ignore[index]
    assert by_task["otel"].get("provenance") is None


def test_job_without_a_source_config_is_refused() -> None:
    """The source-less sweep is gone, so a job naming no source config fails loudly
    rather than doing nothing."""
    reporter = RecordingReporter()
    executor = _executor(run_reporter=reporter)

    with pytest.raises(ValueError, match="no discovery source config"):
        executor.execute(
            _job(),
            DiscoverAgentsJobSpec(
                workspace_id=WORKSPACE_ID,
                data_plane_id=DATA_PLANE_ID,
            ),
        )

    # No source, so nothing for the run store to hold.
    assert reporter.outcomes == []


def _chained_fetches(jobs_client: MagicMock) -> list[tuple[str, PostJobBatch]]:
    return [
        (c.kwargs["project_id"], c.kwargs["post_job_batch"])
        for c in jobs_client.post_submit_jobs_batch.call_args_list
    ]


def test_a_scan_chains_one_fetch_for_its_source() -> None:
    """D-10: every scan completion chains a fetch for that same source, under the
    scan's own project, so what it found reaches the Platform."""
    jobs_client = MagicMock()
    before = datetime.now(timezone.utc)

    _executor(FakeConnector([[_record("a")]]), jobs_client=jobs_client).execute(
        _job(),
        _spec(_config()),
    )

    [(project_id, batch)] = _chained_fetches(jobs_client)
    assert project_id == PROJECT_ID
    [post_job] = batch.jobs
    assert post_job.kind == PostJobKind.FETCH_DISCOVERED_AGENTS
    spec = post_job.job_spec.actual_instance
    assert isinstance(spec, FetchDiscoveredAgentsJobSpec)
    assert str(spec.workspace_id) == WORKSPACE_ID
    assert str(spec.data_plane_id) == DATA_PLANE_ID
    assert str(spec.discovery_source_id) == SOURCE_ID
    # The window opens before the scan did, by the skew allowance: a report stamped
    # by GenAI Engine's clock must not land before a start stamped by this one.
    assert spec.reported_since is not None
    assert spec.reported_since <= before
    assert spec.reported_since >= before - CHAINED_FETCH_SKEW - timedelta(seconds=5)
    # tagged with the manual scan, so the scan reads as complete only once it lands
    assert str(spec.scan_id) == SCAN_ID
    # no nonce: a retried scan chains again, and the fetch is an idempotent upsert
    assert post_job.nonce is None


def test_a_scheduled_scan_chains_an_untagged_fetch() -> None:
    """A scheduled scan has no scan ID and nobody waiting on it, so its fetch
    carries none either."""
    jobs_client = MagicMock()

    _executor(FakeConnector([[_record("a")]]), jobs_client=jobs_client).execute(
        _job(),
        _spec(_config(), scan_id=None),
    )

    [(_, batch)] = _chained_fetches(jobs_client)
    assert batch.jobs[0].job_spec.actual_instance.scan_id is None


def test_a_scan_that_found_nothing_still_chains_its_fetch() -> None:
    """On all runs, not only the ones that found something."""
    jobs_client = MagicMock()

    _executor(FakeConnector([]), jobs_client=jobs_client).execute(
        _job(),
        _spec(_config()),
    )

    assert len(_chained_fetches(jobs_client)) == 1


def test_a_failed_scan_chains_a_fetch_for_what_it_published() -> None:
    """Records published before the failure are kept, and a fetch is what makes
    them visible; the job still fails with the scan's own error."""
    jobs_client = MagicMock()
    connector = FakeConnector([[_record("a")]], raises=RuntimeError("source went away"))

    with pytest.raises(RuntimeError, match="source went away"):
        _executor(connector, jobs_client=jobs_client).execute(_job(), _spec(_config()))

    [(_, batch)] = _chained_fetches(jobs_client)
    # the scan waits for this fetch too, so it carries the scan's ID
    assert str(batch.jobs[0].job_spec.actual_instance.scan_id) == SCAN_ID


def test_a_failed_scan_that_published_nothing_chains_nothing() -> None:
    jobs_client = MagicMock()
    connector = FakeConnector([], raises=RuntimeError("source went away"))

    with pytest.raises(RuntimeError, match="source went away"):
        _executor(connector, jobs_client=jobs_client).execute(_job(), _spec(_config()))

    assert _chained_fetches(jobs_client) == []


def test_a_chaining_failure_does_not_mask_why_the_scan_failed() -> None:
    jobs_client = MagicMock()
    jobs_client.post_submit_jobs_batch.side_effect = RuntimeError("platform down")
    connector = FakeConnector([[_record("a")]], raises=RuntimeError("source went away"))

    with pytest.raises(RuntimeError, match="source went away"):
        _executor(connector, jobs_client=jobs_client).execute(_job(), _spec(_config()))


def test_a_chaining_failure_fails_an_otherwise_successful_scan() -> None:
    """As a failed alert-check submission fails a metrics job: the retry rescans,
    which is idempotent, and chains again."""
    jobs_client = MagicMock()
    jobs_client.post_submit_jobs_batch.side_effect = RuntimeError("platform down")

    with pytest.raises(RuntimeError, match="platform down"):
        _executor(FakeConnector([[_record("a")]]), jobs_client=jobs_client).execute(
            _job(),
            _spec(_config()),
        )


def test_a_scan_that_never_reached_its_source_chains_nothing() -> None:
    jobs_client = MagicMock()

    with pytest.raises(UnsupportedDiscoveryVendorError):
        _executor(
            FakeConnector([[_record("a")]]),
            vendor="some_other_vendor",
            jobs_client=jobs_client,
        ).execute(_job(), _spec(_config()))

    assert _chained_fetches(jobs_client) == []


def test_a_scan_without_a_jobs_client_fails_rather_than_dropping_its_fetch() -> None:
    executor = _executor(FakeConnector([[_record("a")]]))
    executor.jobs_client = None

    with pytest.raises(RuntimeError, match="No jobs client"):
        executor.execute(_job(), _spec(_config()))


def _capture(logger: logging.Logger) -> list[logging.LogRecord]:
    """Collect the records a logger emits, without touching global config."""
    records: list[logging.LogRecord] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Handler()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return records


def _find_outcome(records: list[logging.LogRecord]) -> dict:
    """The outcome rides in the message text, since that is all the exporter ships."""
    for record in records:
        message = record.getMessage()
        if not message.startswith("{"):
            continue
        payload = json.loads(message)
        if payload.get("event") == "discovery_scan_outcome":
            return payload
    raise AssertionError("no discovery_scan_outcome was logged")


# --- the run store (D-11) ------------------------------------------------------------


class RecordingReporter:
    """Keeps every outcome it is handed, as the run store would receive them."""

    def __init__(self) -> None:
        self.outcomes: list[DiscoveryScanOutcome] = []

    def report(self, outcome: DiscoveryScanOutcome) -> None:
        self.outcomes.append(outcome)


class VendorHTTPError(RuntimeError):
    """What an HTTP connector raises: the vendor's answer on `status_code`."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"vendor answered HTTP {status_code}")
        self.status_code = status_code


class DeniedSomewhereConnector(FakeConnector):
    """A connector whose scope has parts: it read what it could and names the rest."""

    def denied_scopes(self) -> Sequence[DeniedScope]:
        return (DeniedScope("projects/acme-dev-456", "permission_denied"),)


def test_a_scan_refused_part_of_its_scope_is_done_with_its_denied_scopes() -> None:
    reporter = RecordingReporter()

    _executor(
        DeniedSomewhereConnector([[_record("a")]]),
        run_reporter=reporter,
    ).execute(_job(), _spec(_config()))

    (outcome,) = reporter.outcomes
    assert (outcome.error, outcome.records_published) == (None, 1)
    assert outcome.denied_scopes == [
        DeniedScope("projects/acme-dev-456", "permission_denied"),
    ]
    assert json.loads(json.dumps(outcome.to_log_payload()))["denied_scopes"] == [
        {"scope": "projects/acme-dev-456", "reason": "permission_denied"},
    ]


def test_a_finished_scan_reports_one_outcome_to_the_run_store() -> None:
    reporter = RecordingReporter()

    _executor(FakeConnector([[_record("a")]]), run_reporter=reporter).execute(
        _job(),
        _spec(_config()),
    )

    (outcome,) = reporter.outcomes
    assert (outcome.error, outcome.error_code, outcome.records_published) == (
        None,
        None,
        1,
    )
    assert outcome.finished_at is not None


@pytest.mark.parametrize(
    "executor_args,spec_args,code",
    [
        (
            {"connector": FakeConnector([], raises=VendorHTTPError(401))},
            {},
            "authentication_failed",
        ),
        (
            {"connector": FakeConnector([], raises=VendorHTTPError(403))},
            {},
            "permission_denied",
        ),
        (
            {"connector": FakeConnector([], raises=VendorHTTPError(500))},
            {},
            "provider_error",
        ),
        (
            {
                "connector": FakeConnector(
                    [],
                    raises=DiscoveryConfigurationError("no base_url"),
                ),
            },
            {},
            "not_configured",
        ),
        (
            {
                "connector": FakeConnector([[_record("a")]]),
                "sink": RaisingSink(fail_on_batch=1),
            },
            {},
            "publication_failed",
        ),
        ({"connector": FakeConnector([], raises=KeyboardInterrupt())}, {}, "cancelled"),
        (
            {"connector": FakeConnector([]), "vendor": "elastic"},
            {},
            "unsupported_vendor",
        ),
        (
            {
                "connector": FakeConnector([]),
                "credentials_client": _credentials_client(
                    {"detail": "denied"},
                    status=403,
                ),
            },
            {},
            "credentials_unavailable",
        ),
        ({"connector": FakeConnector([])}, {"config_id": None}, "invalid_job"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_every_failure_reports_the_code_for_what_failed(
    executor_args: dict,
    spec_args: dict,
    code: str,
) -> None:
    """The run store is told a code, never the error text, so the code has to say
    which step failed: the vendor, its credentials, the publish, or the job itself."""
    reporter = RecordingReporter()

    with pytest.raises(BaseException):
        _executor(run_reporter=reporter, **executor_args).execute(
            _job(),
            _spec(_config(), **spec_args),
        )

    (outcome,) = reporter.outcomes
    assert outcome.error_code is not None
    assert outcome.error_code.value == code
    assert outcome.error_count == 1
