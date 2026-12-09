"""The catalog tools, alone and in one set with the trace tools."""

import json

import pytest

from catalog.checks import CATALOG_KEYS, CATALOG_TEXT, MODEL_DECIDED, catalog_text
from services.onboarding import outline, result
from services.trace_tools.catalog_tools import trace_and_catalog_tool_set
from services.trace_tools.trace_tools import TraceToolSet
from tests.unit.services.trace_tools.fake_source import FakeTraceSource, make_trace


@pytest.fixture
def tools() -> TraceToolSet:
    return trace_and_catalog_tool_set(FakeTraceSource([make_trace("t1", 1)]))


@pytest.mark.unit_tests
def test_one_set_holds_the_trace_tools_then_the_catalog_tools(
    tools: TraceToolSet,
) -> None:
    assert list(tools.tools) == [
        "agent_profile",
        "traces_search",
        "trace_read",
        "tool_calls_search",
        "catalog_list",
        "catalog_read",
    ]


@pytest.mark.unit_tests
def test_catalog_list_is_the_catalog_text(tools: TraceToolSet) -> None:
    listed = tools.call("catalog_list", "{}")

    assert not listed.is_error
    assert listed.content == catalog_text() == CATALOG_TEXT
    # One line per check a model decides, under two headings.
    assert len(listed.content.splitlines()) == len(MODEL_DECIDED) + 2
    assert "guardrail.sensitive_data" not in listed.content


@pytest.mark.unit_tests
def test_catalog_read_gives_one_check_at_length(tools: TraceToolSet) -> None:
    read = tools.call("catalog_read", json.dumps({"key": "eval.groundedness"}))
    assert not read.is_error
    assert read.content.startswith("eval.groundedness (Groundedness eval): whether")
    assert "look-up tool" in read.content

    organization = tools.call(
        "catalog_read",
        json.dumps({"key": "guardrail.keyword_regex"}),
    )
    assert "It is not yours to decide" in organization.content

    unknown = tools.call("catalog_read", json.dumps({"key": "eval.speed"}))
    assert unknown.is_error
    assert unknown.content.startswith("No check has the key eval.speed.")
    assert all(key in unknown.content for key in CATALOG_KEYS)


@pytest.mark.unit_tests
def test_the_analysis_names_the_checks_from_the_one_catalog() -> None:
    assert result.CATALOG_KEYS == CATALOG_KEYS
    assert outline.CATALOG_TEXT == CATALOG_TEXT
    assert set(outline.ORGANIZATION_ONLY) == result.NEEDS_INPUT
