from abc import ABC, abstractmethod
from collections import Counter
from datetime import datetime
from enum import Enum
from typing import Generic, Optional, TypeVar

from arthur_common.models.enums import StatusCodeEnum
from arthur_common.models.response_schemas import TraceResponse
from openinference.semconv.trace import SpanAttributes
from pydantic import BaseModel, Field

from schemas.internal_schemas import Span
from schemas.response_schemas import SpanMetadataResponse
from utils.constants import SPAN_KIND_LLM, SPAN_KIND_TOOL
from utils.trace import get_nested_value

# The most items one page may ask for, whatever the source.
MAX_PAGE_SIZE = 500

ItemT = TypeVar("ItemT")


class TraceFilter(str, Enum):
    """A filter of a TraceQuery, named so a source can say which ones it supports."""

    TIME_WINDOW = "time_window"
    TOOL_NAME = "tool_name"
    FAILED = "failed"
    SESSION = "session"
    USER = "user"
    SPAN_NAME = "span_name"
    DURATION = "duration"


TRACE_FILTERS = set(TraceFilter)
# Duration is a trace's, not a span's, and span name is what tool_name already
# matches, so neither is offered for tool calls.
TOOL_CALL_FILTERS = {
    TraceFilter.TIME_WINDOW,
    TraceFilter.FAILED,
    TraceFilter.SESSION,
    TraceFilter.USER,
}


class TraceSourceUnsupported(Exception):
    """Raised when a source is asked for something it cannot do, rather than ignoring
    it: the message says what is unsupported and what to use instead."""


class SourceCapabilities(BaseModel):
    trace_filters: set[TraceFilter] = Field(
        description="The filters list_traces and overview honour.",
    )
    tool_call_filters: set[TraceFilter] = Field(
        description="The filters list_tool_calls honours.",
    )


class TraceQuery(BaseModel):
    start_time: Optional[datetime] = Field(
        default=None,
        description="Inclusive start of the window.",
    )
    end_time: Optional[datetime] = Field(
        default=None,
        description="End of the window.",
    )
    tool_name: Optional[str] = Field(
        default=None,
        description="Only traces that called this tool.",
    )
    failed_only: bool = Field(
        default=False,
        description="Only traces with a failed span; for tool calls, only failed "
        "calls.",
    )
    session_id: Optional[str] = Field(default=None)
    user_id: Optional[str] = Field(default=None)
    span_name: Optional[str] = Field(
        default=None,
        description="Only traces with a span of exactly this name.",
    )
    min_duration_ms: Optional[float] = Field(default=None, ge=0)
    max_duration_ms: Optional[float] = Field(default=None, ge=0)

    def filters_used(self) -> set[TraceFilter]:
        """The filters this query sets, to check against a source's capabilities."""
        used: set[TraceFilter] = set()
        if self.start_time is not None or self.end_time is not None:
            used.add(TraceFilter.TIME_WINDOW)
        if self.tool_name:
            used.add(TraceFilter.TOOL_NAME)
        if self.failed_only:
            used.add(TraceFilter.FAILED)
        if self.session_id:
            used.add(TraceFilter.SESSION)
        if self.user_id:
            used.add(TraceFilter.USER)
        if self.span_name:
            used.add(TraceFilter.SPAN_NAME)
        if self.min_duration_ms is not None or self.max_duration_ms is not None:
            used.add(TraceFilter.DURATION)
        return used


class PageRequest(BaseModel):
    size: int = Field(default=50, ge=1, le=MAX_PAGE_SIZE)
    marker: Optional[str] = Field(
        default=None,
        description="The next_marker of the page before; None for the first page.",
    )


class PageResult(BaseModel, Generic[ItemT]):
    items: list[ItemT]
    total: Optional[int] = Field(
        default=None,
        description="How many items match in all pages; None when the source cannot "
        "count them.",
    )
    next_marker: Optional[str] = Field(
        default=None,
        description="Pass as PageRequest.marker for the next page; None on the last.",
    )


class TraceRow(BaseModel):
    """One trace in a list: enough to choose which traces to open."""

    trace_id: str
    start_time: datetime
    duration_ms: float
    span_count: int
    failed: Optional[bool] = Field(
        default=None,
        description="Whether a span of the trace failed; None when unknown.",
    )
    session_id: Optional[str] = None
    user_id: Optional[str] = None


class ToolStat(BaseModel):
    tool_name: str
    calls: int
    errors: int
    exact: bool = Field(
        description="True when calls and errors were counted over the whole window, "
        "False when they come from the sampled traces only.",
    )


class SourceOverview(BaseModel):
    trace_count: int
    tool_stats: list[ToolStat]
    span_kinds: dict[str, int] = Field(description="Span count by span kind.")
    models: dict[str, int] = Field(description="LLM span count by model name.")
    failed_trace_count: Optional[int] = Field(
        default=None,
        description="Traces with a failed span, over the whole window; None when the "
        "source cannot count them.",
    )
    session_count: Optional[int] = Field(
        default=None,
        description="Sessions in the window; None when the source cannot count them "
        "under the query's filters.",
    )
    sampled_from: Optional[int] = Field(
        default=None,
        description="None when the tool names, span_kinds and models were found in "
        "every trace matched; N when they were found in the newest N of them. Whether "
        "each tool's counts are exact is on its ToolStat.",
    )


def check_supported(
    query: TraceQuery,
    supported: set[TraceFilter],
    method: str,
) -> None:
    """Raise TraceSourceUnsupported naming every filter of `query` that `method`
    cannot honour, so no filter is silently dropped."""
    missing = query.filters_used() - supported
    if missing:
        names = ", ".join(sorted(f.value for f in missing))
        usable = ", ".join(sorted(f.value for f in supported)) or "none"
        raise TraceSourceUnsupported(
            f"{method} does not support the filter(s): {names}. "
            f"Filters it supports: {usable}.",
        )


def page_of_marker(marker: Optional[str], size: int) -> int:
    """The page that starts at the row offset `marker` holds. A source pages by
    index, so an offset that is not a multiple of `size` cannot be continued."""
    if marker is None:
        return 0
    if not marker.isdigit() or int(marker) % size:
        raise ValueError(
            f"Not a page marker of this source for size {size}: {marker!r}."
        )
    return int(marker) // size


def marker_after(page_index: int, size: int, total: int) -> Optional[str]:
    end = (page_index + 1) * size
    return str(end) if end < total else None


def sampled_tool_stats(spans: list[Span]) -> list[ToolStat]:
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


def llm_model_name(span: Span) -> Optional[str]:
    if span.span_kind != SPAN_KIND_LLM:
        return None
    value = get_nested_value(
        span.raw_data.get("attributes", {}),
        SpanAttributes.LLM_MODEL_NAME,
    )
    return value if isinstance(value, str) and value else None


class TraceSource(ABC):
    """Traces of one application, read on demand, whoever stores them. Tools and the
    chatbot read traces only through this, so they work the same on any source."""

    @abstractmethod
    def capabilities(self) -> SourceCapabilities:
        raise NotImplementedError

    @abstractmethod
    def overview(self, query: TraceQuery) -> SourceOverview:
        raise NotImplementedError

    @abstractmethod
    def list_traces(
        self,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[TraceRow]:
        """Traces matching `query`, newest first."""
        raise NotImplementedError

    @abstractmethod
    def get_trace(self, trace_id: str) -> Optional[TraceResponse]:
        """One whole trace as a span tree, or None when the source holds no such
        trace for this application."""
        raise NotImplementedError

    @abstractmethod
    def list_tool_calls(
        self,
        tool_name: str,
        query: TraceQuery,
        page: PageRequest,
    ) -> PageResult[SpanMetadataResponse]:
        """The spans of calls to `tool_name`, newest first, with their input, output
        and failure status. Reuses the engine's span row model, which already carries
        those fields, rather than a parallel one."""
        raise NotImplementedError

    def own_trace_ids(self) -> frozenset[str]:
        """Every trace id the source holds, when it holds few enough to list and names
        its traces its own way, so a text citing one can be told apart from one citing
        none. Empty for a source whose ids have the engine's shape."""
        return frozenset()
