import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from arthur_client.api_bindings import (
    ConnectorCheckOutcome,
    DatasetLocator,
    DatasetLocatorField,
)
from arthur_common.models.connectors import (
    GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD,
    ConnectorPaginationOptions,
)
from google.api_core.exceptions import PermissionDenied, ResourceExhausted
from google.cloud import trace_v1

from connectors.gcp_trace_span_mapper import map_cloud_trace_span
from connectors.google_cloud_trace_connector import (
    CloudTraceQuotaExceededError,
    GoogleCloudTraceConnector,
)

logger = logging.getLogger("job_logger")

START = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
AGENT_NAME = "review_summarizer"
CREDENTIALS = '{"type": "service_account", "private_key": "SECRET-KEY"}'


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


def make_dataset() -> Mock:
    dataset = Mock()
    dataset.dataset_locator = DatasetLocator(
        fields=[
            DatasetLocatorField(
                key=GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD,
                value=AGENT_NAME,
            ),
        ],
    )
    return dataset


@pytest.fixture
def trace_client():
    with (
        patch(
            "connectors.google_cloud_trace_connector.trace_v1.TraceServiceClient",
        ) as client_class,
        patch(
            "connectors.google_credentials.load_credentials_from_dict",
            return_value=(Mock(), "my-project"),
        ),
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
    trace_client.list_traces.return_value = iter(
        [make_trace("trace-1"), make_trace("trace-2", offset_seconds=10)],
    )

    rows = connector.read(make_dataset(), START, START + timedelta(hours=1))

    request = trace_client.list_traces.call_args.kwargs["request"]
    assert request.project_id == "my-project"
    assert request.view == trace_v1.ListTracesRequest.ViewType.COMPLETE
    assert request.filter == f"+gen_ai.agent.name:{AGENT_NAME}"
    assert request.order_by == "start desc"

    assert [row["trace_id"] for row in rows] == ["trace-1", "trace-2"]
    trace = rows[0]
    assert trace["span_count"] == 2
    assert trace["duration_ms"] == 3000.0
    assert trace["prompt_token_count"] == 100
    assert trace["completion_token_count"] == 20
    assert {span["span_kind"] for span in trace["spans"]} == {"AGENT", "LLM"}


def test_read_returns_only_the_requested_page(connector, trace_client):
    trace_client.list_traces.return_value = iter(
        [make_trace("trace-1"), make_trace("trace-2"), make_trace("trace-3")],
    )

    rows = connector.read(
        make_dataset(),
        START,
        START + timedelta(hours=1),
        pagination_options=ConnectorPaginationOptions(page=2, page_size=1),
    )

    assert [row["trace_id"] for row in rows] == ["trace-2"]


def test_read_fails_with_quota_message_when_rate_limited(connector, trace_client):
    trace_client.list_traces.side_effect = ResourceExhausted("quota exceeded")

    with pytest.raises(
        CloudTraceQuotaExceededError,
        match="Cloud Trace read quota exhausted for GCP project my-project",
    ):
        connector.read(make_dataset(), START, START + timedelta(hours=1))


def test_test_connection_succeeds(connector, trace_client):
    trace_client.list_traces.return_value = iter([])

    result = connector.test_connection()

    assert result.connection_check_outcome == ConnectorCheckOutcome.SUCCEEDED


def test_test_connection_names_missing_role(connector, trace_client, caplog):
    trace_client.list_traces.side_effect = PermissionDenied("denied")

    result = connector.test_connection()

    assert result.connection_check_outcome == ConnectorCheckOutcome.FAILED
    assert "roles/cloudtrace.user" in result.failure_reason
    assert "SECRET-KEY" not in caplog.text


def test_list_datasets_returns_one_dataset_per_agent(connector, trace_client):
    other_agent = make_trace("trace-3")
    for span in other_agent.spans:
        span.labels["gen_ai.agent.name"] = "checkout_assistant"
    trace_client.list_traces.return_value = iter(
        [make_trace("trace-1"), make_trace("trace-2"), other_agent],
    )

    datasets = connector.list_datasets().available_datasets

    request = trace_client.list_traces.call_args.kwargs["request"]
    assert request.view == trace_v1.ListTracesRequest.ViewType.COMPLETE
    assert request.filter == "label:gen_ai.agent.name"
    assert [dataset.name for dataset in datasets] == [
        "checkout_assistant",
        AGENT_NAME,
    ]
    assert datasets[1].dataset_locator.fields[0].value == AGENT_NAME


def test_map_cloud_trace_span():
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

    mapped = map_cloud_trace_span("trace-1", span)

    assert mapped["span_id"] == "00000000000000ff"
    assert mapped["parent_span_id"] is None
    assert mapped["status_code"] == "Error"
    assert mapped["attributes"] == {"gen_ai.agent.name": AGENT_NAME}
