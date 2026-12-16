"""An in-memory TraceSource for tests of code that reads traces through one."""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from arthur_common.models.response_schemas import (
    NestedSpanWithMetricsResponse,
    TraceResponse,
)

from clients.trace_providers import (
    PageRequest,
    PageResult,
    SourceCapabilities,
    SourceOverview,
    ToolStat,
    TraceFilter,
    TraceQuery,
    TraceRow,
    TraceSource,
)
from clients.trace_providers.trace_source import check_supported
from schemas.response_schemas import SpanMetadataResponse

BASE_TIME = datetime(2026, 1, 1, 12, 0, 0)


def _span(
    trace_id: str,
    span_id: str,
    kind: str,
    name: str,
    start: datetime,
    status: str = "Ok",
    input_content: Optional[str] = None,
    output_content: Optional[str] = None,
    attributes: Optional[dict[str, Any]] = None,
    children: Optional[list[NestedSpanWithMetricsResponse]] = None,
    parent: Optional[str] = None,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> NestedSpanWithMetricsResponse:
    return NestedSpanWithMetricsResponse(
        id=f"id-{span_id}",
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent,
        span_kind=kind,
        span_name=name,
        start_time=start,
        end_time=start + timedelta(seconds=1),
        task_id="task-1",
        session_id=session_id,
        user_id=user_id,
        status_code=status,
        created_at=start,
        updated_at=start,
        raw_data={"attributes": attributes or {}, "status": {}},
        input_content=input_content,
        output_content=output_content,
        children=children or [],
    )


def make_trace(
    trace_id: str,
    minute: int,
    tool: str = "search",
    tool_failed: bool = False,
    error: str = "",
    ask: str = "Where is my order?",
    answer: str = "It ships tomorrow.",
    tool_input: str = '{"query": "order 7"}',
    tool_output: str = '{"status": "shipped"}',
    session_id: Optional[str] = "session-1",
    user_id: Optional[str] = "user-1",
) -> TraceResponse:
    """A trace: an agent span asked `ask` and answered `answer`, calling one tool."""
    start = BASE_TIME + timedelta(minutes=minute)
    tool_span = _span(
        trace_id,
        f"{trace_id}-tool",
        "TOOL",
        tool,
        start + timedelta(milliseconds=10),
        status="Error" if tool_failed else "Ok",
        input_content=tool_input,
        output_content=tool_output,
        parent=f"{trace_id}-root",
        session_id=session_id,
        user_id=user_id,
    )
    if error:
        tool_span.raw_data["status"] = {"message": error}
    root = _span(
        trace_id,
        f"{trace_id}-root",
        "AGENT",
        "agent",
        start,
        input_content=ask,
        output_content=answer,
        children=[tool_span],
        session_id=session_id,
        user_id=user_id,
    )
    return TraceResponse(
        trace_id=trace_id,
        start_time=start,
        end_time=start + timedelta(seconds=2),
        root_spans=[root],
    )


def _flat(trace: TraceResponse) -> list[NestedSpanWithMetricsResponse]:
    out: list[NestedSpanWithMetricsResponse] = []
    pending = list(trace.root_spans)
    while pending:
        span = pending.pop()
        out.append(span)
        pending += span.children
    return out


class FakeTraceSource(TraceSource):
    """Traces held in memory, newest first, filtered and paged as a source must. The
    capabilities can be narrowed to test how refusals are handled."""

    def __init__(
        self,
        traces: list[TraceResponse],
        trace_filters: Optional[set[TraceFilter]] = None,
        tool_call_filters: Optional[set[TraceFilter]] = None,
        sampled_from: Optional[int] = None,
    ) -> None:
        self.traces = sorted(traces, key=lambda t: t.start_time, reverse=True)
        self.trace_filters = (
            set(TraceFilter) if trace_filters is None else trace_filters
        )
        self.tool_call_filters = (
            {TraceFilter.TIME_WINDOW, TraceFilter.FAILED}
            if tool_call_filters is None
            else tool_call_filters
        )
        self.sampled_from = sampled_from

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            trace_filters=set(self.trace_filters),
            tool_call_filters=set(self.tool_call_filters),
        )

    def _matches(self, trace: TraceResponse, query: TraceQuery) -> bool:
        spans = _flat(trace)
        root = trace.root_spans[0]
        duration_ms = (trace.end_time - trace.start_time).total_seconds() * 1000
        return (
            (query.start_time is None or trace.start_time >= _naive(query.start_time))
            and (query.end_time is None or trace.end_time <= _naive(query.end_time))
            and (not query.failed_only or any(s.status_code == "Error" for s in spans))
            and (
                not query.tool_name
                or any(
                    s.span_kind == "TOOL" and s.span_name == query.tool_name
                    for s in spans
                )
            )
            and (not query.session_id or root.session_id == query.session_id)
            and (not query.user_id or root.user_id == query.user_id)
            and (
                not query.span_name
                or any(s.span_name == query.span_name for s in spans)
            )
            and (query.min_duration_ms is None or duration_ms >= query.min_duration_ms)
            and (query.max_duration_ms is None or duration_ms <= query.max_duration_ms)
        )

    def overview(self, query: TraceQuery) -> SourceOverview:
        check_supported(query, self.trace_filters, "overview")
        matched = [t for t in self.traces if self._matches(t, query)]
        failed = [t for t in matched if self._matches(t, TraceQuery(failed_only=True))]
        calls: dict[str, list[int]] = {}
        kinds: dict[str, int] = {}
        for trace in matched:
            for span in _flat(trace):
                kinds[span.span_kind or ""] = kinds.get(span.span_kind or "", 0) + 1
                if span.span_kind == "TOOL" and span.span_name:
                    stat = calls.setdefault(span.span_name, [0, 0])
                    stat[0] += 1
                    stat[1] += span.status_code == "Error"
        exact = self.sampled_from is None
        return SourceOverview(
            trace_count=len(matched),
            failed_trace_count=len(failed),
            tool_stats=[
                ToolStat(tool_name=name, calls=c, errors=e, exact=exact)
                for name, (c, e) in sorted(calls.items(), key=lambda x: -x[1][0])
            ],
            span_kinds=kinds,
            models={},
            session_count=len({t.root_spans[0].session_id for t in matched}),
            sampled_from=self.sampled_from,
        )

    def list_traces(
        self,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[TraceRow]:
        check_supported(query, self.trace_filters, "list_traces")
        matched = [t for t in self.traces if self._matches(t, query)]
        offset = _offset(page.marker)
        rows = [
            TraceRow(
                trace_id=t.trace_id,
                start_time=t.start_time,
                duration_ms=(t.end_time - t.start_time).total_seconds() * 1000,
                span_count=len(_flat(t)),
                failed=any(s.status_code == "Error" for s in _flat(t)),
                session_id=t.root_spans[0].session_id,
                user_id=t.root_spans[0].user_id,
            )
            for t in matched[offset : offset + page.size]
        ]
        return _page(rows, offset, page.size, len(matched))

    def get_trace(self, trace_id: str) -> Optional[TraceResponse]:
        return next((t for t in self.traces if t.trace_id == trace_id), None)

    def list_tool_calls(
        self,
        tool_name: str,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[SpanMetadataResponse]:
        check_supported(query, self.tool_call_filters, "list_tool_calls")
        window = query.model_copy(update={"failed_only": False})
        calls = [
            span
            for trace in self.traces
            if self._matches(trace, window)
            for span in _flat(trace)
            if span.span_kind == "TOOL"
            and span.span_name == tool_name
            and (not query.failed_only or span.status_code == "Error")
        ]
        offset = _offset(page.marker)
        items = [
            SpanMetadataResponse(
                id=s.id,
                trace_id=s.trace_id,
                span_id=s.span_id,
                parent_span_id=s.parent_span_id,
                span_kind=s.span_kind,
                span_name=s.span_name,
                start_time=s.start_time,
                end_time=s.end_time,
                duration_ms=(s.end_time - s.start_time).total_seconds() * 1000,
                status_code=s.status_code,
                created_at=s.created_at,
                updated_at=s.updated_at,
                input_content=s.input_content,
                output_content=s.output_content,
                status_message=(s.raw_data.get("status") or {}).get("message"),
            )
            for s in calls[offset : offset + page.size]
        ]
        return _page(items, offset, page.size, len(calls))


def _naive(moment: datetime) -> datetime:
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.replace(tzinfo=None)


def _offset(marker: Optional[str]) -> int:
    if marker is None:
        return 0
    if not marker.startswith("at-") or not marker[3:].isdigit():
        raise ValueError(f"Not a page marker: {marker!r}.")
    return int(marker[3:])


def _page(items: list[Any], offset: int, size: int, total: int) -> PageResult[Any]:
    end = offset + size
    return PageResult[Any](
        items=items,
        total=total,
        next_marker=f"at-{end}" if end < total else None,
    )
