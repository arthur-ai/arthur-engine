"""Reads an agent's traces for the onboarding analysis, in plain Python: counts, what
the agent says about itself, the checks already in place, and the model's answer.

- `tally` counts the light span rows: span kinds, each tool's calls, failures, median
  duration and one example, traces with a failed step, traces with no tool, sessions
  and users.
- `read_declared` takes from the whole traces the model read what the agent says about
  itself: system prompts, tool descriptions, model names.
- `can_block_text` and `already_in_place_text` write what the tool loop's first
  message says of the checks the agent can and already does run.
- `parse_understanding` and `parse_recommendation` check the model's answer.

Standard library and the other onboarding modules only; `read` does the reading.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Iterable, Mapping, Optional, Sequence

from services.onboarding.read import ERROR_CHARS, plain_text
from services.onboarding.result import RULE_KEYS

STEP_CHARS = 120
MAX_SYSTEM_PROMPTS = 2
SYSTEM_PROMPT_CHARS = 600
MAX_TOOL_DESCRIPTIONS = 60
TOOL_DESCRIPTION_CHARS = 160
MAX_MODELS = 3
MAX_AGENT_DESCRIPTIONS = 10
AGENT_DESCRIPTION_CHARS = 300
# How much of a trace's first ask tells two asks apart when picking.
ASK_KEY_CHARS = 120
# Kinds of step that check the agent's traffic: checks it already runs, never tools.
CHECK_KINDS = ("GUARDRAIL", "EVALUATOR")
# Kinds that are never a tool step, whatever their attributes name.
NOT_TOOL_KINDS = ("LLM", "AGENT", "RETRIEVER", "EMBEDDING", "RERANKER", *CHECK_KINDS)
MAX_CHECK_NAMES = 10
# A step of another kind whose name says it is a guard or a rail: a check the agent
# already runs, recorded as a chain or an agent.
_GUARD_NAME = re.compile(r"guard|(?:^|[^a-z])rails?(?:[^a-z]|$)", re.I)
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

# Why a catalog item only the organization can set up, from its own examples or
# lists, is not decided from the traces.
ORGANIZATION_ONLY_REASON = (
    "Only your organization can set this up: it needs your own examples or lists of "
    "what to flag."
)

STRENGTHS = ("recommended", "consider", "not_needed")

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


def span_row(span: Mapping[str, Any]) -> dict[str, Any]:
    """A whole trace's span as the light span row `row_tool` reads: its kind and name
    as recorded, and the tool name the engine resolves for a row (`tool.name`, else
    `gen_ai.tool.name`), which a whole span does not carry."""
    attributes = _attributes(span)
    return {
        "span_kind": span.get("span_kind"),
        "span_name": span.get("span_name"),
        "tool_name": _named(
            _at(attributes, "tool.name"), _at(attributes, "gen_ai.tool.name")
        )
        or None,
    }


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


# ---------------------------------------------------------------- span text


_AGENT_WRAPPER = re.compile(r"^(?:invoke_agent|create_agent)\s+", re.I)


def agent_name(span: Mapping[str, Any]) -> str:
    """An AGENT span's agent: `gen_ai.agent.name`, else its span name without an
    `invoke_agent` prefix. A guardrail that records itself as an agent is not one."""
    name = _named(_at(_attributes(span), "gen_ai.agent.name"))
    name = name or _AGENT_WRAPPER.sub("", str(span.get("span_name") or "")).strip()
    return "" if "guardrail" in name.lower() else name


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


def _usable(text: str) -> str:
    return "" if text.strip().lower() in _NO_CONTENT else text


# ---------------------------------------------------------------- blanks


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


def already_in_place_text(
    t: Tallies,
    rules: Iterable[Mapping[str, Any]] = (),
) -> str:
    """The checks the agent already runs, as the tool loop is told them: its guardrail
    and evaluator steps, its guard or rail steps recorded as other kinds, and the
    task's own rules in Arthur that are on, by name, type and catalog key."""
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
