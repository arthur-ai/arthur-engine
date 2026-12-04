"""The light span list names the tool a span ran, read from its raw attributes."""

from datetime import datetime, timezone
from typing import Any

import pytest

from schemas.internal_schemas import Span

NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)


def _span(name: str, attributes: dict[str, Any], **raw: Any) -> Span:
    return Span(
        id="1",
        trace_id="t",
        span_id="s",
        span_kind="TOOL",
        span_name=name,
        start_time=NOW,
        end_time=NOW,
        raw_data={"attributes": attributes, **raw},
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "attributes, expected",
    [
        # OpenInference, nested as the engine stores it.
        ({"tool": {"name": "lookup_order"}}, "lookup_order"),
        # The same with the dots kept in the key.
        ({"tool.name": "lookup_order"}, "lookup_order"),
        # OpenTelemetry GenAI only.
        ({"gen_ai": {"tool": {"name": "get_ticket"}}}, "get_ticket"),
        ({"gen_ai.tool.name": "get_ticket"}, "get_ticket"),
        # tool.name first; an empty one is skipped.
        (
            {"tool": {"name": "a"}, "gen_ai": {"tool": {"name": "b"}}},
            "a",
        ),
        ({"tool": {"name": "  "}, "gen_ai.tool.name": "b"}, "b"),
        # Neither: none, and the wrapper span name is not repeated.
        ({"input": {"value": "{}"}}, None),
    ],
)
def test_the_metadata_names_the_tool(attributes, expected):
    metadata = _span("mcp.call_tool", attributes)._to_metadata_response_model()

    assert metadata.tool_name == expected


@pytest.mark.unit_tests
def test_a_span_without_attributes_has_no_tool_name():
    span = _span("model", {})
    span.raw_data = {}

    assert span._to_metadata_response_model().tool_name is None


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            {"status": {"code": "ERROR", "message": "gateway timed out"}},
            "gateway timed out",
        ),
        (
            {
                "status": {"code": "ERROR"},
                "events": [
                    {"name": "log", "attributes": {}},
                    {
                        "name": "exception",
                        "attributes": {"exception.message": "no such order"},
                    },
                ],
            },
            "no such order",
        ),
        (
            {
                "events": [
                    {
                        "name": "exception",
                        "attributes": {"exception": {"message": "nested"}},
                    },
                ],
            },
            "nested",
        ),
        ({"status": {"code": "OK"}}, None),
    ],
)
def test_the_metadata_says_why_a_span_failed(raw, expected):
    metadata = _span("lookup_order", {}, **raw)._to_metadata_response_model()

    assert metadata.status_message == expected
