"""Renders one trace as compact text for a model: its ask, its answer, why steps
failed, and its steps with tool inputs and outputs shortened.

Works on a trace's spans as flat dicts in start order, the shape `TraceResponse` takes
as JSON once its span tree is flattened (`trace_spans`). Standard library only.
"""

import json
import re
from typing import Any, Mapping, Optional, Sequence

from arthur_common.models.response_schemas import TraceResponse

MAX_STEPS = 20
# One trace's outline, at most.
TRACE_CHARS = 1_200
STEP_CHARS = 120
ASK_CHARS = 300
# How much of a retrieval step's first document an outline shows.
DOCUMENT_CHARS = 120
# And how much of why a step failed.
ERROR_CHARS = 160
# Kinds of step that check the agent's traffic: checks it already runs, never tools.
CHECK_KINDS = ("GUARDRAIL", "EVALUATOR")
# Kinds that are never a tool step, whatever their attributes name.
NOT_TOOL_KINDS = ("LLM", "AGENT", "RETRIEVER", "EMBEDDING", "RERANKER", *CHECK_KINDS)
# The most distinct error messages an outline shows.
MAX_ERRORS = 3

# A tool that hands the work to another agent (`handoff to Billing`, `transfer_to_x`,
# `delegate_task_to_member`): routing, not a tool doing work.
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


def one_line(value: Any, chars: Optional[int]) -> str:
    """`value` on one line, non-text content replaced, at most `chars` long; all of it
    when `chars` is None."""
    text = " ".join(plain_text(value).split())
    return text if chars is None else text[:chars]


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


def first_named(*values: Any) -> str:
    """The first value that is a non-empty name."""
    return next((v.strip() for v in values if isinstance(v, str) and v.strip()), "")


def span_attributes(span: Mapping[str, Any]) -> dict[str, Any]:
    raw = span.get("raw_data")
    attributes = raw.get("attributes") if isinstance(raw, dict) else None
    return attributes if isinstance(attributes, dict) else {}


def value_ending(data: Any, path: str) -> Any:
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


def value_at(data: Any, path: str) -> Any:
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
            found = value_at(data[key], ".".join(parts[i:]))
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
    operation = value_at(span_attributes(span), "gen_ai.operation.name")
    return GEN_AI_KINDS.get(str(operation or "").strip().lower(), "")


def loaded_json(value: Any) -> Any:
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
    value = loaded_json(value)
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
    value = loaded_json(value_at(span_attributes(span), "gen_ai.system_instructions"))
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
    attributes = span_attributes(span)
    return _messages(value_at(attributes, "llm.output_messages")) or _gen_ai_messages(
        value_at(attributes, "gen_ai.output.messages")
        or value_at(attributes, "gen_ai.completion"),
        role="assistant",
    )


def _input_messages(span: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What a model call was given: OpenInference `llm.input_messages`, else the
    OpenTelemetry GenAI system instructions and `gen_ai.input.messages`, else
    `gen_ai.prompt`."""
    attributes = span_attributes(span)
    return _messages(value_at(attributes, "llm.input_messages")) or [
        *_system_instructions(span),
        *_gen_ai_messages(
            value_at(attributes, "gen_ai.input.messages")
            or value_at(attributes, "gen_ai.prompt"),
        ),
    ]


def _tool_io(span: Mapping[str, Any]) -> tuple[Any, Any]:
    """A tool step's input and output: the engine's fields, else the OpenTelemetry
    GenAI call arguments and result."""
    attributes = span_attributes(span)
    return (
        span.get("input_content")
        or value_at(attributes, "gen_ai.tool.call.arguments")
        or value_ending(attributes, "tool.call.arguments"),
        span.get("output_content")
        or value_at(attributes, "gen_ai.tool.call.result")
        or value_ending(attributes, "tool.call.result"),
    )


def span_key(span: Mapping[str, Any], i: int) -> str:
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
    tool_ids: set[Any] = set()
    pending: list[tuple[str, str, str]] = []
    for i, s in enumerate(spans):
        kind = kind_of(s)
        if kind == "LLM":
            pending = [c for m in _output_messages(s) for c in _tool_calls(m)]
            continue
        attributes = span_attributes(s)
        own = first_named(
            value_at(attributes, "tool.name"),
            value_at(attributes, "gen_ai.tool.name"),
            value_ending(attributes, "tool.definition.name"),
        )
        marked = marked_tool(s.get("span_name"))
        if kind in NOT_TOOL_KINDS or (kind != "TOOL" and not own and not marked):
            continue
        call_id = str(
            value_at(attributes, "tool_call.id")
            or value_at(attributes, "gen_ai.tool.call.id")
            or ""
        )
        call = None
        # A step inside another is left out below, so it takes no call from the
        # steps after it.
        if s.get("parent_span_id") not in tool_ids:
            call = next((c for c in pending if call_id and c[0] == call_id), None)
            call = call or (pending[0] if pending else None)
        if call is not None:
            pending.remove(call)
        called = call[1] if call is not None and call[1] != "?" else ""
        names[span_key(s, i)] = own or called or unwrapped(s.get("span_name"))
        if s.get("span_id"):
            tool_ids.add(s.get("span_id"))
    return {
        span_key(s, i): names[span_key(s, i)]
        for i, s in enumerate(spans)
        if span_key(s, i) in names and s.get("parent_span_id") not in tool_ids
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


def _tool_line(
    name: str,
    ok: bool,
    given: Any,
    returned: Any,
    chars: Optional[int] = STEP_CHARS,
) -> str:
    if routing(name):
        return f"HANDS WORK TO  {name}  in: {one_line(given, chars)}"
    return (
        f"TOOL  {name}  {'ok' if ok else 'FAILED'}  "
        f"in: {one_line(given, chars)}  out: {one_line(returned, chars)}"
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
    message = first_named(
        value_at(raw.get("status"), "message"), span.get("status_message")
    )
    for event in raw.get("events") or []:
        if message:
            break
        if isinstance(event, dict) and event.get("name") == "exception":
            message = first_named(
                value_at(event.get("attributes"), "exception.message")
            )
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
        if (key := span_key(s, i)) in names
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
        line = f"error:  {names.get(span_key(s, i)) or s.get('span_name') or '?'}: {message}"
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
    name = first_named(value_at(span_attributes(span), "gen_ai.agent.name"))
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
        out[span_key(s, i)] = name
    return out


def _call_id(span: Mapping[str, Any]) -> str:
    attributes = span_attributes(span)
    return str(
        value_at(attributes, "tool_call.id")
        or value_at(attributes, "gen_ai.tool.call.id")
        or ""
    )


def _steps_from_history(
    last_llm: Mapping[str, Any],
    spans: Sequence[Mapping[str, Any]],
    names: Mapping[str, str],
    chars: Optional[int] = STEP_CHARS,
) -> list[str]:
    """The steps as the last model call's message history tells them. Whether a tool
    failed comes from the tool steps of the trace, matched by call id, else by the
    tool's resolved name in order."""
    by_id: dict[str, bool] = {}
    by_name: dict[str, list[bool]] = {}
    failing = _failed_steps(spans)
    for i, s in enumerate(spans):
        if span_key(s, i) not in names:
            continue
        ok = span_key(s, i) not in failing
        if _call_id(s):
            by_id[_call_id(s)] = ok
        by_name.setdefault(names[span_key(s, i)], []).append(ok)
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
            name = (call[1] if call[1] != "?" else "") or first_named(
                message.get("name")
            )
            name = name or "?"
            known = by_name.get(name) or []
            ok = known.pop(0) if known else True
            if call[0] and call[0] in by_id:
                ok = by_id[call[0]]
            # The result the model was given can say so too.
            ok = ok and not marks_error(_message_text(message))
            steps.append(
                _tool_line(name, ok, call[2], _message_text(message), chars),
            )
    return steps


def _steps_from_spans(
    spans: Sequence[Mapping[str, Any]],
    names: Mapping[str, str],
    skip: Optional[Mapping[str, Any]] = None,
    agents: Optional[Mapping[str, str]] = None,
    chars: Optional[int] = STEP_CHARS,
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
        elif span_key(s, i) in names:
            steps.append(
                _tool_line(
                    names[span_key(s, i)],
                    span_key(s, i) not in failing,
                    *_tool_io(s),
                    chars,
                ),
            )
        elif kind in CHECK_KINDS:
            steps.append(
                f"CHECK {name}  {'ok' if not failed(s) else 'FAILED'}  "
                f"in: {one_line(s.get('input_content'), chars)}",
            )
        elif kind == "RETRIEVER":
            steps.append(
                f"{kind}  {name}  in: {one_line(s.get('input_content'), chars)}"
                + _documents(s),
            )
        elif kind == "AGENT":
            steps.append(
                f"{kind}  {name}  in: {one_line(s.get('input_content'), chars)}",
            )
        if agents and len(steps) > before and agents.get(span_key(s, i)):
            steps[-1] = f"[{agents[span_key(s, i)]}] {steps[-1]}"
    return steps


def _documents(span: Mapping[str, Any]) -> str:
    """What a retrieval step found: how many documents, and the start of the first."""
    documents = loaded_json(value_at(span_attributes(span), "retrieval.documents"))
    if not isinstance(documents, list):
        return ""
    first = documents[0] if documents else None
    text = value_at(first, "document.content") if isinstance(first, dict) else first
    text = one_line(text if isinstance(text, str) else "", DOCUMENT_CHARS)
    return f"  documents: {len(documents)}" + (f", first: {text}" if text else "")


def _capped(steps: list[str], room: int = TRACE_CHARS) -> list[str]:
    """At most MAX_STEPS steps in about `room` characters: the first ones and the
    last one, how many were left out between them said. How a trace ends says most."""
    if not steps or (
        len(steps) <= MAX_STEPS and sum(len(x) + 3 for x in steps) <= room
    ):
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
    return span.get(f"{side}_content") or value_at(
        span_attributes(span), f"{side}.value"
    )


def _usable(text: str) -> str:
    return "" if text.strip().lower() in _NO_CONTENT else text


def _first_ask(llm_spans: Sequence[Mapping[str, Any]]) -> str:
    """The last user message the first model call was given: the current turn's, when
    it carries earlier turns."""
    for span in llm_spans[:1]:
        for message in reversed(_input_messages(span)):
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


def _ask_and_answer(
    spans: Sequence[Mapping[str, Any]],
    chars: Optional[int] = ASK_CHARS,
) -> tuple[Any, str, str]:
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
    ask = one_line(ask or unwrapped_text(_first_ask(llm_spans)), chars)
    answer = one_line(answer or _last_answer(llm_spans), chars)
    return turn, ask, answer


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


def trace_spans(trace: TraceResponse) -> list[dict[str, Any]]:
    """Every span of a trace as JSON, flat, in start order. A span with no parent among
    them keeps `parent_span_id` as the source gave it."""
    spans: list[dict[str, Any]] = []
    pending = list(trace.model_dump(mode="json")["root_spans"])
    while pending:
        span = pending.pop()
        spans.append(span)
        pending += span.get("children") or []
    spans.sort(key=lambda s: str(s.get("start_time") or ""))
    return spans


def outline(
    spans: Sequence[Mapping[str, Any]],
    limit: int = TRACE_CHARS,
    full: bool = False,
) -> str:
    """One whole trace as its ask, its answer and its steps. An outline is at most
    `limit` characters, each step shortened; `full` keeps every step whole. When its
    AGENT spans name more than one agent, the steps are the spans in start order, each
    labelled with its agent. Otherwise, when the last model call carries the
    conversation so far (more than one message besides the system prompt), the steps
    come from that history from its last user message on, and the earlier turns are
    counted; otherwise from the spans in start order."""
    step_chars = None if full else STEP_CHARS
    turn, ask, answer = _ask_and_answer(spans, None if full else ASK_CHARS)
    llm_spans = [s for s in spans if kind_of(s) == "LLM"]
    names = tool_names(spans)
    agents = agents_of(spans)
    earlier = 0
    if len({a for a in agents.values() if a}) > 1:
        # Sub-agents: the last model call is only the last agent's; walk them all.
        steps = _steps_from_spans(spans, names, turn, agents, step_chars)
    elif llm_spans and len(_history(llm_spans[-1])) > 1:
        earlier = this_turn(_history(llm_spans[-1]))[0]
        steps = _steps_from_history(llm_spans[-1], spans, names, step_chars)
    else:
        steps = _steps_from_spans(spans, names, turn, chars=step_chars)
    head = [
        f"ask:    {ask}",
        f"answer: {answer}",
        *([f"earlier turns in this conversation: {earlier}"] if earlier else []),
        *_error_lines(spans),
        "steps:",
    ]
    if full:
        return "\n".join(
            [*head, *(f"  {step}" for step in steps or ["(no steps recorded)"])],
        )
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
