"""The Vertex AI Agent Engine connector, against a fake Vertex SDK.

The test that matters most is the verbatim one. Tasks the legacy Vertex poller created
are mapped by Google's resource name exactly as the API returned it -- with the project
NUMBER in it -- and GenAI Engine joins a record to such a task only when a service name
matches that key byte for byte. A record that rebuilt the name from the configured project
ID would look right in every other test and mint a duplicate task for every agent a
customer already has.

The failure tests guard the other half of what an admin sees: a key Google refuses and
a project the key cannot read must arrive as `authentication_failed` and
`permission_denied`, not as the `provider_error` that sends them to Google's status page.
"""

import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence

import httpx
import pytest
from arthur_client.api_bindings import DiscoverySourceConfigSpec
from arthur_common.models.agent_governance_schemas import (
    CloudAgentCreationSource,
    RunsOn,
)
from google.auth.credentials import Credentials
from google.auth.exceptions import RefreshError, TransportError
from google.genai.errors import APIError, ClientError, ServerError

from discovery import gcp_credentials, source_connectors
from discovery.cloud.gcp_vertex import connector as vertex
from discovery.cloud.gcp_vertex.connector import (
    ALLOW_ADC_ENV_VAR,
    DEFAULT_LOCATION,
    VENDOR,
    AgentEngineLister,
    VertexAgentEngineConnector,
    VertexScanError,
    VertexSettings,
    credentials_from,
    engine_location,
    find_engine_regions,
    parse_resource_name,
    settings_from,
)
from discovery.gcp_projects import ResourceManagerError, WalkStopped
from job_executors.discovery_output_contract import check_batch
from job_executors.discovery_scan import (
    DENIED_PERMISSION,
    DENIED_UNREACHABLE,
    AcceptsStopCheck,
    DeniedScope,
    DiscoveryConfigurationError,
    DiscoveryErrorCode,
    DiscoveryPublishResult,
    DiscoveryScanOutcome,
    ReportsDeniedScopes,
    failure_code,
    run_source_scan,
)

LOG = logging.getLogger("discovery-test")

# The shape of the real data in the GCP test project: an ID in the source, a NUMBER in
# the resource names the API returns.
PROJECT_ID = "example-project-123456"
PROJECT_NUMBER = "123456789012"
PERSONAL_ASSISTANT = (
    f"projects/{PROJECT_NUMBER}/locations/us-central1/"
    "reasoningEngines/1111111111111111111"
)
IMAGE_SCORING = (
    f"projects/{PROJECT_NUMBER}/locations/us-central1/"
    "reasoningEngines/2222222222222222222"
)
UPDATED = datetime(2026, 1, 8, 16, 34, 10, tzinfo=timezone.utc)
CREATED = datetime(2026, 1, 6, 19, 43, 33, tzinfo=timezone.utc)

FIELDS = {"project_id": PROJECT_ID, "location": "us-central1"}
FAKE_KEY = {
    "type": "service_account",
    "project_id": PROJECT_ID,
    "private_key_id": "abc123",
    "private_key": "-----BEGIN PRIVATE KEY-----\nNOT-A-REAL-KEY\n-----END PRIVATE KEY-----\n",
    "client_email": "discovery@example-project-123456.iam.gserviceaccount.com",
    "client_id": "1234567890",
    "token_uri": "https://oauth2.googleapis.com/token",
}
CREDS = {"service_account_key": json.dumps(FAKE_KEY)}


def engine(
    name: str,
    display_name: Optional[str] = None,
    update_time: Optional[datetime] = UPDATED,
    create_time: Optional[datetime] = CREATED,
) -> SimpleNamespace:
    """An object shaped like the SDK's AgentEngine: the fields live on `api_resource`."""
    return SimpleNamespace(
        api_resource=SimpleNamespace(
            name=name,
            display_name=display_name,
            update_time=update_time,
            create_time=create_time,
        ),
    )


class FakeLister:
    def __init__(self, engines: Iterable[Any]) -> None:
        self.engines = list(engines)
        self.calls: list[tuple[VertexSettings, Optional[Credentials]]] = []

    def __call__(
        self,
        settings: VertexSettings,
        credentials: Optional[Credentials],
    ) -> Iterable[Any]:
        self.calls.append((settings, credentials))
        return iter(self.engines)


def refused_search(
    scope: str,
    credentials: Optional[Credentials],
    should_stop: Callable[[], bool],
) -> Iterable[tuple[str, str]]:
    raise ResourceManagerError("HTTP 403: permission denied", status_code=403)


@pytest.fixture(autouse=True)
def no_region_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every connector a test builds without a region finder of its own is refused the
    Cloud Asset Inventory search, and without locations of its own has us-central1 as
    the only documented Agent Engine location, so a blank `location` lists us-central1
    as the legacy poller did: what the tests written before the search assume. The
    search's own tests pass a finder, and the sweep's own tests pass locations or read
    `REAL_LOCATIONS`."""
    monkeypatch.setattr(vertex, "find_engine_regions", refused_search)
    monkeypatch.setattr(vertex, "AGENT_ENGINE_LOCATIONS", (DEFAULT_LOCATION,))


# Taken before the fixture above replaces them.
REAL_LOCATIONS = vertex.AGENT_ENGINE_LOCATIONS


@pytest.fixture
def config() -> DiscoverySourceConfigSpec:
    return DiscoverySourceConfigSpec.model_construct(
        name="vertex",
        vendor=VENDOR,
        query=None,
    )


@pytest.fixture
def stub_key_loader(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stands in for google-auth's key parser, which would reject the fake PEM."""
    loaded: list[dict[str, Any]] = []

    def from_service_account_info(info: dict[str, Any], scopes: list[str]) -> Any:
        loaded.append({"info": info, "scopes": scopes})
        return SimpleNamespace(service_account_email=info["client_email"])

    monkeypatch.setattr(
        gcp_credentials.service_account.Credentials,
        "from_service_account_info",
        staticmethod(from_service_account_info),
    )
    return loaded


def scan(
    lister: AgentEngineLister,
    config: DiscoverySourceConfigSpec,
    creds: Optional[dict[str, Optional[str]]] = None,
    fields: Optional[dict[str, str]] = None,
) -> list[list[Any]]:
    return [
        list(batch)
        for batch in VertexAgentEngineConnector(lister=lister).scan(
            config,
            24,
            CREDS if creds is None else creds,
            FIELDS if fields is None else fields,
            LOG,
        )
    ]


# --- identity: the no-duplicate rule ------------------------------------------------


def test_external_id_and_service_names_are_the_api_resource_name_verbatim(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = FakeLister(
        [
            engine(PERSONAL_ASSISTANT, "personal-assistant"),
            engine(IMAGE_SCORING, "image-scoring"),
        ],
    )
    [batch] = scan(lister, config)

    assert [r.external_id for r in batch] == [PERSONAL_ASSISTANT, IMAGE_SCORING]
    # Beside the verbatim name, the agent engine key the agent's Cloud Trace record carries
    assert [r.service_names for r in batch] == [
        [PERSONAL_ASSISTANT, f"{PROJECT_ID}/us-central1/1111111111111111111"],
        [IMAGE_SCORING, f"{PROJECT_ID}/us-central1/2222222222222222222"],
    ]
    # Their traces are read from Cloud Trace by the same key
    assert [
        (
            r.creation_source.trace_source.connector_type,
            r.creation_source.trace_source.locator,
        )
        for r in batch
    ] == [
        ("google_cloud_trace", f"{PROJECT_ID}/us-central1/1111111111111111111"),
        ("google_cloud_trace", f"{PROJECT_ID}/us-central1/2222222222222222222"),
    ]
    # The configured project ID must not leak into the identity: the legacy mapping key
    # carries the project number, and only the verbatim string matches it.
    for record in batch:
        assert PROJECT_ID not in record.external_id
        assert PROJECT_NUMBER in record.external_id


def test_a_record_carries_cloud_provenance_with_project_region_and_engine_id(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    [[record]] = scan(
        FakeLister([engine(PERSONAL_ASSISTANT, "personal-assistant")]),
        config,
    )

    assert record.name == "personal-assistant"
    assert record.last_seen == UPDATED
    assert record.runs_on is RunsOn.GCP
    source = record.creation_source
    assert isinstance(source, CloudAgentCreationSource)
    assert source.vendor == "gcp_vertex"
    assert source.address.instance == PROJECT_ID
    assert source.address.scope == "us-central1"
    assert source.address.resource_id == "1111111111111111111"
    assert source.address.query is None


def test_region_comes_from_the_resource_name_not_the_configured_location(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    name = f"projects/{PROJECT_NUMBER}/locations/europe-west1/reasoningEngines/42"
    [[record]] = scan(FakeLister([engine(name, "eu-agent")]), config)
    assert record.creation_source.address.scope == "europe-west1"


def test_output_satisfies_the_discovery_output_contract(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    [batch] = scan(
        FakeLister([engine(PERSONAL_ASSISTANT, "personal-assistant")]),
        config,
    )
    check_batch(batch, "Source config 'vertex' (gcp_vertex)")


# --- fields the API may leave out -------------------------------------------------


def test_display_name_falls_back_to_the_engine_id(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    [[record]] = scan(
        FakeLister([engine(PERSONAL_ASSISTANT, display_name=None)]),
        config,
    )
    assert record.name == "1111111111111111111"


def test_last_seen_falls_back_to_create_time(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    [[record]] = scan(
        FakeLister([engine(PERSONAL_ASSISTANT, "a", update_time=None)]),
        config,
    )
    assert record.last_seen == CREATED


def test_an_engine_with_no_timestamps_is_skipped_not_dated_to_the_scan(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    lister = FakeLister(
        [
            engine(PERSONAL_ASSISTANT, "a", update_time=None, create_time=None),
            engine(IMAGE_SCORING, "b"),
        ],
    )
    with caplog.at_level(logging.WARNING):
        [batch] = scan(lister, config)
    assert [r.external_id for r in batch] == [IMAGE_SCORING]
    assert "neither an update nor a create time" in caplog.text


@pytest.mark.parametrize(
    "name",
    [
        "",
        "reasoningEngines/1",
        f"projects/{PROJECT_NUMBER}/locations/us-central1/agents/1",
        f"projects/{PROJECT_NUMBER}/locations//reasoningEngines/1",
        f"projects/{PROJECT_NUMBER}/locations/us-central1/reasoningEngines/1/extra",
    ],
)
def test_an_unaddressable_resource_name_is_skipped(
    name: str,
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    assert scan(FakeLister([engine(name, "x")]), config) == []


def test_parse_resource_name() -> None:
    assert parse_resource_name(PERSONAL_ASSISTANT) == (
        PROJECT_NUMBER,
        "us-central1",
        "1111111111111111111",
    )


def test_records_are_batched(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vertex, "BATCH_SIZE", 2)
    names = [
        f"projects/{PROJECT_NUMBER}/locations/us-central1/reasoningEngines/{i}"
        for i in range(5)
    ]
    batches = scan(FakeLister([engine(n, n) for n in names]), config)
    assert [len(b) for b in batches] == [2, 2, 1]


def test_an_empty_project_yields_nothing(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    assert scan(FakeLister([]), config) == []


# --- settings ----------------------------------------------------------------------


def test_project_and_location_reach_the_lister(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = FakeLister([])
    scan(lister, config, fields={"project_id": " my-proj ", "location": "asia-east1"})
    [(settings, _)] = lister.calls
    assert settings == VertexSettings(project_id="my-proj", location="asia-east1")


@pytest.mark.parametrize("location", [None, "", "  "])
def test_a_blank_location_asks_for_no_region(location: Optional[str]) -> None:
    """Blank is not us-central1 any more: the regions are found. See below."""
    fields = {"project_id": "my-proj"}
    if location is not None:
        fields["location"] = location
    assert settings_from(fields).locations == ()


def test_a_missing_project_id_is_named() -> None:
    with pytest.raises(ValueError, match="project_id"):
        settings_from({"location": "us-central1"})


# --- credentials -------------------------------------------------------------------


def test_a_service_account_key_is_loaded_with_the_cloud_platform_scope(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = FakeLister([])
    scan(lister, config)
    [loaded] = stub_key_loader
    assert loaded["info"] == FAKE_KEY
    assert loaded["scopes"] == ["https://www.googleapis.com/auth/cloud-platform"]
    [(_, credentials)] = lister.calls
    assert credentials is not None


def test_a_keyless_source_fails_unless_the_engine_opts_in_to_adc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ALLOW_ADC_ENV_VAR, raising=False)
    with pytest.raises(ValueError, match="service_account_key") as exc:
        credentials_from({}, LOG)
    assert ALLOW_ADC_ENV_VAR in str(exc.value)

    monkeypatch.setenv(ALLOW_ADC_ENV_VAR, "false")
    with pytest.raises(ValueError):
        credentials_from({"service_account_key": ""}, LOG)


def test_a_keyless_source_uses_adc_when_the_engine_opts_in(
    config: DiscoverySourceConfigSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ALLOW_ADC_ENV_VAR, "true")
    lister = FakeLister([engine(PERSONAL_ASSISTANT, "personal-assistant")])
    [[record]] = scan(lister, config, creds={"service_account_key": None})
    [(_, credentials)] = lister.calls
    assert credentials is None  # None tells the SDK to use ADC
    assert record.external_id == PERSONAL_ASSISTANT


def test_a_key_is_used_even_when_adc_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    monkeypatch.setenv(ALLOW_ADC_ENV_VAR, "true")
    assert credentials_from(CREDS, LOG) is not None
    assert len(stub_key_loader) == 1


def test_a_key_that_is_not_json_is_reported_without_its_content() -> None:
    secret = '{"type": "service_account", "private_key": "SUPER-SECRET"'
    with pytest.raises(ValueError, match="not valid JSON") as exc:
        credentials_from({"service_account_key": secret}, LOG)
    assert "SUPER-SECRET" not in str(exc.value)
    assert exc.value.__cause__ is None
    # The source's to fix, not Google's error.
    assert failure_code(exc.value) is DiscoveryErrorCode.NOT_CONFIGURED


@pytest.mark.parametrize(
    "key",
    [
        json.dumps({"type": "authorized_user", "refresh_token": "x"}),
        json.dumps({"type": "external_account", "credential_source": {"file": "/x"}}),
        json.dumps(["not", "an", "object"]),
    ],
)
def test_only_service_account_keys_are_accepted(key: str) -> None:
    """External-account configs can name an executable or a file on the engine's disk,
    which is not something a source's author should be able to point the engine at."""
    with pytest.raises(ValueError, match="not a service account key"):
        credentials_from({"service_account_key": key}, LOG)


def test_the_scan_never_logs_key_material(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG):
        scan(FakeLister([engine(PERSONAL_ASSISTANT, "personal-assistant")]), config)
    assert "NOT-A-REAL-KEY" not in caplog.text
    assert "abc123" not in caplog.text
    assert PROJECT_ID in caplog.text  # the project is not a secret, and names the scan


# --- failures: what Google answered -------------------------------------------------


def google_error(code: int, status: str) -> APIError:
    """An error shaped like the SDK raises it: the status on `.code`, not `.status_code`."""
    body = {
        "error": {
            "code": code,
            "message": f"Permission denied on resource project {PROJECT_ID}.",
            "status": status,
        },
    }
    error: APIError = (ClientError if code < 500 else ServerError)(code, body, None)
    return error


class FailingLister:
    """Lists `engines`, then raises -- the way a page Google refuses part-way fails."""

    def __init__(self, error: BaseException, engines: Iterable[Any] = ()) -> None:
        self.error = error
        self.engines = list(engines)

    def __call__(
        self,
        settings: VertexSettings,
        credentials: Optional[Credentials],
    ) -> Iterator[Any]:
        yield from self.engines
        raise self.error


class AcceptingSink:
    def __init__(self) -> None:
        self.published: list[str] = []

    def publish(
        self,
        workspace_id: str,
        data_plane_id: str,
        config: DiscoverySourceConfigSpec,
        records: Sequence[Any],
    ) -> DiscoveryPublishResult:
        self.published.extend(r.external_id for r in records)
        return DiscoveryPublishResult(accepted=len(records))


@pytest.mark.parametrize(
    ("code", "status", "expected"),
    [
        (401, "UNAUTHENTICATED", DiscoveryErrorCode.AUTHENTICATION_FAILED),
        (403, "PERMISSION_DENIED", DiscoveryErrorCode.PERMISSION_DENIED),
        (404, "NOT_FOUND", DiscoveryErrorCode.PROVIDER_ERROR),
        (503, "UNAVAILABLE", DiscoveryErrorCode.PROVIDER_ERROR),
    ],
)
def test_a_google_api_error_is_classified_by_the_status_it_carries(
    code: int,
    status: str,
    expected: DiscoveryErrorCode,
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    error = google_error(code, status)
    raised_type = type(error)
    message = str(error)

    with pytest.raises(raised_type) as exc:
        scan(FailingLister(error), config)

    # The SDK's own exception, re-raised: same object, same type, same message. Only
    # the attribute `failure_code` reads has been added.
    assert exc.value is error
    assert type(exc.value) is raised_type
    assert str(exc.value) == message
    assert getattr(exc.value, "status_code") == code
    assert failure_code(exc.value) is expected


def test_a_lister_that_fails_on_the_call_is_classified_too(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    error = google_error(403, "PERMISSION_DENIED")

    def refuse(settings: VertexSettings, credentials: Optional[Credentials]) -> Any:
        raise error

    with pytest.raises(ClientError) as exc:
        scan(refuse, config)
    assert failure_code(exc.value) is DiscoveryErrorCode.PERMISSION_DENIED


def test_a_denied_project_reaches_the_run_as_permission_denied(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through the scan loop, which is what writes the code to the run.

    The engine listed before the refusal is still published, and the exception
    `run_source_scan` re-raises is still the SDK's ClientError.
    """
    monkeypatch.setattr(vertex, "BATCH_SIZE", 1)
    outcome = DiscoveryScanOutcome(
        discovery_source_config_id=None,
        discovery_source_config_name="vertex",
        discovery_source_id=None,
        vendor=VENDOR,
        job_id="job",
        scan_id=None,
        lookback_hours=24,
    )
    sink = AcceptingSink()
    lister = FailingLister(
        google_error(403, "PERMISSION_DENIED"),
        [engine(PERSONAL_ASSISTANT, "personal-assistant")],
    )

    with pytest.raises(ClientError):
        run_source_scan(
            config=config,
            lookback_hours=24,
            workspace_id="workspace",
            data_plane_id="data-plane",
            outcome=outcome,
            connector=VertexAgentEngineConnector(lister=lister),
            sink=sink,
            logger=LOG,
            credentials=CREDS,
            source_fields=FIELDS,
        )

    assert outcome.error_code is DiscoveryErrorCode.PERMISSION_DENIED
    assert outcome.error is not None and outcome.error.startswith("ClientError: 403")
    assert sink.published == [PERSONAL_ASSISTANT]
    assert outcome.records_published == 1


def test_a_key_google_refuses_is_an_authentication_failure(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """A revoked key never reaches Vertex: google-auth cannot mint a token, and the
    token endpoint's answer is a 400, which only the connector knows to read as 401."""
    error = RefreshError(
        "invalid_grant: Invalid JWT Signature.",
        {"error": "invalid_grant", "error_description": "Invalid JWT Signature."},
        retryable=False,
    )
    with pytest.raises(RefreshError) as exc:
        scan(FailingLister(error), config)
    assert exc.value is error
    assert failure_code(exc.value) is DiscoveryErrorCode.AUTHENTICATION_FAILED


def test_a_token_endpoint_outage_is_not_blamed_on_the_key(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    error = RefreshError(
        "temporarily_unavailable",
        {"error": "temporarily_unavailable"},
        retryable=True,
    )
    with pytest.raises(RefreshError) as exc:
        scan(FailingLister(error), config)
    assert not hasattr(exc.value, "status_code")
    assert failure_code(exc.value) is DiscoveryErrorCode.PROVIDER_ERROR


def test_an_unreachable_metadata_server_is_not_blamed_on_the_key(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """google-auth wraps a metadata-server transport failure in a RefreshError it does
    not mark retryable; the cause, not the flag, says it is the network's fault."""
    cause = TransportError("Failed to retrieve http://metadata.google.internal/...")
    try:
        raise RefreshError(cause) from cause
    except RefreshError as raised:
        error = raised
    assert not error.retryable
    with pytest.raises(RefreshError) as exc:
        scan(FailingLister(error), config)
    assert exc.value is error
    assert exc.value.__cause__ is cause
    assert not hasattr(exc.value, "status_code")
    assert failure_code(exc.value) is DiscoveryErrorCode.PROVIDER_ERROR


# --- an organization or folders as the scope ------------------------------------------

ORG = "organizations/123456789"
NO_VERTEX_API = ClientError(
    403,
    {
        "error": {
            "code": 403,
            "message": "Vertex AI API has not been used in project 1 or it is disabled",
            "status": "PERMISSION_DENIED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "SERVICE_DISABLED",
                    "domain": "googleapis.com",
                },
            ],
        },
    },
    None,
)


def engine_in(location: str, ident: str) -> SimpleNamespace:
    return engine(
        f"projects/{PROJECT_NUMBER}/locations/{location}/reasoningEngines/{ident}",
        f"agent-{ident}",
    )


class OrgLister:
    """One answer per (project, region): engines to list, or an error to raise. A pair
    with no answer has no engines."""

    def __init__(self, answers: dict[tuple[str, str], Any]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []

    def __call__(
        self,
        settings: VertexSettings,
        credentials: Optional[Credentials],
    ) -> Iterator[Any]:
        key = (settings.project_id, settings.location)
        self.asked.append(key)
        answer = self.answers.get(key, [])
        if isinstance(answer, BaseException):
            raise answer
        yield from answer


class Projects:
    """Stands in for Resource Manager's walk: the projects under each parent."""

    def __init__(self, under: dict[str, list[str]]) -> None:
        self.under = under
        self.asked: list[tuple[str, tuple[str, ...]]] = []

    def __call__(
        self,
        parent: str,
        exclude_folders: Sequence[str],
        credentials: Optional[Credentials],
        should_stop: Callable[[], bool],
    ) -> list[str]:
        self.asked.append((parent, tuple(exclude_folders)))
        if should_stop():
            raise WalkStopped()
        return self.under[parent]


class Resolver:
    """Stands in for Resource Manager's `projects.get`: a number's project ID."""

    def __init__(self, ids: dict[str, str]) -> None:
        self.ids = ids
        self.asked: list[str] = []

    def __call__(
        self,
        project: str,
        credentials: Optional[Credentials],
        should_stop: Callable[[], bool],
    ) -> str:
        self.asked.append(project)
        return self.ids.get(project, project)


def scan_org(
    lister: OrgLister,
    projects: Projects,
    config: DiscoverySourceConfigSpec,
    fields: Optional[dict[str, str]] = None,
    **connector_args: Any,
) -> tuple[list[Any], VertexAgentEngineConnector]:
    connector = VertexAgentEngineConnector(
        lister=lister,
        project_lister=projects,
        **connector_args,
    )
    batches = connector.scan(
        config,
        24,
        CREDS,
        fields or {"organization_id": "123456789"},
        LOG,
    )
    return [record for batch in batches for record in batch], connector


def test_every_project_under_the_organization_is_listed_in_every_region(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One listing per project per region, each record addressed to the project it was
    found in, and a project the source names as well is read once."""
    lister = OrgLister(
        {
            ("acme-prod-123", "us-central1"): [engine_in("us-central1", "1")],
            ("acme-ml-789", "europe-west1"): [engine_in("europe-west1", "2")],
        },
    )
    projects = Projects({ORG: ["acme-prod-123", "acme-ml-789"]})
    with caplog.at_level(logging.INFO):
        records, connector = scan_org(
            lister,
            projects,
            config,
            {
                "organization_id": "123456789",
                "project_id": "acme-ml-789",
                "location": "us-central1, europe-west1",
            },
        )

    assert lister.asked == [
        ("acme-ml-789", "us-central1"),
        ("acme-ml-789", "europe-west1"),
        ("acme-prod-123", "us-central1"),
        ("acme-prod-123", "europe-west1"),
    ]
    assert [
        (r.creation_source.address.instance, r.creation_source.address.scope)
        for r in records
    ] == [("acme-ml-789", "europe-west1"), ("acme-prod-123", "us-central1")]
    assert connector.denied_scopes() == ()
    assert f"2 project(s) (acme-ml-789, acme-prod-123), 1 under {ORG}" in caplog.text
    assert f"1 project(s) under {ORG}; 0 without the Vertex AI API" in caplog.text


def test_a_listed_project_without_the_vertex_api_is_counted_and_is_not_a_refusal(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No engine can be deployed there, in any region: its other regions are not asked,
    its audit log is not read, and the run reports no denied scope."""
    lister = OrgLister(
        {
            ("acme-docs-222", "us-central1"): NO_VERTEX_API,
            ("acme-prod-123", "us-central1"): [engine_in("us-central1", "1")],
        },
    )
    audited: list[str] = []

    def audit(project: str, log_filter: str, credentials: Any) -> list[Any]:
        audited.append(project)
        return []

    with caplog.at_level(logging.INFO):
        records, connector = scan_org(
            lister,
            Projects({ORG: ["acme-docs-222", "acme-prod-123"]}),
            config,
            {
                "organization_id": "123456789",
                "location": "us-central1, europe-west1",
                "read_audit_logs": "true",
            },
            audit_reader=audit,
        )

    assert ("acme-docs-222", "europe-west1") not in lister.asked
    assert [r.creation_source.address.instance for r in records] == ["acme-prod-123"]
    assert audited == ["acme-prod-123"]
    assert connector.denied_scopes() == ()
    assert "1 without the Vertex AI API (acme-docs-222); 0 project" in caplog.text


def test_a_listed_project_region_that_refuses_is_a_denied_scope_and_the_rest_are_read(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    lister = OrgLister(
        {
            ("acme-dev-456", "us-central1"): google_error(403, "PERMISSION_DENIED"),
            ("acme-old-000", "us-central1"): google_error(503, "UNAVAILABLE"),
            ("acme-prod-123", "us-central1"): [engine_in("us-central1", "1")],
        },
    )
    with caplog.at_level(logging.WARNING):
        records, connector = scan_org(
            lister,
            Projects({ORG: ["acme-dev-456", "acme-old-000", "acme-prod-123"]}),
            config,
        )

    assert [r.creation_source.address.instance for r in records] == ["acme-prod-123"]
    assert connector.denied_scopes() == (
        DeniedScope("projects/acme-dev-456/locations/us-central1", DENIED_PERMISSION),
        DeniedScope("projects/acme-old-000/locations/us-central1", DENIED_UNREACHABLE),
    )
    assert "projects/acme-dev-456/locations/us-central1: not read" in caplog.text


def test_a_listed_project_region_that_does_not_answer_is_a_denied_scope(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The SDK raises httpx's own error for a timeout or a refused connection, not an
    `APIError`. Under a parent it is one denied scope; a named project still fails in
    a region the source named."""
    answers: dict[tuple[str, str], Any] = {
        ("acme-dev-456", "us-central1"): httpx.ReadTimeout("timed out"),
        ("acme-old-000", "us-central1"): httpx.ConnectError("no route to host"),
        ("acme-prod-123", "us-central1"): [engine_in("us-central1", "1")],
    }
    lister = OrgLister(answers)
    with caplog.at_level(logging.WARNING):
        records, connector = scan_org(
            lister,
            Projects({ORG: ["acme-dev-456", "acme-old-000", "acme-prod-123"]}),
            config,
        )

    assert [r.creation_source.address.instance for r in records] == ["acme-prod-123"]
    assert connector.denied_scopes() == (
        DeniedScope("projects/acme-dev-456/locations/us-central1", DENIED_UNREACHABLE),
        DeniedScope("projects/acme-old-000/locations/us-central1", DENIED_UNREACHABLE),
    )
    assert (
        "projects/acme-dev-456/locations/us-central1: not read (unreachable): "
        "ReadTimeout" in caplog.text
    )

    named = OrgLister(answers)
    with pytest.raises(httpx.ReadTimeout):
        scan_org(
            named,
            Projects({ORG: ["acme-prod-123"]}),
            config,
            {
                "organization_id": "123456789",
                "project_ids": "acme-dev-456",
                "location": "us-central1",
            },
        )
    assert named.asked == [("acme-dev-456", "us-central1")]


@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        ((403, 403), DiscoveryErrorCode.PERMISSION_DENIED),
        ((403, 503), DiscoveryErrorCode.PROVIDER_ERROR),
    ],
    ids=["all-forbidden", "forbidden-and-unreachable"],
)
def test_refused_every_listing_fails_the_run(
    errors: tuple[int, int],
    expected: DiscoveryErrorCode,
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """A scan allowed to read nothing is not an organization without agents. A project
    without the Vertex AI API does not count as readable."""
    names = ["acme-dev-456", "acme-old-000"]
    answers: dict[tuple[str, str], Any] = {
        (name, "us-central1"): google_error(code, "X")
        for name, code in zip(names, errors)
    }
    answers[("acme-docs-222", "us-central1")] = NO_VERTEX_API
    connector = VertexAgentEngineConnector(
        lister=OrgLister(answers),
        project_lister=Projects({ORG: [*names, "acme-docs-222"]}),
    )
    with pytest.raises(VertexScanError, match="refused every listing") as exc:
        list(connector.scan(config, 24, CREDS, {"organization_id": "123456789"}, LOG))

    assert failure_code(exc.value) is expected
    assert len(connector.denied_scopes()) == 2


def test_a_named_project_or_a_refused_credential_still_ends_the_scan(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """A named project keeps failing the scan when it is refused, even beside an
    organization; so does a credential Google refuses, wherever it is met."""
    named = OrgLister(
        {("acme-dev-456", "us-central1"): google_error(403, "PERMISSION_DENIED")},
    )
    with pytest.raises(ClientError):
        scan_org(
            named,
            Projects({ORG: ["acme-prod-123"]}),
            config,
            {"organization_id": "123456789", "project_ids": "acme-dev-456"},
        )
    assert named.asked == [("acme-dev-456", "us-central1")]

    refused = OrgLister(
        {("acme-prod-123", "us-central1"): google_error(401, "UNAUTHENTICATED")},
    )
    with pytest.raises(ClientError) as exc:
        scan_org(refused, Projects({ORG: ["acme-prod-123", "acme-dev-456"]}), config)
    assert failure_code(exc.value) is DiscoveryErrorCode.AUTHENTICATION_FAILED
    assert refused.asked == [("acme-prod-123", "us-central1")]


def test_excluded_projects_are_never_listed_and_excluded_folders_reach_the_walk(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = OrgLister({})
    projects = Projects({ORG: ["acme-prod-123", "acme-dev-456"]})
    scan_org(
        lister,
        projects,
        config,
        {
            "organization_id": "123456789",
            "exclude_project_ids": "acme-dev-456",
            "exclude_folder_ids": "555, 777",
        },
    )

    assert projects.asked == [(ORG, ("555", "777"))]
    assert lister.asked == [("acme-prod-123", "us-central1")]


def test_an_organization_with_no_active_project_is_reported_not_called_clean(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        records, _ = scan_org(OrgLister({}), Projects({ORG: []}), config)
    assert records == []
    assert f"found no active project under {ORG}" in caplog.text


def test_a_stop_check_ends_the_scan_before_the_next_listing(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = OrgLister(
        {("acme-prod-123", "us-central1"): [engine_in("us-central1", "1")]},
    )
    connector = VertexAgentEngineConnector(
        lister=lister,
        project_lister=Projects({ORG: ["acme-prod-123", "acme-dev-456"]}),
    )
    connector.stop_when(lambda: bool(lister.asked))
    batches = connector.scan(config, 24, CREDS, {"organization_id": "123456789"}, LOG)

    assert [r.external_id for batch in batches for r in batch] == [
        f"projects/{PROJECT_NUMBER}/locations/us-central1/reasoningEngines/1",
    ]
    assert lister.asked == [("acme-prod-123", "us-central1")]


def test_a_stop_before_the_scan_reads_no_roster_and_reports_nothing(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    lister = OrgLister({})
    projects = Projects({ORG: ["acme-prod-123"]})
    connector = VertexAgentEngineConnector(lister=lister, project_lister=projects)
    connector.stop_when(lambda: True)
    with caplog.at_level(logging.INFO):
        batches = list(
            connector.scan(config, 24, CREDS, {"organization_id": "123456789"}, LOG)
        )

    assert batches == []
    assert projects.asked == [] and lister.asked == []
    assert "stopped early on request" in caplog.text
    assert "found no active project" not in caplog.text


def test_a_stop_during_the_walk_ends_the_scan_without_failing_it(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = OrgLister({})
    projects = Projects({ORG: ["acme-prod-123"]})
    connector = VertexAgentEngineConnector(lister=lister, project_lister=projects)
    # False for the check before the roster, true by the walk's first call.
    checks = iter([False])
    connector.stop_when(lambda: next(checks, True))

    assert (
        list(connector.scan(config, 24, CREDS, {"organization_id": "123456789"}, LOG))
        == []
    )
    assert projects.asked == [(ORG, ())]
    assert lister.asked == []


def test_a_stop_after_a_refusal_is_not_reported_as_refused_everywhere(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = OrgLister(
        {("acme-prod-123", "us-central1"): google_error(403, "PERMISSION_DENIED")},
    )
    connector = VertexAgentEngineConnector(
        lister=lister,
        project_lister=Projects({ORG: ["acme-prod-123", "acme-dev-456"]}),
    )
    connector.stop_when(lambda: bool(lister.asked))

    assert (
        list(connector.scan(config, 24, CREDS, {"organization_id": "123456789"}, LOG))
        == []
    )
    assert len(connector.denied_scopes()) == 1


def test_a_stop_during_the_only_refused_listing_is_not_a_refusal_everywhere(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """One project, one region: no later check would see the stop."""
    lister = OrgLister(
        {("acme-prod-123", "us-central1"): google_error(403, "PERMISSION_DENIED")},
    )
    connector = VertexAgentEngineConnector(
        lister=lister,
        project_lister=Projects({ORG: ["acme-prod-123"]}),
    )
    connector.stop_when(lambda: bool(lister.asked))

    fields = {"organization_id": "123456789"}
    assert list(connector.scan(config, 24, CREDS, fields, LOG)) == []
    assert len(connector.denied_scopes()) == 1


def test_a_project_named_by_number_is_resolved_where_an_id_could_meet_it(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """Under a parent it is read once, not once per spelling; beside an exclusion by ID
    it is excluded; with neither, it is listed by its number as it always was, and its
    ID is looked up for its agents' engine keys."""
    resolver = Resolver({PROJECT_NUMBER: "acme-prod-123"})
    lister = OrgLister({})
    scan_org(
        lister,
        Projects({ORG: ["acme-prod-123", "acme-dev-456"]}),
        config,
        {"organization_id": "123456789", "project_id": PROJECT_NUMBER},
        project_resolver=resolver,
    )
    assert lister.asked == [
        ("acme-prod-123", "us-central1"),
        ("acme-dev-456", "us-central1"),
    ]

    lister = OrgLister({})
    scan_org(
        lister,
        Projects({}),
        config,
        {
            "project_id": f"{PROJECT_NUMBER}, acme-dev-456",
            "exclude_project_ids": "acme-prod-123",
        },
        project_resolver=resolver,
    )
    assert lister.asked == [("acme-dev-456", "us-central1")]

    resolver = Resolver({PROJECT_NUMBER: "acme-prod-123"})
    lister = OrgLister({})
    scan_org(
        lister,
        Projects({}),
        config,
        {"project_id": PROJECT_NUMBER},
        project_resolver=resolver,
    )
    assert resolver.asked == [PROJECT_NUMBER]
    assert lister.asked == [(PROJECT_NUMBER, "us-central1")]


def test_settings_read_several_projects_and_regions_from_the_fields_a_source_has() -> (
    None
):
    """`project_id` and `location` keep their names and each takes a list; a project
    may still be its number, as Vertex AI has always accepted."""
    settings = settings_from(
        {
            "project_id": "acme-prod-123, 123456789012",
            "project_ids": "acme-dev-456",
            "location": "us-central1, europe-west1",
        },
    )
    assert settings.projects.project_ids == (
        "acme-prod-123",
        "123456789012",
        "acme-dev-456",
    )
    assert settings.locations == ("us-central1", "europe-west1")
    assert settings_from({"folder_ids": "555"}).projects.parents == ("folders/555",)


@pytest.mark.parametrize(
    "location",
    [
        "evil.example.com/",
        "us-central1.evil.example.com",
        "us-central1@evil.example.com",
        "US-CENTRAL1",
        "us-central1, evil.example.com#",
        "us_central1",
    ],
)
def test_a_location_that_is_not_a_region_name_is_refused_before_any_call(
    location: str,
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """Each location becomes part of the host the credential's token is sent to."""
    lister = FakeLister([])
    with pytest.raises(DiscoveryConfigurationError, match="region names"):
        scan(lister, config, fields={"project_id": PROJECT_ID, "location": location})
    assert lister.calls == []
    assert stub_key_loader == []


# --- regions found by Cloud Asset Inventory ----------------------------------------


class Finder:
    """Stands in for the Cloud Asset Inventory search: (project, region) hits per scope,
    or an error to raise."""

    def __init__(self, hits: dict[str, Any]) -> None:
        self.hits = hits
        self.asked: list[str] = []

    def __call__(
        self,
        scope: str,
        credentials: Optional[Credentials],
        should_stop: Callable[[], bool],
    ) -> list[tuple[str, str]]:
        self.asked.append(scope)
        answer = self.hits.get(scope, [])
        if isinstance(answer, BaseException):
            raise answer
        return list(answer)


def test_a_named_project_is_listed_in_the_documented_locations_and_where_it_has_one(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    finder = Finder(
        {
            "projects/acme-prod-123": [
                (PROJECT_NUMBER, "europe-west4"),
                (PROJECT_NUMBER, "asia-northeast1"),
                (PROJECT_NUMBER, "europe-west4"),
            ],
        },
    )
    lister = OrgLister(
        {("acme-prod-123", "europe-west4"): [engine_in("europe-west4", "1")]},
    )
    records, _ = scan_org(
        lister,
        Projects({}),
        config,
        {"project_id": "acme-prod-123, acme-empty-000"},
        region_finder=finder,
        locations=("us-central1", "europe-west4"),
    )

    assert finder.asked == ["projects/acme-prod-123", "projects/acme-empty-000"]
    # Each region once, and a project with no engine still in every documented one.
    assert lister.asked == [
        ("acme-prod-123", "asia-northeast1"),
        ("acme-prod-123", "europe-west4"),
        ("acme-prod-123", "us-central1"),
        ("acme-empty-000", "europe-west4"),
        ("acme-empty-000", "us-central1"),
    ]
    assert [r.creation_source.address.scope for r in records] == ["europe-west4"]


def test_an_organization_is_searched_once_and_its_hits_are_placed_by_project_id(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """A hit names its project by number. One outside the roster -- excluded here --
    is never listed, and a project without a hit is listed in the documented
    locations."""
    finder = Finder(
        {
            ORG: [
                ("111", "us-east4"),
                ("222", "europe-west1"),
                ("111", "us-central1"),
            ],
        },
    )
    resolver = Resolver({"111": "acme-prod-123", "222": "acme-dev-456"})
    lister = OrgLister({})
    scan_org(
        lister,
        Projects({ORG: ["acme-prod-123", "acme-dev-456", "acme-quiet-789"]}),
        config,
        {"organization_id": "123456789", "exclude_project_ids": "acme-dev-456"},
        region_finder=finder,
        project_resolver=resolver,
    )

    assert finder.asked == [ORG]
    assert resolver.asked == ["111", "222"]
    assert lister.asked == [
        ("acme-prod-123", "us-central1"),
        ("acme-prod-123", "us-east4"),
        ("acme-quiet-789", "us-central1"),
    ]


def test_a_location_the_source_sets_is_an_override_and_nothing_is_searched(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    finder = Finder({})
    lister = OrgLister({})
    scan_org(
        lister,
        Projects({ORG: ["acme-prod-123"]}),
        config,
        {"organization_id": "123456789", "location": "europe-west1"},
        region_finder=finder,
    )
    assert finder.asked == []
    assert lister.asked == [("acme-prod-123", "europe-west1")]


def test_a_refused_search_still_lists_its_projects_everywhere_and_says_why(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A named project whose own search answered keeps the regions it found besides the
    documented ones; the rest are listed in the documented ones."""
    finder = Finder(
        {
            ORG: ResourceManagerError("HTTP 403: SERVICE_DISABLED", status_code=403),
            "projects/acme-named-321": [("999", "europe-west1")],
        },
    )
    lister = OrgLister({})
    with caplog.at_level(logging.INFO):
        scan_org(
            lister,
            Projects({ORG: ["acme-prod-123"]}),
            config,
            {"organization_id": "123456789", "project_id": "acme-named-321"},
            region_finder=finder,
        )

    assert lister.asked == [
        ("acme-named-321", "europe-west1"),
        ("acme-named-321", DEFAULT_LOCATION),
        ("acme-prod-123", DEFAULT_LOCATION),
    ]
    assert f"regions under {ORG} not searched" in caplog.text
    assert "cloudasset.assets.searchAllResources" in caplog.text
    # A documented location is not reported as found.
    assert (
        "listing 2 project(s) in every documented Agent Engine location (1) and 1 "
        "more it found an engine in (europe-west1). Cloud Asset Inventory found "
        "engines in 1 of them (acme-named-321/europe-west1)" in caplog.text
    )
    assert f"not searched under 1 scope(s) ({ORG})" in caplog.text


def test_a_refused_search_keeps_the_regions_another_search_found(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """The organization places an engine in europe-west1; a refused folder search
    takes nothing from it."""
    lister = OrgLister({})
    scan_org(
        lister,
        Projects({ORG: ["acme-prod-123"], "folders/555": ["acme-ml-789"]}),
        config,
        {"organization_id": "123456789", "folder_ids": "555"},
        region_finder=Finder(
            {
                ORG: [("111", "europe-west1")],
                "folders/555": ResourceManagerError("HTTP 403", status_code=403),
            },
        ),
        project_resolver=Resolver({"111": "acme-prod-123"}),
    )
    assert lister.asked == [
        ("acme-prod-123", "europe-west1"),
        ("acme-prod-123", "us-central1"),
        ("acme-ml-789", "us-central1"),
    ]


def test_a_stop_is_asked_at_every_project_even_one_with_nothing_to_list(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stop that came during the search is seen at the first project, though no
    project has a region to list and so would ask nothing else."""
    finder = Finder({ORG: []})
    connector = VertexAgentEngineConnector(
        lister=OrgLister({}),
        project_lister=Projects({ORG: ["acme-prod-123", "acme-dev-456"]}),
        region_finder=finder,
    )
    connector.stop_when(lambda: bool(finder.asked))
    with caplog.at_level(logging.INFO):
        fields = {"organization_id": "123456789"}
        assert list(connector.scan(config, 24, CREDS, fields, LOG)) == []
    assert "stopped early on request" in caplog.text


def test_a_hit_whose_project_cannot_be_named_leaves_the_parent_unplaced(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    def resolver(
        project: str,
        credentials: Optional[Credentials],
        should_stop: Callable[[], bool],
    ) -> str:
        raise ResourceManagerError("HTTP 403", status_code=403)

    lister = OrgLister({})
    scan_org(
        lister,
        Projects({ORG: ["acme-prod-123"]}),
        config,
        region_finder=Finder({ORG: [("111", "us-east4")]}),
        project_resolver=resolver,
    )
    assert lister.asked == [("acme-prod-123", DEFAULT_LOCATION)]


@pytest.mark.parametrize(
    "error",
    [
        ResourceManagerError("HTTP 401", status_code=401),
        RefreshError("invalid_grant: Invalid JWT Signature."),
    ],
)
def test_a_search_that_refuses_the_credential_ends_the_scan(
    error: Exception,
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = OrgLister({})
    with pytest.raises(type(error)) as raised:
        scan_org(
            lister,
            Projects({ORG: ["acme-prod-123"]}),
            config,
            region_finder=Finder({ORG: error}),
        )
    assert failure_code(raised.value) == DiscoveryErrorCode.AUTHENTICATION_FAILED
    assert lister.asked == []


def test_a_stop_during_the_search_ends_the_scan_without_failing_it(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    lister = OrgLister({})
    records, connector = scan_org(
        lister,
        Projects({ORG: ["acme-prod-123"]}),
        config,
        region_finder=Finder({ORG: WalkStopped()}),
    )
    assert records == [] and lister.asked == []
    assert connector.denied_scopes() == ()


def test_with_audit_logs_a_project_without_the_api_has_none_read(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """Its callers are still callers, but a project without the Vertex AI API has none:
    the listing says which."""
    read: list[str] = []

    def audit(
        project: str, log_filter: str, credentials: Optional[Credentials]
    ) -> list[dict[str, Any]]:
        read.append(project)
        return []

    projects = Projects({ORG: ["acme-prod-123", "acme-docs-222"]})
    finder = Finder({ORG: []})
    lister = OrgLister({("acme-docs-222", "us-central1"): NO_VERTEX_API})
    scan_org(
        lister,
        projects,
        config,
        {"organization_id": "123456789", "read_audit_logs": "true"},
        region_finder=finder,
        audit_reader=audit,
    )
    assert lister.asked == [
        ("acme-prod-123", "us-central1"),
        ("acme-docs-222", "us-central1"),
    ]
    assert read == ["acme-prod-123"]


def test_the_search_asks_for_agent_engines_and_reads_every_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, dict[str, Any]]] = []
    pages = iter(
        [
            {
                "results": [
                    {
                        "name": "//aiplatform.googleapis.com/projects/111/locations/"
                        "us-east4/reasoningEngines/1",
                        "project": "projects/111",
                        "location": "us-east4",
                    },
                ],
                "nextPageToken": "next",
            },
            {"results": [{"project": "projects/222", "location": "europe-west1"}]},
        ],
    )

    def get(url: str, params: Any, *, method: str = "GET") -> Any:
        asked.append((url, dict(params)))
        return next(pages)

    monkeypatch.setattr(vertex, "resource_manager", lambda *a, **k: get)
    hits = list(find_engine_regions("folders/555", None, lambda: False))

    assert hits == [("111", "us-east4"), ("222", "europe-west1")]
    url = "https://cloudasset.googleapis.com/v1/folders/555:searchAllResources"
    assert [u for u, _ in asked] == [url, url]
    assert asked[0][1] == {
        "assetTypes": "aiplatform.googleapis.com/ReasoningEngine",
        "pageSize": 500,
    }
    assert asked[1][1]["pageToken"] == "next"


@pytest.mark.parametrize(
    ("hit", "expected"),
    [
        (
            {
                "name": "//aiplatform.googleapis.com/projects/111/locations/"
                "us-east4/reasoningEngines/1",
                "location": "ignored-when-the-name-says",
            },
            ("111", "us-east4"),
        ),
        (
            {"project": "projects/222", "location": "europe-west1"},
            ("222", "europe-west1"),
        ),
        ({"project": "projects/222", "location": "global"}, ("222", "global")),
        ({"project": "projects/222", "location": "evil.example.com/"}, None),
        ({"project": "projects/222"}, None),
        ({"location": "us-east4"}, None),
    ],
)
def test_a_hit_is_placed_only_in_a_region_a_host_can_be_built_from(
    hit: dict[str, Any], expected: Optional[tuple[str, str]]
) -> None:
    assert engine_location(hit) == expected


# --- every documented location -------------------------------------------------------

AUSTRALIA = "australia-southeast2"


def test_the_documented_locations_are_googles_agent_runtime_regions() -> None:
    """Agent Runtime's own list, multi-regions included, not every Vertex AI region,
    and both Australian regions, though only one is documented."""
    assert {AUSTRALIA, "australia-southeast1"} <= set(REAL_LOCATIONS)
    assert "asia-south2" not in REAL_LOCATIONS
    assert {"us", "eu", "us-central1"} <= set(REAL_LOCATIONS)
    assert "global" not in REAL_LOCATIONS
    assert len(REAL_LOCATIONS) == len(set(REAL_LOCATIONS)) == 26
    assert all(vertex._LOCATION.match(location) for location in REAL_LOCATIONS)


def test_a_connector_built_with_no_locations_lists_every_documented_one(
    monkeypatch: pytest.MonkeyPatch,
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(vertex, "AGENT_ENGINE_LOCATIONS", REAL_LOCATIONS)
    lister = OrgLister({})
    scan_org(lister, Projects({}), config, {"project_id": "acme-au-001"})
    assert lister.asked == [("acme-au-001", location) for location in REAL_LOCATIONS]


@pytest.mark.parametrize(
    "search",
    [
        pytest.param({"projects/acme-au-001": []}, id="search finds nothing"),
        pytest.param(
            {"projects/acme-au-001": [("111", "us-central1")]},
            id="search misses the region",
        ),
        pytest.param(
            {
                "projects/acme-au-001": ResourceManagerError(
                    "HTTP 403: permission denied", status_code=403
                )
            },
            id="search refused",
        ),
        pytest.param(
            {
                "projects/acme-au-001": ResourceManagerError(
                    "HTTP 403: SERVICE_DISABLED: Cloud Asset API has not been used",
                    status_code=403,
                )
            },
            id="cloud asset api off",
        ),
        pytest.param(
            {
                "projects/acme-au-001": ResourceManagerError(
                    "HTTP 503: unavailable", status_code=503
                )
            },
            id="search does not answer",
        ),
    ],
)
def test_an_engine_in_australia_is_found_whatever_the_search_says(
    search: dict[str, Any],
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A&G's case: every engine in an Australian region, no `location` on the source.
    No answer the search can give, or fail to give, keeps the scan from listing there.
    """
    lister = OrgLister(
        {("acme-au-001", AUSTRALIA): [engine_in(AUSTRALIA, "7")]},
    )
    with caplog.at_level(logging.INFO):
        records, _ = scan_org(
            lister,
            Projects({}),
            config,
            {"project_id": "acme-au-001"},
            region_finder=Finder(search),
            locations=REAL_LOCATIONS,
        )
    assert [r.creation_source.address.scope for r in records] == [AUSTRALIA]
    assert ("acme-au-001", AUSTRALIA) in lister.asked
    assert "in every documented Agent Engine location (26)" in caplog.text


def test_an_organization_with_engines_only_in_australia_is_found_when_the_search_is_empty(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The search answered, and answered nothing: every project is still listed
    everywhere, and the log says the search found nothing rather than that there is
    nothing."""
    lister = OrgLister(
        {
            ("acme-au-001", AUSTRALIA): [engine_in(AUSTRALIA, "1")],
            ("acme-au-002", "eu"): [engine_in("eu", "2")],
        },
    )
    with caplog.at_level(logging.INFO):
        records, connector = scan_org(
            lister,
            Projects({ORG: ["acme-au-001", "acme-au-002"]}),
            config,
            region_finder=Finder({ORG: []}),
            locations=REAL_LOCATIONS,
        )
    assert sorted(r.creation_source.address.scope for r in records) == [
        AUSTRALIA,
        "eu",
    ]
    assert len(lister.asked) == 2 * len(REAL_LOCATIONS)
    assert connector.denied_scopes() == ()
    assert "Cloud Asset Inventory found no engine in any of them" in caplog.text


def test_a_region_only_the_search_knows_is_listed_besides_the_documented_ones(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """asia-south2 is not a documented Agent Runtime location; an engine the search
    places there is still listed."""
    region = "asia-south2"
    lister = OrgLister({("acme-au-001", region): [engine_in(region, "3")]})
    with caplog.at_level(logging.INFO):
        records, _ = scan_org(
            lister,
            Projects({}),
            config,
            {"project_id": "acme-au-001"},
            region_finder=Finder({"projects/acme-au-001": [("111", region)]}),
            locations=REAL_LOCATIONS,
        )
    assert [r.creation_source.address.scope for r in records] == [region]
    assert len(lister.asked) == len(REAL_LOCATIONS) + 1
    assert f"and 1 more it found an engine in ({region})" in caplog.text


def test_a_named_project_that_one_documented_location_fails_is_read_everywhere_else(
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """In a location the scan chose itself, an error or no answer is a denied scope,
    not the end of the scan, even for a project the source names."""
    lister = OrgLister(
        {
            ("acme-au-001", "asia-east1"): google_error(503, "UNAVAILABLE"),
            ("acme-au-001", "asia-east2"): httpx.ConnectError("no route to host"),
            ("acme-au-001", AUSTRALIA): [engine_in(AUSTRALIA, "1")],
        },
    )
    records, connector = scan_org(
        lister,
        Projects({}),
        config,
        {"project_id": "acme-au-001"},
        locations=REAL_LOCATIONS,
    )
    assert [r.creation_source.address.scope for r in records] == [AUSTRALIA]
    assert connector.denied_scopes() == (
        DeniedScope("projects/acme-au-001/locations/asia-east1", DENIED_UNREACHABLE),
        DeniedScope("projects/acme-au-001/locations/asia-east2", DENIED_UNREACHABLE),
    )


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(google_error(403, "PERMISSION_DENIED"), id="refused"),
        pytest.param(NO_VERTEX_API, id="vertex ai api off"),
    ],
)
def test_a_named_project_refused_in_a_documented_location_still_fails_the_scan(
    error: Exception,
    config: DiscoverySourceConfigSpec,
    stub_key_loader: list[dict[str, Any]],
) -> None:
    """A refusal is the project's, not the region's, and the source named the
    project."""
    lister = OrgLister({("acme-au-001", REAL_LOCATIONS[0]): error})
    with pytest.raises(APIError):
        scan_org(
            lister,
            Projects({}),
            config,
            {"project_id": "acme-au-001"},
            locations=REAL_LOCATIONS,
        )
    assert lister.asked == [("acme-au-001", REAL_LOCATIONS[0])]


def test_every_vertex_request_has_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Google's SDK waits forever by default, so one silent endpoint among the
    documented locations would stall every listing after it."""
    made: list[dict[str, Any]] = []

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            made.append(kwargs)
            self.runtimes = SimpleNamespace(list=lambda: iter(()))

    monkeypatch.setattr(vertex.agentplatform, "Client", Client)
    settings = VertexSettings(project_id="acme-au-001", location="australia-southeast2")
    assert list(vertex.list_agent_engines(settings, None)) == []
    assert made == [
        {
            "project": "acme-au-001",
            "location": "australia-southeast2",
            "credentials": None,
            "http_options": {"timeout": vertex.LIST_TIMEOUT_MS},
        },
    ]
    assert 0 < vertex.LIST_TIMEOUT_MS <= 120_000


# --- registration -------------------------------------------------------------------


def test_the_connector_is_registered() -> None:
    assert source_connectors()["gcp_vertex"] is VertexAgentEngineConnector
    connector = source_connectors()["gcp_vertex"]()
    assert isinstance(connector, VertexAgentEngineConnector)
    assert callable(getattr(connector, "scan", None))
    assert isinstance(connector, ReportsDeniedScopes)
    assert isinstance(connector, AcceptsStopCheck)
    assert connector.denied_scopes() == ()
