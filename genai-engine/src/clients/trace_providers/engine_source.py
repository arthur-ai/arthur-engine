from collections import Counter
from contextlib import contextmanager
from typing import Callable, ContextManager, Iterator, Optional
from uuid import UUID

from arthur_common.models.common_schemas import PaginationParameters
from arthur_common.models.enums import PaginationSortMethod, StatusCodeEnum
from arthur_common.models.request_schemas import TraceQueryRequest
from arthur_common.models.response_schemas import (
    NestedSpanWithMetricsResponse,
    TraceResponse,
)
from openinference.semconv.trace import SpanAttributes

from clients.trace_providers.trace_source import (
    PageRequest,
    PageResult,
    SourceCapabilities,
    SourceOverview,
    ToolStat,
    TraceFilter,
    TraceQuery,
    TraceRow,
    TraceSource,
    check_supported,
)
from dependencies import db_session_context
from repositories.metrics_repository import MetricRepository
from repositories.span_repository import SpanRepository
from repositories.tasks_metrics_repository import TasksMetricsRepository
from schemas.internal_schemas import Span
from schemas.response_schemas import SpanMetadataResponse
from utils.constants import SPAN_KIND_LLM, SPAN_KIND_TOOL
from utils.trace import get_nested_value
from utils.utils import calculate_duration_ms

# The newest traces overview reads whole to find tools, span kinds and models.
OVERVIEW_SAMPLE_TRACES = 100
# The most called tools of the sample that overview counts exactly, two queries each.
OVERVIEW_EXACT_TOOLS = 20

TRACE_FILTERS = set(TraceFilter)
# Duration is a trace's, not a span's, and span name is what tool_name already
# matches, so neither is offered for tool calls.
TOOL_CALL_FILTERS = {
    TraceFilter.TIME_WINDOW,
    TraceFilter.FAILED,
    TraceFilter.SESSION,
    TraceFilter.USER,
}
# Filters a span query applies to the span's trace, so tool counts under them are
# exact. Tool name, span name and failed select traces by another of their spans,
# which a span query cannot express.
EXACT_TOOL_COUNT_FILTERS = {
    TraceFilter.TIME_WINDOW,
    TraceFilter.SESSION,
    TraceFilter.USER,
    TraceFilter.DURATION,
}
# Filters the session aggregation also applies, so a session count under them is exact.
SESSION_COUNT_FILTERS = {
    TraceFilter.TIME_WINDOW,
    TraceFilter.SESSION,
    TraceFilter.USER,
}

RepositoryFactory = Callable[[], ContextManager[SpanRepository]]


@contextmanager
def engine_span_repository() -> Iterator[SpanRepository]:
    """A SpanRepository on a session of its own, closed when the block ends."""
    with db_session_context() as db_session:
        yield SpanRepository(
            db_session,
            TasksMetricsRepository(db_session),
            MetricRepository(db_session),
        )


def _page_index(marker: Optional[str], size: int) -> int:
    """The page that starts at the row offset `marker` holds. The repository pages by
    index, so an offset that is not a multiple of `size` cannot be continued."""
    if marker is None:
        return 0
    if not marker.isdigit() or int(marker) % size:
        raise ValueError(
            f"Not a page marker of this source for size {size}: {marker!r}."
        )
    return int(marker) // size


def _next_marker(page_index: int, size: int, total: int) -> Optional[str]:
    end = (page_index + 1) * size
    return str(end) if end < total else None


def _pagination(page_index: int, size: int) -> PaginationParameters:
    return PaginationParameters(
        sort=PaginationSortMethod.DESCENDING,
        page=page_index,
        page_size=size,
    )


class EngineSource(TraceSource):
    """Traces stored in this engine for one task, read through the same SpanRepository
    methods the trace routes call.

    Each call opens its own repository from `repository` and closes it before
    returning, so no database session outlives a call or is shared between threads.
    The user filter matches user ids containing the given text, as the trace routes do.
    """

    def __init__(
        self,
        task_id: str,
        org_id: UUID,
        repository: RepositoryFactory = engine_span_repository,
    ) -> None:
        self.task_id = task_id
        self.org_id = org_id
        self.repository = repository

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            trace_filters=set(TRACE_FILTERS),
            tool_call_filters=set(TOOL_CALL_FILTERS),
        )

    def overview(self, query: TraceQuery) -> SourceOverview:
        """Tool names, span kinds and models found in the newest OVERVIEW_SAMPLE_TRACES
        traces; exact trace, failed trace and session counts; and exact calls and
        errors over the whole window for the OVERVIEW_EXACT_TOOLS most called tools of
        the sample. Under a tool name, span name or failed filter, and for tools past
        that cap, tool counts are the sample's (ToolStat.exact is False)."""
        check_supported(query, TRACE_FILTERS, "overview")
        with self.repository() as repo:
            total, sample = repo.get_traces_metadata(
                filters=self._filters(query),
                pagination_parameters=_pagination(0, OVERVIEW_SAMPLE_TRACES),
                include_spans=True,
            )
            spans = [span for trace in sample for span in trace.spans or []]
            tool_stats = _sampled_tool_stats(spans)
            if query.filters_used() <= EXACT_TOOL_COUNT_FILTERS:
                tool_stats[:OVERVIEW_EXACT_TOOLS] = [
                    self._exact_tool_stat(repo, query, stat.tool_name)
                    for stat in tool_stats[:OVERVIEW_EXACT_TOOLS]
                ]
                tool_stats.sort(key=lambda stat: stat.calls, reverse=True)

            if query.failed_only:
                failed_trace_count = total
            else:
                failed_query = query.model_copy(update={"failed_only": True})
                failed_trace_count, _ = repo.get_traces_metadata(
                    filters=self._filters(failed_query),
                    pagination_parameters=_pagination(0, 1),
                )

            session_count = None
            if query.filters_used() <= SESSION_COUNT_FILTERS:
                session_count, _ = repo.get_sessions_metadata(
                    task_ids=[self.task_id],
                    pagination_parameters=_pagination(0, 1),
                    start_time=query.start_time,
                    end_time=query.end_time,
                    user_ids=[query.user_id] if query.user_id else None,
                    session_ids=[query.session_id] if query.session_id else None,
                )

        return SourceOverview(
            trace_count=total,
            failed_trace_count=failed_trace_count,
            tool_stats=tool_stats,
            span_kinds=dict(Counter(s.span_kind for s in spans if s.span_kind)),
            models=dict(Counter(m for m in map(_model_name, spans) if m)),
            session_count=session_count,
            sampled_from=len(sample) if total > len(sample) else None,
        )

    def list_traces(
        self,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[TraceRow]:
        check_supported(query, TRACE_FILTERS, "list_traces")
        page_index = _page_index(page.marker, page.size)
        with self.repository() as repo:
            total, traces = repo.get_traces_metadata(
                filters=self._filters(query),
                pagination_parameters=_pagination(page_index, page.size),
            )
            trace_ids = [t.trace_id for t in traces]
            if query.failed_only:
                failed_ids = set(trace_ids)
            else:
                failed_ids = self._failed_among(repo, trace_ids)

        rows = [
            TraceRow(
                trace_id=t.trace_id,
                start_time=t.start_time,
                duration_ms=calculate_duration_ms(t.start_time, t.end_time),
                span_count=t.span_count,
                failed=t.trace_id in failed_ids,
                session_id=t.session_id,
                user_id=t.user_id,
            )
            for t in traces
        ]
        return PageResult[TraceRow](
            items=rows,
            total=total,
            next_marker=_next_marker(page_index, page.size, total),
        )

    def get_trace(self, trace_id: str) -> Optional[TraceResponse]:
        """The trace with the metrics already computed for it, none computed here; None
        when it is unknown or its trace record belongs to another task or org. Spans of
        other tasks that share the trace id are left out."""
        with self.repository() as repo:
            owned, _ = repo.get_traces_metadata(
                filters=self._filters(TraceQuery()).model_copy(
                    update={"trace_ids": [trace_id]},
                ),
                pagination_parameters=_pagination(0, 1),
            )
            if not owned:
                return None
            trace = repo.get_trace_by_id(
                trace_id=trace_id,
                include_metrics=True,
                compute_new_metrics=False,
                org_scope=self.org_id,
            )
        if trace is None:
            return None
        roots = [kept for span in trace.root_spans for kept in self._own(span)]
        if not roots:
            return None
        return trace.model_copy(update={"root_spans": roots})

    def _own(
        self,
        span: NestedSpanWithMetricsResponse,
    ) -> list[NestedSpanWithMetricsResponse]:
        """The span with only this task's spans below it; a span of another task is
        replaced by its own descendants of this task."""
        children = [kept for child in span.children for kept in self._own(child)]
        if span.task_id != self.task_id:
            return children
        return [span.model_copy(update={"children": children})]

    def list_tool_calls(
        self,
        tool_name: str,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[SpanMetadataResponse]:
        """TOOL spans whose span name is `tool_name`: the engine's tool filter matches
        the span name, not the `tool.name` attribute."""
        check_supported(query, TOOL_CALL_FILTERS, "list_tool_calls")
        page_index = _page_index(page.marker, page.size)
        filters = self._filters(
            query.model_copy(update={"tool_name": tool_name}),
            span_types=[SPAN_KIND_TOOL],
        )
        with self.repository() as repo:
            spans, total = repo.query_spans(
                sort=PaginationSortMethod.DESCENDING,
                page=page_index,
                page_size=page.size,
                include_metrics=False,
                compute_new_metrics=False,
                filters=filters,
            )
        return PageResult[SpanMetadataResponse](
            items=[s._to_metadata_response_model() for s in spans],
            total=total,
            next_marker=_next_marker(page_index, page.size, total),
        )

    def _filters(
        self,
        query: TraceQuery,
        span_types: Optional[list[str]] = None,
    ) -> TraceQueryRequest:
        return TraceQueryRequest(
            task_ids=[self.task_id],
            start_time=query.start_time,
            end_time=query.end_time,
            tool_name=query.tool_name,
            span_types=span_types,
            status_code=[StatusCodeEnum.ERROR] if query.failed_only else None,
            session_ids=[query.session_id] if query.session_id else None,
            user_ids=[query.user_id] if query.user_id else None,
            span_name=query.span_name,
            trace_duration_gte=(
                query.min_duration_ms / 1000
                if query.min_duration_ms is not None
                else None
            ),
            trace_duration_lte=(
                query.max_duration_ms / 1000
                if query.max_duration_ms is not None
                else None
            ),
            trace_ids=None,
            span_ids=None,
            span_name_contains=None,
            annotation_score=None,
            annotation_type=None,
            continuous_eval_run_status=None,
            continuous_eval_name=None,
            query_relevance_eq=None,
            query_relevance_gt=None,
            query_relevance_gte=None,
            query_relevance_lt=None,
            query_relevance_lte=None,
            response_relevance_eq=None,
            response_relevance_gt=None,
            response_relevance_gte=None,
            response_relevance_lt=None,
            response_relevance_lte=None,
            tool_selection=None,
            tool_usage=None,
            trace_duration_eq=None,
            trace_duration_gt=None,
            trace_duration_lt=None,
        )

    def _exact_tool_stat(
        self,
        repo: SpanRepository,
        query: TraceQuery,
        tool_name: str,
    ) -> ToolStat:
        """Calls and failed calls of one tool over the whole window: the totals of two
        one-row span queries, which count every match before paging."""
        counts = []
        for failed_only in (False, True):
            tool_query = query.model_copy(
                update={"tool_name": tool_name, "failed_only": failed_only},
            )
            filters = self._filters(tool_query, span_types=[SPAN_KIND_TOOL])
            _, count = repo.query_spans(
                sort=PaginationSortMethod.DESCENDING,
                page=0,
                page_size=1,
                include_metrics=False,
                compute_new_metrics=False,
                filters=filters,
            )
            counts.append(count)
        return ToolStat(
            tool_name=tool_name,
            calls=counts[0],
            errors=counts[1],
            exact=True,
        )

    def _failed_among(self, repo: SpanRepository, trace_ids: list[str]) -> set[str]:
        """Which of `trace_ids` have a failed span: one bounded query over just them."""
        if not trace_ids:
            return set()
        _, failed = repo.get_traces_metadata(
            filters=TraceQueryRequest(
                task_ids=[self.task_id],
                trace_ids=trace_ids,
                status_code=[StatusCodeEnum.ERROR],
                start_time=None,
                end_time=None,
                tool_name=None,
                span_types=None,
                span_ids=None,
                session_ids=None,
                user_ids=None,
                span_name=None,
                span_name_contains=None,
                annotation_score=None,
                annotation_type=None,
                continuous_eval_run_status=None,
                continuous_eval_name=None,
                query_relevance_eq=None,
                query_relevance_gt=None,
                query_relevance_gte=None,
                query_relevance_lt=None,
                query_relevance_lte=None,
                response_relevance_eq=None,
                response_relevance_gt=None,
                response_relevance_gte=None,
                response_relevance_lt=None,
                response_relevance_lte=None,
                tool_selection=None,
                tool_usage=None,
                trace_duration_eq=None,
                trace_duration_gt=None,
                trace_duration_gte=None,
                trace_duration_lt=None,
                trace_duration_lte=None,
            ),
            pagination_parameters=_pagination(0, len(trace_ids)),
        )
        return {t.trace_id for t in failed}


def _sampled_tool_stats(spans: list[Span]) -> list[ToolStat]:
    """Calls and failed calls per tool in `spans`, keyed by span name so each name can
    be passed to list_tool_calls; most called first."""
    calls: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    for span in spans:
        if span.span_kind != SPAN_KIND_TOOL or not span.span_name:
            continue
        calls[span.span_name] += 1
        if span.status_code == StatusCodeEnum.ERROR.value:
            errors[span.span_name] += 1
    return [
        ToolStat(tool_name=name, calls=count, errors=errors[name], exact=False)
        for name, count in calls.most_common()
    ]


def _model_name(span: Span) -> Optional[str]:
    if span.span_kind != SPAN_KIND_LLM:
        return None
    value = get_nested_value(
        span.raw_data.get("attributes", {}),
        SpanAttributes.LLM_MODEL_NAME,
    )
    return value if isinstance(value, str) and value else None
