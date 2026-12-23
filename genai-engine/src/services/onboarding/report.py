"""The onboarding analysis's report, from what it read and what the model said: the
window's totals and span profile (`TraceRead`), what Create can wire to the agent's
spans (`span_gaps`), and a finding per catalog item and policy (`catalog_findings`).

No model call and no I/O here: `TraceRead.of` reads through the `get` it is given.
"""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from catalog.checks import CATALOG_KEYS, LABELS, NEEDS_INPUT
from schemas.onboarding_schemas import (
    Finding,
    LookupTool,
    SpanPath,
    SpanProfile,
    Totals,
    TracesInHour,
    TracesOnDay,
)
from services.onboarding.outline import (
    ORGANIZATION_ONLY_REASON,
    Decision,
    Tallies,
    readable_name,
    row_tool,
    span_row,
    tally,
)
from services.onboarding.read import MAX_TRACES as READ_TRACES
from services.onboarding.read import count_traces, read_span_rows, read_widening_window
from services.onboarding.result import (
    MODEL_STRENGTH,
    RETRIEVAL_KINDS,
    STRENGTH_WORDS,
    TOOL_KINDS,
    Checked,
    ItemDecision,
    PolicyDecision,
    is_model_call,
    leaks,
    public_span_name,
    shown,
)
from services.trace_tools.rendering import kind_of

# The OpenInference span kind the GenAI Engine gives the span around a validate call.
GUARDRAIL_SPAN_KIND = "GUARDRAIL"

# The Platform's bounds on `span_names`: it refuses an upload with more names, or with a
# longer one. A transform matches a span by its exact name, so a name too long to send
# is dropped rather than cut, and past the count the most frequent names are kept.
MAX_SPAN_NAMES = 2000
MAX_SPAN_NAME_LENGTH = 512

MAX_LOOKUP_DESCRIPTION = 160


def lookup_description(texts: Iterable[str]) -> str | None:
    """A look-up span's declared tool descriptions, as the tick list shows them."""
    text = "; ".join(" ".join(t.split()) for t in texts if t and t.strip())
    if not text or leaks(text):
        return None
    if len(text) > MAX_LOOKUP_DESCRIPTION:
        text = text[: MAX_LOOKUP_DESCRIPTION - 1].rstrip() + "…"
    return text


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"


def read_line(totals: Totals, days: float, analysed: int, listed: int = 0) -> str:
    """How many traces the window holds, and how many of the newest are analysed; when
    the totals are partial, that the sessions and users are of the newest `listed`."""
    if not totals.traces:
        return f"Found no traces from the last {days:g} days."
    parts = [
        _count(n, noun)
        for n, noun in ((totals.sessions, "session"), (totals.end_users, "user"))
        if n
    ]
    found = f"Found {_count(totals.traces, 'trace')} from the last {days:g} days"
    if parts:
        newest = f" in the newest {listed:,}" if totals.partial else ""
        found += f" ({', '.join(parts)}{newest})"
    if analysed >= totals.traces:
        closely = "it" if totals.traces == 1 else "all of them"
    else:
        closely = f"the newest {analysed:,}"
    return f"{found}; looking closely at {closely}."


def session_verdict(finding: Finding) -> str | None:
    if "fired" in finding.values:
        return "yes" if finding.values["fired"] else "no"
    return None


MAX_TITLE_LENGTH = 300
MAX_DETAIL_LENGTH = 2000

MAX_POLICIES_OFFERED = 20


LLM_SPAN_KIND = "LLM"
TOOL_SPAN_KIND = "TOOL"
RETRIEVER_SPAN_KIND = "RETRIEVER"
NO_LLM_SPANS = "Arthur couldn't find the model calls in this agent's traces"
NO_RETRIEVAL_SPANS = (
    "Arthur couldn't find retrieved or looked-up material in this agent's traces"
)
NO_TOOL_SPANS = "Arthur couldn't find tool calls in this agent's traces"
# The most a grounding check shows when its only reference material is look-up tools,
# none ticked yet: worth considering.
LOOKUP_ONLY_STRENGTH = 1
# Tool selection reads the tool calls a model call returned, which only an LLM span
# records where the eval looks for them (its output messages).
NO_READABLE_TOOL_CHOICE = (
    "This agent's traces record its model calls as generic steps, so Arthur can't yet "
    "read which tool the model chose"
)
# The catalog checks that, run as continuous evals, read the agent's LLM spans.
_TRACE_CHECKS = (
    "guardrail.prompt_injection",
    "guardrail.pii",
    "guardrail.toxicity",
    "guardrail.hallucination",
)


def mark_retrievers(spans: list[SpanProfile]) -> None:
    """Marks each RETRIEVER span as reference material: what it returns is what the
    answer can be checked against, which hallucination and groundedness read."""
    for s in spans:
        s.reference = s.kind == RETRIEVER_SPAN_KIND


def published_tool(tool: str) -> str | None:
    """A tool's name as `lookup_tools` may publish it, or None when the name, before or
    after its connector id is rewritten, is one `leaks` flags."""
    public = public_span_name(tool)
    return None if leaks(tool) or leaks(public) else public


def lookup_tools(
    spans: list[SpanProfile],
    span_tools: Mapping[str, set[str]] | None = None,
    descriptions: Mapping[str, str] | None = None,
) -> list[LookupTool]:
    out = []
    for s in sorted(spans, key=lambda s: s.name):
        if not s.lookup:
            continue
        tools = sorted((span_tools or {}).get(s.name) or {s.name})
        out.append(
            LookupTool(
                name=", ".join(tools),
                span_name=s.name,
                description=lookup_description(
                    (descriptions or {}).get(t, "") for t in tools
                ),
            ),
        )
    return out


def mark_paths(
    spans: list[SpanProfile],
    paths: Sequence[str],
    counts: Mapping[tuple[str, str], list[int]],
) -> None:
    if not paths:
        return
    for s in spans:
        s.paths = [
            SpanPath(
                path=p,
                present=counts.get((s.name, p), [0, 0])[1],
                total=counts.get((s.name, p), [0, 0])[0],
            )
            for p in paths
        ]


# What the Platform's eval catalog reads, item by item: the same picks and paths as its
# `pick_spans` and `targets_for`, so an item it would refuse is unavailable here too.
INPUT_PATH = "attributes.input.value"
OUTPUT_PATH = "attributes.output.value"
LLM_OUTPUT_MESSAGES_PATH = "attributes.llm.output_messages"
RETRIEVED_DOCUMENTS_PATH = "attributes.retrieval.documents"
MAX_OUTSIDE_SPANS = 5
MAX_REFERENCE_SPANS = 3
# The share of the traces holding a span that must carry a path for an item reading it
# to be offered; the Platform's catalog uses the same bar.
PATH_COVERAGE_BAR = 0.9
# The share of the traces holding a model-call span whose last such span must carry an
# output value for tool selection to read it: an output is read from the last span.
OUTPUT_VALUE_SHARE = 0.9
Target = list[tuple[str, str]]  # (span name, path)


def _busiest(spans: list[SpanProfile]) -> list[SpanProfile]:
    return sorted(spans, key=lambda s: (-s.traces, s.name))


def catalog_targets(spans: list[SpanProfile]) -> dict[str, list[Target]]:
    """Per catalog item, the (span, path) pairs each of its continuous evals reads."""
    llms = sorted(
        (s for s in spans if s.kind == LLM_SPAN_KIND or s.model_call),
        key=lambda s: (s.position, s.name),
    )
    if not llms:
        return {}
    first, last = llms[0].name, llms[-1].name
    first_kind = next((s.name for s in llms if s.kind == LLM_SPAN_KIND), None)
    outside = _busiest([s for s in spans if s.reaches_outside])[:MAX_OUTSIDE_SPANS]
    reference = _busiest(
        [s for s in spans if s.reference or s.kind == RETRIEVER_SPAN_KIND],
    )[:MAX_REFERENCE_SPANS]
    question, answer = (first, INPUT_PATH), (last, OUTPUT_PATH)
    grounded = [
        [
            question,
            (
                s.name,
                (
                    RETRIEVED_DOCUMENTS_PATH
                    if s.kind == RETRIEVER_SPAN_KIND
                    else OUTPUT_PATH
                ),
            ),
            answer,
        ]
        for s in reference
    ]
    tool_choice = (
        [[(first_kind, INPUT_PATH), (first_kind, LLM_OUTPUT_MESSAGES_PATH)]]
        if first_kind
        else [[(first, INPUT_PATH), (first, OUTPUT_PATH)]]
    )
    return {
        "guardrail.prompt_injection": [[question]]
        + [[(s.name, OUTPUT_PATH)] for s in outside],
        "guardrail.pii": [[question], [answer]],
        "guardrail.toxicity": [[question], [answer]],
        "guardrail.hallucination": grounded,
        "eval.groundedness": grounded,
        "eval.tool_selection": tool_choice,
        "eval.goal_accuracy": [[question, answer]],
        "eval.response_relevance": [[question, answer]],
    }


def input_check(spans: list[SpanProfile]) -> tuple[dict[str, str], dict[str, str]]:
    """The items whose inputs too few traces carry, with the numbers, and the items
    some traces lack an input of, with how many. A span without counts passes."""
    by_name = {s.name: s for s in spans}
    gaps: dict[str, str] = {}
    notes: dict[str, str] = {}
    for key, targets in catalog_targets(spans).items():
        if not targets:
            continue
        kept, refused, partial = 0, [], []
        for target in targets:
            short, lacking = [], []
            for name, path in target:
                span = by_name.get(name)
                counts = {p.path: p for p in span.paths or []} if span else {}
                if path not in counts:
                    continue
                present, total = counts[path].present, counts[path].total
                where = path.removeprefix("attributes.")
                if total == 0 or present < PATH_COVERAGE_BAR * total:
                    short.append(
                        f"{where} is found on {present} of {total} recent traces with {name}",
                    )
                elif present < total:
                    lacking.append(
                        f"{total - present} of {total} recent traces lack {where} on "
                        f"{name}; the eval records an error on those",
                    )
            if short:
                refused.extend(short)
            else:
                kept += 1
                partial.extend(lacking)
        if not kept:
            gaps[key] = "Arthur can't find what this check reads: " + "; ".join(
                dict.fromkeys(refused),
            )
            continue
        partial.extend(f"not wired where {r}" for r in refused)
        if partial:
            notes[key] = "; ".join(dict.fromkeys(partial))
    return gaps, notes


def coverage_notes(
    spans: list[SpanProfile],
    gaps: Mapping[str, str],
    calls_validate: bool | None,
) -> dict[str, str]:
    """The notes from `input_check` for the offered items that read stored traces: the
    evals, and a check only when it runs as a continuous eval, as `span_gaps` has it.
    A check validate runs screens what the agent sends, which no stored path holds."""
    trace_checks = _TRACE_CHECKS if calls_validate is False else ()
    return {
        k: v
        for k, v in input_check(spans)[1].items()
        if k not in gaps and (not k.startswith("guardrail.") or k in trace_checks)
    }


def mark_model_calls(
    spans: list[SpanProfile],
    names: set[str],
    tool_names: Iterable[str] = frozenset(),
) -> None:
    """Marks each span name that records model calls, LLM kind or not, and each that
    records tool steps, TOOL kind or not. A retriever is reference material, not a tool
    the model chose, so it never enables tool selection."""
    for s in spans:
        s.model_call = s.kind == LLM_SPAN_KIND or s.name in names
        s.tool_call = s.kind == TOOL_SPAN_KIND or (
            s.name in tool_names and s.kind not in RETRIEVAL_KINDS
        )


def span_gaps(
    spans: list[SpanProfile],
    calls_validate: bool | None,
    model_call_outputs: Iterable[str] = (),
    complete: bool = True,
) -> dict[str, str]:
    """The catalog items Create cannot wire to this agent's spans, with why. The same
    rules as the Platform's onboarding eval catalog, which builds the evals from these
    spans. The evals always read spans; a check reads them only as a continuous eval,
    which it is when the agent does not call validate. `model_call_outputs` names the
    model-call spans that carry an output value: tool selection reads the output value
    of the first model call, on its last span in a trace, when no model call is an LLM
    span. When the spans were not all
    read (`complete` False), a kind of span not among them may be in the rest, so no
    item is unavailable for lacking one; nor for its input, counted on the spans read
    only."""
    has_llm = any(s.kind == LLM_SPAN_KIND or s.model_call for s in spans)
    has_reference = any(s.reference for s in spans)
    has_tool = any(s.kind == TOOL_SPAN_KIND or s.tool_call for s in spans)
    gaps: dict[str, str] = {}
    trace_checks = _TRACE_CHECKS if calls_validate is False else ()
    if not has_llm and complete:
        for key in (*trace_checks, *(k for k in CATALOG_KEYS if k.startswith("eval."))):
            gaps[key] = NO_LLM_SPANS
        return gaps
    # With a look-up tool the user may tick at Create, the recommendation's strength
    # stands; the check is wired only to a ticked tool.
    if complete and not has_reference and not any(s.lookup for s in spans):
        gaps["eval.groundedness"] = NO_RETRIEVAL_SPANS
        if "guardrail.hallucination" in trace_checks:
            gaps["guardrail.hallucination"] = NO_RETRIEVAL_SPANS
    if complete and not has_tool:
        gaps["eval.tool_selection"] = NO_TOOL_SPANS
    elif complete and not any(s.kind == LLM_SPAN_KIND for s in spans):
        # The Platform's catalog picks the first model call by position, then name.
        first = min(
            (s for s in spans if s.model_call),
            key=lambda s: (s.position, s.name),
        )
        if first.name not in set(model_call_outputs):
            gaps["eval.tool_selection"] = NO_READABLE_TOOL_CHOICE
    if not complete:
        return gaps
    # An item Create would wire but whose input too few traces carry.
    for key, reason in input_check(spans)[0].items():
        if key in gaps or (key.startswith("guardrail.") and key not in trace_checks):
            continue
        gaps[key] = reason
    return gaps


def lookup_caps(
    spans: list[SpanProfile],
    calls_validate: bool | None,
) -> dict[str, int]:
    """The highest strength each grounding check may show on an agent whose only
    reference material is look-up tools. Nothing is ticked when the analysis runs, and
    the check runs only on a ticked tool, so it shows at most worth considering; ticking
    a tool at Create turns it on. A check that is unavailable stays so."""
    if any(s.reference for s in spans) or not any(s.lookup for s in spans):
        return {}
    caps = {"eval.groundedness": LOOKUP_ONLY_STRENGTH}
    if calls_validate is False:
        caps["guardrail.hallucination"] = LOOKUP_ONLY_STRENGTH
    return caps


def _utc(moment: Any) -> datetime | None:
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(moment, datetime):
        return None
    return (
        moment.replace(tzinfo=timezone.utc)
        if moment.tzinfo is None
        else moment.astimezone(timezone.utc)
    )


def _quantile(values: list[float], q: float) -> float | None:
    """The `q` quantile with linear interpolation (DuckDB's `quantile_cont`)."""
    if not values:
        return None
    values = sorted(values)
    at = (len(values) - 1) * q
    low = int(at)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (at - low)


def window_totals(
    traces: Sequence[Mapping[str, Any]],
    count: int,
    failing: int,
    start: datetime,
    end: datetime,
) -> Totals:
    """The window's totals from its trace list rows: `count` traces, `failing` of them
    with a span marked Error. Partial when the rows stopped short of `count`."""
    durations = [
        float(t["duration_ms"])
        for t in traces
        if isinstance(t.get("duration_ms"), (int, float))
    ]
    costs = [
        float(t["total_token_cost"])
        for t in traces
        if isinstance(t.get("total_token_cost"), (int, float))
    ]
    starts = [moment for t in traces if (moment := _utc(t.get("start_time")))]
    per_day = Counter(moment.date() for moment in starts)
    per_hour = Counter(moment.hour for moment in starts)
    window_days = max((end - start).total_seconds() / 86400, 1.0)
    hours = [
        TracesInHour(hour_utc=hour, traces=per_hour[hour] / window_days)
        for hour in range(24)
    ]
    return Totals(
        traces=count,
        partial=count > len(traces),
        sessions=len({t["session_id"] for t in traces if t.get("session_id")}),
        end_users=len({t["user_id"] for t in traces if t.get("user_id")}),
        error_rate=failing / count if count else None,
        p95_latency_ms=_quantile(durations, 0.95),
        token_cost=sum(costs) if costs else None,
        traces_per_day=[
            TracesOnDay(date=day, traces=n) for day, n in sorted(per_day.items())
        ],
        traces_per_hour_avg=hours,
        quietest_hour_utc=(
            min(hours, key=lambda h: (h.traces, h.hour_utc)).hour_utc if count else None
        ),
    )


# The paths a light span row shows whether a span carries: its input and output value.
ROW_PATHS = {INPUT_PATH: "input_content", OUTPUT_PATH: "output_content"}


@dataclass
class TraceRead:
    """What the analysis reads, once, and every number its result carries: the
    window's trace list for the totals (widened when the window asked for holds no
    traces), with counts of the traces with an Error span and with a GUARDRAIL span;
    and the light span rows of the newest READ_TRACES traces, over which the span names
    and the span profile are counted. Of the paths the job spec names, only the input
    and output value are counted: a light row says nothing about other paths."""

    # The start of the window read: the one asked for, or a wider one when it held
    # no traces.
    start: datetime
    window_traces: list[dict[str, Any]]
    traces: list[dict[str, Any]]
    rows: list[dict[str, Any]]
    tallies: Tallies
    totals: Totals
    guardrail_traces: int
    span_names: list[str]
    spans: list[SpanProfile]
    span_tools: dict[str, set[str]]
    model_call_names: set[str]
    # Every span of the traces read was read: False when the span pages stopped at
    # their cap.
    spans_complete: bool = True

    @property
    def calls_validate(self) -> bool:
        return self.guardrail_traces > 0

    @classmethod
    def of(
        cls,
        get: Callable[[str, Mapping[str, Any]], Any],
        task_id: str | None,
        start: datetime,
        end: datetime,
        eval_paths: Sequence[str] = (),
    ) -> "TraceRead":
        window_traces, count, start = read_widening_window(get, task_id, start, end)
        traces = window_traces[:READ_TRACES]
        rows, spans_complete = (
            read_span_rows(get, task_id, traces, end) if traces else ([], True)
        )
        failing = (
            count_traces(get, task_id, start, end, status_code="Error") if count else 0
        )
        guardrail_traces = (
            count_traces(get, task_id, start, end, span_types=GUARDRAIL_SPAN_KIND)
            if count
            else 0
        )
        span_tools: dict[str, set[str]] = {}
        names: Counter[str] = Counter()
        for row in rows:
            name = row.get("span_name")
            # Only a name sent as is: a transform matches the exact name, and a
            # rewritten one (a connector's span) would match no stored span.
            if name and len(name) <= MAX_SPAN_NAME_LENGTH:
                if public_span_name(name) == name and not leaks(name):
                    names[name] += 1
            tool = row_tool(row)
            published = published_tool(tool) if tool else None
            if published and name:
                span_tools.setdefault(public_span_name(name), set()).add(published)
        read = cls(
            start=start,
            window_traces=window_traces,
            traces=traces,
            rows=rows,
            tallies=tally(traces, rows),
            totals=window_totals(window_traces, count, failing, start, end),
            guardrail_traces=guardrail_traces,
            span_names=sorted(
                sorted(names, key=lambda n: (-names[n], n))[:MAX_SPAN_NAMES],
            ),
            spans=_row_profile(rows),
            span_tools=span_tools,
            model_call_names={
                public_span_name(r["span_name"])
                for r in rows
                if r.get("span_kind") == LLM_SPAN_KIND and r.get("span_name")
            },
            spans_complete=spans_complete,
        )
        mark_model_calls(read.spans, read.model_call_names, set(span_tools))
        paths = [p for p in eval_paths if p in ROW_PATHS]
        mark_paths(read.spans, paths, _row_path_counts(rows, paths))
        mark_retrievers(read.spans)
        return read

    def add_model_calls(self, whole: Iterable[Sequence[Mapping[str, Any]]]) -> None:
        """Span names the whole traces show recording a model call, whatever their
        kind (a CHAIN span with a model name, a span with no kind and a GenAI chat
        operation), marked as model calls."""
        for spans in whole:
            for s in spans:
                raw = s.get("raw_data")
                attrs = raw.get("attributes") if isinstance(raw, dict) else None
                if s.get("span_name") and (
                    kind_of(s) == LLM_SPAN_KIND
                    or is_model_call(s, attrs if isinstance(attrs, dict) else {})
                ):
                    self.model_call_names.add(public_span_name(s["span_name"]))
        mark_model_calls(self.spans, self.model_call_names, set(self.span_tools))

    def add_read_lookups(self, whole: Iterable[Sequence[Mapping[str, Any]]]) -> None:
        """Tool and retriever span names the whole traces show that the light rows do
        not (an old trace's look-up the model opened), profiled from those traces the
        way `_row_profile` profiles the rows, so the answers' look-ups can be marked on
        them. A name the rows hold keeps its profile, tools and marks.

        Only tools and retrievers are added: a model call seen only there would move
        the first or last model call the checks read. Their path counts are left out:
        traces the model chose are no measure of how many carry a path, and a span
        without counts passes `input_check`."""
        known = {s.name for s in self.spans} | {
            str(r.get("span_name") or "") for r in self.rows
        }
        kinds: dict[str, Counter[str]] = {}
        places: dict[str, list[float]] = {}
        traces: dict[str, int] = {}
        tools: dict[str, set[str]] = {}
        for spans in whole:
            held: set[str] = set()
            for position, s in enumerate(spans):
                name = s.get("span_name")
                if (
                    not name
                    or len(name) > MAX_SPAN_NAME_LENGTH
                    or public_span_name(name) != name
                    or name in known
                ):
                    continue
                row = span_row(s)
                kinds.setdefault(name, Counter())[row["span_kind"] or "UNKNOWN"] += 1
                place = places.setdefault(name, [0.0, 0])
                place[0] += position
                place[1] += 1
                if name not in held:
                    held.add(name)
                    traces[name] = traces.get(name, 0) + 1
                tool = row_tool(row)
                published = published_tool(tool) if tool else None
                if published:
                    tools.setdefault(name, set()).add(published)
        added = [
            SpanProfile(
                name=name,
                kind=max(by_kind, key=lambda k: (by_kind[k], k)),
                position=round(places[name][0] / places[name][1], 3),
                traces=traces[name],
            )
            for name, by_kind in kinds.items()
        ]
        added = [
            s
            for s in added
            if (s.kind == RETRIEVER_SPAN_KIND or s.name in tools)
            and s.kind != LLM_SPAN_KIND
            and s.name not in self.model_call_names
            and not leaks(s.name)
        ]
        added.sort(key=lambda p: (-p.traces, p.name))
        room = MAX_SPAN_NAMES - max(len(self.spans), len(self.span_names))
        added = added[: max(room, 0)]
        for profile in added:
            if profile.name in tools:
                self.span_tools[profile.name] = tools[profile.name]
        mark_model_calls(added, self.model_call_names, set(self.span_tools))
        mark_retrievers(added)
        self.spans += added
        self.span_names = sorted({*self.span_names, *(s.name for s in added)})

    @property
    def model_call_outputs(self) -> set[str]:
        """Model-call span names whose last span in nearly every trace holding one
        carries an output value."""
        seen: dict[str, list[int]] = {}
        for spans in _rows_by_trace(self.rows).values():
            last: dict[str, Mapping[str, Any]] = {}
            for row in spans:
                name = public_span_name(str(row.get("span_name") or ""))
                if name in self.model_call_names:
                    last[name] = row
            for name, row in last.items():
                counts = seen.setdefault(name, [0, 0])
                counts[0] += 1
                counts[1] += bool(row.get("output_content"))
        return {
            name
            for name, (n, with_output) in seen.items()
            if n and with_output >= OUTPUT_VALUE_SHARE * n
        }


def _rows_by_trace(
    rows: Iterable[Mapping[str, Any]],
) -> dict[str, list[Mapping[str, Any]]]:
    """Each trace's span rows in start order."""
    by_trace: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_trace.setdefault(str(row.get("trace_id")), []).append(row)
    return {
        trace_id: sorted(
            spans,
            key=lambda r: (str(r.get("start_time") or ""), str(r.get("span_id") or "")),
        )
        for trace_id, spans in by_trace.items()
    }


def _row_profile(rows: Iterable[Mapping[str, Any]]) -> list[SpanProfile]:
    """The span profile from light rows: per span name, the kind most of its spans
    have, its average 0-based place in its trace by start time, and how many traces
    hold it, the most frequent names first, within the Platform's bounds. Places count
    every span, a span with no name or one too long to report included. A name the
    Platform is not sent as is (a connector's span) is left out: a transform matches the
    exact name, so a rewritten one would match nothing. So is one that `leaks`."""
    # name -> kind -> spans of that kind; and per name, its place sum, spans and traces.
    kinds: dict[str, Counter[str]] = {}
    places: dict[str, list[float]] = {}
    traces: dict[str, set[str]] = {}
    for trace_id, spans in _rows_by_trace(rows).items():
        for position, row in enumerate(spans):
            name = row.get("span_name")
            if not name or len(name) > MAX_SPAN_NAME_LENGTH:
                continue
            kinds.setdefault(name, Counter())[row.get("span_kind") or "UNKNOWN"] += 1
            place = places.setdefault(name, [0.0, 0])
            place[0] += position
            place[1] += 1
            traces.setdefault(name, set()).add(trace_id)
    profiles = [
        SpanProfile(
            name=name,
            kind=max(by_kind, key=lambda k: (by_kind[k], k)),
            position=round(places[name][0] / places[name][1], 3),
            traces=len(traces[name]),
        )
        for name, by_kind in kinds.items()
        if public_span_name(name) == name and not leaks(name)
    ]
    profiles.sort(key=lambda p: (-p.traces, p.name))
    return profiles[:MAX_SPAN_NAMES]


def _row_path_counts(
    rows: Iterable[Mapping[str, Any]],
    paths: Sequence[str],
) -> dict[tuple[str, str], list[int]]:
    """For each span name and path: [traces holding the span, of those whose first
    span of that name carries an input path, or last span an output path]."""
    counts: dict[tuple[str, str], list[int]] = {}
    for spans in _rows_by_trace(rows).values():
        first: dict[str, Mapping[str, Any]] = {}
        last: dict[str, Mapping[str, Any]] = {}
        for row in spans:
            name = str(row.get("span_name") or "")
            if name:
                first.setdefault(name, row)
                last[name] = row
        for name in first:
            for path in paths:
                row = last[name] if path == OUTPUT_PATH else first[name]
                count = counts.setdefault((name, path), [0, 0])
                count[0] += 1
                count[1] += bool(row.get(ROW_PATHS[path]))
    return counts


def mark_relied_on(
    spans: list[SpanProfile],
    span_tools: Mapping[str, set[str]],
    relied_on: Iterable[str],
) -> None:
    """Marks as a look-up each tool span whose tool (or name) the model said the
    agent's answers rely on: Create lists it to tick, and the grounding checks can
    read it. Names are compared without their opaque ids, as the answer gives them."""
    names = {readable_name(name) for name in relied_on} - {""}
    for s in spans:
        if s.reference or not (s.kind in TOOL_KINDS or s.tool_call):
            continue
        own = {s.name} | set(span_tools.get(s.name) or ())
        if names & {readable_name(name) for name in own}:
            s.lookup = True


def _kept_reason(reason: str) -> str:
    """A reason as the recommendation gave it, or "" (withheld) when `leaks` flags
    it."""
    return "" if not reason or leaks(reason) else reason


# The catalog items the recommendation decides: not those that need the
# organization's own examples or lists, which only it can judge.
MODEL_KEYS = tuple(key for key in CATALOG_KEYS if key not in NEEDS_INPUT)


def checked_from(
    items: list[Decision],
    policies: list[Decision],
    keys: Sequence[str] = CATALOG_KEYS,
) -> Checked:
    """The recommendation as `catalog_findings` reads it: each item's strength and reason, a
    reason `leaks` flags withheld; a catalog item the model left out is missing.

    An item that needs the organization's own examples or lists is not the model's to
    judge: it is worth considering, and needs the organization's input, in its place
    among the findings."""
    checked = Checked(items={}, policies=[])
    for key in NEEDS_INPUT:
        checked.items[key] = ItemDecision(
            key=key,
            strength=MODEL_STRENGTH["consider"],
            reason=ORGANIZATION_ONLY_REASON,
        )
    for d in items:
        if d.name in NEEDS_INPUT:
            continue
        reason = _kept_reason(d.reason)
        checked.items[d.name] = ItemDecision(
            key=d.name,
            strength=MODEL_STRENGTH[d.strength],
            reason=reason,
            reason_dropped=not reason,
        )
    checked.missing = [key for key in keys if key not in checked.items]
    checked.policies = [
        PolicyDecision(d.name, MODEL_STRENGTH[d.strength], _kept_reason(d.reason))
        for d in policies
    ]
    return checked


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def understanding_summary(understanding: Mapping[str, Any]) -> str | None:
    """The profile's detail, the line the wizard shows first: the model's one-sentence
    `in_short`, or, when it gave none or `leaks` flags it, the first sentence of what
    the agent does (left out too when `leaks` flags it). The longer sentences go to
    the recommendation only."""
    short = " ".join(str(understanding.get("in_short") or "").split())
    if not short or leaks(short):
        does = " ".join(str(understanding.get("what_it_does") or "").split())
        short = _SENTENCE_END.split(does, maxsplit=1)[0] if does else ""
        if leaks(short):
            short = ""
    return short[:MAX_DETAIL_LENGTH] or None


ALREADY_IN_ARTHUR = "Already configured on this agent in Arthur."


def catalog_findings(
    traces: int,
    already: Mapping[str, int],
    checked: Checked,
    gaps: Mapping[str, str],
    notes: Mapping[str, str],
    caps: Mapping[str, int],
    keys: Sequence[str] = CATALOG_KEYS,
) -> list[Finding]:
    """A finding per catalog item, then each policy matched. `already` counts, per item
    the task's own rules already run, the traces it runs on."""
    findings = []
    for key in keys:
        decision = checked.items.get(key)
        if decision is None:
            continue  # listed in skipped
        has = already.get(key, 0)
        gap = gaps.get(key)
        strength = 0 if has or gap else decision.strength
        strength = min(strength, caps.get(key, strength))
        if gap:
            # Whatever the model said, Create could not wire it: it says so instead.
            title = f"{LABELS[key]}: unavailable: {gap}"
        elif has:
            # The count stays in values; titles never state how many traces were read.
            title = f"{LABELS[key]}: already in place"
        else:
            title = f"{LABELS[key]}: {STRENGTH_WORDS[strength]}"
            if strength and key in NEEDS_INPUT:
                title += ", needs your input"
        values = {
            "traces_in_sample": float(traces),
            "fired": 1.0 if strength else 0.0,
            "strength": float(strength),
        }
        if has:
            values["traces_matched"] = float(has)
        if key in NEEDS_INPUT:
            values["needs_input"] = 1.0
        if decision.reason_dropped:
            values["reason_withheld"] = 1.0
        if gap:
            values["unavailable"] = 1.0
            detail = gap
        elif has:
            detail = ALREADY_IN_ARTHUR
        else:
            detail = shown(decision.reason)
        note = None if gap or has else notes.get(key)
        if note and detail:
            # Kept within the detail's length: the note is cut before the reason is.
            room = MAX_DETAIL_LENGTH - len(detail) - 3
            detail = f"{detail} ({note[: max(room, 0)]})" if room > 20 else detail
        elif note:
            # With the reason withheld, the note is still worth saying.
            detail = note
        findings.append(
            Finding(
                kind=key,
                title=title[:MAX_TITLE_LENGTH],
                detail=detail[:MAX_DETAIL_LENGTH] or None,
                basis="window",
                values=values,
            ),
        )
    for p in checked.policies:
        values = {"strength": float(p.strength), "fired": 1.0 if p.strength else 0.0}
        if not p.reason:
            values["reason_withheld"] = 1.0
        findings.append(
            Finding(
                kind=f"policy.match.{p.alias}",
                title=f"Your policy {p.alias}: {STRENGTH_WORDS[p.strength]}"[
                    :MAX_TITLE_LENGTH
                ],
                detail=shown(p.reason)[:MAX_DETAIL_LENGTH] or None,
                basis="window",
                values=values,
            ),
        )
    return findings
