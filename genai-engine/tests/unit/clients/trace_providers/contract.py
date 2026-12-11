"""The behaviours every TraceSource must have, as one helper any source's tests call."""

from datetime import datetime, timezone

import pytest

from clients.trace_providers import (
    PageRequest,
    TraceFilter,
    TraceQuery,
    TraceSource,
    TraceSourceUnsupported,
)

UNKNOWN_TRACE_ID = "trace-that-does-not-exist"

# One query per filter, each setting only that filter.
QUERY_FOR_FILTER = {
    TraceFilter.TIME_WINDOW: TraceQuery(
        start_time=datetime(2020, 1, 1, tzinfo=timezone.utc),
    ),
    TraceFilter.TOOL_NAME: TraceQuery(tool_name="search"),
    TraceFilter.FAILED: TraceQuery(failed_only=True),
    TraceFilter.SESSION: TraceQuery(session_id="session-1"),
    TraceFilter.USER: TraceQuery(user_id="user-1"),
    TraceFilter.SPAN_NAME: TraceQuery(span_name="agent"),
    TraceFilter.DURATION: TraceQuery(min_duration_ms=1),
}


def assert_trace_source_contract(
    source: TraceSource,
    tool_name: str,
    page_size: int = 2,
) -> None:
    """Check `source` against the contract. It must hold more than `page_size` traces
    and calls to `tool_name`, so paging is exercised."""
    capabilities = source.capabilities()

    # Pages respect their size, do not repeat items, and end when has_more is False.
    seen: list[str] = []
    marker = None
    total = None
    while True:
        result = source.list_traces(
            TraceQuery(),
            PageRequest(size=page_size, marker=marker),
        )
        assert len(result.items) <= page_size
        assert result.has_more == (result.next_marker is not None)
        if result.has_more:
            assert result.items, "a page before the last must not be empty"
        seen += [row.trace_id for row in result.items]
        total = result.total
        if not result.has_more:
            break
        marker = result.next_marker
    assert len(seen) > page_size, "the source must hold more than one page of traces"
    assert len(seen) == len(set(seen)), "a trace was listed on two pages"
    if capabilities.exact_counts:
        assert total == len(seen)

    calls = source.list_tool_calls(tool_name, TraceQuery(), PageRequest(size=1))
    assert len(calls.items) == 1
    assert calls.has_more

    # An unknown trace is None, not an error.
    assert source.get_trace(UNKNOWN_TRACE_ID) is None
    assert source.get_trace(seen[0]) is not None

    # A filter is either honoured or refused, never ignored: each raises exactly when
    # the capabilities leave it out.
    for trace_filter, query in QUERY_FOR_FILTER.items():
        if trace_filter in capabilities.trace_filters:
            source.list_traces(query, PageRequest(size=1))
        else:
            with pytest.raises(TraceSourceUnsupported):
                source.list_traces(query, PageRequest(size=1))
        if trace_filter in capabilities.tool_call_filters:
            source.list_tool_calls(tool_name, query, PageRequest(size=1))
        else:
            with pytest.raises(TraceSourceUnsupported):
                source.list_tool_calls(tool_name, query, PageRequest(size=1))

    overview = source.overview(TraceQuery())
    if capabilities.exact_counts:
        assert overview.trace_count == len(seen)
    if capabilities.per_tool_aggregates:
        assert any(stat.exact for stat in overview.tool_stats)
    else:
        assert not any(stat.exact for stat in overview.tool_stats)
    if overview.failed_trace_count is not None:
        assert 0 <= overview.failed_trace_count <= overview.trace_count
    if overview.sampled_from is not None:
        assert 0 < overview.sampled_from < overview.trace_count
    assert tool_name in {stat.tool_name for stat in overview.tool_stats}
