"""The catalog tool, alone and in one set with the trace tools."""

import json

import pytest

from catalog.checks import CATALOG_KEYS
from services.onboarding import result
from services.trace_tools.catalog_tools import trace_and_catalog_tool_set
from services.trace_tools.trace_tools import TraceToolSet
from tests.unit.services.trace_tools.fake_source import FakeTraceSource, make_trace


@pytest.fixture
def tools() -> TraceToolSet:
    return trace_and_catalog_tool_set(FakeTraceSource([make_trace("t1", 1)]))


@pytest.mark.unit_tests
def test_one_set_holds_the_trace_tools_then_the_catalog_tool(
    tools: TraceToolSet,
) -> None:
    assert list(tools.tools) == [
        "agent_profile",
        "traces_search",
        "trace_read",
        "tool_calls_search",
        "catalog_read",
    ]


@pytest.mark.unit_tests
def test_catalog_read_requires_a_key_and_offers_the_catalog_keys(
    tools: TraceToolSet,
) -> None:
    definition = tools.definitions()[-1]
    parameters = definition.function.parameters

    assert definition.function.name == "catalog_read"
    assert parameters is not None
    assert parameters.required == ["key"]
    assert parameters.properties["key"].enum == list(CATALOG_KEYS)

    assert tools.call("catalog_read", "{}").is_error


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
