"""Reads an agent's traces for the onboarding analysis, in plain Python: counts, what
the agent says about itself, the checks already in place, and the model's answer.

- `tally` counts the light span rows: the distinct sets of tools the traces use, and
  the checks the agent already runs.
- `read_declared` takes from the whole traces the model read the tool descriptions the
  agent sends.
- `can_block_text` and `already_in_place_text` write what the tool loop's first
  message says of the checks the agent can and already does run.
- `parse_understanding` and `parse_recommendation` check the model's answer.

Standard library and the other onboarding modules only; `read` does the reading.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

from services.onboarding.read import plain_text
from services.onboarding.result import RULE_KEYS

TOOL_DESCRIPTION_CHARS = 160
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
# `delegate_task_to_member`): routing, never counted as a tool.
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
class Tallies:
    # The traces that use each distinct set of tool names, in the order read.
    tool_sets: dict[tuple[str, ...], list[str]] = field(default_factory=dict)
    # Guardrail and evaluator steps, by (name, kind): checks the agent already runs.
    checks: Counter[tuple[str, str]] = field(default_factory=Counter)
    # Steps of other kinds whose name says they are a guard or a rail, by (name, kind).
    guard_steps: Counter[tuple[str, str]] = field(default_factory=Counter)


def tally(
    traces: Sequence[Mapping[str, Any]],
    spans: Iterable[Mapping[str, Any]],
) -> Tallies:
    """Counts over the trace list rows and their trimmed span rows."""
    t = Tallies()
    tools_of: dict[str, set[str]] = {str(tr["trace_id"]): set() for tr in traces}
    spans = list(spans)
    # A tool step inside another tool step is the same call recorded twice (the
    # client and the server side of an MCP call, a wrapper and the function it runs):
    # only the outer one is counted.
    tool_ids = {
        (str(s.get("trace_id")), s.get("span_id"))
        for s in spans
        if s.get("span_id") and row_tool(s)
    }
    for s in spans:
        trace_id = str(s.get("trace_id"))
        kind = s.get("span_kind") or NO_KIND
        name = str(s.get("span_name") or "")
        if kind in CHECK_KINDS:
            t.checks[(name, kind)] += 1
        elif guard_step(s):
            t.guard_steps[(name, kind)] += 1
        name = row_tool(s) or ""
        if not name or (trace_id, s.get("parent_span_id")) in tool_ids:
            continue
        # A tool that hands the work to another agent is not one of its tools.
        if routing(name):
            continue
        tools_of.setdefault(trace_id, set()).add(name)
    for trace_id, names in tools_of.items():
        t.tool_sets.setdefault(tuple(sorted(names)), []).append(trace_id)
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


def _output_messages(span: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What a model call returned: OpenInference `llm.output_messages`, else the
    OpenTelemetry GenAI `gen_ai.output.messages`, else `gen_ai.completion`."""
    attributes = _attributes(span)
    return _messages(_at(attributes, "llm.output_messages")) or _gen_ai_messages(
        _at(attributes, "gen_ai.output.messages")
        or _at(attributes, "gen_ai.completion"),
        role="assistant",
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
    """The tool descriptions the agent sends in the whole traces read."""

    tool_descriptions: dict[str, str] = field(default_factory=dict)

    def add_tool(self, name: Optional[str], description: str) -> None:
        if not name:
            return
        description = one_line(description, TOOL_DESCRIPTION_CHARS)
        # A description is kept over none.
        if description or name not in self.tool_descriptions:
            self.tool_descriptions[name] = description


def read_declared(whole_traces: Iterable[Sequence[Mapping[str, Any]]]) -> Declared:
    """Tool descriptions from the tools the model calls were given (`llm.tools`) and
    from the tool steps themselves (`tool.description`, `tool.json_schema`), under the
    tool's resolved name."""
    declared = Declared()
    for spans in whole_traces:
        names = tool_names(spans)
        for i, span in enumerate(spans):
            attributes = _attributes(span)
            if kind_of(span) == "LLM":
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
    """The understanding in the tool loop's final answer, or None when it is not one: what the agent is in short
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
