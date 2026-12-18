"""The traces the analysis's first message holds, picked in code so the model reads the
ones that matter without searching for them: failed runs, a run of each tool, the
slowest and the longest, a few sessions, then the newest."""

from datetime import datetime

from clients.trace_providers import PageRequest, TraceFilter, TraceQuery, TraceSource
from clients.trace_providers.trace_source import MAX_PAGE_SIZE, TraceRow

MAX_PICKED = 20
FAILED_PICKS = 5
SESSION_PICKS = 5


def pick_traces(
    source: TraceSource,
    start: datetime,
    end: datetime,
    limit: int = MAX_PICKED,
) -> list[str]:
    """The ids of up to `limit` traces in the window, most telling first."""
    window = TraceQuery(start_time=start, end_time=end)
    filters = source.capabilities().trace_filters
    picked: dict[str, None] = {}

    def add(trace_ids: list[str]) -> None:
        for trace_id in trace_ids:
            if len(picked) < limit:
                picked[trace_id] = None

    def newest(query: TraceQuery, size: int) -> list[TraceRow]:
        return source.list_traces(query, PageRequest(size=size)).items

    rows = newest(window, MAX_PAGE_SIZE)
    if TraceFilter.FAILED in filters:
        failed = newest(window.model_copy(update={"failed_only": True}), FAILED_PICKS)
    else:
        failed = [row for row in rows if row.failed][:FAILED_PICKS]
    add([row.trace_id for row in failed])
    if TraceFilter.TOOL_NAME in filters:
        for stat in source.overview(window).tool_stats:
            tool_query = window.model_copy(update={"tool_name": stat.tool_name})
            add([row.trace_id for row in newest(tool_query, 1)])
    if rows:
        add(
            [
                max(rows, key=lambda row: row.duration_ms).trace_id,
                max(rows, key=lambda row: row.span_count).trace_id,
            ],
        )
    sessions: set[str] = set()
    for row in rows:
        session = row.session_id or row.user_id
        if session and session not in sessions and len(sessions) < SESSION_PICKS:
            sessions.add(session)
            add([row.trace_id])
    add([row.trace_id for row in rows])
    return list(picked)
