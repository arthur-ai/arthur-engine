"""D-12: the Test Connection executor, against a fake connector and against Jamf's.

What is under test is the contract the Platform and the UI read: the first N mapped
rows and no more, the output-column check naming unmapped columns, reachability that
tells a 401 from a DNS failure, the vendor's error with its credentials removed, and
nothing published anywhere but the one result route.
"""

import io
import logging
import ssl
from datetime import datetime, timezone
from typing import Callable, Iterator, Mapping, Optional, Sequence
from unittest.mock import MagicMock

import pytest
import requests
import responses

from arthur_client_support import TEST_DISCOVERY_SOURCE_SUPPORTED

if not TEST_DISCOVERY_SOURCE_SUPPORTED:
    pytest.skip(
        "installed arthur-client predates TEST_DISCOVERY_SOURCE "
        "(TestDiscoverySourceJobSpec, put_discovery_source_test_result)",
        allow_module_level=True,
    )

# isort: split
from arthur_client.api_bindings import (
    DiscoverySourceConfigSpec,
    DiscoverySourceReachability,
    DiscoverySourcesV1Api,
    DiscoverySourceTestErrorCategory,
    DiscoverySourceTestOutcome,
    Job,
    PutDiscoverySourceTestResult,
    TestDiscoverySourceJobSpec,
    ValidationOutcome,
)
from arthur_client.api_bindings.exceptions import ForbiddenException
from arthur_common.models.agent_discovery_schemas import DiscoveryOutputRecord
from arthur_common.models.agent_governance_schemas import (
    AgentObservations,
    EndpointAgentCreationSource,
    SourceAddress,
)

from discovery.endpoint.jamf.client import JamfError
from discovery.endpoint.jamf.connector import JamfConnector
from job_executors.discovery_output_contract import OutputContractError, check_columns
from job_executors.discovery_scan import (
    AgentFrameworkRecord,
    CorroboratingRecord,
    DiscoveryConfigurationError,
    McpServerDetection,
    McpServerRecord,
    NonAgentRecord,
)
from job_executors.discovery_source_test_executor import (
    PREVIEW_DEADLINE_SECONDS,
    DiscoverySourceTestExecutor,
)
from log_redaction import SecretRedactingFilter

JOB_ID = "77777777-7777-7777-7777-777777777777"
JOB_RUN_ID = "99999999-9999-9999-9999-999999999999"
CONFIG_ID = "33333333-3333-3333-3333-333333333333"
SOURCE_ID = "44444444-4444-4444-4444-444444444444"
CLIENT_SECRET = "shhh-this-is-a-fake-client-secret-42"
JAMF_URL = "https://tenant.jamfcloud.example"


def _spec(
    vendor: str = "fake_vendor",
    preview_limit: int = 4,
    source_fields: Optional[dict[str, str]] = None,
) -> TestDiscoverySourceJobSpec:
    return TestDiscoverySourceJobSpec(
        workspace_id="11111111-1111-1111-1111-111111111111",
        data_plane_id="22222222-2222-2222-2222-222222222222",
        discovery_source_config_id=CONFIG_ID,
        discovery_source_config=DiscoverySourceConfigSpec(
            discovery_source_id=SOURCE_ID,
            name="fake prod",
            vendor=vendor,
            query="",
            query_language="jamf_api",
            lookback_window_seconds=3600,
            source_fields=source_fields,
        ),
        lookback_hours=1,
        test_id="66666666-6666-6666-6666-666666666666",
        preview_limit=preview_limit,
    )


def _job() -> Job:
    job = MagicMock(spec=Job)
    job.id = JOB_ID
    return job


def _record(external_id: str) -> DiscoveryOutputRecord:
    return DiscoveryOutputRecord(
        external_id=external_id,
        name=f"agent-{external_id}",
        last_seen=datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc),
    )


class FakeConnector:
    """Yields the given batches, or raises after them; remembers how far it got."""

    def __init__(
        self,
        batches: Sequence[Sequence[object]] = (),
        raise_after: Optional[BaseException] = None,
    ) -> None:
        self.batches = batches
        self.raise_after = raise_after
        self.yielded = 0
        self.closed = False
        self.seen_credentials: Optional[Mapping[str, Optional[str]]] = None

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[object]]:
        self.seen_credentials = credentials
        try:
            for batch in self.batches:
                self.yielded += 1
                yield batch
            if self.raise_after is not None:
                raise self.raise_after
        finally:
            self.closed = True


def _client(
    credentials: Optional[dict[str, str]] = None,
    credentials_error: Optional[Exception] = None,
) -> MagicMock:
    client = MagicMock(spec=DiscoverySourcesV1Api)
    if credentials_error is not None:
        client.retrieve_discovery_source_credentials.side_effect = credentials_error
    else:
        client.retrieve_discovery_source_credentials.return_value = (
            {"client_id": "fake-client-id", "client_secret": CLIENT_SECRET}
            if credentials is None
            else credentials
        )
    return client


@pytest.fixture
def job_log() -> tuple[logging.Logger, io.StringIO]:
    """A logger shaped like a job's: redacting filter on, output captured."""
    logger = logging.getLogger(f"test-connection-{id(object())}")
    logger.setLevel(logging.INFO)
    logger.addFilter(SecretRedactingFilter())
    stream = io.StringIO()
    logger.addHandler(logging.StreamHandler(stream))
    return logger, stream


def _run(
    connector: object,
    spec: TestDiscoverySourceJobSpec,
    client: MagicMock,
    logger: logging.Logger,
    vendor: str = "fake_vendor",
    clock: Optional[object] = None,
) -> PutDiscoverySourceTestResult:
    kwargs = {"clock": clock} if clock is not None else {}
    return DiscoverySourceTestExecutor(
        client,
        logger,
        connectors={vendor: lambda: connector},
        **kwargs,
    ).execute(_job(), JOB_RUN_ID, spec)


def _delivered(client: MagicMock) -> PutDiscoverySourceTestResult:
    client.put_discovery_source_test_result.assert_called_once()
    kwargs = client.put_discovery_source_test_result.call_args.kwargs
    assert kwargs["job_id"] == JOB_ID
    assert kwargs["job_run_id"] == JOB_RUN_ID
    result: PutDiscoverySourceTestResult = kwargs["put_discovery_source_test_result"]
    return result


def test_returns_the_first_n_mapped_rows_and_stops_reading(job_log) -> None:
    logger, _ = job_log
    connector = FakeConnector(
        batches=[
            [_record("a"), _record("b"), _record("c")],
            [_record("d"), _record("e"), _record("f")],
            [_record("never-read")],
        ],
    )
    client = _client()

    _run(connector, _spec(preview_limit=4), client, logger)

    result = _delivered(client)
    assert result.outcome == DiscoverySourceTestOutcome.SUCCEEDED
    assert result.reachability == DiscoverySourceReachability.REACHABLE
    assert [row["external_id"] for row in result.rows] == ["a", "b", "c", "d"]
    # rows are mapped onto the contract, not the vendor's raw payload
    assert result.rows[0]["name"] == "agent-a"
    assert result.rows[0]["last_seen"] == "2026-09-17T12:00:00Z"
    assert result.truncated is True
    assert result.output_column_check.outcome == ValidationOutcome.PASS
    assert result.error is None
    # the connector was stopped at the limit, not drained
    assert connector.yielded == 2
    assert connector.closed is True
    # credentials were fetched at run time and handed to the connector
    client.retrieve_discovery_source_credentials.assert_called_once_with(CONFIG_ID)
    assert connector.seen_credentials["client_secret"] == CLIENT_SECRET
    # the only write is the result: no publish, no chained job, no run outcome
    assert {name for name, _, _ in client.method_calls} == {
        "retrieve_discovery_source_credentials",
        "put_discovery_source_test_result",
    }


def _corroboration(agent_external_id: str) -> CorroboratingRecord:
    return CorroboratingRecord(
        corroborates=agent_external_id,
        external_id=f"{agent_external_id}:binaries:~/.local/bin/a",
        name=f"agent-{agent_external_id}",
        last_seen=datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc),
        creation_source=EndpointAgentCreationSource(
            vendor="jamf_pro",
            address=SourceAddress(instance="m1", resource_id="~/.local/bin/a"),
            observations=AgentObservations(),
        ),
    )


def test_a_corroboration_is_not_a_row_of_its_own(job_log) -> None:
    """A row per agent, as the sinks count them. A corroboration as a row would read as
    the same agent again, and spend the limit on it."""
    logger, _ = job_log
    connector = FakeConnector(
        batches=[[_record("a"), _corroboration("a"), _record("b"), _record("c")]],
    )
    client = _client()

    _run(connector, _spec(preview_limit=2), client, logger)

    assert [row["external_id"] for row in _delivered(client).rows] == ["a", "b"]


@pytest.mark.parametrize(
    "found",
    [
        McpServerRecord(
            external_id="litellm:gw:mcp_server:github",
            name="github",
            last_seen=datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc),
            detection=McpServerDetection.CALLED,
        ),
        AgentFrameworkRecord(
            external_id="m1:langchain",
            name="LangChain",
            last_seen=datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc),
        ),
    ],
    ids=lambda r: r.RECORD_CLASS.value,
)
def test_a_record_that_is_not_an_agent_is_not_a_preview_row(
    job_log,
    found: NonAgentRecord,
) -> None:
    """The preview lists the agents a scan would create, and a server or a library
    is not one."""
    logger, _ = job_log
    connector = FakeConnector(batches=[[_record("a"), found, _record("b")]])
    client = _client()

    _run(connector, _spec(), client, logger)

    assert [row["external_id"] for row in _delivered(client).rows] == ["a", "b"]


def test_a_401_is_reachable_and_surfaces_the_vendors_error_redacted(job_log) -> None:
    logger, log = job_log
    connector = FakeConnector(
        raise_after=JamfError(
            f"Jamf token request failed with HTTP 401 for client_secret={CLIENT_SECRET} "
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.minted.at.runtime",
        ),
    )
    client = _client()

    _run(connector, _spec(), client, logger)

    result = _delivered(client)
    assert result.outcome == DiscoverySourceTestOutcome.FAILED
    # a rejected credential proves the host answered
    assert result.reachability == DiscoverySourceReachability.REACHABLE
    assert result.error.category == DiscoverySourceTestErrorCategory.AUTHENTICATION
    assert result.error.vendor_status_code == 401
    assert "HTTP 401" in result.error.message
    assert result.error.message.startswith("JamfError: ")
    for leaked in (CLIENT_SECRET, "eyJhbGciOiJIUzI1NiJ9"):
        assert leaked not in result.error.message
        assert leaked not in log.getvalue()
    assert "[redacted]" in result.error.message
    # no rows were read, so nothing was checked -- distinct from a check that passed
    assert result.rows == []
    assert result.output_column_check is None


def test_jamfs_real_401_is_reported_as_authentication(job_log) -> None:
    """The real connector against a Jamf that rejects the client credentials."""
    logger, log = job_log
    client = _client()
    with responses.RequestsMock() as mock:
        mock.add(
            responses.POST,
            f"{JAMF_URL}/api/oauth/token",
            status=401,
            body=f'{{"error":"invalid_client","echo":"{CLIENT_SECRET}"}}',
        )
        _run(
            JamfConnector(),
            _spec(vendor="jamf_pro", source_fields={"base_url": JAMF_URL}),
            client,
            logger,
            vendor="jamf_pro",
        )

    result = _delivered(client)
    assert result.outcome == DiscoverySourceTestOutcome.FAILED
    assert result.reachability == DiscoverySourceReachability.REACHABLE
    assert result.error.category == DiscoverySourceTestErrorCategory.AUTHENTICATION
    assert result.error.vendor_status_code == 401
    assert result.error.message == (
        "JamfError: Jamf token request failed with HTTP 401"
    )
    assert CLIENT_SECRET not in log.getvalue()


def test_an_unreachable_host_is_not_an_authentication_failure(job_log) -> None:
    logger, _ = job_log
    client = _client()
    with responses.RequestsMock() as mock:
        mock.add(
            responses.POST,
            f"{JAMF_URL}/api/oauth/token",
            body=requests.ConnectionError(
                "Failed to resolve 'tenant.jamfcloud.example'",
            ),
        )
        _run(
            JamfConnector(),
            _spec(vendor="jamf_pro", source_fields={"base_url": JAMF_URL}),
            client,
            logger,
            vendor="jamf_pro",
        )

    result = _delivered(client)
    assert result.reachability == DiscoverySourceReachability.UNREACHABLE
    assert result.error.category == DiscoverySourceTestErrorCategory.NETWORK
    assert result.error.vendor_status_code is None


def test_a_wrapped_connection_timeout_reads_as_unreachable(job_log) -> None:
    logger, _ = job_log
    try:
        try:
            raise requests.ConnectTimeout("connect timed out")
        except requests.ConnectTimeout as exc:
            raise JamfError("Jamf GET /api/v1/computers-inventory unreachable") from exc
    except JamfError as wrapped:
        error = wrapped
    client = _client()

    _run(FakeConnector(raise_after=error), _spec(), client, logger)

    result = _delivered(client)
    assert result.reachability == DiscoverySourceReachability.UNREACHABLE
    assert result.error.category == DiscoverySourceTestErrorCategory.TIMEOUT


@pytest.mark.parametrize(
    ("timeout", "reachability"),
    [
        (requests.ReadTimeout("read timed out"), DiscoverySourceReachability.REACHABLE),
        (TimeoutError("timed out"), DiscoverySourceReachability.UNREACHABLE),
    ],
)
def test_a_timeout_under_a_connection_error_is_still_a_timeout(
    job_log,
    timeout: BaseException,
    reachability: DiscoverySourceReachability,
) -> None:
    logger, _ = job_log
    try:
        try:
            raise timeout
        except type(timeout) as exc:
            raise ConnectionError("connection aborted") from exc
    except ConnectionError as wrapped:
        error = wrapped
    client = _client()

    _run(FakeConnector(raise_after=error), _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.TIMEOUT
    assert result.reachability == reachability


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("PermissionDenied", DiscoverySourceTestErrorCategory.AUTHORIZATION),
        ("Unauthenticated", DiscoverySourceTestErrorCategory.AUTHENTICATION),
    ],
)
def test_a_google_api_status_is_read_from_its_code(
    job_log,
    name: str,
    category: DiscoverySourceTestErrorCategory,
) -> None:
    google_exceptions = pytest.importorskip("google.api_core.exceptions")
    logger, _ = job_log
    error = getattr(google_exceptions, name)("Permission denied on resource")
    client = _client()

    _run(FakeConnector(raise_after=error), _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == category
    assert result.reachability == DiscoverySourceReachability.REACHABLE


def test_a_code_that_is_not_an_http_status_is_ignored(job_log) -> None:
    logger, _ = job_log

    class GrpcStyleError(Exception):
        code = "PERMISSION_DENIED"  # not an int: says nothing about HTTP

    client = _client()

    _run(FakeConnector(raise_after=GrpcStyleError("denied")), _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category != DiscoverySourceTestErrorCategory.AUTHORIZATION


class _VendorError(Exception):
    """A connector's vendor error carrying the status on an attribute, as Splunk's,
    Elastic's and Jamf's do."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _raised_from(outer: BaseException, cause: BaseException) -> BaseException:
    try:
        try:
            raise cause
        except type(cause) as exc:
            raise outer from exc
    except type(outer) as wrapped:
        return wrapped


@pytest.mark.parametrize(
    ("error", "batches", "reachability", "status"),
    [
        pytest.param(
            _raised_from(
                DiscoveryConfigurationError("gateway gw-1 is not in this account"),
                _VendorError("GET /gateways/gw-1 failed with HTTP 404", 404),
            ),
            [],
            DiscoverySourceReachability.REACHABLE,
            404,
            id="raised-from-the-vendors-404",
        ),
        pytest.param(
            DiscoveryConfigurationError("the key is not an admin key"),
            [[_record("1")]],
            DiscoverySourceReachability.REACHABLE,
            None,
            id="after-a-batch",
        ),
        pytest.param(
            DiscoveryConfigurationError("Splunk refused the query (HTTP 400)"),
            [],
            DiscoverySourceReachability.REACHABLE,
            400,
            id="status-in-its-own-message",
        ),
        pytest.param(
            # Splunk's current form: reworded and unchained to dodge the status lookup
            DiscoveryConfigurationError("Splunk refused the query (status 400)"),
            [],
            DiscoverySourceReachability.UNKNOWN,
            None,
            id="splunks-unchained-workaround",
        ),
    ],
)
def test_a_configuration_error_anywhere_in_the_chain_is_configuration(
    job_log,
    error: BaseException,
    batches: Sequence[Sequence[object]],
    reachability: DiscoverySourceReachability,
    status: Optional[int],
) -> None:
    """The connector's own verdict wins over any status, as it does for a scan, which
    reports the same failure NOT_CONFIGURED."""
    logger, _ = job_log
    client = _client()

    _run(FakeConnector(batches=batches, raise_after=error), _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.CONFIGURATION
    assert result.reachability == reachability
    assert result.error.vendor_status_code == status


def test_a_status_written_into_the_outermost_message_is_still_read(job_log) -> None:
    """Jamf's retries-exhausted error carries its last status only in its text."""
    logger, _ = job_log
    error = _VendorError(
        "Jamf GET /api/v1/computers-inventory still failing after 3 attempts (HTTP 503)",
    )
    client = _client()

    _run(FakeConnector(raise_after=error), _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.VENDOR_ERROR
    assert result.error.vendor_status_code == 503
    assert result.reachability == DiscoverySourceReachability.REACHABLE


def test_a_status_quoted_in_a_deeper_message_is_not_read(job_log) -> None:
    """A cause's text can quote a vendor body or an earlier attempt; only the
    outermost message is the connector's own account of the failure."""
    logger, _ = job_log
    error = _raised_from(
        RuntimeError("the inventory export was abandoned"),
        Exception("upstream proxy said: HTTP 401 Unauthorized"),
    )
    client = _client()

    _run(FakeConnector(raise_after=error), _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.VENDOR_ERROR
    assert result.error.vendor_status_code is None


def test_a_missing_field_is_configuration_with_reachability_unknown(job_log) -> None:
    logger, _ = job_log
    client = _client()

    # no base_url source field: the Jamf connector refuses before any request
    _run(JamfConnector(), _spec(vendor="jamf_pro"), client, logger, vendor="jamf_pro")

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.CONFIGURATION
    assert result.reachability == DiscoverySourceReachability.UNKNOWN
    assert "base_url" in result.error.message


class EagerConnector:
    """A connector whose scan() is a plain function that validates before returning."""

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[object]]:
        raise ValueError(
            f"source field 'base_url' is required; got {credentials['client_secret']}",
        )


def test_a_connector_that_refuses_eagerly_is_configuration_not_internal(
    job_log,
) -> None:
    logger, _ = job_log
    client = _client()

    _run(EagerConnector(), _spec(), client, logger)

    result = _delivered(client)
    assert result.outcome == DiscoverySourceTestOutcome.FAILED
    assert result.error.category == DiscoverySourceTestErrorCategory.CONFIGURATION
    assert result.reachability == DiscoverySourceReachability.UNKNOWN
    assert "base_url" in result.error.message
    assert CLIENT_SECRET not in result.error.message


def _chained(outer: BaseException, cause: BaseException) -> BaseException:
    outer.__cause__ = cause
    return outer


def test_a_refused_certificate_is_configuration_on_a_reachable_host(job_log) -> None:
    """requests' SSLError is a ConnectionError, but a refused certificate is a host
    that answered; the fix is the source's TLS settings, not the network."""
    logger, _ = job_log
    connector = FakeConnector(
        raise_after=_chained(
            RuntimeError(
                "Splunk POST /services/search/v2/jobs: TLS verification failed",
            ),
            requests.exceptions.SSLError(
                "certificate verify failed: Hostname mismatch",
            ),
        ),
    )
    client = _client()

    _run(connector, _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.CONFIGURATION
    assert result.reachability == DiscoverySourceReachability.REACHABLE


def test_a_ca_bundle_that_will_not_load_is_configuration_not_network(job_log) -> None:
    """A bare ssl.SSLError from loading a CA is local; nothing was sent anywhere."""
    logger, _ = job_log
    connector = FakeConnector(
        raise_after=_chained(
            ValueError("source's ca_certificate is not a PEM certificate"),
            ssl.SSLError("no start line: cadata does not contain a certificate"),
        ),
    )
    client = _client()

    _run(connector, _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.CONFIGURATION
    assert result.reachability == DiscoverySourceReachability.UNKNOWN


def test_columns_a_connector_refuses_inside_scan_are_an_output_contract_failure(
    job_log,
) -> None:
    """The SIEM connectors check the result's columns before building a record, so
    the refusal arrives from `scan` rather than from `check_batch`."""
    logger, _ = job_log
    check = check_columns(["external_id", "agentName", "last_seen"])
    connector = FakeConnector(
        raise_after=OutputContractError(
            "Source config does not satisfy the discovery output contract: missing "
            "name; agentName not described by the contract.",
            check,
        ),
    )
    client = _client()

    _run(connector, _spec(), client, logger)

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.OUTPUT_CONTRACT
    assert result.reachability == DiscoverySourceReachability.REACHABLE
    assert result.output_column_check.outcome == ValidationOutcome.FAIL
    assert result.output_column_check.missing_columns == ["name"]
    assert result.output_column_check.unmapped_columns == ["agentName"]


def test_unmapped_columns_are_named_and_the_raw_rows_shown(job_log) -> None:
    logger, _ = job_log
    connector = FakeConnector(
        batches=[
            [
                {
                    "external_id": "a",
                    "agentName": "Copilot",
                    "last_seen": "2026-09-17T12:00:00Z",
                    "note": f"token {CLIENT_SECRET}",
                },
            ],
        ],
    )
    client = _client()

    _run(connector, _spec(), client, logger)

    result = _delivered(client)
    assert result.outcome == DiscoverySourceTestOutcome.FAILED
    assert result.error.category == DiscoverySourceTestErrorCategory.OUTPUT_CONTRACT
    assert result.reachability == DiscoverySourceReachability.REACHABLE
    assert result.output_column_check.outcome == ValidationOutcome.FAIL
    assert "name" in result.output_column_check.missing_columns
    assert set(result.output_column_check.unmapped_columns) == {"agentName", "note"}
    assert "agentName" in result.error.message
    # the row the source returned, so the mistake is visible -- credentials removed
    assert result.rows[0]["agentName"] == "Copilot"
    assert CLIENT_SECRET not in str(result.rows)


def test_an_empty_source_succeeds_without_a_column_check(job_log) -> None:
    logger, _ = job_log
    client = _client()

    _run(FakeConnector(batches=[[], []]), _spec(), client, logger)

    result = _delivered(client)
    assert result.outcome == DiscoverySourceTestOutcome.SUCCEEDED
    assert result.rows == []
    assert result.truncated is False
    assert result.output_column_check is None
    assert result.error is None


def test_the_deadline_stops_reading_and_keeps_what_was_read(job_log) -> None:
    logger, _ = job_log
    ticks = iter([0.0, PREVIEW_DEADLINE_SECONDS + 1])
    connector = FakeConnector(batches=[[_record("a")], [_record("b")]])
    client = _client()

    _run(connector, _spec(preview_limit=10), client, logger, clock=lambda: next(ticks))

    result = _delivered(client)
    assert result.outcome == DiscoverySourceTestOutcome.SUCCEEDED
    assert [row["external_id"] for row in result.rows] == ["a"]
    assert result.truncated is True
    assert connector.yielded == 1


class PagingConnector:
    """Pages a source that never yields, asking the stop check between pages, as Jamf
    does on a fleet with no discovered agents."""

    def __init__(self, pages: int, records_on_first_page: int = 0) -> None:
        self.pages = pages
        self.records_on_first_page = records_on_first_page
        self.pages_read = 0
        self.should_stop: Callable[[], bool] = lambda: False

    def stop_when(self, should_stop: Callable[[], bool]) -> None:
        self.should_stop = should_stop

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[object]]:
        for page in range(self.pages):
            self.pages_read += 1
            if page == 0 and self.records_on_first_page:
                yield [_record(str(i)) for i in range(self.records_on_first_page)]
            if self.should_stop():
                return


class SteppingClock:
    """Starts at zero and advances by `step` on every read."""

    def __init__(self, step: float) -> None:
        self.now = -step
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def test_the_deadline_stops_a_connector_that_never_yields(job_log) -> None:
    logger, stream = job_log
    connector = PagingConnector(pages=10_000)
    client = _client()

    # Ten seconds a page: the deadline passes on the twelfth.
    _run(connector, _spec(), client, logger, clock=SteppingClock(10.0))

    result = _delivered(client)
    assert connector.pages_read == 12
    # no answer is not an empty answer: a failed TIMEOUT, not a success with no rows
    assert result.outcome == DiscoverySourceTestOutcome.FAILED
    assert result.error.category == DiscoverySourceTestErrorCategory.TIMEOUT
    assert result.reachability == DiscoverySourceReachability.UNKNOWN
    assert "No rows arrived within the 120s test deadline" in result.error.message
    assert result.rows == []
    assert result.truncated is True
    assert result.output_column_check is None
    assert stream.getvalue().count("Test stopped at its 120s deadline") == 1


def test_a_connector_stopped_at_the_deadline_keeps_what_it_yielded(job_log) -> None:
    logger, _ = job_log
    connector = PagingConnector(pages=10_000, records_on_first_page=2)
    client = _client()

    _run(connector, _spec(preview_limit=10), client, logger, clock=SteppingClock(10.0))

    result = _delivered(client)
    assert connector.pages_read < 20
    assert result.outcome == DiscoverySourceTestOutcome.SUCCEEDED
    assert [row["external_id"] for row in result.rows] == ["0", "1"]
    assert result.truncated is True


def test_the_deadline_is_checked_on_an_empty_batch(job_log) -> None:
    """A connector without a stop check that yields [] as a heartbeat is bounded too."""
    logger, _ = job_log
    connector = FakeConnector(batches=[[]] * 10_000)
    client = _client()

    _run(connector, _spec(), client, logger, clock=SteppingClock(10.0))

    result = _delivered(client)
    assert connector.yielded == 12
    assert connector.closed is True
    assert result.outcome == DiscoverySourceTestOutcome.FAILED
    assert result.error.category == DiscoverySourceTestErrorCategory.TIMEOUT
    assert result.truncated is True


def test_a_source_that_ends_before_the_deadline_is_not_truncated(job_log) -> None:
    logger, _ = job_log
    connector = PagingConnector(pages=3)
    client = _client()

    _run(connector, _spec(), client, logger, clock=SteppingClock(1.0))

    result = _delivered(client)
    assert connector.pages_read == 3
    assert result.truncated is False
    # a source that ended with no rows did answer: empty, and a success
    assert result.outcome == DiscoverySourceTestOutcome.SUCCEEDED
    assert result.rows == []


def test_an_unsupported_vendor_never_reads_credentials(job_log) -> None:
    logger, _ = job_log
    client = _client()

    DiscoverySourceTestExecutor(client, logger, connectors={}).execute(
        _job(),
        JOB_RUN_ID,
        _spec(vendor="splunk_enterprise"),
    )

    result = _delivered(client)
    assert result.error.category == DiscoverySourceTestErrorCategory.UNSUPPORTED_VENDOR
    assert result.reachability == DiscoverySourceReachability.UNKNOWN
    assert "splunk_enterprise" in result.error.message
    client.retrieve_discovery_source_credentials.assert_not_called()


def test_refused_credentials_are_reported_not_scanned(job_log) -> None:
    logger, _ = job_log
    connector = FakeConnector(batches=[[_record("a")]])
    client = _client(credentials_error=ForbiddenException(status=403, reason="no"))

    _run(connector, _spec(), client, logger)

    result = _delivered(client)
    assert (
        result.error.category
        == DiscoverySourceTestErrorCategory.CREDENTIALS_UNAVAILABLE
    )
    assert "HTTP 403" in result.error.message
    assert connector.yielded == 0


def test_a_result_that_cannot_be_delivered_fails_the_job(job_log) -> None:
    logger, _ = job_log
    client = _client()
    client.put_discovery_source_test_result.side_effect = RuntimeError("platform down")

    with pytest.raises(RuntimeError, match="platform down"):
        _run(FakeConnector(batches=[[_record("a")]]), _spec(), client, logger)
