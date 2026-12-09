"""Reads an agent's recent traces from the GenAI Engine for the three-step onboarding
analysis, through three existing addresses:

- `GET /api/v1/traces`: the newest traces of the task, without spans. One row a trace:
  session, user, tokens, cost, span count.
- `GET /api/v1/traces/spans`: light span rows (kind, name, status, duration and the
  start of the input and output), without raw data. Each content field is cut as its
  page arrives, so memory stays flat however many pages there are.
- `GET /api/v1/traces/{trace_id}`: one whole trace with raw data, only for the few
  traces picked to be outlined.

Every function takes `get(path, params) -> dict`, so nothing here knows about HTTP and
the tests need no network. Standard library only.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

Get = Callable[[str, Mapping[str, Any]], Any]

MAX_TRACES = 500  # the most the trace list returns in one page
# A stop for the pages of the trace list read for the window's totals.
MAX_TRACE_LIST_PAGES = 200
# Wider windows, in days back from the window's end, tried in turn when the window
# asked for holds no traces: an agent that went quiet is still analysed.
WIDER_WINDOWS_DAYS = (90, 365)
SPAN_PAGE_SIZE = 5000
# A stop for the span pages: 500 traces of 400 spans each.
MAX_SPAN_PAGES = 40
# A span row keeps this much of its input and of its output.
SPAN_CONTENT_CHARS = 240
# And this much of why it failed.
ERROR_CHARS = 160
# Only this much of a content field is looked at before it is cut.
_SCAN_CHARS = 2000

_DATA_URI = re.compile(r"data:([\w.+-]+)/[\w.+-]+;base64,[A-Za-z0-9+/=_-]*")
# A long run with no space or punctuation: base64 or hex, not something to read.
_BINARY_RUN = re.compile(r"[A-Za-z0-9+/=_-]{200,}")
# How base64 PNG, JPEG, GIF and WebP data begins.
_IMAGE_STARTS = ("iVBORw0KGgo", "/9j/", "R0lGOD", "UklGR")


def plain_text(value: Any) -> str:
    """`value` as text a person could read: image data becomes `[image]` and any other
    long binary-looking run `[binary]`."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = _DATA_URI.sub(
        lambda m: "[image]" if m.group(1) == "image" else "[binary]",
        text,
    )
    return _BINARY_RUN.sub(
        lambda m: "[image]" if m.group(0).startswith(_IMAGE_STARTS) else "[binary]",
        text,
    )


def cut_content(value: Any, chars: int = SPAN_CONTENT_CHARS) -> str:
    """The start of a content field, non-text content replaced, at most `chars` long."""
    if not value:
        return ""
    text = value if isinstance(value, str) else str(value)
    return plain_text(text[:_SCAN_CHARS])[:chars]


def _iso(moment: datetime | str) -> str:
    """A time as the engine's query takes it; one without an offset is UTC."""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def read_trace_list(
    get: Get,
    task_id: str | None,
    start: datetime | str,
    end: datetime | str,
    limit: int = MAX_TRACES,
) -> list[dict[str, Any]]:
    """The newest `limit` traces of the task in the window, without spans."""
    body = get(
        "/api/v1/traces",
        {
            **({"task_ids": task_id} if task_id is not None else {}),
            "page": 0,
            "page_size": limit,
            "start_time": _iso(start),
            "end_time": _iso(end),
        },
    )
    traces = body.get("traces") if isinstance(body, dict) else None
    return [t for t in traces or [] if isinstance(t, dict) and t.get("trace_id")]


# The fields of a trace list row the counts read; its content is not kept.
TRACE_FIELDS = (
    "trace_id",
    "session_id",
    "user_id",
    "start_time",
    "end_time",
    "duration_ms",
    "span_count",
    "total_token_count",
    "total_token_cost",
)


def _window(
    task_id: str | None,
    start: datetime | str,
    end: datetime | str,
) -> dict[str, Any]:
    task = {"task_ids": task_id} if task_id is not None else {}
    return {**task, "start_time": _iso(start), "end_time": _iso(end)}


def read_trace_window(
    get: Get,
    task_id: str | None,
    start: datetime | str,
    end: datetime | str,
    max_pages: int = MAX_TRACE_LIST_PAGES,
) -> tuple[list[dict[str, Any]], int]:
    """Every trace of the task in the window, newest first, without spans or content,
    a page at a time; and how many the window holds, which is more than the rows only
    when the pages stopped at `max_pages`."""
    rows: list[dict[str, Any]] = []
    count = None
    for page in range(max_pages):
        body = get(
            "/api/v1/traces",
            {**_window(task_id, start, end), "page": page, "page_size": MAX_TRACES},
        )
        body = body if isinstance(body, dict) else {}
        if count is None and isinstance(body.get("count"), int):
            count = body["count"]
        traces = [t for t in body.get("traces") or [] if isinstance(t, dict)]
        rows += [
            {k: t.get(k) for k in TRACE_FIELDS} for t in traces if t.get("trace_id")
        ]
        if len(traces) < MAX_TRACES:
            break
    return rows, max(count or 0, len(rows))


def _moment(moment: datetime | str) -> datetime:
    return datetime.fromisoformat(_iso(moment).replace("Z", "+00:00"))


def read_widening_window(
    get: Get,
    task_id: str | None,
    start: datetime | str,
    end: datetime | str,
    wider_days: Iterable[int] = WIDER_WINDOWS_DAYS,
    max_pages: int = MAX_TRACE_LIST_PAGES,
) -> tuple[list[dict[str, Any]], int, datetime]:
    """`read_trace_window`, and when the window holds no traces, the same over each
    wider window in turn, until one holds some: the rows, their count, and the start
    of the window read last."""
    used = _moment(start)
    rows, count = read_trace_window(get, task_id, used, end, max_pages)
    for days in wider_days:
        if count:
            break
        wider = _moment(end) - timedelta(days=days)
        if wider >= used:
            continue
        used = wider
        rows, count = read_trace_window(get, task_id, used, end, max_pages)
    return rows, count, used


def window_line(
    asked: datetime | str, used: datetime | str, end: datetime | str
) -> str:
    """Which window the traces were read from, for the activity block."""
    days = (_moment(end) - _moment(used)).total_seconds() / 86400
    asked_days = (_moment(end) - _moment(asked)).total_seconds() / 86400
    line = f"window: the last {days:g} days"
    if _moment(used) < _moment(asked):
        line += f" (the {asked_days:g} days asked for held no traces)"
    return line


def count_traces(
    get: Get,
    task_id: str | None,
    start: datetime | str,
    end: datetime | str,
    **filters: Any,
) -> int:
    """How many traces of the task in the window match `filters` (a trace list
    filter: `status_code`, `span_types`), read from one row's page."""
    body = get(
        "/api/v1/traces",
        {**_window(task_id, start, end), "page": 0, "page_size": 1, **filters},
    )
    count = body.get("count") if isinstance(body, dict) else None
    return count if isinstance(count, int) else 0


def trim_span(span: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a span row the tallies and the picking read, content cut."""
    return {
        "trace_id": span.get("trace_id"),
        "span_id": span.get("span_id"),
        "parent_span_id": span.get("parent_span_id"),
        "span_kind": span.get("span_kind"),
        "span_name": span.get("span_name"),
        # The engine's resolved tool name (`tool.name`, else `gen_ai.tool.name`); an
        # engine older than that field sends none.
        "tool_name": span.get("tool_name"),
        "status_code": span.get("status_code"),
        # Why it failed (status message, else exception event); none from an older
        # engine.
        "status_message": cut_content(span.get("status_message"), ERROR_CHARS),
        "start_time": span.get("start_time"),
        "duration_ms": span.get("duration_ms"),
        "session_id": span.get("session_id"),
        "user_id": span.get("user_id"),
        "input_content": cut_content(span.get("input_content")),
        "output_content": cut_content(span.get("output_content")),
    }


def read_span_rows(
    get: Get,
    task_id: str | None,
    traces: Iterable[Mapping[str, Any]],
    end: datetime | str,
    page_size: int = SPAN_PAGE_SIZE,
    max_pages: int = MAX_SPAN_PAGES,
) -> list[dict[str, Any]]:
    """The trimmed span rows of `traces`: every span of the task from the oldest of
    those traces on, a page at a time, keeping only the spans of those traces."""
    starts = [str(t["start_time"]) for t in traces if t.get("start_time")]
    ids = {t.get("trace_id") for t in traces}
    if not starts:
        return []
    oldest = min(starts, key=_iso)
    rows: list[dict[str, Any]] = []
    for page in range(max_pages):
        body = get(
            "/api/v1/traces/spans",
            {
                **({"task_ids": task_id} if task_id is not None else {}),
                "page": page,
                "page_size": page_size,
                "start_time": _iso(oldest),
                "end_time": _iso(end),
            },
        )
        spans = (body.get("spans") if isinstance(body, dict) else None) or []
        # Trimmed here, before the next page is asked for.
        rows += [
            trim_span(s)
            for s in spans
            if isinstance(s, dict) and s.get("trace_id") in ids
        ]
        if len(spans) < page_size:
            break
    return rows


def _flatten(span: Any, out: list[dict[str, Any]]) -> None:
    if not isinstance(span, dict):
        return
    out.append(span)
    for child in span.get("children") or []:
        _flatten(child, out)


def read_whole_trace(get: Get, trace_id: str) -> list[dict[str, Any]]:
    """Every span of one trace with its raw data, flat, in start order. A span with
    no parent among them keeps `parent_span_id` as the engine gave it."""
    body = get(f"/api/v1/traces/{trace_id}", {})
    spans: list[dict[str, Any]] = []
    for root in (body.get("root_spans") if isinstance(body, dict) else None) or []:
        _flatten(root, spans)
    spans.sort(key=lambda s: str(s.get("start_time") or ""))
    return spans


def read_whole_traces(
    get: Get,
    trace_ids: Iterable[str],
) -> dict[str, list[dict[str, Any]]]:
    """The whole traces picked, by trace id, in the order picked."""
    return {trace_id: read_whole_trace(get, trace_id) for trace_id in trace_ids}
