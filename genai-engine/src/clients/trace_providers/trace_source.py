from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import Generic, Optional, TypeVar

from arthur_common.models.response_schemas import TraceResponse
from pydantic import BaseModel, Field

from schemas.response_schemas import SpanMetadataResponse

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
    exact_counts: bool = Field(
        description="Whether page totals and overview trace counts are exact.",
    )
    per_tool_aggregates: bool = Field(
        description="Whether overview counts calls and errors exactly over the whole "
        "window for the tools seen in its sample; tools used only in older traces may "
        "be missing. When False, every tool count comes from the sample.",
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

    @property
    def has_more(self) -> bool:
        return self.next_marker is not None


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
    tool_names: Optional[list[str]] = Field(
        default=None,
        description="The tools the trace called; None when the source cannot list "
        "them without reading the whole trace.",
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
