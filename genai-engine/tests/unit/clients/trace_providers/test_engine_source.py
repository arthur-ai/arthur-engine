"""EngineSource against an in-memory SpanRepository: which repository call each method
makes, with which filters, and how the results are mapped."""

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Iterator, Optional

import pytest
from arthur_common.models.common_schemas import PaginationParameters
from arthur_common.models.request_schemas import TraceQueryRequest
from arthur_common.models.response_schemas import (
    NestedSpanWithMetricsResponse,
    TraceResponse,
)

from clients.trace_providers import (
    EngineSource,
    PageRequest,
    TraceFilter,
    TraceQuery,
    TraceSourceUnsupported,
    engine_source,
)
from schemas.internal_schemas import Span, TraceMetadata
from tests.unit.clients.trace_providers.contract import (
    UNKNOWN_TRACE_ID,
    assert_trace_source_contract,
)

TASK_ID = "task-1"
OTHER_TASK_ID = "task-2"
ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
BASE_TIME = datetime(2026, 1, 1, 12, 0, 0)


def _span(
    trace_id: str,
    span_id: str,
    kind: str,
    name: str,
    start: datetime,
    task_id: str = TASK_ID,
    status: str = "Ok",
    parent: Optional[str] = None,
    attributes: Optional[dict[str, Any]] = None,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Span:
    return Span(
        id=f"id-{span_id}",
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent,
        span_kind=kind,
        span_name=name,
        start_time=start,
        end_time=start + timedelta(seconds=1),
        task_id=task_id,
        session_id=session_id,
        user_id=user_id,
        status_code=status,
        raw_data={"attributes": attributes or {}},
        created_at=start,
        updated_at=start,
    )


def _trace(
    n: int,
    tool: str = "search",
    tool_status: str = "Ok",
    task_id: str = TASK_ID,
) -> tuple[TraceMetadata, list[Span]]:
    """Trace `t{n}`: an agent span calling one LLM and one tool; higher n is newer."""
    trace_id = f"t{n}"
    start = BASE_TIME + timedelta(minutes=n)
    session_id = f"session-{n % 2}"
    user_id = f"user-{n % 2}"
    common = {"task_id": task_id, "session_id": session_id, "user_id": user_id}
    spans = [
        _span(trace_id, f"{trace_id}-root", "AGENT", "agent", start, **common),
        _span(
            trace_id,
            f"{trace_id}-llm",
            "LLM",
            "chat",
            start,
            parent=f"{trace_id}-root",
            attributes={"llm": {"model_name": "gpt-test"}},
            **common,
        ),
        _span(
            trace_id,
            f"{trace_id}-tool",
            "TOOL",
            tool,
            start,
            status=tool_status,
            parent=f"{trace_id}-root",
            attributes={"input": {"value": "q"}, "output": {"value": "a"}},
            **common,
        ),
    ]
    metadata = TraceMetadata(
        trace_id=trace_id,
        task_id=task_id,
        org_id=ORG_ID if task_id == TASK_ID else OTHER_ORG_ID,
        session_id=session_id,
        user_id=user_id,
        start_time=start,
        end_time=start + timedelta(seconds=2),
        span_count=len(spans),
        created_at=start,
        updated_at=start,
    )
    return metadata, spans


class FakeSpanRepository:
    """The public SpanRepository methods EngineSource uses, over in-memory traces,
    honouring the filters the tests rely on and recording every call."""

    def __init__(self, traces: list[tuple[TraceMetadata, list[Span]]]) -> None:
        self.metadata = {m.trace_id: m for m, _ in traces}
        self.spans = {m.trace_id: s for m, s in traces}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @staticmethod
    def _trace_fields_match(m: TraceMetadata, f: TraceQueryRequest) -> bool:
        """The filters on the trace's own fields, which span queries also apply."""
        return (
            m.task_id in f.task_ids
            and (not f.trace_ids or m.trace_id in f.trace_ids)
            # Stored times are naive UTC, as in the database.
            and (
                f.start_time is None
                or m.start_time >= f.start_time.replace(tzinfo=None)
            )
            and (not f.session_ids or m.session_id in f.session_ids)
            and (not f.user_ids or any(u in (m.user_id or "") for u in f.user_ids))
        )

    def _trace_matches(self, m: TraceMetadata, f: TraceQueryRequest) -> bool:
        spans = self.spans[m.trace_id]
        return (
            self._trace_fields_match(m, f)
            and (
                not f.status_code or any(s.status_code in f.status_code for s in spans)
            )
            and (
                not f.tool_name
                or any(
                    s.span_kind == "TOOL" and s.span_name == f.tool_name for s in spans
                )
            )
            and (not f.span_name or any(s.span_name == f.span_name for s in spans))
        )

    def get_traces_metadata(
        self,
        filters: TraceQueryRequest,
        pagination_parameters: PaginationParameters,
        user_ids: Optional[list[str]] = None,
        include_spans: bool = False,
        sort_by: str = "start_time",
    ) -> tuple[int, list[TraceMetadata]]:
        self.calls.append(
            (
                "get_traces_metadata",
                {
                    "filters": filters,
                    "pagination": pagination_parameters,
                    "include_spans": include_spans,
                },
            ),
        )
        matched = sorted(
            (m for m in self.metadata.values() if self._trace_matches(m, filters)),
            key=lambda m: m.start_time,
            reverse=True,
        )
        size = pagination_parameters.page_size
        page = matched[
            pagination_parameters.page * size : (pagination_parameters.page + 1) * size
        ]
        page = [
            m.model_copy(
                update={"spans": self.spans[m.trace_id] if include_spans else None},
            )
            for m in page
        ]
        return len(matched), page

    def query_spans(
        self,
        sort: Any,
        page: int,
        page_size: int = 5,
        include_metrics: bool = False,
        compute_new_metrics: bool = True,
        filters: Optional[TraceQueryRequest] = None,
        **_: Any,
    ) -> tuple[list[Span], int]:
        assert filters is not None
        self.calls.append(
            (
                "query_spans",
                {
                    "filters": filters,
                    "page": page,
                    "page_size": page_size,
                    "include_metrics": include_metrics,
                    "compute_new_metrics": compute_new_metrics,
                },
            ),
        )
        matched = sorted(
            (
                s
                for m in self.metadata.values()
                if self._trace_fields_match(m, filters)
                for s in self.spans[m.trace_id]
                if (not filters.span_types or s.span_kind in filters.span_types)
                and (not filters.tool_name or s.span_name == filters.tool_name)
                and (not filters.status_code or s.status_code in filters.status_code)
            ),
            key=lambda s: s.start_time,
            reverse=True,
        )
        return matched[page * page_size : (page + 1) * page_size], len(matched)

    def get_sessions_metadata(
        self,
        task_ids: list[str],
        pagination_parameters: PaginationParameters,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        user_ids: Optional[list[str]] = None,
        trace_ids: Optional[list[str]] = None,
        session_ids: Optional[list[str]] = None,
        include_experiment_sessions: Optional[bool] = False,
    ) -> tuple[int, list[Any]]:
        self.calls.append(("get_sessions_metadata", {"user_ids": user_ids}))
        sessions = {
            m.session_id
            for m in self.metadata.values()
            if m.task_id in task_ids
            and (not user_ids or any(u in (m.user_id or "") for u in user_ids))
        }
        return len(sessions), []

    def get_trace_by_id(
        self,
        trace_id: str,
        include_metrics: bool = False,
        compute_new_metrics: bool = False,
        org_scope: Optional[uuid.UUID] = None,
    ) -> Optional[TraceResponse]:
        self.calls.append(
            (
                "get_trace_by_id",
                {
                    "trace_id": trace_id,
                    "include_metrics": include_metrics,
                    "compute_new_metrics": compute_new_metrics,
                    "org_scope": org_scope,
                },
            ),
        )
        if trace_id not in self.metadata:
            return None
        m = self.metadata[trace_id]
        if org_scope is not None and m.org_id != org_scope:
            return None
        spans = self.spans[trace_id]

        def nested(span: Span) -> NestedSpanWithMetricsResponse:
            return span._to_nested_metrics_response_model(
                children=[
                    nested(child)
                    for child in spans
                    if child.parent_span_id == span.span_id
                ],
            )

        return TraceResponse(
            trace_id=trace_id,
            start_time=m.start_time,
            end_time=m.end_time,
            root_spans=[nested(s) for s in spans if s.parent_span_id is None],
        )

    def calls_to(self, method: str) -> list[dict[str, Any]]:
        return [arguments for name, arguments in self.calls if name == method]


def _traces() -> list[tuple[TraceMetadata, list[Span]]]:
    """Five traces of the task, t2 with a failed `search` call and t4 calling `lookup`,
    and one trace of another task."""
    return [
        _trace(1),
        _trace(2, tool_status="Error"),
        _trace(3),
        _trace(4, tool="lookup"),
        _trace(5),
        _trace(9, task_id=OTHER_TASK_ID),
    ]


@pytest.fixture
def repo() -> FakeSpanRepository:
    return FakeSpanRepository(_traces())


@pytest.fixture
def opened() -> list[int]:
    return []


def _factory(repo: FakeSpanRepository) -> Any:
    @contextmanager
    def factory() -> Iterator[FakeSpanRepository]:
        yield repo

    return factory


@pytest.fixture
def source(repo: FakeSpanRepository, opened: list[int]) -> EngineSource:
    @contextmanager
    def factory() -> Iterator[FakeSpanRepository]:
        opened.append(1)
        yield repo

    return EngineSource(TASK_ID, ORG_ID, repository=factory)  # type: ignore[arg-type]


@pytest.mark.unit_tests
def test_engine_source_meets_the_contract(source: EngineSource) -> None:
    assert_trace_source_contract(source, tool_name="search")


@pytest.mark.unit_tests
def test_list_traces_maps_query_to_repository_filters(
    source: EngineSource,
    repo: FakeSpanRepository,
) -> None:
    start = BASE_TIME
    source.list_traces(
        TraceQuery(
            start_time=start,
            end_time=start + timedelta(days=1),
            tool_name="search",
            failed_only=True,
            session_id="session-0",
            user_id="user-0",
            span_name="agent",
            min_duration_ms=1500,
            max_duration_ms=3000,
        ),
        PageRequest(size=10, marker="20"),
    )

    call = repo.calls_to("get_traces_metadata")[0]
    filters = call["filters"]
    assert filters.task_ids == [TASK_ID]
    assert filters.start_time == start
    assert filters.end_time == start + timedelta(days=1)
    assert filters.tool_name == "search"
    assert [str(code) for code in filters.status_code] == ["Error"]
    assert filters.session_ids == ["session-0"]
    assert filters.user_ids == ["user-0"]
    assert filters.span_name == "agent"
    assert filters.trace_duration_gte == 1.5
    assert filters.trace_duration_lte == 3.0
    assert call["pagination"].page == 2
    assert call["pagination"].page_size == 10
    assert call["include_spans"] is False
    # failed_only already says which failed: no second query.
    assert len(repo.calls_to("get_traces_metadata")) == 1


@pytest.mark.unit_tests
def test_list_traces_maps_rows_and_marks_failed(
    source: EngineSource,
    repo: FakeSpanRepository,
) -> None:
    result = source.list_traces(TraceQuery(), PageRequest(size=3))

    assert [row.trace_id for row in result.items] == ["t5", "t4", "t3"]
    assert result.total == 5
    assert result.next_marker == "3"
    t5 = result.items[0]
    assert t5.duration_ms == 2000
    assert t5.span_count == 3
    assert t5.session_id == "session-1"
    assert t5.user_id == "user-1"
    assert all(row.failed is False for row in result.items)

    last = source.list_traces(TraceQuery(), PageRequest(size=3, marker="3"))
    assert [row.trace_id for row in last.items] == ["t2", "t1"]
    assert {row.trace_id: row.failed for row in last.items} == {
        "t2": True,
        "t1": False,
    }
    assert last.next_marker is None

    # The failed check asks only about the page's traces, with the error status.
    failed_check = repo.calls_to("get_traces_metadata")[-1]
    assert failed_check["filters"].trace_ids == ["t2", "t1"]
    assert [str(code) for code in failed_check["filters"].status_code] == ["Error"]


@pytest.mark.unit_tests
def test_list_traces_rejects_a_marker_it_did_not_issue(source: EngineSource) -> None:
    with pytest.raises(ValueError):
        source.list_traces(TraceQuery(), PageRequest(size=3, marker="abc"))


@pytest.mark.unit_tests
def test_a_marker_does_not_skip_rows_when_the_page_size_changes(
    source: EngineSource,
) -> None:
    first = source.list_traces(TraceQuery(), PageRequest(size=2))
    assert [row.trace_id for row in first.items] == ["t5", "t4"]

    with pytest.raises(ValueError):
        source.list_traces(TraceQuery(), PageRequest(size=3, marker=first.next_marker))
    rest = source.list_traces(
        TraceQuery(), PageRequest(size=1, marker=first.next_marker)
    )
    assert [row.trace_id for row in rest.items] == ["t3"]


@pytest.mark.unit_tests
def test_list_tool_calls_maps_to_query_spans(
    source: EngineSource,
    repo: FakeSpanRepository,
) -> None:
    result = source.list_tool_calls(
        "search",
        TraceQuery(failed_only=True, session_id="session-0"),
        PageRequest(size=5),
    )

    call = repo.calls_to("query_spans")[0]
    filters = call["filters"]
    assert filters.task_ids == [TASK_ID]
    assert filters.tool_name == "search"
    assert filters.span_types == ["TOOL"]
    assert [str(code) for code in filters.status_code] == ["Error"]
    assert filters.session_ids == ["session-0"]
    assert call["include_metrics"] is False
    assert call["compute_new_metrics"] is False

    assert result.total == 1
    assert result.next_marker is None
    (span,) = result.items
    assert span.trace_id == "t2"
    assert span.tool_name is None
    assert span.span_name == "search"
    assert span.status_code == "Error"
    assert span.input_content == "q"
    assert span.output_content == "a"


@pytest.mark.unit_tests
def test_list_tool_calls_pages(source: EngineSource) -> None:
    first = source.list_tool_calls("search", TraceQuery(), PageRequest(size=2))
    second = source.list_tool_calls(
        "search",
        TraceQuery(),
        PageRequest(size=2, marker=first.next_marker),
    )

    assert first.total == 4
    assert [s.trace_id for s in first.items] == ["t5", "t3"]
    assert first.next_marker == "2"
    assert [s.trace_id for s in second.items] == ["t2", "t1"]
    assert second.next_marker is None


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "query",
    [
        TraceQuery(min_duration_ms=10),
        TraceQuery(span_name="search"),
        TraceQuery(tool_name="lookup"),
    ],
)
def test_list_tool_calls_refuses_filters_it_cannot_honour(
    source: EngineSource,
    repo: FakeSpanRepository,
    query: TraceQuery,
) -> None:
    with pytest.raises(TraceSourceUnsupported, match="list_tool_calls"):
        source.list_tool_calls("search", query, PageRequest())
    assert repo.calls == []


@pytest.mark.unit_tests
def test_unsupported_message_names_the_filter_and_the_alternatives(
    source: EngineSource,
) -> None:
    with pytest.raises(TraceSourceUnsupported) as raised:
        source.list_tool_calls("search", TraceQuery(min_duration_ms=10), PageRequest())
    message = str(raised.value)
    assert "duration" in message
    assert "failed" in message and "session" in message


@pytest.mark.unit_tests
def test_get_trace_returns_the_trace_of_the_task(
    source: EngineSource,
    repo: FakeSpanRepository,
) -> None:
    trace = source.get_trace("t3")

    assert trace is not None
    assert trace.trace_id == "t3"
    assert repo.calls_to("get_trace_by_id") == [
        {
            "trace_id": "t3",
            "include_metrics": True,
            "compute_new_metrics": False,
            "org_scope": ORG_ID,
        },
    ]
    assert [s.span_id for s in trace.root_spans] == ["t3-root"]
    assert [c.span_id for c in trace.root_spans[0].children] == ["t3-llm", "t3-tool"]


@pytest.mark.unit_tests
def test_get_trace_of_another_task_or_unknown_is_none(source: EngineSource) -> None:
    assert source.get_trace("t9") is None
    assert source.get_trace(UNKNOWN_TRACE_ID) is None


@pytest.mark.unit_tests
def test_get_trace_of_another_task_is_none_even_with_a_root_span_of_this_task() -> None:
    """The trace record names the other task; a root span of this task in it does not
    make the trace this task's."""
    metadata, spans = _trace(9, task_id=OTHER_TASK_ID)
    spans[0] = spans[0].model_copy(update={"task_id": TASK_ID})
    source = EngineSource(
        TASK_ID,
        ORG_ID,
        repository=_factory(FakeSpanRepository([(metadata, spans)])),
    )

    assert source.get_trace("t9") is None


@pytest.mark.unit_tests
def test_get_trace_of_another_org_is_none() -> None:
    metadata, spans = _trace(3)
    repo = FakeSpanRepository([(metadata, spans)])

    assert (
        EngineSource(TASK_ID, OTHER_ORG_ID, repository=_factory(repo)).get_trace(
            "t3",
        )
        is None
    )


@pytest.mark.unit_tests
def test_get_trace_shared_with_another_task_returns_only_this_tasks_spans() -> None:
    """t3 is this task's; another task wrote a span under its root, with a span of
    this task below that one."""
    metadata, spans = _trace(3)
    start = spans[0].start_time
    spans += [
        _span(
            "t3",
            "t3-foreign",
            "AGENT",
            "other",
            start,
            task_id=OTHER_TASK_ID,
            parent="t3-root",
        ),
        _span("t3", "t3-under", "LLM", "chat", start, parent="t3-foreign"),
        _span("t3", "t3-foreign-root", "AGENT", "other", start, task_id=OTHER_TASK_ID),
    ]
    source = EngineSource(
        TASK_ID,
        ORG_ID,
        repository=_factory(FakeSpanRepository([(metadata, spans)])),
    )

    trace = source.get_trace("t3")

    assert trace is not None
    assert [s.span_id for s in trace.root_spans] == ["t3-root"]
    assert [c.span_id for c in trace.root_spans[0].children] == [
        "t3-llm",
        "t3-tool",
        "t3-under",
    ]


@pytest.mark.unit_tests
def test_overview_is_exact_when_the_sample_covers_every_trace(
    source: EngineSource,
    repo: FakeSpanRepository,
) -> None:
    overview = source.overview(TraceQuery())

    assert overview.trace_count == 5
    assert overview.failed_trace_count == 1
    assert overview.sampled_from is None
    assert [(s.tool_name, s.calls, s.errors, s.exact) for s in overview.tool_stats] == [
        ("search", 4, 1, True),
        ("lookup", 1, 0, True),
    ]
    assert overview.span_kinds == {"AGENT": 5, "LLM": 5, "TOOL": 5}
    assert overview.models == {"gpt-test": 5}
    assert overview.session_count == 2
    sample_call = repo.calls_to("get_traces_metadata")[0]
    assert sample_call["include_spans"] is True
    assert sample_call["pagination"].page_size == engine_source.OVERVIEW_SAMPLE_TRACES
    failed_call = repo.calls_to("get_traces_metadata")[1]
    assert [str(code) for code in failed_call["filters"].status_code] == ["Error"]
    assert failed_call["pagination"].page_size == 1
    # Two one-row counts per tool: every call, then the failed ones.
    counts = [
        (
            c["filters"].tool_name,
            c["filters"].span_types,
            c["filters"].status_code,
            c["page_size"],
        )
        for c in repo.calls_to("query_spans")
    ]
    assert counts == [
        ("search", ["TOOL"], None, 1),
        ("search", ["TOOL"], ["Error"], 1),
        ("lookup", ["TOOL"], None, 1),
        ("lookup", ["TOOL"], ["Error"], 1),
    ]


@pytest.mark.unit_tests
def test_overview_says_when_it_sampled(
    source: EngineSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_source, "OVERVIEW_SAMPLE_TRACES", 2)

    overview = source.overview(TraceQuery())

    assert overview.trace_count == 5
    assert overview.sampled_from == 2
    # The tools were found in the newest two traces, t5 and t4, and counted over all.
    assert [(s.tool_name, s.calls, s.errors, s.exact) for s in overview.tool_stats] == [
        ("search", 4, 1, True),
        ("lookup", 1, 0, True),
    ]
    assert overview.span_kinds == {"AGENT": 2, "LLM": 2, "TOOL": 2}


@pytest.mark.unit_tests
def test_overview_counts_errors_older_than_the_sample() -> None:
    """The newest 100 traces call `search` without failing; the 5 before them fail."""
    traces = [_trace(n, tool_status="Error") for n in range(5)] + [
        _trace(n) for n in range(5, 105)
    ]
    source = EngineSource(
        TASK_ID, ORG_ID, repository=_factory(FakeSpanRepository(traces))
    )

    overview = source.overview(TraceQuery())

    assert overview.trace_count == 105
    assert overview.sampled_from == 100
    assert overview.failed_trace_count == 5
    assert [(s.tool_name, s.calls, s.errors, s.exact) for s in overview.tool_stats] == [
        ("search", 105, 5, True)
    ]


@pytest.mark.unit_tests
def test_overview_counts_only_the_most_called_tools_exactly() -> None:
    """25 tools in the sample: the 20 most called are counted exactly, the rest are
    the sample's counts."""
    traces = [
        _trace(n, tool=f"tool-{n % 25:02d}")
        for n in range(25 + engine_source.OVERVIEW_EXACT_TOOLS)
    ]
    repo = FakeSpanRepository(traces)
    source = EngineSource(TASK_ID, ORG_ID, repository=_factory(repo))

    overview = source.overview(TraceQuery())

    assert len(overview.tool_stats) == 25
    exact = [s for s in overview.tool_stats if s.exact]
    assert len(exact) == engine_source.OVERVIEW_EXACT_TOOLS
    assert len(repo.calls_to("query_spans")) == 2 * engine_source.OVERVIEW_EXACT_TOOLS
    # tool-00 to tool-19 are called twice, the rest once.
    assert {s.tool_name for s in exact} == {f"tool-{i:02d}" for i in range(20)}
    assert all(s.calls == 2 for s in exact)
    assert all(s.calls == 1 for s in overview.tool_stats if not s.exact)


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "query",
    [
        TraceQuery(failed_only=True),
        TraceQuery(tool_name="search"),
        TraceQuery(span_name="agent"),
    ],
)
def test_overview_tool_counts_come_from_the_sample_under_span_filters(
    source: EngineSource,
    repo: FakeSpanRepository,
    query: TraceQuery,
) -> None:
    overview = source.overview(query)

    assert overview.tool_stats
    assert not any(s.exact for s in overview.tool_stats)
    assert repo.calls_to("query_spans") == []


@pytest.mark.unit_tests
def test_overview_failed_trace_count_under_failed_filter_is_the_trace_count(
    source: EngineSource,
    repo: FakeSpanRepository,
) -> None:
    overview = source.overview(TraceQuery(failed_only=True))

    assert overview.trace_count == 1
    assert overview.failed_trace_count == 1
    assert len(repo.calls_to("get_traces_metadata")) == 1


@pytest.mark.unit_tests
def test_overview_counts_sessions_only_under_filters_sessions_take(
    source: EngineSource,
    repo: FakeSpanRepository,
) -> None:
    by_user = source.overview(TraceQuery(user_id="user-1"))
    assert by_user.session_count == 1
    assert repo.calls_to("get_sessions_metadata") == [{"user_ids": ["user-1"]}]

    by_tool = source.overview(TraceQuery(tool_name="lookup"))
    assert by_tool.trace_count == 1
    assert by_tool.session_count is None
    assert len(repo.calls_to("get_sessions_metadata")) == 1


@pytest.mark.unit_tests
def test_capabilities_match_what_is_refused(source: EngineSource) -> None:
    capabilities = source.capabilities()

    assert capabilities.trace_filters == set(TraceFilter)
    assert TraceFilter.DURATION not in capabilities.tool_call_filters


@pytest.mark.unit_tests
def test_each_call_opens_its_own_repository(
    source: EngineSource,
    opened: list[int],
) -> None:
    source.list_traces(TraceQuery(), PageRequest(size=2))
    source.get_trace("t1")
    source.overview(TraceQuery())
    source.list_tool_calls("search", TraceQuery(), PageRequest(size=2))

    assert len(opened) == 4
