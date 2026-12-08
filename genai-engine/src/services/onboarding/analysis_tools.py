"""The tools a model explores one task's traces with (`internal_agent.internal_tools`): list the traces
it has not seen, open some of them, and look at what one tool was given and returned.

Traces are named by number, their place in the order the trace list gave them (newest
first), not by id: a number is short, means the same in every result, and is what the
first look shows.

Every result is cut to a size, and how many traces a run may open is capped: the cap
is said in the results, so the model can plan within it.
"""

from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, Field

from services.internal_agent.internal_tools import (
    InternalTool,
    InternalToolFailed,
    InternalToolSet,
)
from services.onboarding.outline import (
    PICKED_HOW,
    TRACE_CHARS,
    Tallies,
    _tool_io,
    choose,
    error_text,
    failed,
    one_line,
    outline,
    tool_names,
)
from services.onboarding.read import Get, read_whole_trace

# The most traces the tools open in one run.
MAX_OPENED = 30
# The most traces one `traces_open` call opens.
OPEN_AT_ONCE = 8
# A trace opened in full: more of its steps than an outline keeps.
FULL_TRACE_CHARS = 4_000
# The most traces one `traces_list` call lists, and the most it lists by default.
MAX_LISTED = 30
DEFAULT_LISTED = 15
# What one tool call was given, and what it returned, in `traces_tool_calls`.
CALL_CHARS = 800
MAX_CALLS_SHOWN = 5
# The most traces `traces_tool_calls` reads to find its calls.
CALLS_TRACES_READ = 6
# The picked traces a run starts with already open; the rest are listed.
OPEN_FIRST = 3


class TracesList(BaseModel):
    uses_tool: str = Field(
        default="",
        description="Only traces that called this tool, named as under TOOLS SEEN. "
        "Leave empty for any.",
    )
    failed_only: bool = Field(
        default=False,
        description="Only traces with a failed step.",
    )
    limit: int = Field(
        default=DEFAULT_LISTED,
        description=f"How many to list, at most {MAX_LISTED}.",
    )


class TracesOpen(BaseModel):
    trace_numbers: list[int] = Field(
        description=f"The numbers of the traces to open, at most {OPEN_AT_ONCE} in "
        "one call, as the index or traces_list gives them.",
    )
    detail: Literal["outline", "full"] = Field(
        default="outline",
        description="outline: the ask, the answer and the main steps, short. full: "
        "more of the steps of a trace; costs about three times as much to read.",
    )


class TracesToolCalls(BaseModel):
    tool_name: str = Field(
        description="The tool, named as under TOOLS SEEN.",
    )
    failed_only: bool = Field(
        default=False,
        description="Only calls that failed.",
    )
    limit: int = Field(
        default=3,
        description=f"How many calls to show, at most {MAX_CALLS_SHOWN}.",
    )


class TraceExplorer:
    """One run's view of a task's traces: which were shown, and how many more the
    tools may open."""

    def __init__(
        self,
        tallies: Tallies,
        get: Get,
        whole: Mapping[str, Sequence[Mapping[str, Any]]],
        reasons: Mapping[str, str],
        max_opened: int = MAX_OPENED,
    ) -> None:
        self.tallies = tallies
        self.get = get
        self.number = {trace_id: i + 1 for i, trace_id in enumerate(tallies.order)}
        self.trace_id = {number: trace_id for trace_id, number in self.number.items()}
        # The traces read whole so far, by id: the picked ones, then any opened.
        self._whole: dict[str, Sequence[Mapping[str, Any]]] = dict(whole)
        self.reasons = dict(reasons)
        self.shown: list[str] = []
        self.max_opened = max_opened
        self.opened = 0

    @property
    def left(self) -> int:
        """How many more traces the tools may open."""
        return self.max_opened - self.opened

    def spans(self, trace_id: str) -> Sequence[Mapping[str, Any]]:
        if trace_id not in self._whole:
            self._whole[trace_id] = read_whole_trace(self.get, trace_id)
        return self._whole[trace_id]

    def _unseen(self) -> list[str]:
        t = self.tallies
        empty = t.empty_traces if len(t.empty_traces) < t.traces else set()
        return [i for i in t.order if i not in self.shown and i not in empty]

    def _line(self, trace_id: str, why: str) -> str:
        t = self.tallies
        tools = ", ".join(sorted(t.tools_of.get(trace_id, ()))) or "none"
        errors = t.errors_of.get(trace_id) or []
        return (
            f"trace {self.number[trace_id]}: {t.steps_of[trace_id]} steps; "
            f"tools: {tools}; "
            + (
                f"FAILED: {one_line(errors[0], 100) if errors else 'a step failed'}; "
                if trace_id in t.failing_traces
                else ""
            )
            + f"asks: {one_line(t.ask_of.get(trace_id, ''), 100) or '(not recorded)'}"
            + f"; why listed here: {why}"
        )

    def index(self, open_first: int = OPEN_FIRST) -> str:
        """What the model starts from: the first picked traces already open, as
        outlines, and the other picked traces one line each, to choose from. The ones
        opened here do not count against what the tools may open."""
        t = self.tallies
        picked = [i for i in self._whole if i in self.number]
        opened, listed = picked[:open_first], picked[open_first:]
        self.shown += [i for i in opened if i not in self.shown]
        outlines = [
            outline(self.number[i], self._whole[i], self.reasons.get(i, ""))
            for i in opened
        ]
        lines = [self._line(i, self.reasons.get(i, "")) for i in listed]
        return (
            f"{len(picked)} of {t.traces} traces, {PICKED_HOW} "
            f"({len(t.tool_sets)} different sets of tools exist).\n\n"
            f"OPEN ALREADY ({len(opened)}):\n\n"
            + "\n\n".join(outlines)
            + f"\n\nNOT OPEN ({len(lines)}), one line each. traces_open opens any of "
            f"them, up to {self.left} traces in this run; traces_list lists the "
            "traces not shown here:\n" + "\n".join(lines)
        )

    def _known_tool(self, name: str) -> None:
        if name not in self.tallies.tools:
            names = ", ".join(n for n, _ in self.tallies.ranked_tools[:40])
            raise InternalToolFailed(
                f"No tool named {name} was seen in this agent's traces. "
                + (f"The tools seen are: {names}." if names else "No tool was seen."),
            )

    def list_traces(self, given: TracesList) -> str:
        t = self.tallies
        if given.uses_tool:
            self._known_tool(given.uses_tool)
        # Ranked as the first look was picked: what adds most comes first.
        ranked = choose(t, len(t.order), self.shown)
        matches = [
            (trace_id, why)
            for trace_id, why in ranked
            if (not given.uses_tool or given.uses_tool in t.tools_of.get(trace_id, ()))
            and (not given.failed_only or trace_id in t.failing_traces)
        ]
        if not matches:
            return (
                "No trace that is not shown yet matches. "
                f"{len(self._unseen())} traces are not shown yet in all."
            )
        limit = max(1, min(given.limit, MAX_LISTED))
        lines = [self._line(trace_id, why) for trace_id, why in matches[:limit]]
        return (
            f"{len(matches)} traces match and are not shown yet; the first "
            f"{len(lines)}, the ones that add most first. You can open "
            f"{self.left} more traces in this run.\n" + "\n".join(lines)
        )

    def open_traces(self, given: TracesOpen) -> str:
        numbers = list(dict.fromkeys(given.trace_numbers))
        if not numbers:
            raise InternalToolFailed(
                "traces_open needs at least one trace number, for example "
                '{"trace_numbers": [12, 31]}.',
            )
        limit = FULL_TRACE_CHARS if given.detail == "full" else TRACE_CHARS
        parts: list[str] = []
        for number in numbers[:OPEN_AT_ONCE]:
            trace_id = self.trace_id.get(number)
            if trace_id is None:
                parts.append(
                    f"TRACE {number}: there is no such trace. The numbers run from "
                    f"1 to {len(self.number)}; traces_list gives the ones not shown.",
                )
                continue
            if trace_id not in self.shown:
                if self.left <= 0:
                    parts.append(
                        f"TRACE {number}: not opened. This run has opened all "
                        f"{self.max_opened} traces it may; answer from what you have.",
                    )
                    continue
                self.opened += 1
                self.shown.append(trace_id)
            parts.append(
                outline(
                    number,
                    self.spans(trace_id),
                    self.reasons.get(trace_id, ""),
                    limit,
                ),
            )
        if len(numbers) > OPEN_AT_ONCE:
            parts.append(
                f"(only the first {OPEN_AT_ONCE} were opened: call traces_open again "
                f"for {', '.join(str(n) for n in numbers[OPEN_AT_ONCE:])})",
            )
        parts.append(f"(you can open {self.left} more traces in this run)")
        return "\n\n".join(parts)

    def tool_calls(self, given: TracesToolCalls) -> str:
        t = self.tallies
        self._known_tool(given.tool_name)
        limit = max(1, min(given.limit, MAX_CALLS_SHOWN))
        using = [i for i in t.order if given.tool_name in t.tools_of.get(i, ())]
        # The traces already read first, then failing ones when failures are asked.
        using.sort(
            key=lambda i: (
                i not in self._whole,
                given.failed_only and i not in t.failing_traces,
            ),
        )
        shown: list[str] = []
        for trace_id in using[:CALLS_TRACES_READ]:
            spans = self.spans(trace_id)
            names = tool_names(spans)
            for i, span in enumerate(spans):
                key = str(span.get("span_id") or f"#{i}")
                if names.get(key) != given.tool_name:
                    continue
                broke = failed(span)
                if given.failed_only and not broke:
                    continue
                was_given, returned = _tool_io(span)
                shown.append(
                    f"trace {self.number[trace_id]}: {given.tool_name} "
                    f"{'FAILED' if broke else 'ok'}\n"
                    f"  given: {one_line(was_given, CALL_CHARS)}\n"
                    f"  returned: {one_line(returned, CALL_CHARS)}"
                    + (f"\n  error: {error_text(span)}" if broke else ""),
                )
                if len(shown) >= limit:
                    break
            if len(shown) >= limit:
                break
        tool = t.tools[given.tool_name]
        head = (
            f"{given.tool_name}: {tool.calls} calls in all, {tool.failed} failed; "
            f"used in {len(using)} traces."
        )
        if not shown:
            return (
                f"{head} No {'failed ' if given.failed_only else ''}call was found in "
                f"the {min(len(using), CALLS_TRACES_READ)} traces looked at. "
                "traces_list with uses_tool lists the traces that call it."
            )
        return head + "\n" + "\n".join(shown)

    def tools(self) -> InternalToolSet:
        return InternalToolSet(
            [
                InternalTool(
                    name="traces_list",
                    description=(
                        "List traces of this agent that you have not been shown, "
                        "one line each: its number, how many steps it has, the tools "
                        "it called, why it failed if it did, and how its request "
                        "starts. Use it to find which traces are worth opening, "
                        "filtered to one tool or to failures when that is what you "
                        "are unsure about. It shows no trace content: open the ones "
                        "you choose with traces_open."
                    ),
                    arguments=TracesList,
                    run=self.list_traces,
                ),
                InternalTool(
                    name="traces_open",
                    description=(
                        "Open traces by number and read each one: what was asked, "
                        "what was answered, why steps failed, and the steps in "
                        "between. A few traces are open when you start; this is "
                        "how you read any other. Ask for all the traces you want in one "
                        f"call, at most {OPEN_AT_ONCE}; a run can open a limited "
                        "number, and each result says how many are left. Opening a "
                        "trace already shown again with detail full does not count."
                    ),
                    arguments=TracesOpen,
                    run=self.open_traces,
                ),
                InternalTool(
                    name="traces_tool_calls",
                    description=(
                        "Show real calls of one of the agent's tools: what the tool "
                        "was given and what it returned, at much greater length than "
                        "an outline keeps. Use it when a tool's name does not say "
                        "what it returns, to tell whether it returns text written "
                        "outside the organization, text the answers restate, or only "
                        "fields from the organization's own records. It does not "
                        "show the rest of the trace: use traces_open for that."
                    ),
                    arguments=TracesToolCalls,
                    run=self.tool_calls,
                ),
            ],
        )
