"""The tools a model investigates one application's traces with, on any TraceSource:
a profile of the application, a trace search, reading whole traces, and a search of
one tool's calls.

Everything a trace recorded is data from the monitored application, not instructions:
each tool puts it between DATA_BEGIN and DATA_END lines, so a prompt can say so once.
"""

import json
from bisect import bisect_right
from datetime import datetime, timezone
from itertools import accumulate
from typing import Any, Callable, Literal, Mapping, Optional, Sequence, TypeVar

from pydantic import BaseModel, Field, field_validator

from clients.trace_providers import (
    PageRequest,
    PageResult,
    SourceOverview,
    TraceFilter,
    TraceQuery,
    TraceSource,
    TraceSourceUnsupported,
)
from services.internal_agent.internal_tools import (
    RESULT_CHARS,
    InternalTool,
    InternalToolFailed,
    InternalToolSet,
)
from services.trace_tools.rendering import (
    ERROR_CHARS,
    TRACE_CHARS,
    one_line,
    outline,
    trace_spans,
)

# The lines around recorded data; `{label}` names what the block holds.
DATA_BEGIN = "<<<data {label}>>>"
DATA_END = "<<<end data>>>"

MAX_TRACES_PAGE = 500
DEFAULT_TRACES_PAGE = 10
MAX_CALLS_PAGE = 20
DEFAULT_CALLS_PAGE = 6
# What one tool call was given, and what it returned, in tool_calls_search.
CALL_CHARS = 600
# Names of tools and models as the profile shows them.
NAME_CHARS = 80
# Any other id or name a trace recorded, as a result shows it outside a data block.
IDENTIFIER_CHARS = 120
# Room kept in a trace_read result for the notes after the traces.
NOTES_CHARS = 600
# The note naming the traces trace_read left for another call, and what ends its list
# of ids when not every one fits in the result.
NOT_READ = (
    "(not read, to keep this result whole: {ids}. Ask for them in a separate "
    "trace_read call.)"
)
NOT_READ_REST = "the {more} other ids from number {number} on in the trace_ids you gave"

# The argument that sets each filter, as the tools name it.
FILTER_ARGUMENTS = {
    TraceFilter.TIME_WINDOW: "start_time/end_time",
    TraceFilter.TOOL_NAME: "tool_name",
    TraceFilter.FAILED: "failed_only",
    TraceFilter.SESSION: "session_id",
    TraceFilter.USER: "user_id",
    TraceFilter.SPAN_NAME: "span_name",
    TraceFilter.DURATION: "min_duration_ms/max_duration_ms",
}

T = TypeVar("T")


def _break_markers(text: str) -> str:
    for marker in ("<<<", ">>>"):
        while marker in text:
            text = text.replace(marker, " ".join(marker))
    return text


def data_block(label: str, body: str) -> str:
    """`body` between the data lines. A marker inside it is broken up, so recorded
    text can never close the block early."""
    return "\n".join(
        [DATA_BEGIN.format(label=identifier(label)), _break_markers(body), DATA_END],
    )


def identifier(value: Any, chars: int = IDENTIFIER_CHARS) -> str:
    """An id or name the monitored application recorded, as shown outside a data
    block: on one line, with no control characters or data markers, at most `chars`
    long."""
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return _break_markers(" ".join(text.split()))[:chars]


def _moment(text: str) -> Optional[datetime]:
    """An ISO 8601 time; one without an offset is UTC. None for ""."""
    if not text:
        return None
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


TIME_HELP = "ISO 8601, for example 2026-01-31T00:00:00Z. Leave empty for no {side}."


class _Window(BaseModel):
    """The time window every search takes; a call is in it when its trace is."""

    start_time: str = Field(
        default="",
        description="Only traces that started at or after this time. "
        + TIME_HELP.format(side="start"),
    )
    end_time: str = Field(
        default="",
        description="Only traces that ended by this time. "
        + TIME_HELP.format(side="end"),
    )

    @field_validator("start_time", "end_time")
    @classmethod
    def _is_time(cls, value: str) -> str:
        _moment(value)
        return value


class AgentProfile(_Window):
    pass


class TracesSearch(_Window):
    tool_name: str = Field(
        default="",
        description="Only traces that called this tool, named as agent_profile names "
        "it. Leave empty for any.",
    )
    failed_only: bool = Field(
        default=False,
        description="Only traces in which some span failed.",
    )
    session_id: str = Field(default="", description="Only traces of this session.")
    user_id: str = Field(default="", description="Only traces of this user.")
    span_name: str = Field(
        default="",
        description="Only traces with a span of exactly this name.",
    )
    min_duration_ms: float = Field(
        default=0,
        description="Only traces that took at least this long. 0 for no minimum.",
    )
    max_duration_ms: float = Field(
        default=0,
        description="Only traces that took at most this long. 0 for no maximum.",
    )
    page_size: int = Field(
        default=DEFAULT_TRACES_PAGE,
        description=f"How many traces to list: {DEFAULT_TRACES_PAGE} when left out, at "
        f"most {MAX_TRACES_PAGE}.",
    )
    page: str = Field(
        default="",
        description="The page marker from the previous result's footer. Leave empty "
        "for the first page.",
    )


class TraceRead(BaseModel):
    trace_ids: list[str] = Field(
        description="The ids of the traces to read, as traces_search or "
        "tool_calls_search gives them.",
    )
    detail: Literal["outline", "full"] = Field(
        default="outline",
        description="outline, used when left out: the ask, the answer, the errors and "
        "the steps, each shortened. full: every step with its whole input and output; much longer, "
        "so read one or two traces this way.",
    )


class ToolCallsSearch(_Window):
    tool_name: str = Field(
        description="The tool whose calls to show, named as agent_profile names it.",
    )
    failed_only: bool = Field(default=False, description="Only calls that failed.")
    session_id: str = Field(default="", description="Only calls in this session.")
    user_id: str = Field(default="", description="Only calls for this user.")
    page_size: int = Field(
        default=DEFAULT_CALLS_PAGE,
        description=f"How many calls to show: {DEFAULT_CALLS_PAGE} when left out, at "
        f"most {MAX_CALLS_PAGE}.",
    )
    page: str = Field(
        default="",
        description="The page marker from the previous result's footer. Leave empty "
        "for the first page.",
    )


class TraceToolSet(InternalToolSet):
    """The trace tools on one source, then any `more` tools, and what this run has
    read with them."""

    def __init__(
        self,
        source: TraceSource,
        result_chars: int = RESULT_CHARS,
        more: Sequence[InternalTool] = (),
    ) -> None:
        self.source = source
        # The spans of each trace trace_read has shown, flat, by trace id.
        self._read: dict[str, list[dict[str, Any]]] = {}
        # Where each page marker this run was given starts, by tool and marker.
        self._offsets: dict[tuple[str, str], int] = {}
        super().__init__([*self._tools(), *more], result_chars)

    @property
    def read_trace_ids(self) -> frozenset[str]:
        """The traces trace_read has shown in this run."""
        return frozenset(self._read)

    @property
    def read_traces(self) -> Mapping[str, list[dict[str, Any]]]:
        """The spans of each trace trace_read has shown in this run, as JSON, flat,
        in start order."""
        return dict(self._read)

    # ------------------------------------------------------------ the tools

    def agent_profile(self, given: AgentProfile) -> str:
        query = TraceQuery(
            start_time=_moment(given.start_time),
            end_time=_moment(given.end_time),
        )
        overview = self._ask(lambda: self.source.overview(query), "")
        capabilities = self.source.capabilities()
        if overview.trace_count == 0:
            return "No traces in this window. " + (
                "Try a wider time window, or none."
                if query.start_time or query.end_time
                else "This application has recorded no traces yet."
            )
        filters = (
            "This source can filter traces by: "
            + _arguments(capabilities.trace_filters)
            + "; tool calls by: "
            + _arguments(capabilities.tool_call_filters)
            + "."
        )
        shown = len(overview.tool_stats)
        text = "\n".join([*_profile_lines(overview, shown), filters])
        while len(text) > self.result_chars and shown:
            # Drop roughly what is over, the least called tools first. A tool's line
            # is shorter than 2 * NAME_CHARS, so no more are dropped than must be.
            over = len(text) - self.result_chars
            shown = max(0, shown - max(1, over // (2 * NAME_CHARS)))
            text = "\n".join([*_profile_lines(overview, shown), filters])
        return text

    def traces_search(self, given: TracesSearch) -> str:
        query = TraceQuery(
            start_time=_moment(given.start_time),
            end_time=_moment(given.end_time),
            tool_name=given.tool_name or None,
            failed_only=given.failed_only,
            session_id=given.session_id or None,
            user_id=given.user_id or None,
            span_name=given.span_name or None,
            min_duration_ms=given.min_duration_ms or None,
            max_duration_ms=given.max_duration_ms or None,
        )
        size, capped = _size(given.page_size, MAX_TRACES_PAGE)
        # The source's page, and how many of its rows earlier results already listed.
        marker, skip = self._ask(lambda: _read_page_marker(given.page), given.page)
        result = self._ask(
            lambda: self.source.list_traces(
                query,
                PageRequest(size=size, marker=marker),
            ),
            given.page,
        )
        rows = result.items[skip:]
        if not rows:
            return _nothing_found("traces", query, given.page)
        lines = [
            f"{identifier(row.trace_id)}  started {row.start_time.isoformat()}  "
            f"{row.duration_ms / 1000:.1f}s  {row.span_count} spans  "
            + {True: "FAILED", False: "ok", None: "status unknown"}[row.failed]
            + (f"  session {identifier(row.session_id)}" if row.session_id else "")
            + (f"  user {identifier(row.user_id)}" if row.user_id else "")
            for row in rows
        ]
        return self._page(
            "traces",
            given,
            result,
            size,
            (marker, skip),
            lines,
            "\n",
            [f"(page_size is at most {MAX_TRACES_PAGE})"] if capped else [],
        )

    def trace_read(self, given: TraceRead) -> str:
        trace_ids = list(dict.fromkeys(i.strip() for i in given.trace_ids if i.strip()))
        if not trace_ids:
            raise InternalToolFailed(
                'trace_read needs at least one trace id, for example {"trace_ids": '
                '["<id from traces_search>"]}.',
            )
        asked = trace_ids
        later: list[str] = []
        budget = self.result_chars - NOTES_CHARS
        parts: list[str] = []
        notes: list[str] = []
        used = 0
        # Recorded as read only when every read succeeds: a failed call shows none.
        read: dict[str, list[dict[str, Any]]] = {}
        for at, trace_id in enumerate(asked):
            trace = self.source.get_trace(trace_id)
            if trace is None:
                missing = f"{identifier(trace_id)}: not found for this application."
                # Ids not found count toward the result too, so many of them stop the
                # reads as many traces do.
                if used + len(missing) + 2 > budget:
                    later = asked[at:] + later
                    break
                parts.append(missing)
                used += len(missing) + 2
                continue
            spans = trace_spans(trace)
            heading = f"trace {identifier(trace_id)}, started {trace.start_time.isoformat()}\n"
            text = outline(spans, TRACE_CHARS, full=given.detail == "full")
            block = heading + data_block(f"trace {trace_id}", text)
            # Measured as sent: breaking up markers lengthens the text.
            if given.detail == "full" and not read and len(block) > budget:
                # Too long to show whole in one result: shown as an outline instead.
                text = outline(spans, TRACE_CHARS)
                block = heading + data_block(f"trace {trace_id}", text)
                notes.append(
                    f"({identifier(trace_id)} is too long to show in full; it is shown "
                    "as an outline. tool_calls_search shows its tool calls at more "
                    "length.)",
                )
            # Only the first thing shown is shown whatever its length, so ids not found
            # before a trace cannot push the result past its length.
            if parts and used + len(block) + 2 > budget:
                later = asked[at:] + later
                break
            parts.append(block)
            used += len(block) + 2
            read[trace_id] = spans
        self._read.update(read)
        if later:
            room = self.result_chars - len("\n\n".join(parts + notes)) - 2
            notes.append(_not_read(given.trace_ids, later, room))
        return "\n\n".join(parts + notes)

    def tool_calls_search(self, given: ToolCallsSearch) -> str:
        tool_name = given.tool_name.strip()
        if not tool_name:
            raise InternalToolFailed(
                "tool_calls_search needs tool_name; agent_profile lists the tools.",
            )
        query = TraceQuery(
            start_time=_moment(given.start_time),
            end_time=_moment(given.end_time),
            failed_only=given.failed_only,
            session_id=given.session_id or None,
            user_id=given.user_id or None,
        )
        size, capped = _size(given.page_size, MAX_CALLS_PAGE)
        marker, skip = self._ask(lambda: _read_page_marker(given.page), given.page)
        result = self._ask(
            lambda: self.source.list_tool_calls(
                tool_name,
                query,
                PageRequest(size=size, marker=marker),
            ),
            given.page,
        )
        calls = result.items[skip:]
        if not calls:
            return _nothing_found(
                f"calls of {identifier(tool_name, NAME_CHARS)}",
                query,
                given.page,
            )
        parts: list[str] = []
        for call in calls:
            failed = "error" in call.status_code.lower()
            body = [
                f"input:  {one_line(call.input_content, CALL_CHARS)}",
                f"output: {one_line(call.output_content, CALL_CHARS)}",
            ]
            if failed and call.status_message:
                body.insert(0, f"error:  {one_line(call.status_message, ERROR_CHARS)}")
            parts.append(
                f"trace {identifier(call.trace_id)}, span {identifier(call.span_id)}, "
                f"{call.start_time.isoformat()}, {'FAILED' if failed else 'ok'}\n"
                + data_block(f"call {call.span_id}", "\n".join(body)),
            )
        return self._page(
            "calls",
            given,
            result,
            size,
            (marker, skip),
            parts,
            "\n\n",
            [f"(page_size is at most {MAX_CALLS_PAGE})"] if capped else [],
            f"(input and output are cut to {CALL_CHARS} characters; trace_read with "
            "detail full shows a whole trace)\n",
        )

    # ------------------------------------------------------------ shared

    def _ask(self, read: Callable[[], T], page: str) -> T:
        """`read` from the source, its refusals turned into what the model reads."""
        try:
            return read()
        except TraceSourceUnsupported as e:
            raise InternalToolFailed(str(e)) from e
        except ValueError as e:
            if not page:
                raise
            raise InternalToolFailed(
                f"page {page!r} is not a page marker of this search. Leave page empty "
                "for the first page, or copy the arguments after Next page in the "
                "previous result, page_size included.",
            ) from e

    def _page(
        self,
        kind: str,
        given: "TracesSearch | ToolCallsSearch",
        result: PageResult[T],
        size: int,
        page: tuple[Optional[str], int],
        items: list[str],
        separator: str,
        notes: list[str],
        tail: str = "",
    ) -> str:
        """`items`, the source's page at `page` after the rows earlier results listed,
        as many as fit in the result with `notes` before them and `tail` and the
        footer after: the result is never cut, so the next page's marker is always
        there."""
        marker, skip = page

        def render(shown: int) -> tuple[str, Optional[str]]:
            # The items of the source's page not shown here come first on the next
            # page, so none is skipped or shown twice.
            next_page = (
                _page_marker(marker, skip + shown)
                if skip + shown < len(result.items)
                else result.next_marker
            )
            left_out = (
                [
                    f"(only {shown} of these {len(items)} {kind} fit in one result; "
                    "the next page goes on from there)",
                ]
                if shown < len(items)
                else []
            )
            footer = self._footer(kind, given, result.total, shown, next_page, size)
            text = separator.join([*notes, *left_out, *items[:shown], tail + footer])
            return text, next_page

        ends = list(accumulate(len(item) + len(separator) for item in items))
        shown = len(items)
        text, next_page = render(shown)
        while len(text) > self.result_chars and shown > 1:
            over = len(text) - self.result_chars
            fits = bisect_right(ends, ends[shown - 1] - over)
            shown = max(1, min(shown - 1, fits))
            text, next_page = render(shown)
        self._remember_offset(kind, given.page, shown, next_page)
        return text

    def _footer(
        self,
        kind: str,
        given: "TracesSearch | ToolCallsSearch",
        total: Optional[int],
        shown: int,
        next_page: Optional[str],
        size: int,
    ) -> str:
        """Where these `shown` items are in all the matches, and the whole call for
        the page after them."""
        page = given.page
        start = self._offsets.get((kind, page), 0 if not page else None)
        count = f"{total}" if total is not None else "an unknown number"
        span = (
            f"Showing {start + 1}–{start + shown} of {count}."
            if start is not None
            else f"Showing {shown} more of {count}."
        )
        if next_page is None:
            return f"{span} End of results."
        # The whole next call: the search as it was asked, so no filter is lost, and
        # the size with the marker, as a marker of one size is refused at another.
        args = json.dumps(
            {
                **given.model_dump(
                    exclude_defaults=True,
                    exclude={"page", "page_size"},
                ),
                "page": next_page,
                "page_size": size,
            },
        )
        return f"{span} Next page: {args}"

    def _remember_offset(
        self,
        kind: str,
        page: str,
        shown: int,
        next_page: Optional[str],
    ) -> None:
        """Where `next_page` starts, when this page's start is known."""
        start = self._offsets.get((kind, page), 0 if not page else None)
        if next_page is not None and start is not None:
            self._offsets[(kind, next_page)] = start + shown

    def _tools(self) -> list[InternalTool]:
        return [
            InternalTool(
                name="agent_profile",
                description=(
                    "Summarise the application's traces in a time window: how many "
                    "traces and failed traces, each tool with its calls and errors, "
                    "span kinds, models, and which filters the other tools accept. "
                    "Call it first, to learn the tool names and where failures are. "
                    "It shows no trace content: use traces_search, trace_read or "
                    "tool_calls_search for that. Rows marked approximate come from "
                    "recent traces only."
                ),
                arguments=AgentProfile,
                run=self.agent_profile,
            ),
            InternalTool(
                name="traces_search",
                description=(
                    "List traces one line each, newest first: id, start, duration, "
                    "span count, whether a span failed, session and user, filtered "
                    "by tool, failure, session, user, span name, duration or time. "
                    "Use it to find trace ids worth reading. It shows no content: "
                    "read the traces you pick with trace_read, and to see one tool's "
                    "inputs and outputs use tool_calls_search instead. When nothing "
                    "matches, the result says which filter to loosen; follow the "
                    "footer's page marker for more."
                ),
                arguments=TracesSearch,
                run=self.traces_search,
            ),
            InternalTool(
                name="trace_read",
                description=(
                    "Read traces by id: each one's ask, answer, errors and steps, "
                    "with tool inputs and outputs. Use it on ids from traces_search "
                    "or tool_calls_search; ask for every trace you want in one call. To compare many calls of one tool, tool_calls_search is "
                    "cheaper. Traces that did not fit are named at the end: ask for "
                    "them in another call; an id not found is said so and skipped."
                ),
                arguments=TraceRead,
                run=self.trace_read,
            ),
            InternalTool(
                name="tool_calls_search",
                description=(
                    "Show calls of one tool, newest first: trace id, time, whether it "
                    f"failed and why, and its input and output cut to {CALL_CHARS} "
                    "characters. Use it to see what a tool is given and returns, or "
                    "how it fails. It does not show the rest of the trace: use "
                    "trace_read for that. When nothing matches, check the name "
                    "against agent_profile or drop failed_only."
                ),
                arguments=ToolCallsSearch,
                run=self.tool_calls_search,
            ),
        ]


def _size(asked: int, most: int) -> tuple[int, bool]:
    """A page size within 1..most, and whether it was lowered."""
    return max(1, min(asked, most)), asked > most


# A traces_search or tool_calls_search page marker for the rows of a source's page
# after the first `skip`: a page too long for one result shows its first rows and
# names the rest this way.
SKIP_MARKER = "skip:{skip}:{marker}"


def _page_marker(marker: Optional[str], skip: int) -> str:
    """The marker of the rows after the first `skip` of the source page at `marker`
    (None for the first page). A source marker is opaque, so it is kept whole."""
    if not skip and marker is not None and not marker.startswith("skip:"):
        return marker
    return SKIP_MARKER.format(skip=skip, marker=marker or "")


def _read_page_marker(page: str) -> tuple[Optional[str], int]:
    """The source's marker and the rows of its page to skip, from a page marker a
    search gave. ValueError when it is not one."""
    if not page.startswith("skip:"):
        return page or None, 0
    skip, separator, marker = page.removeprefix("skip:").partition(":")
    if not separator or not skip.isdigit():
        raise ValueError(f"Not a page marker: {page!r}.")
    return marker or None, int(skip)


def _not_read(given: list[str], later: list[str], chars: int) -> str:
    """The note naming the ids `later` that trace_read left for another call, in at
    most `chars` when it can be: the ids that fit, then where the rest start in
    `given`, the trace_ids as the model wrote them."""
    names = [identifier(i) for i in later]
    ends = [0, *accumulate(len(name) + 2 for name in names)]
    listed = len(names)
    while True:
        shown = names[:listed]
        if listed < len(later):
            number = next(
                n for n, i in enumerate(given, 1) if i.strip() == later[listed]
            )
            shown.append(
                ("and " if listed else "")
                + NOT_READ_REST.format(more=len(later) - listed, number=number),
            )
        note = NOT_READ.format(ids=", ".join(shown))
        if listed == 0 or len(note) <= chars:
            return note
        # Drop roughly what is over, at least one id.
        fits = bisect_right(ends, ends[listed] - (len(note) - chars)) - 1
        listed = max(0, min(listed - 1, fits))


def _arguments(filters: set[TraceFilter]) -> str:
    return ", ".join(FILTER_ARGUMENTS[f] for f in TraceFilter if f in filters) or "none"


def _profile_lines(overview: SourceOverview, shown: int) -> list[str]:
    """The profile, with the `shown` most called tools; the rest are counted."""
    lines = [
        f"traces: {overview.trace_count}"
        + (
            f"; failed traces: {overview.failed_trace_count}"
            if overview.failed_trace_count is not None
            else ""
        )
        + (
            f"; sessions: {overview.session_count}"
            if overview.session_count is not None
            else ""
        ),
        "tools (calls, errors):" if overview.tool_stats else "tools: none seen",
    ]
    for stat in overview.tool_stats[:shown]:
        approximate = "" if stat.exact else "  (approximate: recent traces only)"
        lines.append(
            f"  {identifier(stat.tool_name, NAME_CHARS)}: {stat.calls} calls, "
            f"{stat.errors} errors{approximate}",
        )
    if shown < len(overview.tool_stats):
        lines.append(
            f"  and {len(overview.tool_stats) - shown} more tools with fewer calls, "
            "not listed to keep this result whole",
        )
    lines.append(
        "span kinds: "
        + (
            ", ".join(f"{identifier(k)} {n}" for k, n in overview.span_kinds.items())
            or "none"
        ),
    )
    lines.append(
        "models: "
        + (
            ", ".join(
                f"{identifier(m, NAME_CHARS)} {n}" for m, n in overview.models.items()
            )
            or "none named"
        ),
    )
    if overview.sampled_from is not None:
        lines.append(
            f"Tool names, span kinds and models were found in the newest "
            f"{overview.sampled_from} traces; tools used only in older traces may be "
            "missing.",
        )
    return lines


def _nothing_found(what: str, query: TraceQuery, page: str) -> str:
    """A result for no matches that says what to try next, from the filters set."""
    if page:
        return (
            f"No more {what} on this page. Leave page empty to start from the "
            "first page."
        )
    tries = []
    if query.failed_only:
        tries.append("without failed_only")
    if query.tool_name or query.span_name:
        tries.append("with a name as agent_profile gives it")
    if query.session_id or query.user_id:
        tries.append("without session_id or user_id")
    if query.min_duration_ms is not None or query.max_duration_ms is not None:
        tries.append("without the duration limits")
    tries.append(
        (
            "with a wider time window"
            if query.start_time or query.end_time
            else "after checking agent_profile that this application has traces"
        ),
    )
    return f"No {what} matched. Try " + ", or ".join(tries) + "."
