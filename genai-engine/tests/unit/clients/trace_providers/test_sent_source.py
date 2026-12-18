"""SentTraceSource over spans held in memory: the traces sent with an analysis request
for an agent whose traces are in another tool."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from clients.trace_providers import PageRequest, SentTraceSource, TraceQuery
from schemas.internal_schemas import Span
from services.trace_tools.trace_tools import TraceToolSet
from tests.unit.clients.trace_providers.contract import assert_trace_source_contract

BASE_TIME = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _span(trace_id: str, span_id: str, kind: str, name: str, start: datetime) -> Span:
    return Span(
        id=f"id-{span_id}",
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=None if kind == "AGENT" else f"{trace_id}-agent",
        span_kind=kind,
        span_name=name,
        start_time=start,
        end_time=start + timedelta(seconds=1),
        session_id="session-1",
        user_id="user-1",
        status_code="Ok",
        raw_data={"attributes": {}},
        created_at=start,
        updated_at=start,
    )


def _spans(count: int) -> list[Span]:
    """Traces `t0`..`t{count - 1}`, each an agent span calling the search tool; higher
    is newer."""
    spans = []
    for n in range(count):
        start = BASE_TIME + timedelta(minutes=n)
        spans += [
            _span(f"t{n}", f"t{n}-agent", "AGENT", "agent", start),
            _span(f"t{n}", f"t{n}-tool", "TOOL", "search", start),
        ]
    return spans


@pytest.mark.unit_tests
def test_the_sent_source_meets_the_trace_source_contract() -> None:
    assert_trace_source_contract(SentTraceSource(_spans(5)), tool_name="search")


@pytest.mark.unit_tests
def test_a_page_marker_of_the_sent_source_holds_a_row_offset() -> None:
    source = SentTraceSource(_spans(5))

    first = source.list_traces(TraceQuery(), PageRequest(size=2))
    second = source.list_traces(
        TraceQuery(),
        PageRequest(size=2, marker=first.next_marker),
    )

    assert first.next_marker == "2"
    assert [row.trace_id for row in first.items] == ["t4", "t3"]
    assert [row.trace_id for row in second.items] == ["t2", "t1"]
    with pytest.raises(ValueError):
        source.list_traces(TraceQuery(), PageRequest(size=3, marker="2"))


@pytest.mark.unit_tests
def test_a_trace_sent_child_first_counts_its_session_from_its_earliest_span() -> None:
    agent = _span("t0", "t0-agent", "AGENT", "agent", BASE_TIME)
    # The child is sent first, and carries no session.
    tool = _span("t0", "t0-tool", "TOOL", "search", BASE_TIME + timedelta(seconds=1))
    tool.session_id = None
    source = SentTraceSource([tool, agent])

    overview = source.overview(TraceQuery())
    listed = source.list_traces(TraceQuery(session_id="session-1"), PageRequest())

    assert overview.session_count == 1
    assert [row.trace_id for row in listed.items] == ["t0"]


@pytest.mark.unit_tests
def test_copying_the_footer_recovers_after_changing_page_size() -> None:
    tools = TraceToolSet(SentTraceSource(_spans(60)))
    result = tools.call("traces_search", '{"page_size": 20}')
    bad = tools.call("traces_search", '{"page": "20", "page_size": 50}')
    assert bad.is_error and "page_size" in bad.content

    ids: list[str] = []
    for index in range(3):
        assert not result.is_error
        lines = result.content.splitlines()
        ids.extend(row.split()[0] for row in lines[:-1])
        if index < 2:
            args = lines[-1].split("Next page: ")[1]
            assert json.loads(args)["page_size"] == 20
            result = tools.call("traces_search", args)
    assert result.content.endswith("End of results.")
    assert ids == [f"t{i}" for i in reversed(range(60))]


def _two_tools(count: int) -> list[Span]:
    """Traces `t0`..`t{count - 1}`: the even ones call search, the odd ones lookup."""
    spans = []
    for n in range(count):
        start = BASE_TIME + timedelta(minutes=n)
        spans += [
            _span(f"t{n}", f"t{n}-agent", "AGENT", "agent", start),
            _span(
                f"t{n}", f"t{n}-tool", "TOOL", "lookup" if n % 2 else "search", start
            ),
        ]
    return spans


def _every_page(tools: TraceToolSet, name: str, arguments: str) -> list[str]:
    """Each page of a search, the next asked with its footer's arguments as written."""
    pages = []
    result = tools.call(name, arguments)
    while True:
        assert not result.is_error, result.content
        pages.append(result.content)
        if result.content.endswith("End of results."):
            return pages
        result = tools.call(name, result.content.split("Next page: ")[1])


@pytest.mark.unit_tests
def test_the_footer_of_a_filtered_trace_search_keeps_its_filter() -> None:
    tools = TraceToolSet(SentTraceSource(_two_tools(60)))

    pages = _every_page(
        tools,
        "traces_search",
        '{"tool_name": "search", "page_size": 10}',
    )

    ids = [row.split()[0] for page in pages for row in page.splitlines()[:-1]]
    assert len(pages) == 3
    assert ids == [f"t{n}" for n in reversed(range(0, 60, 2))]


@pytest.mark.unit_tests
def test_the_footer_of_a_tool_call_search_is_a_whole_call() -> None:
    tools = TraceToolSet(SentTraceSource(_two_tools(60)))

    pages = _every_page(
        tools,
        "tool_calls_search",
        '{"tool_name": "lookup", "page_size": 10}',
    )

    traces = [
        line.split()[1].rstrip(",")
        for page in pages
        for line in page.splitlines()
        if line.startswith("trace ")
    ]
    assert len(pages) == 3
    assert traces == [f"t{n}" for n in reversed(range(1, 60, 2))]
