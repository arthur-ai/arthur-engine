"""Turns an agent's recent traces into the text the three-step onboarding analysis
sends: counts, a table of the tools seen, and a short outline of a few traces.

- `tally` counts the light span rows in plain Python: span kinds, each tool's calls,
  failures, median duration and one example, traces with a failed step, traces with no
  tool, sessions and users.
- `choose` chooses the traces to outline: a greedy cover of the tools,
  then traces that differ by error, agents, entry point, length and session, each
  with why it was picked. `more_to_show` goes on from there for the follow-up, only
  when that would show something new.
- `read_declared` takes from the whole picked traces what the agent says about itself:
  system prompts, tool descriptions, model names.
- `outline` writes one trace as an ask, an answer and at most MAX_STEPS steps, in
  about TRACE_CHARS; `fit_outlines` keeps as many outlines as TRACES_CHARS holds.
- `understand_blanks`, `more_traces_text` and `recommend_blanks` assemble the values
  the saved prompts' blanks take.

Standard library only; `read` does the reading.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Iterable, Mapping, Optional, Sequence

from services.onboarding.read import ERROR_CHARS, plain_text
from services.onboarding.result import RULE_KEYS

PICKED_TRACES = 20
MORE_TRACES = 20
# The picking tags that say a trace shows something the traces shown before did not.
NEW_TAGS = ("tools+", "error", "agents", "entry")
# How many tools the follow-up's recap of the first input names.
MAX_RECAP_TOOLS = 60
MAX_STEPS = 20
# The input's budget: one trace's outline, all the outlines of one prompt together
# (fewer traces are shown rather than each cut further), and the tool table.
TRACE_CHARS = 1_200
TRACES_CHARS = 24_000
TOOLS_CHARS = 6_000
STEP_CHARS = 120
ASK_CHARS = 300
# How much of a retrieval step's first document an outline shows.
DOCUMENT_CHARS = 120
# Tools past the most-called MAX_TOOL_LINES are listed by name and count only.
MAX_TOOL_LINES = 25
MAX_SYSTEM_PROMPTS = 2
SYSTEM_PROMPT_CHARS = 600
MAX_TOOL_DESCRIPTIONS = 60
TOOL_DESCRIPTION_CHARS = 160
MAX_MODELS = 3
MAX_AGENT_NAMES = 10
MAX_AGENT_DESCRIPTIONS = 10
AGENT_DESCRIPTION_CHARS = 300
# How much of a trace's first ask tells two asks apart when picking.
ASK_KEY_CHARS = 120
# Kinds of step whose presence alone says something about the agent.
NOTED_KINDS = ("RETRIEVER", "EMBEDDING", "RERANKER")
# Kinds of step that check the agent's traffic: checks it already runs, never tools.
CHECK_KINDS = ("GUARDRAIL", "EVALUATOR")
# Kinds that are never a tool step, whatever their attributes name.
NOT_TOOL_KINDS = ("LLM", "AGENT", "RETRIEVER", "EMBEDDING", "RERANKER", *CHECK_KINDS)
MAX_CHECK_NAMES = 10
# What the checks already in place say they check: at most this many names.
MAX_CHECKED_NAMES = 20
# A step of another kind whose name says it is a guard or a rail: a check the agent
# already runs, recorded as a chain or an agent.
_GUARD_NAME = re.compile(r"guard|(?:^|[^a-z])rails?(?:[^a-z]|$)", re.I)
# The attributes in which a check names what it checks: its validators, its rails, the
# validator that failed.
_CHECKED_KEYS = ("validators", "validator", "failed_validator", "rails", "rail")
# The most common distinct error messages the activity lists, and an outline shows.
MAX_ERRORS = 3
NO_KIND = "(none)"

# A tool that hands the work to another agent (`handoff to Billing`, `transfer_to_x`,
# `delegate_task_to_member`): routing, listed apart and never counted as a tool.
_ROUTING = re.compile(
    r"^(?:handoff|hand_off|transfer)[ _]to(?:[ _]|$)|^delegate[ _]", re.I
)
# Span names that say they are a tool call and wrap the tool's name: `execute_tool x`,
# `tool: 'x'`, `tool_call x`. A span of any kind but a model, agent or check kind named
# so is a tool step.
_MARKED = (
    re.compile(r"^execute_tool\s+(.+)$"),
    re.compile(r"""^tool:\s*['"]?([^'"]+?)['"]?$"""),
    re.compile(r"^tool_call\s+(.+)$"),
)
# Span names that wrap a tool's name only when the span is already a tool step: `x.run`.
_WRAPPED = (*_MARKED, re.compile(r"^(.+)\.run$"))

# Catalog items only the organization can set up, from its own examples or lists:
# whether one fits is not something traces show, so the model is not asked about them.
ORGANIZATION_ONLY = ("guardrail.sensitive_data", "guardrail.keyword_regex")
ORGANIZATION_ONLY_REASON = (
    "Only your organization can set this up: it needs your own examples or lists of "
    "what to flag."
)

# Arthur's catalog, by the keys the analysis reports findings under, without the items
# only the organization can set up.
CATALOG_TEXT = """Guardrails, which check each model input or output as it happens:
- guardrail.prompt_injection: flags text that tries to take over the agent's instructions.
- guardrail.pii: flags personal data such as names, email addresses, phone numbers and card numbers.
- guardrail.hallucination: flags claims in a response that its context does not support.
- guardrail.toxicity: flags toxic or abusive text.
Evals, which score traces after they finish:
- eval.goal_accuracy: whether the agent reached the user's goal.
- eval.tool_selection: whether the agent chose the right tool with the right arguments.
- eval.groundedness: whether the response stays true to the retrieved context.
- eval.response_relevance: whether the response answers what was asked."""

STRENGTHS = ("recommended", "consider", "not_needed")

# Said instead of a description when the traces record nothing to read.
NOT_ENOUGH_ACTIVITY = (
    "Not enough recorded activity to tell: the traces read hold no request, answer, "
    "tool or instructions."
)

# Said when the first answer is not sure and no trace not shown yet adds a tool, an
# error, an agent path or an entry point: no follow-up runs, and that is said plainly.
NO_FURTHER_TRACES = "Not sure, and no further traces would help."

UNDERSTANDING_FIELDS = (
    ("what_it_does", "What it does"),
    ("who_uses_it", "Who uses it"),
    ("data_it_touches", "Data it touches"),
    ("what_it_can_change", "What it can change"),
)
# Two more sentences the model decides, for the recommendation to reason from; an
# older answer may not have them.
REASONING_FIELDS = (
    ("outside_content", "Text from outside the organization"),
    ("how_it_answers", "How it answers"),
)


def one_line(value: Any, chars: int) -> str:
    """`value` on one line, non-text content replaced, at most `chars` long."""
    return " ".join(plain_text(value).split())[:chars]


def failed(span: Mapping[str, Any]) -> bool:
    return "error" in str(span.get("status_code") or "").lower()


# A tool's output that says it failed: `{"error": ...}`, `"isError": true`.
_ERROR_OUTPUT = re.compile(
    r'^\s*\{\s*"error"\s*:(?!\s*(?:null|false|""|\{\s*\}|\[\s*\]))'
    r'|"(?:isError|is_error)"\s*:\s*true',
)


def marks_error(output: Any) -> bool:
    """Whether a tool's output says the call failed, though its step's status may not:
    an object with a non-empty `error`, or `isError: true` (an MCP result)."""
    if isinstance(output, dict):
        return bool(output.get("error")) or output.get("isError") is True
    return bool(_ERROR_OUTPUT.search(str(output or "")[:2000]))


def unwrapped(span_name: Any) -> str:
    """A span name with a known wrapper around a tool's name taken off."""
    name = str(span_name or "").strip()
    for wrapper in _WRAPPED:
        match = wrapper.match(name)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return name


def marked_tool(span_name: Any) -> str:
    """The tool a span name says it calls (`tool_call x`), or "" when it says none."""
    name = str(span_name or "").strip()
    for wrapper in _MARKED:
        match = wrapper.match(name)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return ""


def routing(tool: str) -> bool:
    """Whether a tool hands the work to another agent rather than doing it."""
    return bool(_ROUTING.match(tool))


def _named(*values: Any) -> str:
    """The first value that is a non-empty name."""
    return next((v.strip() for v in values if isinstance(v, str) and v.strip()), "")


def row_tool(row: Mapping[str, Any]) -> Optional[str]:
    """The tool a light span row ran, or None when it ran none: the engine's resolved
    `tool_name`, else the span name with its wrapper taken off. A span of a kind that
    is never a tool is not one, whatever it names; a span of another kind, or of none,
    is one when the engine names its tool or its name says it calls one
    (`tool:get_order`, `tool_call findOrder`)."""
    kind = row.get("span_kind") or ""
    named = _named(row.get("tool_name"))
    if kind in NOT_TOOL_KINDS:
        return None
    if kind != "TOOL":
        return named or marked_tool(row.get("span_name")) or None
    return named or unwrapped(row.get("span_name")) or None


# ---------------------------------------------------------------- tallies


@dataclass
class ToolTally:
    calls: int = 0
    failed: int = 0
    durations: list[float] = field(default_factory=list)
    # The first call seen with an input: (input, output), each cut to STEP_CHARS.
    example: Optional[tuple[str, str]] = None

    @property
    def median_ms(self) -> Optional[float]:
        return median(self.durations) if self.durations else None


@dataclass
class Tallies:
    traces: int = 0
    spans: int = 0
    kinds: Counter[str] = field(default_factory=Counter)
    tools: dict[str, ToolTally] = field(default_factory=dict)
    sessions: int = 0
    users: int = 0
    # Sessions with more than one trace: a conversation, not a single request.
    returning_sessions: int = 0
    tokens: int = 0
    cost: float = 0.0
    agent_names: Counter[str] = field(default_factory=Counter)
    failing_traces: set[str] = field(default_factory=set)
    no_tool_traces: int = 0
    # The traces that use each distinct set of tool names, in the order read.
    tool_sets: dict[tuple[str, ...], list[str]] = field(default_factory=dict)
    # Each trace's tools, routing left out.
    tools_of: dict[str, set[str]] = field(default_factory=dict)
    # Tools that hand the work to another agent, with their calls.
    handoffs: Counter[str] = field(default_factory=Counter)
    # Guardrail and evaluator steps, by (name, kind): checks the agent already runs.
    checks: Counter[tuple[str, str]] = field(default_factory=Counter)
    # Steps of other kinds whose name says they are a guard or a rail, by (name, kind).
    guard_steps: Counter[tuple[str, str]] = field(default_factory=Counter)
    # Per trace, in the order the trace list gave them (newest first): its session,
    # its agents in start order, its root span's name and its number of steps.
    order: list[str] = field(default_factory=list)
    session_of: dict[str, str] = field(default_factory=dict)
    agents_path: dict[str, tuple[str, ...]] = field(default_factory=dict)
    root_name: dict[str, str] = field(default_factory=dict)
    steps_of: Counter[str] = field(default_factory=Counter)
    # Which window the traces came from, as `read.window_line` says it.
    window: str = ""
    # Traces whose span rows carry no input, no output and no tool: nothing to outline.
    empty_traces: set[str] = field(default_factory=set)
    # Why steps failed, as each recorded it, cut to ERROR_CHARS: over every span, and
    # the distinct ones of each trace.
    errors: Counter[str] = field(default_factory=Counter)
    errors_of: dict[str, list[str]] = field(default_factory=dict)
    # Each trace's first ask, as its root span's input starts, for telling traces apart.
    ask_of: dict[str, str] = field(default_factory=dict)

    @property
    def tool_calls(self) -> int:
        return sum(t.calls for t in self.tools.values())

    @property
    def ranked_tools(self) -> list[tuple[str, ToolTally]]:
        """The tools, most called first, then by name."""
        return sorted(self.tools.items(), key=lambda kv: (-kv[1].calls, kv[0]))


def tally(
    traces: Sequence[Mapping[str, Any]],
    spans: Iterable[Mapping[str, Any]],
) -> Tallies:
    """Counts over the trace list rows and their trimmed span rows."""
    t = Tallies(traces=len(traces))
    per_session: Counter[str] = Counter()
    users: set[str] = set()
    for trace in traces:
        if trace.get("session_id"):
            per_session[str(trace["session_id"])] += 1
        if trace.get("user_id"):
            users.add(str(trace["user_id"]))
        t.tokens += int(trace.get("total_token_count") or 0)
        t.cost += float(trace.get("total_token_cost") or 0.0)
    t.sessions = len(per_session)
    t.returning_sessions = sum(1 for n in per_session.values() if n > 1)
    t.users = len(users)

    tools_of: dict[str, set[str]] = {str(tr["trace_id"]): set() for tr in traces}
    t.order = list(tools_of)
    t.session_of = {
        str(tr["trace_id"]): str(tr["session_id"])
        for tr in traces
        if tr.get("session_id")
    }
    with_content: set[str] = set()
    spans = list(spans)
    span_ids: dict[str, set[Any]] = {}
    for s in spans:
        span_ids.setdefault(str(s.get("trace_id")), set()).add(s.get("span_id"))
    roots: dict[str, tuple[str, str, str]] = {}
    agents: dict[str, list[tuple[str, str]]] = {}
    # A tool step inside another tool step is the same call recorded twice (the
    # client and the server side of an MCP call, a wrapper and the function it runs):
    # only the outer one is counted.
    tool_ids = {
        (str(s.get("trace_id")), s.get("span_id"))
        for s in spans
        if s.get("span_id") and row_tool(s)
    }
    for s in spans:
        t.spans += 1
        trace_id = str(s.get("trace_id"))
        t.steps_of[trace_id] += 1
        start = str(s.get("start_time") or "")
        parent = s.get("parent_span_id")
        if (not parent or parent not in span_ids[trace_id]) and (
            trace_id not in roots or start < roots[trace_id][0]
        ):
            roots[trace_id] = (
                start,
                str(s.get("span_name") or ""),
                str(s.get("input_content") or ""),
            )
        if (s.get("span_kind") or "") == "AGENT" and s.get("span_name"):
            agents.setdefault(trace_id, []).append((start, str(s["span_name"])))
        if s.get("input_content") or s.get("output_content") or row_tool(s):
            with_content.add(str(s.get("trace_id")))
        kind = s.get("span_kind") or NO_KIND
        t.kinds[kind] += 1
        trace_id = str(s.get("trace_id"))
        name = str(s.get("span_name") or "")
        if failed(s):
            t.failing_traces.add(trace_id)
            message = one_line(s.get("status_message"), ERROR_CHARS)
            if message:
                t.errors[message] += 1
                seen = t.errors_of.setdefault(trace_id, [])
                if message not in seen:
                    seen.append(message)
        if kind == "AGENT" and name:
            t.agent_names[name] += 1
        if kind in CHECK_KINDS:
            t.checks[(name, kind)] += 1
        elif guard_step(s):
            t.guard_steps[(name, kind)] += 1
        name = row_tool(s) or ""
        if not name or (trace_id, parent) in tool_ids:
            continue
        if routing(name):
            t.handoffs[name] += 1
            continue
        tools_of.setdefault(trace_id, set()).add(name)
        tool = t.tools.setdefault(name, ToolTally())
        tool.calls += 1
        # Failed by its status, or by an output that says so.
        tool_failed = failed(s) or marks_error(s.get("output_content"))
        tool.failed += tool_failed
        if tool_failed:
            t.failing_traces.add(trace_id)
        if isinstance(s.get("duration_ms"), (int, float)):
            tool.durations.append(float(s["duration_ms"]))
        if tool.example is None and s.get("input_content"):
            tool.example = (
                one_line(s.get("input_content"), STEP_CHARS),
                one_line(s.get("output_content"), STEP_CHARS),
            )
    for trace_id, names in tools_of.items():
        t.tool_sets.setdefault(tuple(sorted(names)), []).append(trace_id)
        t.no_tool_traces += not names
    t.tools_of = tools_of
    t.empty_traces = set(tools_of) - with_content
    t.root_name = {i: name for i, (_, name, _) in roots.items()}
    t.ask_of = {i: key for i, (_, _, given) in roots.items() if (key := ask_key(given))}
    for trace_id, named in agents.items():
        path: list[str] = []
        for _, name in sorted(named):
            if not path or path[-1] != name:
                path.append(name)
        t.agents_path[trace_id] = tuple(path)
    return t


def guard_step(row: Mapping[str, Any]) -> bool:
    """Whether a span of no check kind is a guard or a rail by its name: not a model
    call and not a tool."""
    kind = row.get("span_kind") or ""
    return bool(
        kind not in (*CHECK_KINDS, "LLM")
        and _GUARD_NAME.search(str(row.get("span_name") or ""))
        and not row_tool(row)
    )


def ask_key(given: Any) -> str:
    """An ask as a key that tells it apart from other asks: its text, lower case, its
    spaces squeezed, cut to ASK_KEY_CHARS; "" when there is none."""
    text = _usable(unwrapped_text(given)) if given else ""
    return " ".join(text.lower().split())[:ASK_KEY_CHARS]


def activity_text(t: Tallies) -> str:
    """The counts, a line each. No trace content."""
    lines = [t.window] if t.window else []
    lines += [
        f"{t.traces} traces, {t.spans} steps, {t.sessions} sessions "
        f"({t.returning_sessions} with more than one trace), {t.users} users",
        "kinds of step: "
        + (", ".join(f"{k} {n}" for k, n in t.kinds.most_common()) or "none"),
        f"traces with a failed step: {len(t.failing_traces)} of {t.traces}",
        f"traces that use no tool: {t.no_tool_traces} of {t.traces}",
    ]
    if t.empty_traces:
        lines.append(
            f"traces with no content at all: {len(t.empty_traces)} of {t.traces}",
        )
    if t.agent_names:
        names = [name for name, _ in t.agent_names.most_common(MAX_AGENT_NAMES)]
        lines.append("agent names: " + ", ".join(names))
    if t.errors:
        lines.append(
            "most common errors: "
            + "; ".join(
                f'"{message}" ({n})' for message, n in t.errors.most_common(MAX_ERRORS)
            ),
        )
    if t.handoffs:
        lines.append(
            "hands work to: "
            + ", ".join(f"{name} {n}" for name, n in t.handoffs.most_common()),
        )
    if t.checks:
        lines.append(
            "checks the agent already runs: "
            + ", ".join(
                f"{name} ({kind.lower()}, {n} steps)"
                for (name, kind), n in t.checks.most_common(MAX_CHECK_NAMES)
            ),
        )
    noted = [k.lower() for k in NOTED_KINDS if t.kinds.get(k)]
    lines.append("also seen: " + (", ".join(f"{k} steps" for k in noted) or "nothing"))
    if t.tokens or t.cost:
        lines.append(f"tokens: {t.tokens}, cost: {t.cost:.2f}")
    return "\n".join(lines)


def tools_text(t: Tallies) -> str:
    """The tool table: a full line for each of the MAX_TOOL_LINES most-called tools,
    then names and counts only."""
    handoffs = (
        "hands work to: "
        + ", ".join(f"{name} {n}" for name, n in t.handoffs.most_common())
        if t.handoffs
        else ""
    )
    if not t.tools:
        return "\n".join(filter(None, ["(no tool calls seen)", handoffs]))
    ranked = t.ranked_tools
    lines = [f"{len(ranked)} tools, {t.tool_calls} calls"]
    # Half the budget at most for full lines, so the rest can still be named.
    room = TOOLS_CHARS // 2 - len(handoffs)
    full = 0
    for name, tool in ranked[:MAX_TOOL_LINES]:
        line = f"  {name}  {tool.calls} calls, {tool.failed} failed"
        if tool.median_ms is not None:
            line += f", median {tool.median_ms:.0f} ms"
        if tool.example:
            line += f"  in: {tool.example[0]}  out: {tool.example[1]}"
        if full and sum(len(x) + 1 for x in lines) + len(line) > room:
            break
        lines.append(line)
        full += 1
    rest = ranked[full:]
    if rest:
        room = TOOLS_CHARS - sum(len(x) + 1 for x in lines) - len(handoffs) - 40
        named: list[str] = []
        for name, tool in rest:
            if sum(len(x) + 2 for x in named) + len(name) + 8 > room:
                break
            named.append(f"{name} {tool.calls}")
        left = len(rest) - len(named)
        lines.append(
            f"  and {len(rest)} more: "
            + ", ".join(named)
            + (f", and {left} more not named" if left else ""),
        )
    if handoffs:
        lines.append(handoffs)
    return "\n".join(lines)


# ---------------------------------------------------------------- picking


def choose(
    t: Tallies,
    n: int = PICKED_TRACES,
    already: Iterable[str] = (),
) -> list[tuple[str, str]]:
    """At most `n` traces to outline, none of `already`, each with why it was picked:

    - `tools+k`: greedy cover of the tools, each next the trace that adds the most
      tools not shown yet (`already`'s count as shown), a failing then a newer trace
      first among equals;
    - then, while there is room: `error`, one failing trace per distinct error
      message, the most common first; `agents`, one per distinct path through the
      sub-agents; `entry`, one per distinct root span name; `longest` and
      `shortest`, by steps; `session`, one per session, sessions with several traces
      first; `newest`, the newest left, a trace whose first ask is not shown yet
      before one whose ask is.

    A trace with no content at all is never picked, unless every trace is one."""
    empty = t.empty_traces if len(t.empty_traces) < t.traces else set()
    taken = set(already)
    pool = [i for i in t.order if i not in empty]
    place = {trace_id: i for i, trace_id in enumerate(t.order)}
    picked: list[tuple[str, str]] = []

    def free() -> list[str]:
        return [i for i in pool if i not in taken]

    def take(trace_id: str, why: str) -> None:
        picked.append((trace_id, why))
        taken.add(trace_id)

    shown = set().union(*(t.tools_of.get(i, set()) for i in taken))
    while len(picked) < n and free():
        best = max(
            free(),
            key=lambda i: (
                len(t.tools_of.get(i, set()) - shown),
                i in t.failing_traces,
                -place[i],
            ),
        )
        gain = len(t.tools_of.get(best, set()) - shown)
        if not gain:
            break
        take(best, f"tools+{gain}")
        shown |= t.tools_of.get(best, set())

    def one_each(why: str, key: Any, candidates: list[str]) -> None:
        covered = {key(i) for i in taken}
        for trace_id in candidates:
            if len(picked) >= n:
                return
            k = key(trace_id)
            if trace_id in taken or not k or k in covered:
                continue
            take(trace_id, why)
            covered.add(k)

    # Failing traces, by their most common error first.
    rank = {m: i for i, (m, _) in enumerate(t.errors.most_common())}
    failing = sorted(
        (i for i in free() if i in t.failing_traces),
        key=lambda i: min(
            (rank.get(m, len(rank)) for m in t.errors_of.get(i, [])), default=len(rank)
        ),
    )
    covered_errors = {m for i in taken for m in t.errors_of.get(i, [])}
    for trace_id in failing:
        if len(picked) >= n:
            break
        messages = set(t.errors_of.get(trace_id, [])) or {"(no message)"}
        if messages - covered_errors:
            take(trace_id, "error")
            covered_errors |= messages
    one_each("agents", lambda i: t.agents_path.get(i), free())
    one_each("entry", lambda i: t.root_name.get(i), free())
    if free() and len(picked) < n:
        take(min(free(), key=lambda i: (-t.steps_of[i], place[i])), "longest")
    if free() and len(picked) < n:
        take(min(free(), key=lambda i: (t.steps_of[i], place[i])), "shortest")
    per_session = Counter(t.session_of.get(i) for i in t.order if t.session_of.get(i))
    one_each(
        "session",
        lambda i: t.session_of.get(i),
        sorted(free(), key=lambda i: (-per_session[t.session_of.get(i)], place[i])),
    )
    asked = {t.ask_of.get(i) for i in taken} - {None}
    for trace_id in free():
        if len(picked) >= n:
            break
        ask = t.ask_of.get(trace_id)
        if ask and ask not in asked:
            take(trace_id, "newest")
            asked.add(ask)
    for trace_id in free()[: max(n - len(picked), 0)]:
        take(trace_id, "newest")
    return picked


def more_to_show(
    t: Tallies,
    shown: Iterable[str],
    n: int = MORE_TRACES,
) -> list[tuple[str, str]]:
    """The traces for the follow-up, chosen as `choose` does after the `shown` ones;
    none when not one of them adds a tool, an error, a path through the agents or an
    entry point the shown traces do not have: more of the same would not help."""
    chosen = choose(t, n, shown)
    if not any(why.startswith(NEW_TAGS) for _, why in chosen):
        return []
    return chosen


# ---------------------------------------------------------------- whole traces


def _attributes(span: Mapping[str, Any]) -> dict[str, Any]:
    raw = span.get("raw_data")
    attributes = raw.get("attributes") if isinstance(raw, dict) else None
    return attributes if isinstance(attributes, dict) else {}


def _ending(data: Any, path: str) -> Any:
    """The first value whose dotted path ends with `path` (`spring.ai.tool.call.result`
    for `tool.call.result`), however the attributes nest; None when none does."""
    want = path.split(".")

    def walk(value: Any, keys: list[str]) -> Any:
        if not isinstance(value, dict):
            return value if keys[-len(want) :] == want else None
        for key, inner in value.items():
            found = walk(inner, keys + str(key).split("."))
            if found is not None:
                return found
        return None

    return walk(data, []) if isinstance(data, dict) else None


def _at(data: Any, path: str) -> Any:
    """The value at a dotted path, the attributes nested (`{"tool": {"name": x}}`),
    with the dots kept in their keys (`{"tool.name": x}`), or a mix; None when absent.
    """
    if not isinstance(data, dict):
        return None
    parts = path.split(".")
    for i in range(len(parts), 0, -1):
        key = ".".join(parts[:i])
        if key in data:
            if i == len(parts):
                return data[key]
            found = _at(data[key], ".".join(parts[i:]))
            if found is not None:
                return found
    return None


# OpenTelemetry GenAI operations, as the span kinds they stand for.
GEN_AI_KINDS = {
    "chat": "LLM",
    "text_completion": "LLM",
    "generate_content": "LLM",
    "execute_tool": "TOOL",
    "invoke_agent": "AGENT",
    "create_agent": "AGENT",
    "embeddings": "EMBEDDING",
    "retrieval": "RETRIEVER",
}


def kind_of(span: Mapping[str, Any]) -> str:
    """The span's kind; for a span recorded with OpenTelemetry GenAI attributes only,
    the kind its `gen_ai.operation.name` stands for; "" when neither says."""
    if span.get("span_kind"):
        return str(span["span_kind"])
    operation = _at(_attributes(span), "gen_ai.operation.name")
    return GEN_AI_KINDS.get(str(operation or "").strip().lower(), "")


def _loaded_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _gen_ai_messages(value: Any, role: str = "user") -> list[dict[str, Any]]:
    """OpenTelemetry GenAI messages (`{"role", "parts": [...]}`) in the shape the
    OpenInference ones have: text as `content`, a `tool_call` part as a tool call, a
    `tool_call_response` part as a `tool` message. A bare text (the older
    `gen_ai.prompt` and `gen_ai.completion`) is one message of `role`.

    A list of bare texts says nothing of who wrote each. Given (`role` user), the
    first of several is taken as the instructions and the next as the ask, the rest
    left out; returned (`role` assistant), they are one answer."""
    value = _loaded_json(value)
    if isinstance(value, str):
        return [{"role": role, "content": value}] if value.strip() else []
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        texts = [v for v in value if v.strip()]
        if not texts:
            return []
        if role != "user":
            return [{"role": role, "content": " ".join(texts)}]
        if len(value) == 1:
            return [{"role": "user", "content": texts[0]}]
        system = [{"role": "system", "content": value[0]}] if value[0].strip() else []
        return system + [
            {"role": "user", "content": v} for v in value[1:2] if v.strip()
        ]
    if isinstance(value, dict):
        value = [value]
    out: list[dict[str, Any]] = []
    for message in value if isinstance(value, list) else []:
        if not isinstance(message, dict):
            continue
        parts = message.get("parts")
        if not isinstance(parts, list):
            out.append({**message, "role": message.get("role") or role})
            continue
        texts, calls = [], []
        for part in parts:
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind == "text":
                texts.append(str(part.get("content") or ""))
            elif kind == "tool_call":
                arguments = part.get("arguments")
                calls.append(
                    {
                        "tool_call": {
                            "id": part.get("id") or "",
                            "function": {
                                "name": part.get("name") or "?",
                                "arguments": (
                                    arguments
                                    if isinstance(arguments, str)
                                    else json.dumps(arguments, default=str)
                                ),
                            },
                        },
                    },
                )
            elif kind == "tool_call_response":
                response = part.get("response", part.get("result"))
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": part.get("id") or "",
                        "content": (
                            response
                            if isinstance(response, str)
                            else json.dumps(response, default=str)
                        ),
                    },
                )
        if texts or calls:
            out.append(
                {
                    "role": message.get("role") or role,
                    "content": " ".join(texts),
                    "tool_calls": calls,
                },
            )
    return out


def _system_instructions(span: Mapping[str, Any]) -> list[dict[str, Any]]:
    value = _loaded_json(_at(_attributes(span), "gen_ai.system_instructions"))
    if isinstance(value, list):
        value = " ".join(
            str(p.get("content") or "") if isinstance(p, dict) else str(p)
            for p in value
        )
    text = str(value or "").strip()
    return [{"role": "system", "content": text}] if text else []


def _output_messages(span: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What a model call returned: OpenInference `llm.output_messages`, else the
    OpenTelemetry GenAI `gen_ai.output.messages`, else `gen_ai.completion`."""
    attributes = _attributes(span)
    return _messages(_at(attributes, "llm.output_messages")) or _gen_ai_messages(
        _at(attributes, "gen_ai.output.messages")
        or _at(attributes, "gen_ai.completion"),
        role="assistant",
    )


def _input_messages(span: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What a model call was given: OpenInference `llm.input_messages`, else the
    OpenTelemetry GenAI system instructions and `gen_ai.input.messages`, else
    `gen_ai.prompt`."""
    attributes = _attributes(span)
    return _messages(_at(attributes, "llm.input_messages")) or [
        *_system_instructions(span),
        *_gen_ai_messages(
            _at(attributes, "gen_ai.input.messages")
            or _at(attributes, "gen_ai.prompt"),
        ),
    ]


def _model(span: Mapping[str, Any]) -> str:
    attributes = _attributes(span)
    return _named(
        _at(attributes, "llm.model_name"),
        _at(attributes, "gen_ai.request.model"),
        _at(attributes, "gen_ai.response.model"),
    )


def _tool_io(span: Mapping[str, Any]) -> tuple[Any, Any]:
    """A tool step's input and output: the engine's fields, else the OpenTelemetry
    GenAI call arguments and result."""
    attributes = _attributes(span)
    return (
        span.get("input_content")
        or _at(attributes, "gen_ai.tool.call.arguments")
        or _ending(attributes, "tool.call.arguments"),
        span.get("output_content")
        or _at(attributes, "gen_ai.tool.call.result")
        or _ending(attributes, "tool.call.result"),
    )


def _key(span: Mapping[str, Any], i: int) -> str:
    return str(span.get("span_id") or f"#{i}")


def tool_names(spans: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """The tool each tool step of a whole trace ran, by span id, in start order: its
    `tool.name`, else its `gen_ai.tool.name` or a tool definition's name, else the name
    in the tool call of the model call before it (matched by call id, else in order),
    else its span name with any wrapper taken off. A span of no tool kind is a tool
    step when it names its tool or its name says it calls one. Guardrail and evaluator
    steps are not tools, and a tool step inside another is that one's call, not a
    second."""
    names: dict[str, str] = {}
    pending: list[tuple[str, str, str]] = []
    for i, s in enumerate(spans):
        kind = kind_of(s)
        if kind == "LLM":
            pending = [c for m in _output_messages(s) for c in _tool_calls(m)]
            continue
        attributes = _attributes(s)
        own = _named(
            _at(attributes, "tool.name"),
            _at(attributes, "gen_ai.tool.name"),
            _ending(attributes, "tool.definition.name"),
        )
        marked = marked_tool(s.get("span_name"))
        if kind in NOT_TOOL_KINDS or (kind != "TOOL" and not own and not marked):
            continue
        call_id = str(
            _at(attributes, "tool_call.id")
            or _at(attributes, "gen_ai.tool.call.id")
            or ""
        )
        call = next((c for c in pending if call_id and c[0] == call_id), None)
        call = call or (pending[0] if pending else None)
        if call is not None:
            pending.remove(call)
        called = call[1] if call is not None and call[1] != "?" else ""
        names[_key(s, i)] = own or called or unwrapped(s.get("span_name"))
    tool_ids = {
        s.get("span_id")
        for i, s in enumerate(spans)
        if s.get("span_id") and _key(s, i) in names
    }
    return {
        _key(s, i): names[_key(s, i)]
        for i, s in enumerate(spans)
        if _key(s, i) in names and s.get("parent_span_id") not in tool_ids
    }


def _messages(value: Any) -> list[dict[str, Any]]:
    """OpenInference messages, as `[{"message": {...}}]` or as the messages themselves."""
    out = []
    for item in value if isinstance(value, list) else []:
        message = item.get("message", item) if isinstance(item, dict) else None
        if isinstance(message, dict):
            out.append(message)
    return out


def _message_text(message: Mapping[str, Any]) -> str:
    """A message's text; a part that is not text is named, not copied."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    parts = content if isinstance(content, list) else message.get("contents")
    texts = []
    for part in parts if isinstance(parts, list) else []:
        part = part.get("message_content", part) if isinstance(part, dict) else part
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif isinstance(part, dict):
            texts.append("[image]" if "image" in str(part.get("type")) else "[binary]")
    if texts:
        return " ".join(texts)
    return "" if content is None else json.dumps(content, default=str)


def _tool_calls(message: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """The tools a model message calls: (call id, name, arguments)."""
    calls = []
    for call in message.get("tool_calls") or []:
        call = call.get("tool_call", call) if isinstance(call, dict) else {}
        function = call.get("function") if isinstance(call, dict) else None
        function = function if isinstance(function, dict) else {}
        arguments = function.get("arguments")
        calls.append(
            (
                str(call.get("id") or ""),
                str(function.get("name") or "?"),
                arguments if isinstance(arguments, str) else json.dumps(arguments),
            ),
        )
    return calls


def _schema_tool(schema: Any) -> tuple[Optional[str], str]:
    """A tool's name and description from its JSON schema (OpenAI function style)."""
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            return None, ""
    if not isinstance(schema, dict):
        return None, ""
    function = schema.get("function", schema)
    if not isinstance(function, dict):
        return None, ""
    name = function.get("name")
    description = function.get("description")
    return (
        name if isinstance(name, str) else None,
        description if isinstance(description, str) else "",
    )


@dataclass
class Declared:
    """What the agent says about itself in the whole traces read."""

    system_prompts: Counter[str] = field(default_factory=Counter)
    tool_descriptions: dict[str, str] = field(default_factory=dict)
    models: Counter[str] = field(default_factory=Counter)
    # What each agent says it is (`gen_ai.agent.description`), by agent name.
    agent_descriptions: dict[str, str] = field(default_factory=dict)

    def add_tool(self, name: Optional[str], description: str) -> None:
        if not name:
            return
        description = one_line(description, TOOL_DESCRIPTION_CHARS)
        # A description is kept over none.
        if description or name not in self.tool_descriptions:
            self.tool_descriptions[name] = description

    def text(self) -> str:
        prompts = [p for p, _ in self.system_prompts.most_common(MAX_SYSTEM_PROMPTS)]
        lines = ["system prompt: " + ("; ".join(prompts) or "(none found)")]
        if self.agent_descriptions:
            lines.append(f"agent descriptions ({len(self.agent_descriptions)}):")
            lines += [
                f"  {name}: {description}"
                for name, description in list(self.agent_descriptions.items())[
                    :MAX_AGENT_DESCRIPTIONS
                ]
            ]
        if self.tool_descriptions:
            lines.append(f"tool descriptions ({len(self.tool_descriptions)}):")
            lines += [
                f"  {name}: {description or '(no description)'}"
                for name, description in list(self.tool_descriptions.items())[
                    :MAX_TOOL_DESCRIPTIONS
                ]
            ]
        else:
            lines.append("tool descriptions: (none sent)")
        models = [m for m, _ in self.models.most_common(MAX_MODELS)]
        lines.append("models: " + (", ".join(models) or "(none named)"))
        return "\n".join(lines)


def read_declared(whole_traces: Iterable[Sequence[Mapping[str, Any]]]) -> Declared:
    """System prompts and model names from the model calls; what each agent says it is;
    tool descriptions from the
    tools the model calls were given (`llm.tools`) and from the tool steps themselves
    (`tool.description`, `tool.json_schema`), under the tool's resolved name."""
    declared = Declared()
    for spans in whole_traces:
        names = tool_names(spans)
        for i, span in enumerate(spans):
            attributes = _attributes(span)
            kind = kind_of(span)
            described = one_line(
                _named(
                    _at(attributes, "gen_ai.agent.description"),
                    _at(attributes, "agent.description"),
                ),
                AGENT_DESCRIPTION_CHARS,
            )
            if described:
                agent = agent_name(span) or str(span.get("span_name") or "agent")
                declared.agent_descriptions.setdefault(agent, described)
            if kind == "LLM":
                model = _model(span)
                if model:
                    declared.models[model] += 1
                for message in _input_messages(span):
                    text = one_line(_message_text(message), SYSTEM_PROMPT_CHARS)
                    if message.get("role") == "system" and text:
                        declared.system_prompts[text] += 1
                tools = _at(attributes, "llm.tools")
                for tool in tools if isinstance(tools, list) else []:
                    schema = _at(tool, "tool.json_schema") or tool
                    declared.add_tool(*_schema_tool(schema))
                definitions = _loaded_json(_at(attributes, "gen_ai.tool.definitions"))
                for tool in definitions if isinstance(definitions, list) else []:
                    declared.add_tool(*_schema_tool(tool))
            elif _key(span, i) in names:
                name, description = _schema_tool(_at(attributes, "tool.json_schema"))
                own = _named(
                    _at(attributes, "tool.description"),
                    _at(attributes, "gen_ai.tool.description"),
                    _ending(attributes, "tool.definition.description"),
                )
                declared.add_tool(
                    names[_key(span, i)] or name,
                    own if isinstance(own, str) and own else description,
                )
    return declared


# ---------------------------------------------------------------- outline


def _tool_line(name: str, ok: bool, given: Any, returned: Any) -> str:
    if routing(name):
        return f"HANDS WORK TO  {name}  in: {one_line(given, STEP_CHARS)}"
    return (
        f"TOOL  {name}  {'ok' if ok else 'FAILED'}  "
        f"in: {one_line(given, STEP_CHARS)}  out: {one_line(returned, STEP_CHARS)}"
    )


def _model_line(calls: Sequence[tuple[str, str, str]]) -> str:
    if calls:
        return "LLM   -> calls " + ", ".join(name for _, name, _ in calls)
    return "LLM   -> answers"


def _history(span: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The conversation a model call was given, without its system messages."""
    return [m for m in _input_messages(span) if m.get("role") != "system"]


def error_text(span: Mapping[str, Any]) -> str:
    """Why a whole trace's span failed, as it recorded it: its status message, else
    its first exception event's message; cut to ERROR_CHARS."""
    raw = span.get("raw_data")
    raw = raw if isinstance(raw, dict) else {}
    message = _named(_at(raw.get("status"), "message"), span.get("status_message"))
    for event in raw.get("events") or []:
        if message:
            break
        if isinstance(event, dict) and event.get("name") == "exception":
            message = _named(_at(event.get("attributes"), "exception.message"))
    return one_line(message, ERROR_CHARS)


def _failed_steps(spans: Sequence[Mapping[str, Any]]) -> set[str]:
    """The keys of the tool steps that failed: by their status, by an output that says
    so, or by a step they called (the server side of an MCP call, the wrapped
    function) that failed."""
    names = tool_names(spans)
    failing_parents = {s.get("parent_span_id") for s in spans if failed(s)}
    return {
        key
        for i, s in enumerate(spans)
        if (key := _key(s, i)) in names
        and (
            failed(s)
            or marks_error(_tool_io(s)[1])
            or (s.get("span_id") and s.get("span_id") in failing_parents)
        )
    }


def _error_lines(spans: Sequence[Mapping[str, Any]]) -> list[str]:
    """Why the trace's steps failed: at most MAX_ERRORS distinct messages, each with
    the step it came from."""
    names = tool_names(spans)
    lines: list[str] = []
    for i, s in enumerate(spans):
        message = error_text(s) if failed(s) else ""
        if not message:
            continue
        line = (
            f"error:  {names.get(_key(s, i)) or s.get('span_name') or '?'}: {message}"
        )
        if line not in lines:
            lines.append(line)
    return lines[:MAX_ERRORS]


def this_turn(history: Sequence[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
    """A conversation split at its last user message: how many user messages came
    before it (earlier turns), and the messages after it, which are this trace's."""
    users = [i for i, m in enumerate(history) if m.get("role") == "user"]
    if not users:
        return 0, list(history)
    return len(users) - 1, list(history[users[-1] + 1 :])


_AGENT_WRAPPER = re.compile(r"^(?:invoke_agent|create_agent)\s+", re.I)


def agent_name(span: Mapping[str, Any]) -> str:
    """An AGENT span's agent: `gen_ai.agent.name`, else its span name without an
    `invoke_agent` prefix. A guardrail that records itself as an agent is not one."""
    name = _named(_at(_attributes(span), "gen_ai.agent.name"))
    name = name or _AGENT_WRAPPER.sub("", str(span.get("span_name") or "")).strip()
    return "" if "guardrail" in name.lower() else name


def agents_of(spans: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Each span's agent, by key: its own when it is an AGENT span, else its nearest
    AGENT ancestor's; "" when it has none."""
    by_id = {s.get("span_id"): s for s in spans if s.get("span_id")}
    out: dict[str, str] = {}
    for i, s in enumerate(spans):
        name, seen = "", set()
        at: Optional[Mapping[str, Any]] = s
        while at is not None and id(at) not in seen:
            seen.add(id(at))
            if kind_of(at) == "AGENT" and agent_name(at):
                name = agent_name(at)
                break
            at = by_id.get(at.get("parent_span_id"))
        out[_key(s, i)] = name
    return out


def _call_id(span: Mapping[str, Any]) -> str:
    attributes = _attributes(span)
    return str(
        _at(attributes, "tool_call.id") or _at(attributes, "gen_ai.tool.call.id") or ""
    )


def _steps_from_history(
    last_llm: Mapping[str, Any],
    spans: Sequence[Mapping[str, Any]],
    names: Mapping[str, str],
) -> list[str]:
    """The steps as the last model call's message history tells them. Whether a tool
    failed comes from the tool steps of the trace, matched by call id, else by the
    tool's resolved name in order."""
    by_id: dict[str, bool] = {}
    by_name: dict[str, list[bool]] = {}
    failing = _failed_steps(spans)
    for i, s in enumerate(spans):
        if _key(s, i) not in names:
            continue
        ok = _key(s, i) not in failing
        if _call_id(s):
            by_id[_call_id(s)] = ok
        by_name.setdefault(names[_key(s, i)], []).append(ok)
    steps: list[str] = []
    pending: list[tuple[str, str, str]] = []
    for message in [*this_turn(_history(last_llm))[1], *_output_messages(last_llm)]:
        role = message.get("role")
        if role in ("assistant", "model"):
            pending = _tool_calls(message)
            steps.append(_model_line(pending))
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            call = next((c for c in pending if call_id and c[0] == call_id), None)
            call = call or (pending[0] if pending else ("", "", ""))
            if call in pending:
                pending.remove(call)
            name = (call[1] if call[1] != "?" else "") or _named(message.get("name"))
            name = name or "?"
            known = by_name.get(name) or []
            ok = known.pop(0) if known else True
            if call[0] and call[0] in by_id:
                ok = by_id[call[0]]
            # The result the model was given can say so too.
            ok = ok and not marks_error(_message_text(message))
            steps.append(_tool_line(name, ok, call[2], _message_text(message)))
    return steps


def _steps_from_spans(
    spans: Sequence[Mapping[str, Any]],
    names: Mapping[str, str],
    skip: Optional[Mapping[str, Any]] = None,
    agents: Optional[Mapping[str, str]] = None,
) -> list[str]:
    """The steps in start order; with `agents`, each labelled with its agent."""
    steps: list[str] = []
    failing = _failed_steps(spans)
    for i, s in enumerate(spans):
        if s is skip:
            continue
        before = len(steps)
        kind = kind_of(s)
        name = str(s.get("span_name") or "")
        if kind == "LLM":
            calls = [c for m in _output_messages(s) for c in _tool_calls(m)]
            steps.append(_model_line(calls))
        elif _key(s, i) in names:
            steps.append(
                _tool_line(names[_key(s, i)], _key(s, i) not in failing, *_tool_io(s)),
            )
        elif kind in CHECK_KINDS:
            steps.append(
                f"CHECK {name}  {'ok' if not failed(s) else 'FAILED'}  "
                f"in: {one_line(s.get('input_content'), STEP_CHARS)}",
            )
        elif kind == "RETRIEVER":
            steps.append(
                f"{kind}  {name}  in: {one_line(s.get('input_content'), STEP_CHARS)}"
                + _documents(s),
            )
        elif kind == "AGENT":
            steps.append(
                f"{kind}  {name}  in: {one_line(s.get('input_content'), STEP_CHARS)}",
            )
        if agents and len(steps) > before and agents.get(_key(s, i)):
            steps[-1] = f"[{agents[_key(s, i)]}] {steps[-1]}"
    return steps


def _documents(span: Mapping[str, Any]) -> str:
    """What a retrieval step found: how many documents, and the start of the first."""
    documents = _loaded_json(_at(_attributes(span), "retrieval.documents"))
    if not isinstance(documents, list):
        return ""
    first = documents[0] if documents else None
    text = _at(first, "document.content") if isinstance(first, dict) else first
    text = one_line(text if isinstance(text, str) else "", DOCUMENT_CHARS)
    return f"  documents: {len(documents)}" + (f", first: {text}" if text else "")


def _capped(steps: list[str], room: int = TRACE_CHARS) -> list[str]:
    """At most MAX_STEPS steps in about `room` characters: the first ones and the
    last one, how many were left out between them said. How a trace ends says most."""
    if len(steps) <= MAX_STEPS and sum(len(x) + 3 for x in steps) <= room:
        return steps
    for first in range(min(MAX_STEPS - 1, len(steps) - 1), 0, -1):
        kept = [*steps[:first], f"(+{len(steps) - first - 1} more steps)", steps[-1]]
        if sum(len(x) + 3 for x in kept) <= room:
            return kept
    return [steps[0], f"(+{len(steps) - 2} more steps)", steps[-1]]


# The fields an ask or an answer wrapped in JSON keeps its text in, first found first.
_TEXT_FIELDS = (
    "input",
    "query",
    "question",
    "message",
    "text",
    "content",
    "prompt",
    "inputs",
    "output",
    "answer",
    "response",
    "result",
    "final_output",
)
_NO_CONTENT = ("", "null", "none", "{}", "[]", '""')


def unwrapped_text(value: Any, depth: int = 3) -> str:
    """An ask or an answer as its text: JSON with an obvious text field (`{"input": x}`,
    `{"messages": [..., {"content": x}]}`) gives that field's text; anything else is
    kept as it is."""
    data = value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            return value
    if depth <= 0:
        return value if isinstance(value, str) else json.dumps(value, default=str)
    if isinstance(data, dict):
        messages = data.get("messages")
        if isinstance(messages, list) and messages:
            return unwrapped_text(messages[-1], depth - 1)
        for key in _TEXT_FIELDS:
            if isinstance(data.get(key), (str, dict, list)) and data.get(key):
                return unwrapped_text(data[key], depth - 1)
        if len(data) == 1:
            return unwrapped_text(next(iter(data.values())), depth - 1)
    elif isinstance(data, list) and data and all(isinstance(x, str) for x in data):
        # A message as [role, content].
        return str(data[-1])
    if isinstance(data, str):
        return data
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _content(span: Mapping[str, Any], side: str) -> Any:
    """A span's input or output value: the engine's field, else the attribute."""
    return span.get(f"{side}_content") or _at(_attributes(span), f"{side}.value")


def _usable(text: str) -> str:
    return "" if text.strip().lower() in _NO_CONTENT else text


def _first_ask(llm_spans: Sequence[Mapping[str, Any]]) -> str:
    """The first user message the first model call was given."""
    for span in llm_spans[:1]:
        for message in _input_messages(span):
            if message.get("role") == "user":
                return _message_text(message)
    return ""


def _last_answer(llm_spans: Sequence[Mapping[str, Any]]) -> str:
    """The last assistant message the last model call gave that has text."""
    for span in llm_spans[-1:]:
        for message in reversed(_output_messages(span)):
            if message.get("role") in ("assistant", "model", None):
                text = _message_text(message)
                if _usable(text):
                    return text
    return ""


def _ask_and_answer(spans: Sequence[Mapping[str, Any]]) -> tuple[Any, str, str]:
    """The span holding the trace's turn, if any, and its ask and answer: the root's;
    when it has none, the model calls'."""
    ids = {s.get("span_id") for s in spans}
    with_content = [s for s in spans if _content(s, "input")]
    turn = next(
        (s for s in with_content if s.get("parent_span_id") not in ids),
        next((s for s in with_content if s.get("span_kind") == "CHAIN"), None),
    )
    llm_spans = [s for s in spans if kind_of(s) == "LLM"]
    ask = _usable(unwrapped_text(_content(turn, "input"))) if turn else ""
    answer = _usable(unwrapped_text(_content(turn, "output") or "")) if turn else ""
    ask = one_line(ask or unwrapped_text(_first_ask(llm_spans)), ASK_CHARS)
    answer = one_line(answer or _last_answer(llm_spans), ASK_CHARS)
    return turn, ask, answer


def has_content(spans: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a whole trace records anything to read: an ask, an answer, a tool
    step, a span with an input or output, or a model call's messages."""
    _, ask, answer = _ask_and_answer(spans)
    return bool(
        ask
        or answer
        or tool_names(spans)
        or any(_content(s, "input") or _content(s, "output") for s in spans)
        or any(_input_messages(s) or _output_messages(s) for s in spans)
    )


def nothing_to_show(
    t: Tallies,
    declared: Declared,
    whole_traces: Sequence[Sequence[Mapping[str, Any]]],
) -> bool:
    """Whether the outline would show a model nothing: no tools, no instructions or
    tool descriptions, and no trace with content. A model name alone says nothing
    about what the agent does."""
    return not (
        t.tools
        or t.handoffs
        or declared.system_prompts
        or declared.tool_descriptions
        or declared.agent_descriptions
        or any(has_content(spans) for spans in whole_traces)
    )


CUT_SHORT = "  (cut short)"


def hard_cut(text: str, limit: int = TRACE_CHARS) -> str:
    """`text` at most `limit` characters: when longer, cut at the last whole line that
    fits with CUT_SHORT after it, or mid-line when no whole line does."""
    if len(text) <= limit:
        return text
    room = limit - len(CUT_SHORT) - 1
    end = text.rfind("\n", 0, room + 1)
    kept = text[:end] if end > 0 else text[:room]
    return f"{kept}\n{CUT_SHORT}"[:limit]


def outline(
    number: int,
    spans: Sequence[Mapping[str, Any]],
    why: str = "",
    limit: int = TRACE_CHARS,
) -> str:
    """One whole trace as its ask, its answer and its steps, at most `limit`
    characters. When its AGENT spans name
    more than one agent, the steps are the spans in start order, each labelled with its
    agent. Otherwise, when the last model call carries the conversation so far (more
    than one message besides the system prompt), the steps come from that history from
    its last user message on, and the earlier turns are counted; otherwise from the
    spans in start order."""
    turn, ask, answer = _ask_and_answer(spans)
    llm_spans = [s for s in spans if kind_of(s) == "LLM"]
    names = tool_names(spans)
    agents = agents_of(spans)
    earlier = 0
    if len({a for a in agents.values() if a}) > 1:
        # Sub-agents: the last model call is only the last agent's; walk them all.
        steps = _steps_from_spans(spans, names, skip=turn, agents=agents)
    elif llm_spans and len(_history(llm_spans[-1])) > 1:
        earlier = this_turn(_history(llm_spans[-1]))[0]
        steps = _steps_from_history(llm_spans[-1], spans, names)
    else:
        steps = _steps_from_spans(spans, names, skip=turn)
    head = [
        f"TRACE {number}" + (f"  (picked: {why})" if why else ""),
        f"ask:    {ask}",
        f"answer: {answer}",
        *([f"earlier turns in this conversation: {earlier}"] if earlier else []),
        *_error_lines(spans),
        "steps:",
    ]
    room = limit - sum(len(x) + 1 for x in head)
    # The steps are fitted to the room the head leaves; the cut makes the limit hard
    # when the head alone, or the fewest steps kept, are longer.
    return hard_cut(
        "\n".join(
            [
                *head,
                *(
                    f"  {step}"
                    for step in _capped(steps, room) or ["(no steps recorded)"]
                ),
            ],
        ),
        limit,
    )


def fit_outlines(
    whole_traces: Iterable[Sequence[Mapping[str, Any]]],
    first_number: int = 1,
    reasons: Sequence[str] = (),
    budget: int = TRACES_CHARS,
) -> list[str]:
    """The outlines, numbered on from `first_number`, each with why it was picked and
    at most TRACE_CHARS long, in the order given, as many as `budget` characters hold
    (at least one): when it is reached, the traces after are left out rather than each
    cut further."""
    texts: list[str] = []
    used = 0
    for i, spans in enumerate(whole_traces):
        text = outline(first_number + i, spans, reasons[i] if i < len(reasons) else "")
        if texts and used + len(text) + 2 > budget:
            break
        texts.append(text)
        used += len(text) + 2
    return texts


def _left_out(picked: int, shown: int) -> str:
    return (
        f"; {picked - shown} more were picked but left out to keep this short"
        if picked > shown
        else ""
    )


# ---------------------------------------------------------------- blanks


PICKED_HOW = (
    "picked to show every tool at least once, then failures with different errors, "
    "different paths through the agents, entry points, the longest and the shortest, "
    "and different sessions"
)


def understand_blanks(
    t: Tallies,
    declared: Declared,
    whole_traces: Sequence[Sequence[Mapping[str, Any]]],
    reasons: Sequence[str] = (),
) -> dict[str, str]:
    """The four blanks of the Understand prompt; `reasons` says why each trace was
    picked. The traces past what TRACES_CHARS holds are left out, and said to be."""
    texts = fit_outlines(whole_traces, reasons=reasons)
    return {
        "declared": declared.text(),
        "activity": activity_text(t),
        "tools": tools_text(t),
        "traces": (
            f"{len(texts)} of {t.traces} traces, {PICKED_HOW} "
            f"({len(t.tool_sets)} different sets of tools exist"
            f"{_left_out(len(whole_traces), len(texts))})\n" + "\n\n".join(texts)
        ),
    }


def shown_text(t: Tallies, shown: int) -> str:
    """A short recap of the first input, for the follow-up: counts and tool names only,
    no trace content."""
    lines = [
        f"{shown} of {t.traces} traces outlined, {t.spans} steps counted, "
        f"{len(t.failing_traces)} traces with a failed step",
    ]
    ranked = t.ranked_tools
    if ranked:
        named = ", ".join(
            f"{name} {tool.calls}" for name, tool in ranked[:MAX_RECAP_TOOLS]
        )
        more = len(ranked) - MAX_RECAP_TOOLS
        lines.append(
            f"tools seen, with calls: {named}"
            + (f", and {more} more" if more > 0 else ""),
        )
    else:
        lines.append("tools seen: none")
    if t.agent_names:
        lines.append(
            "agent names: "
            + ", ".join(name for name, _ in t.agent_names.most_common(MAX_AGENT_NAMES)),
        )
    return "\n".join(lines)


def understand_input_text(blanks: Mapping[str, str]) -> str:
    """The first input as one text, for the follow-up's `first_input` blank."""
    return (
        f"WHAT THE AGENT SAYS ABOUT ITSELF\n{blanks['declared']}\n\n"
        f"ACTIVITY\n{blanks['activity']}\n\n"
        f"TOOLS SEEN\n{blanks['tools']}\n\n"
        f"TRACES\n{blanks['traces']}"
    )


def more_traces_text(
    whole_traces: Sequence[Sequence[Mapping[str, Any]]],
    already: int,
    reasons: Sequence[str] = (),
) -> str:
    """The follow-up's `more_traces` blank, numbered on from the traces sent first,
    under the same budget as the first."""
    texts = fit_outlines(whole_traces, already + 1, reasons)
    left_out = _left_out(len(whole_traces), len(texts))
    return f"{len(texts)} more traces{f' ({left_out[2:]})' if left_out else ''}\n" + (
        "\n\n".join(texts)
    )


def understand_more_blanks(
    t: Tallies,
    shown: int,
    first_answer: str,
    whole_traces: Sequence[Sequence[Mapping[str, Any]]],
    reasons: Sequence[str] = (),
) -> dict[str, str]:
    """The three blanks of the follow-up prompt: a recap of what was shown first (not
    the first input again), the first answer, and the new traces, numbered on from the
    `shown` ones."""
    return {
        "first_shown": shown_text(t, shown),
        "first_answer": first_answer,
        "more_traces": more_traces_text(whole_traces, shown, reasons),
    }


def understanding_text(understanding: Mapping[str, Any]) -> str:
    """The understanding as labelled sentences, for the recommendation."""
    lines = [
        f"{label}: {' '.join(str(understanding.get(key) or 'Not known.').split())}"
        for key, label in UNDERSTANDING_FIELDS
    ]
    lines += [
        f"{label}: {' '.join(str(understanding[key]).split())}"
        for key, label in REASONING_FIELDS
        if understanding.get(key)
    ]
    relied_on = understanding.get("answers_rely_on") or []
    lines.append(
        (
            "Retrieved text its answers rely on: " + ", ".join(relied_on)
            if relied_on
            else "Retrieved text its answers rely on: none."
        ),
    )
    if understanding.get("not_sure_about"):
        # Sure or not: what traces cannot show is said even when the model is sure.
        unsure = " ".join(str(understanding["not_sure_about"]).split())
        lines.append(f"Still not sure about: {unsure}")
    return "\n".join(lines)


def counts_text(t: Tallies) -> str:
    """Counts for the recommendation: the activity lines and each tool's calls and
    failures, with no example input or output."""
    lines = [activity_text(t)]
    if t.tools:
        lines.append(
            "tools: "
            + ", ".join(
                f"{name} ({tool.calls} calls, {tool.failed} failed)"
                for name, tool in t.ranked_tools[:MAX_TOOL_LINES]
            ),
        )
    return "\n".join(lines)


def can_block_text(calls_validate: bool) -> str:
    if calls_validate:
        return (
            "Yes. The agent already sends its traffic through Arthur's checks as it "
            "runs, so a guardrail can stop a message before it goes on."
        )
    return (
        "No. The agent does not send its traffic through Arthur's checks as it runs, "
        "so a guardrail would look at stored traces afterwards and cannot stop anything."
    )


def _checked_names(value: Any, out: list[str]) -> None:
    """The names under a check's `_CHECKED_KEYS` attributes, wherever they nest."""
    if isinstance(value, dict):
        for key, inner in value.items():
            if str(key).split(".")[-1] in _CHECKED_KEYS:
                names = _loaded_json(inner)
                for name in names if isinstance(names, list) else [names]:
                    if isinstance(name, str) and name.strip() and name not in out:
                        out.append(name.strip())
            else:
                _checked_names(inner, out)


def checked_names(whole_traces: Iterable[Sequence[Mapping[str, Any]]]) -> list[str]:
    """What the checks in the whole traces say they check: the validators and rails
    their attributes name, and the validator their output says failed."""
    out: list[str] = []
    for spans in whole_traces:
        for s in spans:
            if not (kind_of(s) in CHECK_KINDS or guard_step(s)):
                continue
            _checked_names(_attributes(s), out)
            output = _loaded_json(_content(s, "output"))
            _checked_names(output if isinstance(output, dict) else {}, out)
    return out[:MAX_CHECKED_NAMES]


def _filter_categories(results: Any) -> tuple[list[str], bool]:
    """A content-filter result's categories (`{"jailbreak": {"filtered": false}}`), and
    whether any of them stopped or flagged the text."""
    if not isinstance(results, dict):
        return [], False
    names = [str(c) for c, v in results.items() if isinstance(v, dict)]
    flagged = any(
        v.get("filtered") is True or v.get("detected") is True
        for v in results.values()
        if isinstance(v, dict)
    )
    return names, flagged


def model_call_filters(
    whole_traces: Iterable[Sequence[Mapping[str, Any]]],
) -> tuple[list[str], list[str], int, int, int]:
    """The content filters the model's provider recorded on the model calls read, in
    the call's own metadata (`metadata.prompt_filter_results[].content_filter_results`
    on what the model was given, `metadata.content_filter_results` on what it answered):
    the categories on each side, the model calls read, those carrying a filter, and
    those a filter stopped or flagged."""
    given: list[str] = []
    answered: list[str] = []
    calls = carrying = flagged = 0
    for spans in whole_traces:
        for s in spans:
            if kind_of(s) != "LLM":
                continue
            calls += 1
            meta = _loaded_json(_at(_attributes(s), "metadata"))
            if not isinstance(meta, dict):
                continue
            seen = stopped = False
            prompt_results = _loaded_json(meta.get("prompt_filter_results"))
            for result in prompt_results if isinstance(prompt_results, list) else []:
                names, hit = _filter_categories(
                    (
                        _loaded_json(result.get("content_filter_results"))
                        if isinstance(result, dict)
                        else None
                    ),
                )
                given += [n for n in names if n not in given]
                seen, stopped = seen or bool(names), stopped or hit
            names, hit = _filter_categories(
                _loaded_json(meta.get("content_filter_results")),
            )
            answered += [n for n in names if n not in answered]
            seen, stopped = seen or bool(names), stopped or hit
            carrying += seen
            flagged += stopped
    return sorted(given), sorted(answered), calls, carrying, flagged


def model_call_filters_text(
    whole_traces: Iterable[Sequence[Mapping[str, Any]]],
) -> str:
    """The content filters recorded on the model calls, as one line of the checks
    already in place; "" when none is."""
    given, answered, calls, carrying, flagged = model_call_filters(whole_traces)
    if not carrying:
        return ""
    sides = [
        f"on what the model is given: {', '.join(given)}" if given else "",
        f"on what it answers: {', '.join(answered)}" if answered else "",
    ]
    return (
        "content filters the model's provider runs, recorded on its model calls ("
        + "; ".join(x for x in sides if x)
        + f"); on {carrying} of {calls} model calls read, {flagged} stopped or flagged"
    )


def already_in_place_text(
    t: Tallies,
    rules: Iterable[Mapping[str, Any]] = (),
    whole_traces: Iterable[Sequence[Mapping[str, Any]]] = (),
) -> str:
    """The checks the agent already runs, as the job and the harness both tell them:
    its guardrail and evaluator steps, its guard or rail steps recorded as other kinds,
    what those checks say they check (validators, rails), the content filters recorded
    on its model calls, and the task's own rules in Arthur that are on, by name, type
    and catalog key."""
    lines = []
    if t.checks:
        lines.append(
            "guardrail and evaluator steps it already runs: "
            + ", ".join(
                f"{name} ({kind.lower()})"
                for (name, kind), _ in t.checks.most_common(MAX_CHECK_NAMES)
            ),
        )
    if t.guard_steps:
        lines.append(
            "guard or rail steps recorded as other kinds of step: "
            + ", ".join(
                f"{name} ({'no kind' if kind in ('', NO_KIND) else kind.lower()})"
                for (name, kind), _ in t.guard_steps.most_common(MAX_CHECK_NAMES)
            ),
        )
    whole_traces = [list(spans) for spans in whole_traces]
    checked = checked_names(whole_traces)
    if checked:
        lines.append("what those steps say they check: " + ", ".join(checked))
    filters = model_call_filters_text(whole_traces)
    if filters:
        lines.append(filters)
    on = [
        r
        for r in rules
        if isinstance(r, Mapping) and r.get("enabled") and r.get("type")
    ]
    if on:
        lines.append(
            "rules already set on it in Arthur: "
            + ", ".join(
                f"{one_line(r.get('name') or r['type'], 80)} ({r['type']}"
                + (f", {RULE_KEYS[r['type']]}" if r["type"] in RULE_KEYS else "")
                + ")"
                for r in on
            ),
        )
    return "\n".join(lines) or "(none)"


def recommend_blanks(
    understanding: Mapping[str, Any],
    t: Tallies,
    calls_validate: bool,
    policies: str,
    rules: Iterable[Mapping[str, Any]] = (),
    whole_traces: Iterable[Sequence[Mapping[str, Any]]] = (),
) -> dict[str, str]:
    """The six blanks of the recommendation prompt; `rules` are the task's own rules
    in the engine and `whole_traces` the traces read whole, for the checks already in
    place."""
    return {
        "understanding": understanding_text(understanding),
        "counts": counts_text(t),
        "can_block": can_block_text(calls_validate),
        "already_in_place": already_in_place_text(t, rules, whole_traces),
        "catalog": CATALOG_TEXT,
        "policies": policies or "(none)",
    }


# ---------------------------------------------------------------- answers


def _loaded(content: Any) -> Any:
    """A prompt's answer as JSON, whether or not the model wrapped it in a code
    fence."""
    if isinstance(content, dict):
        return content
    text = str(content or "")
    first, last = text.find("{"), text.rfind("}")
    if first < 0 or last < first:
        return None
    try:
        return json.loads(text[first : last + 1])
    except ValueError:
        return None


# An opaque identifier inside a tool or source name: a UUID, a long run of hex, or a
# run of twenty or more letters and digits with six or more digits (a connector's or a
# deployment's id).
_OPAQUE_ID = re.compile(
    r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}"
    r"|[0-9a-f]{16,}"
    r"|(?=(?:[a-z]*[0-9]){6})(?=[a-z0-9]*[a-z])[a-z0-9]{20,}",
    re.I,
)
# What separates the parts of a name: `mcp__<id>__read_thread`, `kb.<id>.search`.
_NAME_PARTS = re.compile(r"(__|[.:/])")


def readable_name(name: str) -> str:
    """A tool or source name without the opaque identifiers in it (connector, server
    or deployment ids), the readable parts kept in order: `mcp__<uuid>__read_thread`
    is `mcp__read_thread`. "" when nothing readable is left."""
    parts = _NAME_PARTS.split(name.strip())
    kept: list[str] = []
    for i in range(0, len(parts), 2):
        part = _OPAQUE_ID.sub("", parts[i]).strip("_-")
        if part:
            kept += [parts[i - 1], part] if kept else [part]
    return "".join(kept)


def parse_understanding(content: Any) -> Optional[dict[str, Any]]:
    """The Understand answer, or None when it is not one: what the agent is in short
    (None when an older answer does not say), four sentences, whether the model is
    sure, what it is not sure about (None when it gave nothing), whether text
    from outside the organization reaches the model and how it answers (None when an
    older answer does not say), and the tools or retrieval steps that return the text
    its answers restate, with opaque ids taken out of their names (empty when none, or
    when an older answer does not say)."""
    data = _loaded(content)
    if not isinstance(data, dict) or not isinstance(data.get("sure"), bool):
        return None
    out: dict[str, Any] = {}
    short = data.get("in_short")
    out["in_short"] = (
        " ".join(short.split()) if isinstance(short, str) and short.strip() else None
    )
    for key, _ in UNDERSTANDING_FIELDS:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        out[key] = " ".join(value.split())
    for key, _ in REASONING_FIELDS:
        value = data.get(key)
        out[key] = (
            " ".join(value.split())
            if isinstance(value, str) and value.strip()
            else None
        )
    unsure = data.get("not_sure_about")
    out["sure"] = data["sure"]
    out["not_sure_about"] = (
        " ".join(unsure.split()) if isinstance(unsure, str) and unsure.strip() else None
    )
    relied_on = data.get("answers_rely_on")
    # Readable names only: an opaque id is neither used nor shown.
    out["answers_rely_on"] = list(
        dict.fromkeys(
            readable
            for name in (relied_on if isinstance(relied_on, list) else [])
            if isinstance(name, str) and (readable := readable_name(name))
        ),
    )
    return out


@dataclass(frozen=True)
class Decision:
    """A strength and its one-sentence reason, for a catalog key or a policy alias."""

    name: str
    strength: str
    reason: str


def _decisions(entries: Any, named: str, allowed: Iterable[str]) -> list[Decision]:
    """The entries that name something allowed with a known strength, each name once."""
    allowed = set(allowed)
    out: dict[str, Decision] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        name, strength = entry.get(named), entry.get("strength")
        if name not in allowed or strength not in STRENGTHS or name in out:
            continue
        reason = entry.get("reason")
        out[name] = Decision(
            name,
            strength,
            " ".join(reason.split()) if isinstance(reason, str) else "",
        )
    return list(out.values())


def parse_recommendation(
    content: Any,
    keys: Iterable[str],
    aliases: Iterable[str],
) -> Optional[tuple[list[Decision], list[Decision]]]:
    """The recommendation's decisions on the catalog keys and on the policies given, or
    None when the answer is not a recommendation. A key or alias that was not given, or
    a strength that is not one of the three, is dropped."""
    data = _loaded(content)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    return (
        _decisions(data["items"], "key", keys),
        _decisions(data.get("policies"), "alias", aliases),
    )
