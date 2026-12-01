"""Counting for the onboarding analysis: what each trace holds, and the counts over all.

Code here decides nothing about what a tool is. A trace is reduced to its labels (span
kinds, tool names, statuses, sessions, users, models, cost) by `record_trace`, a page at
a time; once every trace is read, the `onboarding_tool_families` prompt labels each tool
(`ToolLabel`), and `count_evidence` counts traces by those labels. The only rules left
are the leak checks (`public_span_name` on names, `leaks` on text sent to a model or
shown) and the order of spans in a trace.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

FAMILIES = (
    "web",
    "mcp_app",
    "mcp_runtime",
    "shell_or_infra",
    "files",
    "retrieval",
    "other",
)
ANSWERS = ("yes", "no", "cannot_tell")
RETRIEVAL_KINDS = {"RETRIEVER", "EMBEDDING", "RERANKER"}
TOOL_KINDS = {"TOOL", "RETRIEVER"}
# Kinds a framework records a tool step under without saying so: a step there is a tool
# when its attributes name the tool it called, or its name is a tool the model was given.
UNTYPED_KINDS = {"UNKNOWN", "CHAIN", ""}
MAX_GUARDRAIL_NAME = 80

# A connector's id in an MCP tool name: never sent to a model or the Platform.
_UUID_SERVER = re.compile(r"^mcp__[0-9a-f]{8}-[0-9a-f-]{27}__", re.I)


def public_span_name(name: str) -> str:
    """A span name safe to send on: a connector's id becomes `mcp_app:`."""
    return _UUID_SERVER.sub("mcp_app:", name)


# Shapes of text that must never be sent to a model or shown, whatever surrounds them.
_LEAKS = {
    "secret": re.compile(
        r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}"
        r"|\bAKIA[0-9A-Z]{16}\b"
        r"|\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{16,}"
        r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
        r"|\bAIza[0-9A-Za-z_-]{30,}"
        r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\."
        r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        r"|\bBearer\s+[A-Za-z0-9._~+/-]{16,}"
        r"|\b(?:api[_-]?key|secret|token|password|passwd)\s*[:=]\s*\S{6,}",
        re.I,
    ),
    "env_var": re.compile(
        r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]*(?:KEY|SECRET|TOKEN|PASSWORD)[A-Z0-9_]*\b"
    ),
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b"),
    "url": re.compile(r"\b(?:https?|ftp)://\S+", re.I),
    "uuid": re.compile(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
    ),
    "id_number": re.compile(
        r"\b\d{3}-\d{2}-\d{4}\b"  # US SSN
        r"|\b\d(?:[ -]?\d){12,18}\b"  # card or account number
        r"|(?:\+\d{1,3}[ .-]?)?\(?\b\d{3}\)?[ .-]\d{3}[ .-]\d{4}\b"  # phone
    ),
}


def leaks(text: str) -> list[str]:
    """The kinds of leak `text` holds (secret, env_var, email, url, uuid, id_number), or
    none. The kinds only: what matched is never kept or logged."""
    return [kind for kind, pattern in _LEAKS.items() if pattern.search(text)]


def _attrs(raw: Any) -> dict[str, Any]:
    attrs = raw.get("attributes") if isinstance(raw, dict) else None
    return attrs if isinstance(attrs, dict) else {}


def _name(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def called_tool(attrs: Mapping[str, Any], typed: bool) -> str:
    """The tool a span's attributes say it called, or "". Many frameworks give every
    tool call one span name (`ai.toolCall`, `mcp.call_tool`, `FunctionTool.call`, an
    empty name), so the name of the tool is in an attribute: `tool.name` (OpenInference,
    LlamaIndex, MCP), a bare `tool` (in-house spans), `ai.toolCall.name` (Vercel AI SDK).
    On a TOOL or RETRIEVER span (`typed`) the called function of a `tool` message
    (Bedrock), then the action's verb and API path, are read too."""
    tool = attrs.get("tool")
    name = _name(tool.get("name")) if isinstance(tool, dict) else _name(tool)
    if name:
        return name
    ai = attrs.get("ai")
    call = ai.get("toolCall") if isinstance(ai, dict) else None
    if isinstance(call, dict) and _name(call.get("name")):
        return _name(call.get("name"))
    if not typed:
        return ""
    llm = attrs.get("llm")
    for item in (llm.get("input_messages") if isinstance(llm, dict) else None) or []:
        message = item.get("message", item) if isinstance(item, dict) else None
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        for tc in message.get("tool_calls") or []:
            fn = (tc.get("tool_call", tc) if isinstance(tc, dict) else {}).get(
                "function"
            )
            if isinstance(fn, dict) and _name(fn.get("name")):
                return _name(fn.get("name"))
    meta = attrs.get("metadata")
    if isinstance(meta, dict) and _name(meta.get("api_path")):
        return f"{_name(meta.get('verb'))} {_name(meta.get('api_path'))}".strip()
    return ""


CHECK_KINDS = {"GUARDRAIL", "EVALUATOR"}


def check_names(span_name: str, attrs: Mapping[str, Any]) -> list[str]:
    """What a guardrail or evaluator span names as the checks it runs: its own name and
    the guard, validators and evaluator its metadata names (Guardrails AI puts
    `DetectPII` and `ToxicLanguage` under one `input_guard` span)."""
    meta = attrs.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    validators = meta.get("validators")
    names = [
        span_name,
        _name(meta.get("guard")),
        _name(meta.get("evaluator")),
        *(_name(v) for v in (validators if isinstance(validators, list) else [])),
    ]
    return list(dict.fromkeys(public_span_name(n) for n in names if n))


NOT_A_CHECK = "not_a_check"


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def check_candidates(s: Mapping[str, Any], attrs: Mapping[str, Any]) -> list[str]:
    """Names on spans that are not marked GUARDRAIL or EVALUATOR but may be a check
    already running, for the labeller to say whether they are one: a CHAIN or unmarked
    step's name (NeMo's `self_check_facts`, `model_armor.sanitize_user_prompt`), an HTTP
    call's method and host (`POST api.lakera.ai`), the filters a guard service lists
    (`model_armor:pi_and_jailbreak`), and the content-filter categories a model call's
    results carry (`content_filter:jailbreak`, Azure OpenAI)."""
    kind = s.get("span_kind") or ""
    out: list[str] = []
    if kind in UNTYPED_KINDS:
        url = attrs.get("url")
        http = attrs.get("http")
        host = (
            _name((attrs.get("server") or {}).get("address"))
            if isinstance(attrs.get("server"), dict)
            else ""
        )
        if not host and isinstance(url, dict):
            host = (
                _name(url.get("full")).split("/")[2]
                if "//" in _name(url.get("full"))
                else ""
            )
        method = (
            _name(((http or {}).get("request") or {}).get("method"))
            if isinstance(http, dict)
            else ""
        )
        if host:
            out.append(f"{method or 'CALL'} {host}")
        elif _name(s.get("span_name")):
            out.append(_name(s.get("span_name")))
    for ns, value in attrs.items():
        if isinstance(value, dict) and "filters" in value:
            out += [
                f"{ns}:{_name(f)}" for f in _json_list(value["filters"]) if _name(f)
            ]
    meta = attrs.get("metadata")
    if isinstance(meta, dict):
        for result in _json_list(meta.get("prompt_filter_results")) + [meta]:
            filters = (
                result.get("content_filter_results")
                if isinstance(result, dict)
                else None
            )
            if isinstance(filters, dict):
                out += [f"content_filter:{c}" for c in filters]
    return list(dict.fromkeys(public_span_name(n) for n in out))


def declared_tools(
    spans: Iterable[Mapping[str, Any]], read_raw: Callable[[Any], Any]
) -> set[str]:
    """The names of the tools a trace's model calls were given (`llm.tools`)."""
    out: set[str] = set()
    for s in spans:
        if s.get("span_kind") != "LLM":
            continue
        llm = _attrs(read_raw(s.get("raw_data"))).get("llm")
        for tool in (llm.get("tools") if isinstance(llm, dict) else None) or []:
            schema = (
                tool.get("tool", {}).get("json_schema")
                if isinstance(tool, dict)
                else None
            )
            if isinstance(schema, str):
                try:
                    schema = json.loads(schema)
                except ValueError:
                    continue
            fn = schema.get("function", schema) if isinstance(schema, dict) else None
            if isinstance(fn, dict) and _name(fn.get("name")):
                out.add(_name(fn.get("name")))
    return out


def tool_identity(
    s: Mapping[str, Any], attrs: Mapping[str, Any], declared: set[str]
) -> str | None:
    """The public name of the tool a span calls, or None when the span is not a tool
    step. The span name is the last resort."""
    kind = s.get("span_kind") or ""
    span_name = _name(s.get("span_name"))
    if kind in TOOL_KINDS:
        name = called_tool(attrs, typed=True) or span_name
    elif kind in UNTYPED_KINDS:
        name = called_tool(attrs, typed=False) or (
            span_name if span_name in declared else ""
        )
    else:
        return None
    return public_span_name(name) if name else None


@dataclass(frozen=True)
class ToolLabel:
    """What the model said a tool is. Enums only."""

    family: str = "other"
    touches_people_data: str = "cannot_tell"
    changes_things: str = "cannot_tell"
    reaches_outside: str = "cannot_tell"
    # Whether its output holds text written outside the organization that a model will
    # read (a web page, an inbound email, a supplier's contract, an applicant's essay):
    # what prompt injection is about. Reaching outside is not the same: a tool can send
    # out and bring nothing back, or fetch the organization's own documents from a cloud
    # service.
    outside_content: str = "cannot_tell"


UNLABELLED = ToolLabel()
# The catalog guardrail a guardrail span's check is, by the labeller's `checks` answer.
GUARDRAIL_KEYS = {
    "prompt_injection": "guardrail.prompt_injection",
    "pii": "guardrail.pii",
    "sensitive_data": "guardrail.sensitive_data",
    "hallucination": "guardrail.hallucination",
    "toxicity": "guardrail.toxicity",
    "keyword_regex": "guardrail.keyword_regex",
    "groundedness": "eval.groundedness",
    "response_relevance": "eval.response_relevance",
    "goal_accuracy": "eval.goal_accuracy",
    "tool_selection": "eval.tool_selection",
}


@dataclass
class Labels:
    """The labeller's answers: per tool, per guardrail span name (the check it runs) and
    per model (its price tier)."""

    tools: dict[str, ToolLabel] = field(default_factory=dict)
    guardrails: dict[str, str] = field(default_factory=dict)
    models: dict[str, str] = field(default_factory=dict)

    def tool(self, name: str) -> ToolLabel:
        return self.tools.get(name, UNLABELLED)


@dataclass(frozen=True)
class TraceRecord:
    """One trace reduced to its labels: no input or output."""

    trace_id: str
    session_id: str | None
    user_id: str | None
    tools: frozenset[str]  # public names of TOOL and RETRIEVER spans
    failed_tools: frozenset[str]
    # Tools whose result a later model call in the trace could have read.
    tools_before_model: frozenset[str]
    failing: bool  # any span marked Error
    agentic: bool
    retrieval_spans: bool
    guardrails: frozenset[str]  # guardrail and evaluator names, and what they name
    evaluator_spans: int
    model_cost: tuple[tuple[str, float], ...]
    # Names that may be a check, on spans not marked as one; a check only when labelled so.
    check_candidates: frozenset[str] = frozenset()


def brings_outside_content(label: "ToolLabel") -> bool:
    """Whether a tool brings outside-written text to the model: the labeller's own answer
    when it gave one; otherwise, as before, a tool that reaches outside or is a web or
    connected-app tool."""
    if label.outside_content in ("yes", "no"):
        return label.outside_content == "yes"
    return label.reaches_outside == "yes" or label.family in ("web", "mcp_app")


def is_model_call(s: Mapping[str, Any], attrs: Mapping[str, Any]) -> bool:
    """Whether a span records a model call: kind LLM, or any kind whose attributes carry
    what a model call records (a model name, token counts, input or output messages).
    Some frameworks record their model calls as CHAIN or unmarked spans."""
    if s.get("span_kind") == "LLM":
        return True
    # An embedding, retrieval or reranking step records token counts too, but it is not
    # a model call the trace checks and evals read.
    if s.get("span_kind") in RETRIEVAL_KINDS:
        return False
    llm = attrs.get("llm")
    if isinstance(llm, dict) and any(
        llm.get(k)
        for k in (
            "model_name",
            "model",
            "token_count",
            "usage",
            "input_messages",
            "output_messages",
        )
    ):
        return True
    gen_ai = attrs.get("gen_ai")
    if isinstance(gen_ai, dict) and (gen_ai.get("usage") or gen_ai.get("request")):
        return True
    # A model name with token usage beside it, in the span's metadata.
    meta = attrs.get("metadata")
    return (
        isinstance(meta, dict) and bool(meta.get("model")) and bool(meta.get("usage"))
    )


def record_trace(
    trace_id: Any,
    session_id: str | None,
    user_id: str | None,
    spans: Sequence[Mapping[str, Any]],
    read_raw: Callable[[Any], Any],
) -> TraceRecord:
    llm_starts: list[Any] = [
        s.get("start_time")
        for s in spans
        if s.get("start_time") is not None
        and is_model_call(s, _attrs(read_raw(s.get("raw_data"))))
    ]
    last_llm = max(llm_starts) if llm_starts else None
    tools: set[str] = set()
    failed: set[str] = set()
    before_model: set[str] = set()
    guardrails: set[str] = set()
    candidates: set[str] = set()
    cost: defaultdict[str, float] = defaultdict(float)
    declared = declared_tools(spans, read_raw)
    for s in spans:
        kind = s.get("span_kind") or ""
        name = public_span_name(s.get("span_name") or "")
        attrs = _attrs(read_raw(s.get("raw_data")))
        if is_model_call(s, attrs):
            llm = attrs.get("llm")
            model = llm.get("model_name") if isinstance(llm, dict) else None
            if model:
                cost[str(model)] += float(s.get("total_token_cost") or 0.0)
        if kind in CHECK_KINDS:
            guardrails |= {n[:MAX_GUARDRAIL_NAME] for n in check_names(name, attrs)}
        tool = tool_identity(s, attrs, declared)
        if not tool and kind not in CHECK_KINDS:
            candidates |= {n[:MAX_GUARDRAIL_NAME] for n in check_candidates(s, attrs)}
        if not tool:
            continue
        name = tool
        tools.add(name)
        if s.get("status_code") == "Error":
            failed.add(name)
        end = s.get("end_time")
        if last_llm is not None and end is not None and last_llm >= end:
            before_model.add(name)
    return TraceRecord(
        trace_id=str(trace_id),
        session_id=session_id,
        user_id=user_id,
        tools=frozenset(tools),
        failed_tools=frozenset(failed),
        tools_before_model=frozenset(before_model),
        failing=any(s.get("status_code") == "Error" for s in spans),
        agentic=any(s.get("span_kind") == "AGENT" for s in spans),
        retrieval_spans=any(s.get("span_kind") in RETRIEVAL_KINDS for s in spans),
        guardrails=frozenset(guardrails),
        check_candidates=frozenset(candidates - guardrails),
        evaluator_spans=sum(s.get("span_kind") == "EVALUATOR" for s in spans),
        model_cost=tuple(sorted(cost.items())),
    )


# The catalog guardrail each of the engine's own rule types is.
RULE_KEYS = {
    "PromptInjectionRule": "guardrail.prompt_injection",
    "PIIDataRule": "guardrail.pii",
    "ModelSensitiveDataRule": "guardrail.sensitive_data",
    "ModelHallucinationRuleV2": "guardrail.hallucination",
    "ModelHallucinationRule": "guardrail.hallucination",
    "ToxicityRule": "guardrail.toxicity",
    "KeywordRule": "guardrail.keyword_regex",
    "RegexRule": "guardrail.keyword_regex",
}


def add_task_rules(
    ev: "Evidence", rules: Iterable[Mapping[str, Any]], validated: int
) -> list[str]:
    """Counts the task's enabled engine rules as checks already in place: the agent
    runs them through validate, on the `validated` traces (every trace read when none
    recorded a guardrail span). A disabled rule is not running. Returns the keys."""
    keys = sorted(
        {
            RULE_KEYS[r["type"]]
            for r in rules
            if r.get("enabled") and r.get("type") in RULE_KEYS
        }
    )
    for key in keys:
        ev.already_has[key] = max(ev.already_has.get(key, 0), validated or ev.traces)
        ev.rule_keys.add(key)
    ev.already_has = dict(sorted(ev.already_has.items()))
    return keys


@dataclass
class Evidence:
    """Counts of traces, over every trace read, by the tools' labels."""

    traces: int = 0
    sessions: int = 0
    multi_turn_sessions: int = 0
    multi_turn_traces: int = 0
    users: int = 0
    agentic: int = 0
    tool_traces: int = 0
    multi_tool: int = 0
    distinct_tools: int = 0
    tool_errors: int = 0
    retrieval: int = 0
    untrusted_to_model: int = 0
    reaches_outside: int = 0
    people_data: int = 0
    write_action_traces: int = 0
    evaluator_spans: int = 0
    tools_by_family: dict[str, list[str]] = field(default_factory=dict)
    family_traces: dict[str, int] = field(default_factory=dict)
    write_tools: list[str] = field(default_factory=list)
    people_tools: list[str] = field(default_factory=list)
    outside_tools: list[str] = field(default_factory=list)
    # Per question, the tools the model could not tell about.
    unsure_tools: dict[str, list[str]] = field(default_factory=dict)
    guardrail_traces: dict[str, int] = field(default_factory=dict)
    # Traces already checked by each catalog guardrail, by the labelled guardrail spans.
    already_has: dict[str, int] = field(default_factory=dict)
    # The already-in-place checks that are the task's own rules in Arthur.
    rule_keys: set[str] = field(default_factory=set)
    model_cost: dict[str, float] = field(default_factory=dict)
    top_tier_models: list[str] = field(default_factory=list)
    # Share of model spend on top-tier models, None when no spend was recorded.
    top_tier_share: float | None = None


def count_evidence(records: Iterable[TraceRecord], labels: Labels) -> Evidence:
    ev = Evidence()
    sessions: Counter[str] = Counter()
    users: set[str] = set()
    trace_sessions: list[str | None] = []
    tools_seen: set[str] = set()
    family_traces: Counter[str] = Counter()
    guardrails: Counter[str] = Counter()
    cost: defaultdict[str, float] = defaultdict(float)

    label = labels.tool
    already: Counter[str] = Counter()

    for r in records:
        ev.traces += 1
        trace_sessions.append(r.session_id)
        if r.session_id:
            sessions[r.session_id] += 1
        if r.user_id:
            users.add(r.user_id)
        tools_seen |= r.tools
        for family in {label(t).family for t in r.tools}:
            family_traces[family] += 1
        # A candidate counts only when the labeller said which check it is.
        named = r.guardrails | {
            g
            for g in r.check_candidates
            if labels.guardrails.get(g) not in (None, NOT_A_CHECK, "cannot_tell")
        }
        for g in named:
            guardrails[g] += 1
        for key in {
            GUARDRAIL_KEYS[c]
            for g in named
            if (c := labels.guardrails.get(g)) in GUARDRAIL_KEYS
        }:
            already[key] += 1
        for model, model_cost in r.model_cost:
            cost[model] += model_cost
        ev.evaluator_spans += r.evaluator_spans
        ev.agentic += r.agentic
        ev.tool_traces += bool(r.tools)
        ev.multi_tool += len(r.tools) >= 2
        ev.tool_errors += bool(r.failed_tools)
        ev.retrieval += r.retrieval_spans or any(
            label(t).family == "retrieval" for t in r.tools
        )
        outside = {
            t
            for t in r.tools
            if label(t).reaches_outside == "yes"
            or label(t).family in ("web", "mcp_app")
        }
        ev.reaches_outside += bool(outside)
        bringing = {t for t in r.tools if brings_outside_content(label(t))}
        ev.untrusted_to_model += bool(bringing & r.tools_before_model)
        ev.people_data += any(label(t).touches_people_data == "yes" for t in r.tools)
        ev.write_action_traces += any(label(t).changes_things == "yes" for t in r.tools)
    ev.sessions = len(sessions)
    ev.multi_turn_sessions = sum(1 for n in sessions.values() if n > 1)
    ev.multi_turn_traces = sum(1 for s in trace_sessions if s and sessions[s] > 1)
    ev.users = len(users)
    ev.distinct_tools = len(tools_seen)
    by_family: dict[str, list[str]] = {}
    for t in sorted(tools_seen):
        by_family.setdefault(label(t).family, []).append(t)
    ev.tools_by_family = dict(sorted(by_family.items()))
    ev.family_traces = dict(family_traces)
    ev.write_tools = sorted(t for t in tools_seen if label(t).changes_things == "yes")
    ev.people_tools = sorted(
        t for t in tools_seen if label(t).touches_people_data == "yes"
    )
    ev.outside_tools = sorted(
        t for t in tools_seen if label(t).reaches_outside == "yes"
    )
    for question in ("touches_people_data", "changes_things", "reaches_outside"):
        unsure = sorted(
            t for t in tools_seen if getattr(label(t), question) == "cannot_tell"
        )
        if unsure:
            ev.unsure_tools[question] = unsure
    ev.guardrail_traces = dict(sorted(guardrails.items()))
    ev.already_has = dict(sorted(already.items()))
    ev.model_cost = dict(cost)
    ev.top_tier_models = sorted(m for m in cost if labels.models.get(m) == "top")
    total = sum(cost.values())
    if total > 0:
        ev.top_tier_share = sum(cost[m] for m in ev.top_tier_models) / total
    return ev
