import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import google.auth.exceptions
import pytest
import requests
from arthur_client.api_bindings import (
    ConnectorCheckOutcome,
    DatasetLocator,
    DatasetLocatorField,
)
from arthur_common.models.connectors import (
    TRACE_PROVIDER_AGENT_NAME_FIELD,
    ConnectorPaginationOptions,
)
from google.api_core.exceptions import Forbidden, PermissionDenied, ResourceExhausted
from google.cloud import trace_v1

from connectors.google_cloud_trace_connector import (
    CloudTraceQuotaExceededError,
    GoogleCloudTraceConnector,
)

logger = logging.getLogger("job_logger")

START = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
AGENT_NAME = "review_summarizer"
CREDENTIALS = '{"type": "service_account", "private_key": "SECRET-KEY"}'
BUCKET = "shop-genai-content"
GEN_AI_OPERATION_DETAILS = "gen_ai.client.inference.operation.details"
# A model call's content as the GenAI instrumentation records it
INPUT_MESSAGE = {
    "role": "user",
    "parts": [{"type": "text", "content": "Where is order 1042?"}],
}
OUTPUT_MESSAGE = {
    "role": "assistant",
    "parts": [{"type": "text", "content": "It shipped with UPS."}],
    "finish_reason": "stop",
}
INPUT_MESSAGES = json.dumps([INPUT_MESSAGE])
OUTPUT_MESSAGES = json.dumps([OUTPUT_MESSAGE])
INPUT_MESSAGES_JSONL = json.dumps(INPUT_MESSAGE) + "\n"
OUTPUT_MESSAGES_JSONL = json.dumps(OUTPUT_MESSAGE) + "\n"


def make_trace(trace_id: str, offset_seconds: int = 0) -> trace_v1.Trace:
    """A trace as ADK records it: an agent span and one model call, each naming the agent."""
    start = START + timedelta(seconds=offset_seconds)
    return trace_v1.Trace(
        trace_id=trace_id,
        spans=[
            trace_v1.TraceSpan(
                span_id=1001,
                name=f"invoke_agent {AGENT_NAME}",
                start_time=start,
                end_time=start + timedelta(seconds=3),
                labels={
                    "gen_ai.agent.name": AGENT_NAME,
                    "gen_ai.operation.name": "invoke_agent",
                },
            ),
            trace_v1.TraceSpan(
                span_id=1002,
                parent_span_id=1001,
                name="generate_content gpt-4o",
                start_time=start + timedelta(seconds=1),
                end_time=start + timedelta(seconds=2),
                labels={
                    "gen_ai.agent.name": AGENT_NAME,
                    "gen_ai.operation.name": "generate_content",
                    "gen_ai.request.model": "gpt-4o",
                    "gen_ai.usage.input_tokens": "100",
                    "gen_ai.usage.output_tokens": "20",
                },
            ),
        ],
    )


def gen_ai_traces(traces: list[trace_v1.Trace]):
    """Answers the listing by gen_ai.agent.name with the traces, and others with none."""
    return lambda request: iter(traces if "gen_ai.agent.name" in request.filter else [])


def filters(trace_client) -> list[str]:
    return [c.kwargs["request"].filter for c in trace_client.list_traces.call_args_list]


def log_entry(
    event_name: str,
    labels: dict | None = None,
    payload: dict | None = None,
    trace_id: str = "trace-1",
) -> dict:
    """A GenAI log event for the model call span of make_trace's trace (trace-1)."""
    return {
        "trace": f"projects/my-project/traces/{trace_id}",
        "spanId": format(1002, "016x"),
        "labels": {"event.name": event_name, **(labels or {})},
        "jsonPayload": payload or {},
    }


def make_dataset(locator: str = AGENT_NAME) -> Mock:
    dataset = Mock()
    dataset.dataset_locator = DatasetLocator(
        fields=[
            DatasetLocatorField(
                key=TRACE_PROVIDER_AGENT_NAME_FIELD,
                value=locator,
            ),
        ],
    )
    return dataset


def log_response(entries: list[dict] | None = None, status_code: int = 200) -> Mock:
    response = Mock(status_code=status_code, ok=status_code < 400, text="denied")
    response.json.return_value = {"entries": entries or []}
    return response


def on_agent_runtime(trace: trace_v1.Trace, engine_id: str) -> trace_v1.Trace:
    """The trace as Agent Runtime exports it, with its engine on every span."""
    for span in trace.spans:
        span.labels["cloud.platform"] = "gcp.agent_engine"
        span.labels["cloud.resource_id"] = (
            "//aiplatform.googleapis.com/projects/my-project/locations/us-central1/"
            f"reasoningEngines/{engine_id}"
        )
    return trace


def with_content(trace: trace_v1.Trace, **labels: str) -> trace_v1.Trace:
    """The trace with labels added to its model call span."""
    trace.spans[1].labels.update(labels)
    return trace


def llm_span(row: dict) -> dict:
    return next(span for span in row["spans"] if span["span_kind"] == "LLM")


def llm_messages(row: dict, direction: str) -> str:
    return json.dumps(
        llm_span(row)["raw_data"]["attributes"]["llm"][f"{direction}_messages"],
    )


@pytest.fixture
def storage_client():
    with patch("connectors.gcp_trace_content.storage.Client") as client_class:
        yield client_class.return_value


@pytest.fixture
def logging_session():
    with patch("connectors.gcp_trace_content.AuthorizedSession") as session_class:
        session = session_class.return_value
        session.post.return_value = log_response()
        yield session


@pytest.fixture
def trace_client(storage_client, logging_session):
    with (
        patch(
            "connectors.google_cloud_trace_connector.trace_v1.TraceServiceClient",
        ) as client_class,
        patch(
            "connectors.connector_credentials.load_credentials_from_dict",
            return_value=(Mock(), "my-project"),
        ),
        patch("connectors.gcp_trace_content.with_scopes_if_required"),
    ):
        yield client_class.return_value


@pytest.fixture
def connector(trace_client) -> GoogleCloudTraceConnector:
    connector_config = Mock()
    connector_config.fields = [
        Mock(key="project_id", value="my-project"),
        Mock(key="credentials", value=CREDENTIALS),
    ]
    return GoogleCloudTraceConnector(connector_config, logger)


def test_read_returns_trace_rows_for_the_agent(connector, trace_client):
    trace_client.list_traces.side_effect = gen_ai_traces(
        [make_trace("trace-1"), make_trace("trace-2", offset_seconds=10)],
    )

    rows = connector.read(make_dataset(), START, START + timedelta(hours=1))

    request = trace_client.list_traces.call_args.kwargs["request"]
    assert request.project_id == "my-project"
    assert request.view == trace_v1.ListTracesRequest.ViewType.COMPLETE
    assert request.order_by == "start desc"
    assert filters(trace_client) == [
        f"+gen_ai.agent.name:{AGENT_NAME}",
        f"+agent.name:{AGENT_NAME}",
    ]

    assert [row["trace_id"] for row in rows] == ["trace-1", "trace-2"]
    trace = rows[0]
    assert trace["span_count"] == 2
    assert trace["duration_ms"] == 3000.0
    assert trace["prompt_token_count"] == 100
    assert trace["completion_token_count"] == 20
    assert {span["span_kind"] for span in trace["spans"]} == {"AGENT", "LLM"}


def test_read_finds_traces_naming_the_agent_the_openinference_way(
    connector,
    trace_client,
):
    openinference = make_trace("trace-2", offset_seconds=10)
    for span in openinference.spans:
        span.labels["agent.name"] = span.labels.pop("gen_ai.agent.name")
    both = make_trace("trace-1")
    both.spans[0].labels["agent.name"] = AGENT_NAME
    trace_client.list_traces.side_effect = lambda request: iter(
        [both] if "gen_ai" in request.filter else [openinference, both],
    )

    rows = connector.read(make_dataset(), START, START + timedelta(hours=1))

    # Listed newest first across both labels; the rows come back oldest first.
    assert [row["trace_id"] for row in rows] == ["trace-1", "trace-2"]


def test_read_merges_the_listings_by_root_span_start(connector, trace_client):
    # trace-1's root starts at 12:00:10, but a child span, clock-skewed, at 12:00:02;
    # trace-2's root starts at 12:00:08. Cloud Trace orders by the root's start, so
    # trace-1 is the newer one.
    skewed = make_trace("trace-1", offset_seconds=10)
    skewed.spans[1].start_time = START + timedelta(seconds=2)
    openinference = make_trace("trace-2", offset_seconds=8)
    for span in openinference.spans:
        span.labels["agent.name"] = span.labels.pop("gen_ai.agent.name")
    trace_client.list_traces.side_effect = lambda request: iter(
        [skewed] if "gen_ai" in request.filter else [openinference],
    )

    rows = connector.read(
        make_dataset(),
        START,
        START + timedelta(hours=1),
        pagination_options=ConnectorPaginationOptions(page=1, page_size=1),
    )

    assert [row["trace_id"] for row in rows] == ["trace-1"]


def test_read_finds_an_agent_runtime_agent_by_its_agent_engine_key(
    connector,
    trace_client,
):
    trace_client.list_traces.side_effect = lambda request: iter(
        (
            [on_agent_runtime(make_trace("trace-1"), "123")]
            if "cloud.resource_id" in request.filter
            else []
        ),
    )

    rows = connector.read(
        make_dataset("my-project/us-central1/123"),
        START,
        START + timedelta(hours=1),
    )

    resource_id = (
        "//aiplatform.googleapis.com/projects/my-project/locations/us-central1/"
        "reasoningEngines/123"
    )
    assert filters(trace_client) == [
        '+gen_ai.agent.name:"my-project/us-central1/123"',
        '+agent.name:"my-project/us-central1/123"',
        f'+cloud.resource_id:"{resource_id}"',
        f'+cloud.resource.id:"{resource_id}"',
    ]
    assert [row["trace_id"] for row in rows] == ["trace-1"]


def test_read_returns_only_the_requested_page(connector, trace_client):
    trace_client.list_traces.side_effect = gen_ai_traces(
        [make_trace("trace-1"), make_trace("trace-2"), make_trace("trace-3")],
    )

    rows = connector.read(
        make_dataset(),
        START,
        START + timedelta(hours=1),
        pagination_options=ConnectorPaginationOptions(page=2, page_size=1),
    )

    assert [row["trace_id"] for row in rows] == ["trace-2"]


def test_read_takes_content_from_the_spans(connector, trace_client, logging_session):
    trace_client.list_traces.side_effect = gen_ai_traces(
        [
            with_content(
                make_trace("trace-1"),
                **{
                    "gen_ai.input.messages": INPUT_MESSAGES,
                    "gen_ai.output.messages": OUTPUT_MESSAGES,
                },
            ),
        ],
    )

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    assert "Where is order 1042?" in llm_messages(row, "input")
    assert "It shipped with UPS." in llm_messages(row, "output")
    assert llm_span(row)["input_content"] == "Where is order 1042?"
    assert llm_span(row)["output_content"] == "It shipped with UPS."
    logging_session.post.assert_not_called()


def test_read_takes_content_from_cloud_storage(connector, trace_client, storage_client):
    trace_client.list_traces.side_effect = gen_ai_traces(
        [
            with_content(
                make_trace("trace-1"),
                **{
                    "gen_ai.input.messages_ref": f"gs://{BUCKET}/completions/1_inputs.jsonl",
                    "gen_ai.output.messages_ref": f"gs://{BUCKET}/completions/1_outputs.jsonl",
                },
            ),
        ],
    )
    objects = {
        "completions/1_inputs.jsonl": INPUT_MESSAGES_JSONL,
        "completions/1_outputs.jsonl": OUTPUT_MESSAGES_JSONL,
    }
    storage_client.bucket.return_value.blob.side_effect = lambda name: Mock(
        download_as_text=Mock(return_value=objects[name]),
    )

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    storage_client.bucket.assert_called_with(BUCKET)
    assert "Where is order 1042?" in llm_messages(row, "input")
    assert "It shipped with UPS." in llm_messages(row, "output")


def test_read_takes_content_from_cloud_logging(
    connector,
    trace_client,
    logging_session,
):
    trace_client.list_traces.side_effect = gen_ai_traces([make_trace("trace-1")])
    logging_session.post.return_value = log_response(
        [
            log_entry(
                GEN_AI_OPERATION_DETAILS,
                labels={
                    "gen_ai.input.messages": INPUT_MESSAGES,
                    "gen_ai.output.messages": OUTPUT_MESSAGES,
                },
            ),
        ],
    )

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    request = logging_session.post.call_args.kwargs["json"]
    assert request["resourceNames"] == ["projects/my-project"]
    assert 'trace:"trace-1"' in request["filter"]
    assert "Where is order 1042?" in llm_messages(row, "input")
    assert "It shipped with UPS." in llm_messages(row, "output")


def test_read_takes_content_from_earlier_cloud_logging_events(
    connector,
    trace_client,
    logging_session,
):
    trace_client.list_traces.side_effect = gen_ai_traces([make_trace("trace-1")])
    # As Agent Engine wrote them to the reasoning engine's stdout log: one per message
    logging_session.post.return_value = log_response(
        [
            log_entry(
                "gen_ai.system.message",
                payload={"content": "You help shoppers."},
            ),
            log_entry(
                "gen_ai.user.message",
                payload={
                    "content": {
                        "role": "user",
                        "parts": [
                            {"text": "Where is order 1042?", "function_call": None},
                        ],
                    },
                },
            ),
            log_entry(
                "gen_ai.choice",
                payload={
                    "finish_reason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "It shipped with UPS.", "function_call": None},
                        ],
                    },
                },
            ),
        ],
    )

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    assert "Where is order 1042?" in llm_messages(row, "input")
    assert "It shipped with UPS." in llm_messages(row, "output")
    assert '"assistant"' in llm_messages(row, "output")


def test_read_takes_system_instructions_from_storage_beside_inline_messages(
    connector,
    trace_client,
    storage_client,
    logging_session,
):
    trace_client.list_traces.side_effect = gen_ai_traces(
        [
            with_content(
                make_trace("trace-1"),
                **{
                    "gen_ai.input.messages": INPUT_MESSAGES,
                    "gen_ai.output.messages": OUTPUT_MESSAGES,
                    "gen_ai.system_instructions_ref": f"gs://{BUCKET}/completions/1_system.jsonl",
                },
            ),
        ],
    )
    system = json.dumps({"type": "text", "content": "You help shoppers."}) + "\n"
    storage_client.bucket.return_value.blob.side_effect = lambda name: Mock(
        download_as_text=Mock(return_value=system),
    )

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    storage_client.bucket.return_value.blob.assert_called_once_with(
        "completions/1_system.jsonl",
    )
    assert "You help shoppers." in json.dumps(llm_span(row))
    assert "Where is order 1042?" in llm_messages(row, "input")
    # The messages were inline: Cloud Logging is not asked.
    logging_session.post.assert_not_called()


def test_read_keys_logged_content_by_trace_and_span(
    connector,
    trace_client,
    logging_session,
):
    # Both traces' model calls have span id 1002: unique only within a trace.
    trace_client.list_traces.side_effect = gen_ai_traces(
        [make_trace("trace-1"), make_trace("trace-2", offset_seconds=10)],
    )

    def asked(trace_id: str) -> dict:
        message = {"role": "user", "parts": [{"type": "text", "content": trace_id}]}
        return log_entry(
            GEN_AI_OPERATION_DETAILS,
            labels={
                "gen_ai.input.messages": json.dumps([message]),
                "gen_ai.output.messages": OUTPUT_MESSAGES,
            },
            trace_id=trace_id,
        )

    logging_session.post.return_value = log_response(
        [asked("trace-1"), asked("trace-2")],
    )

    rows = connector.read(make_dataset(), START, START + timedelta(hours=1))

    by_trace = {row["trace_id"]: llm_messages(row, "input") for row in rows}
    assert '"trace-1"' in by_trace["trace-1"] and "trace-2" not in by_trace["trace-1"]
    assert '"trace-2"' in by_trace["trace-2"] and "trace-1" not in by_trace["trace-2"]


def test_a_logging_error_that_is_not_a_lack_of_access_skips_one_batch_only(
    connector,
    trace_client,
    logging_session,
    caplog,
):
    traces = [make_trace(f"trace-{n:02d}", offset_seconds=n) for n in range(51)]
    trace_client.list_traces.side_effect = gen_ai_traces(traces)
    logging_session.post.side_effect = [
        log_response(status_code=503),
        log_response(),
    ]

    connector.read(make_dataset(), START, START + timedelta(hours=1))

    # 51 traces are two batches: the second is still asked for.
    assert logging_session.post.call_count == 2
    assert "503" in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.Timeout("read timed out"),
        google.auth.exceptions.RefreshError("token refresh failed"),
    ],
)
def test_a_logging_request_that_raises_keeps_the_trace_rows_and_later_batches(
    connector,
    trace_client,
    logging_session,
    caplog,
    error,
):
    traces = [make_trace(f"trace-{n:02d}", offset_seconds=n) for n in range(51)]
    trace_client.list_traces.side_effect = gen_ai_traces(traces)
    logging_session.post.side_effect = [error, log_response()]

    rows = connector.read(make_dataset(), START, START + timedelta(hours=1))

    assert len(rows) == 51
    # 51 traces are two batches: the second is still asked for.
    assert logging_session.post.call_count == 2
    assert str(error) in caplog.text


def test_read_leaves_out_content_the_credentials_cannot_read(
    connector,
    trace_client,
    storage_client,
    caplog,
):
    trace_client.list_traces.side_effect = gen_ai_traces(
        [
            with_content(
                make_trace("trace-1"),
                **{
                    "gen_ai.input.messages_ref": f"gs://{BUCKET}/completions/1_inputs.jsonl",
                },
            ),
        ],
    )
    storage_client.bucket.return_value.blob.return_value.download_as_text.side_effect = Forbidden(
        "denied",
    )

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    assert "input_messages" not in llm_span(row)["raw_data"]["attributes"].get(
        "llm",
        {},
    )
    assert f"Cloud Storage bucket {BUCKET}" in caplog.text
    assert "roles/storage.objectViewer" in caplog.text


def test_test_connection_names_the_storage_role(
    connector,
    trace_client,
    storage_client,
):
    trace_client.list_traces.side_effect = lambda request: iter(
        [
            with_content(
                make_trace("trace-1"),
                **{
                    "gen_ai.input.messages_ref": f"gs://{BUCKET}/completions/1_inputs.jsonl",
                },
            ),
        ],
    )
    storage_client.bucket.return_value.blob.return_value.download_as_text.side_effect = Forbidden(
        "denied",
    )

    result = connector.test_connection()

    assert result.connection_check_outcome == ConnectorCheckOutcome.FAILED
    assert f"Cloud Storage bucket {BUCKET}" in result.failure_reason
    assert "roles/storage.objectViewer" in result.failure_reason


def test_test_connection_names_the_logging_role(
    connector,
    trace_client,
    logging_session,
):
    trace_client.list_traces.side_effect = lambda request: iter([make_trace("trace-1")])
    logging_session.post.return_value = log_response(status_code=403)

    result = connector.test_connection()

    assert result.connection_check_outcome == ConnectorCheckOutcome.FAILED
    assert "Cloud Logging in GCP project my-project" in result.failure_reason
    assert "roles/logging.viewer" in result.failure_reason


def test_read_fails_with_quota_message_when_rate_limited(connector, trace_client):
    trace_client.list_traces.side_effect = ResourceExhausted("quota exceeded")

    with pytest.raises(
        CloudTraceQuotaExceededError,
        match="Cloud Trace read quota exhausted for GCP project my-project",
    ):
        connector.read(make_dataset(), START, START + timedelta(hours=1))


def test_test_connection_succeeds(connector, trace_client):
    trace_client.list_traces.side_effect = gen_ai_traces([])

    result = connector.test_connection()

    assert result.connection_check_outcome == ConnectorCheckOutcome.SUCCEEDED


def test_test_connection_fails_when_the_agent_has_no_traces(trace_client):
    connector_config = Mock()
    connector_config.fields = [
        Mock(key="project_id", value="my-project"),
        Mock(key="agent_name", value="order_helpr"),
    ]
    trace_client.list_traces.side_effect = lambda request: iter([])

    result = GoogleCloudTraceConnector(connector_config, logger).test_connection()

    assert filters(trace_client)[-2:] == [
        "+gen_ai.agent.name:order_helpr",
        "+agent.name:order_helpr",
    ]
    assert result.connection_check_outcome == ConnectorCheckOutcome.FAILED
    assert result.failure_reason == (
        "No agent named order_helpr found in GCP project my-project in the last 7 days."
    )


def test_an_agent_name_with_a_space_or_a_quote_is_one_filter_value(trace_client):
    connector_config = Mock()
    connector_config.fields = [
        Mock(key="project_id", value="my-project"),
        Mock(key="agent_name", value='Customer "Support" \\ desk'),
    ]
    trace_client.list_traces.side_effect = lambda request: iter([])

    GoogleCloudTraceConnector(connector_config, logger).test_connection()

    assert filters(trace_client)[-2:] == [
        '+gen_ai.agent.name:"Customer \\"Support\\" \\\\ desk"',
        '+agent.name:"Customer \\"Support\\" \\\\ desk"',
    ]


@pytest.mark.parametrize("initial_reads", [0, 1])
def test_test_connection_names_missing_role(
    connector,
    trace_client,
    caplog,
    initial_reads,
):
    trace_client.list_traces.side_effect = [iter([])] * initial_reads + [
        PermissionDenied("denied"),
    ]

    result = connector.test_connection()

    assert result.connection_check_outcome == ConnectorCheckOutcome.FAILED
    assert "roles/cloudtrace.user" in result.failure_reason
    assert "SECRET-KEY" not in caplog.text


def test_list_datasets_returns_one_dataset_per_agent(connector, trace_client):
    other_agent = make_trace("trace-3")
    for span in other_agent.spans:
        del span.labels["gen_ai.agent.name"]
        span.labels["agent.name"] = "checkout_assistant"
    trace_client.list_traces.side_effect = lambda request: iter(
        (
            [make_trace("trace-1"), make_trace("trace-2")]
            if "gen_ai" in request.filter
            else [other_agent]
        ),
    )

    datasets = connector.list_datasets().available_datasets

    request = trace_client.list_traces.call_args.kwargs["request"]
    assert request.view == trace_v1.ListTracesRequest.ViewType.COMPLETE
    assert filters(trace_client) == [
        "label:gen_ai.agent.name",
        "label:agent.name",
        "+cloud.platform:gcp.agent_engine label:cloud.resource_id",
        "+cloud.platform:gcp.agent_engine label:cloud.resource.id",
    ]
    assert [dataset.name for dataset in datasets] == [
        "checkout_assistant",
        AGENT_NAME,
    ]
    assert datasets[1].dataset_locator.fields[0].value == AGENT_NAME

    # Two Agent Runtime deployments sharing an agent name are two agents, by engine
    trace_client.list_traces.side_effect = gen_ai_traces(
        [
            on_agent_runtime(make_trace("trace-4", offset_seconds=10), "111"),
            on_agent_runtime(make_trace("trace-5"), "222"),
        ],
    )

    agents = connector.list_agents(START, START + timedelta(hours=1))

    assert [(a.locator, a.name, a.service_names) for a in agents] == [
        ("my-project/us-central1/111", AGENT_NAME, ["my-project/us-central1/111"]),
        ("my-project/us-central1/222", AGENT_NAME, ["my-project/us-central1/222"]),
    ]
    assert agents[0].last_seen == START + timedelta(seconds=10)

    # Every agent name in a trace without an engine, and every engine in one with several
    with_worker = make_trace("trace-6")
    with_worker.spans[1].labels["gen_ai.agent.name"] = "worker"
    two_engines = on_agent_runtime(make_trace("trace-7"), "333")
    two_engines.spans[1].labels["cloud.resource_id"] = (
        "//aiplatform.googleapis.com/projects/my-project/locations/us-central1/"
        "reasoningEngines/444"
    )
    trace_client.list_traces.side_effect = gen_ai_traces([with_worker, two_engines])

    agents = connector.list_agents(START, START + timedelta(hours=1))

    assert [a.locator for a in agents] == [
        "my-project/us-central1/333",
        "my-project/us-central1/444",
        AGENT_NAME,
        "worker",
    ]


def test_map_span():
    span = trace_v1.TraceSpan(
        span_id=255,
        parent_span_id=0,
        name="root",
        start_time=START,
        end_time=START + timedelta(seconds=1),
        labels={
            "/error/message": "boom",
            "/http/route": "/run",
            "g.co/agent": "opentelemetry-python",
            "gen_ai.agent.name": AGENT_NAME,
        },
    )

    mapped = GoogleCloudTraceConnector.map_span("trace-1", span)

    assert mapped["span_id"] == "00000000000000ff"
    assert mapped["parent_span_id"] is None
    assert mapped["status_code"] == "Error"
    assert mapped["attributes"] == {"gen_ai.agent.name": AGENT_NAME}


def test_an_agent_name_starting_with_a_hyphen_is_quoted(trace_client):
    connector_config = Mock()
    connector_config.fields = [
        Mock(key="project_id", value="my-project"),
        Mock(key="agent_name", value="-support"),
    ]
    trace_client.list_traces.side_effect = lambda request: iter([])

    GoogleCloudTraceConnector(connector_config, logger).test_connection()

    assert filters(trace_client)[-2:] == [
        '+gen_ai.agent.name:"-support"',
        '+agent.name:"-support"',
    ]


@pytest.mark.parametrize("failure", [log_response(status_code=503), "raise"])
def test_a_later_logging_page_that_fails_keeps_the_entries_already_read(
    connector,
    trace_client,
    logging_session,
    failure,
):
    trace_client.list_traces.side_effect = gen_ai_traces([make_trace("trace-1")])
    first_page = log_response(
        [
            log_entry(
                GEN_AI_OPERATION_DETAILS,
                labels={
                    "gen_ai.input.messages": INPUT_MESSAGES,
                    "gen_ai.output.messages": OUTPUT_MESSAGES,
                },
            ),
        ],
    )
    first_page.json.return_value["nextPageToken"] = "page-2"
    logging_session.post.side_effect = [
        first_page,
        (
            requests.exceptions.Timeout("read timed out")
            if failure == "raise"
            else failure
        ),
    ]

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    assert logging_session.post.call_count == 2
    assert "Where is order 1042?" in llm_messages(row, "input")


def test_a_storage_token_refresh_failure_leaves_out_that_content_only(
    connector,
    trace_client,
    storage_client,
    caplog,
):
    trace_client.list_traces.side_effect = gen_ai_traces(
        [
            with_content(
                make_trace("trace-1"),
                **{
                    "gen_ai.input.messages_ref": f"gs://{BUCKET}/completions/1_inputs.jsonl",
                },
            ),
        ],
    )
    storage_client.bucket.return_value.blob.return_value.download_as_text.side_effect = google.auth.exceptions.RefreshError(
        "token refresh failed",
    )

    [row] = connector.read(make_dataset(), START, START + timedelta(hours=1))

    assert row["trace_id"] == "trace-1"
    assert "token refresh failed" in caplog.text


@pytest.mark.parametrize(
    ("call", "response"),
    [("function_call", "function_response"), ("functionCall", "functionResponse")],
)
def test_tool_parts_in_both_google_encodings(connector, call, response):
    message = connector.content_reader._to_message(
        {
            "parts": [
                {"thought": True, call: {"name": "private"}},
                {call: {"id": "1", "name": "lookup", "args": {"order": 7}}},
                {response: {"id": "1", "response": {"found": True}}},
            ],
        },
        "model",
    )
    assert message["parts"] == [
        {"type": "tool_call", "id": "1", "name": "lookup", "arguments": {"order": 7}},
        {"type": "tool_call_response", "id": "1", "response": {"found": True}},
    ]
