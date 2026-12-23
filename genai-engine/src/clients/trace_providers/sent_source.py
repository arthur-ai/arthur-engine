from collections import Counter, defaultdict
from typing import Optional, Sequence

from arthur_common.models.enums import PaginationSortMethod, StatusCodeEnum
from arthur_common.models.response_schemas import TraceResponse

from clients.trace_providers.trace_source import (
    TOOL_CALL_FILTERS,
    TRACE_FILTERS,
    PageRequest,
    PageResult,
    SourceCapabilities,
    SourceOverview,
    TraceQuery,
    TraceRow,
    TraceSource,
    check_supported,
    llm_model_name,
    marker_after,
    page_of_marker,
    sampled_tool_stats,
)
from schemas.internal_schemas import Span
from schemas.response_schemas import SpanMetadataResponse
from services.trace.tree_building_service import TreeBuildingService
from utils.constants import SPAN_KIND_TOOL
from utils.utils import calculate_duration_ms


class SentTraceSource(TraceSource):
    """Traces of an agent whose traces are in another tool, sent with the request:
    every span is already in memory, so each query filters them here. It honours the
    same filters as EngineSource, matched the same way (a tool by its TOOL span's
    name, a user id by the text it contains), and every count is exact."""

    def __init__(self, spans: Sequence[Span]) -> None:
        by_trace: dict[str, list[Span]] = defaultdict(list)
        for span in spans:
            by_trace[span.trace_id].append(span)
        self.by_trace = dict(by_trace)

    def own_trace_ids(self) -> frozenset[str]:
        # The caller names its traces: the ids need not look like the engine's.
        return frozenset(self.by_trace)

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            trace_filters=set(TRACE_FILTERS),
            tool_call_filters=set(TOOL_CALL_FILTERS),
        )

    def overview(self, query: TraceQuery) -> SourceOverview:
        check_supported(query, TRACE_FILTERS, "overview")
        traces = self._matching(query)
        spans = [span for trace_id in traces for span in self.by_trace[trace_id]]
        failed = self._matching(query.model_copy(update={"failed_only": True}))
        return SourceOverview(
            trace_count=len(traces),
            failed_trace_count=len(failed),
            tool_stats=[
                stat.model_copy(update={"exact": True})
                for stat in sampled_tool_stats(spans)
            ],
            span_kinds=dict(Counter(s.span_kind for s in spans if s.span_kind)),
            models=dict(Counter(m for m in map(llm_model_name, spans) if m)),
            session_count=len(
                {
                    s.session_id
                    for trace_id in traces
                    for s in [_first(self.by_trace[trace_id])]
                    if s.session_id
                },
            ),
            sampled_from=None,
        )

    def list_traces(
        self,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[TraceRow]:
        check_supported(query, TRACE_FILTERS, "list_traces")
        page_index = page_of_marker(page.marker, page.size)
        traces = self._matching(query)
        rows = []
        for trace_id in traces[page_index * page.size : (page_index + 1) * page.size]:
            spans = self.by_trace[trace_id]
            start = min(s.start_time for s in spans)
            first = _first(spans)
            rows.append(
                TraceRow(
                    trace_id=trace_id,
                    start_time=start,
                    duration_ms=calculate_duration_ms(
                        start,
                        max(s.end_time for s in spans),
                    ),
                    span_count=len(spans),
                    failed=any(_failed(s) for s in spans),
                    session_id=first.session_id,
                    user_id=first.user_id,
                ),
            )
        return PageResult[TraceRow](
            items=rows,
            total=len(traces),
            next_marker=marker_after(page_index, page.size, len(traces)),
        )

    def get_trace(self, trace_id: str) -> Optional[TraceResponse]:
        spans = self.by_trace.get(trace_id)
        if not spans:
            return None
        [trace] = TreeBuildingService().group_spans_into_traces(
            spans,
            PaginationSortMethod.DESCENDING,
        )
        return trace

    def list_tool_calls(
        self,
        tool_name: str,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[SpanMetadataResponse]:
        check_supported(query, TOOL_CALL_FILTERS, "list_tool_calls")
        page_index = page_of_marker(page.marker, page.size)
        calls = sorted(
            (
                span
                for spans in self.by_trace.values()
                for span in spans
                if span.span_kind == SPAN_KIND_TOOL
                and span.span_name == tool_name
                and self._in_window(span, query)
                and (not query.failed_only or _failed(span))
                and (not query.session_id or span.session_id == query.session_id)
                and _user_matches(span, query.user_id)
            ),
            key=lambda span: span.start_time,
            reverse=True,
        )
        return PageResult[SpanMetadataResponse](
            items=[
                s._to_metadata_response_model()
                for s in calls[page_index * page.size : (page_index + 1) * page.size]
            ],
            total=len(calls),
            next_marker=marker_after(page_index, page.size, len(calls)),
        )

    def _matching(self, query: TraceQuery) -> list[str]:
        """The ids of the traces `query` matches, newest first."""
        matched = []
        for trace_id, spans in self.by_trace.items():
            start = min(s.start_time for s in spans)
            end = max(s.end_time for s in spans)
            first = _first(spans)
            duration = calculate_duration_ms(start, end)
            if query.start_time is not None and start < query.start_time:
                continue
            if query.end_time is not None and start > query.end_time:
                continue
            if query.tool_name and not any(
                s.span_kind == SPAN_KIND_TOOL and s.span_name == query.tool_name
                for s in spans
            ):
                continue
            if query.failed_only and not any(_failed(s) for s in spans):
                continue
            if query.session_id and first.session_id != query.session_id:
                continue
            if not _user_matches(first, query.user_id):
                continue
            if query.span_name and not any(
                s.span_name == query.span_name for s in spans
            ):
                continue
            if query.min_duration_ms is not None and duration < query.min_duration_ms:
                continue
            if query.max_duration_ms is not None and duration > query.max_duration_ms:
                continue
            matched.append((start, trace_id))
        return [trace_id for _, trace_id in sorted(matched, reverse=True)]

    @staticmethod
    def _in_window(span: Span, query: TraceQuery) -> bool:
        if query.start_time is not None and span.start_time < query.start_time:
            return False
        return query.end_time is None or span.start_time <= query.end_time


def _first(spans: Sequence[Span]) -> Span:
    """A trace's earliest span, whose session and user are the trace's: the spans
    arrive in whatever order the caller sent them."""
    return min(spans, key=lambda s: s.start_time)


def _failed(span: Span) -> bool:
    return span.status_code == StatusCodeEnum.ERROR.value


def _user_matches(span: Span, user_id: Optional[str]) -> bool:
    if not user_id:
        return True
    return user_id.lower() in (span.user_id or "").lower()
