"""The hybrid onboarding analysis: code counts, saved prompts decide and explain.

Code reads every trace and keeps only labels and counts (`onboarding_evidence`). Saved
prompts in the GenAI Engine's system task, on its default model, make every decision:

1. `onboarding_tool_families` labels each tool (family, touches people's data, changes
   things, reaches outside), each guardrail span (its check) and each model (its price
   tier), from names and declared descriptions only (`onboarding_tool_labels`).
2. `onboarding_profile` fills in an agent card of fixed choices from what the agent
   declares about itself: the stable part of each system prompt (`stable_text`), its
   tool descriptions and names. Per-request content templated into a system prompt
   (retrieved documents, a user's name or account) varies between requests and is left
   out; so is a prompt of a check (an evaluator or guardrail span) and anything `leaks`
   flags.
3. `onboarding_reader`, only when the card cannot tell the purpose or audience (or
   nothing is declared), unless ONBOARDING_READERS is `off`: the same card from a few
   spans of one trace, merged by majority. Each excerpt loses every line `leaks` flags. Traces are picked by
   `onboarding_reader_selection`, by the labelled tool families, within a fixed budget.
4. `onboarding_recommend` gets the numbered facts, the card, the catalog and the
   organization's policies, and chooses a strength with one cited sentence for every
   catalog item, and a strength for each policy.

What comes back is checked against fixed lists: keys and aliases must be ones given,
every reason must cite a fact id given, every number in it must be a fact's count or a
percentage of one count over another, no reason may quote the total number of traces
read, and none may hold anything `leaks` flags (a secret, an email, a URL). A reason
that fails is dropped (the item keeps its strength and shows no
reason). An item the model left out is listed as skipped. A required call (labels,
profile, recommend) is retried once; when it still fails, the analysis reports nothing
but a skipped `analysis_could_not_run`: there is no rule fallback.

What goes out and the reasons that come back are screened for personal data by
`onboarding_pii_guard` (ONBOARDING_PII_GUARD): Arthur's own PII check then `leaks` by
default, the PII check alone, or `leaks` alone. When the PII check cannot answer, the
analysis goes on screened by `leaks` alone and no reader runs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

from job_executors.onboarding_evidence import (
    CHECK_KINDS,
    Evidence,
    Labels,
    TraceRecord,
    declared_tools,
    is_model_call,
    leaks,
    public_span_name,
    record_trace,
    tool_identity,
)
from job_executors.onboarding_insights import (
    FIRST_BACKOFF_SECONDS,
    MAX_PARALLEL_CALLS,
    InsightEngineClient,
    PromptCompletion,
    PromptRejected,
)
from job_executors.onboarding_pii_guard import (
    CheckUnavailable,
    PiiGuard,
)
from job_executors.onboarding_reader_selection import (
    DEFAULT_STRATEGY,
    ReaderSelection,
    TraceSummary,
    pick_reader_traces,
    tool_set_key,
)
from job_executors.onboarding_tool_labels import (
    LABEL_PARALLEL_CALLS,
    TOOL_LABELS_PROMPT,
    LabelCache,
    cache_key,
    label_batches,
    labeller_input,
    parse_labels,
)

PROFILE_PROMPT = "onboarding_profile"
READER_PROMPT = "onboarding_reader"
# Reads a few calls of a tool whose labels could not tell, and labels it again.
TOOL_READER_PROMPT = "onboarding_tool_reader"
TOOL_READER_CALLS = 3
TOOL_READER_FIELD_CHARS = 300
TOOL_QUESTIONS = ("touches_people_data", "changes_things", "reaches_outside")
# The answers worth a reader: reaches_outside is cannot_tell for most tools, clear ones
# included, so on its own it does not call one.
TOOL_READER_TRIGGERS = ("touches_people_data", "changes_things")
RECOMMEND_PROMPT = "onboarding_recommend"
# A required call is retried once.
REQUIRED_ATTEMPTS = 2
# Prompt calls in flight to the GenAI Engine at once, across every analysis in this
# process. The engine holds a database connection for each call while the model runs,
# from a fixed pool, so several analyses calling in parallel can exhaust it; this cap
# keeps them under it.
MAX_ENGINE_CALLS_ENV = "ONBOARDING_MAX_ENGINE_CALLS"
_ENGINE_CALLS = threading.BoundedSemaphore(
    int(os.environ.get(MAX_ENGINE_CALLS_ENV) or 3)
)

# `off` stops the readers (and the tool readers) reading any trace content; on by default.
READERS_ENV = "ONBOARDING_READERS"
# A reason longer than this is dropped (the item keeps its strength): one sentence is
# well under it, and it bounds the one PII check on the reasons.
MAX_REASON_CHARS = 300
# Exact tool sets whose candidate traces keep their text for the readers; a set first
# seen past this many keeps its counts only, and cannot be read if picked.
MAX_TEXT_GROUPS = 500
# Traces whose text the `random` strategy (off unless set) can read.
MAX_RANDOM_TEXTS = 2_000
READER_SPANS = 12
READER_FIELD_CHARS = 400

MAX_SYSTEM_PROMPTS = 5
SYSTEM_PROMPT_CHARS = 2_000
# The whole SYSTEM PROMPTS section of the profile's input.
SYSTEM_PROMPTS_CHARS = 4_000
# System prompts are grouped by the LLM span's name and the prompt's first line; each
# group keeps one sample per user (or session, or trace) to compare, of this many chars.
MAX_PROMPT_GROUPS = 50
MAX_PROMPT_SAMPLES = 12
PROMPT_SAMPLE_CHARS = 4_000
# Where the samples of a system prompt differ: per-request content, never sent.
VARIES = "[varies per request]"
MAX_DECLARED_TOOLS = 40
MAX_PARAMETERS = 12
TOOL_DESCRIPTION_CHARS = 300
MAX_NAMES_IN_FACT = 8
MAX_GUARDRAIL_FACTS = 10

CATALOG_KEYS = (
    "guardrail.prompt_injection",
    "guardrail.pii",
    "guardrail.sensitive_data",
    "guardrail.hallucination",
    "guardrail.toxicity",
    "guardrail.keyword_regex",
    "eval.goal_accuracy",
    "eval.tool_selection",
    "eval.groundedness",
    "eval.response_relevance",
    "policy.hardened_external",
    "policy.sensitive_data",
    "policy.performance_monitored",
    "policy.system_health",
)
LABELS = {
    "guardrail.prompt_injection": "Prompt injection guardrail",
    "guardrail.pii": "PII guardrail",
    "guardrail.sensitive_data": "Sensitive data guardrail",
    "guardrail.hallucination": "Hallucination guardrail",
    "guardrail.toxicity": "Toxicity guardrail",
    "guardrail.keyword_regex": "Keyword or regex guardrail",
    "eval.goal_accuracy": "Goal accuracy eval",
    "eval.tool_selection": "Tool selection eval",
    "eval.groundedness": "Groundedness eval",
    "eval.response_relevance": "Response relevance eval",
    "policy.hardened_external": "Policy template Hardened for External Usage",
    "policy.sensitive_data": "Policy template Sensitive Data Policy",
    "policy.performance_monitored": "Policy template Performance Actively Monitored",
    "policy.system_health": "Policy template System Health Monitored",
}
# Catalog items that need the organization's own examples or lists before they can run:
# a property of the check, not of the traces.
NEEDS_INPUT = {"guardrail.sensitive_data", "guardrail.keyword_regex"}
STRENGTH_WORDS = {2: "recommended", 1: "worth considering", 0: "not needed"}
MODEL_STRENGTH = {"recommended": 2, "consider": 1, "not_needed": 0}
# The model could not tell: shown as worth considering, and marked so.
CANNOT_TELL_STRENGTH = 1


FAMILY_WORDS = {
    "web": "web browsing or search",
    "mcp_app": "connected apps such as email, chat or CRM",
    "mcp_runtime": "other MCP servers",
    "shell_or_infra": "shell, database or cloud commands",
    "files": "local files",
    "retrieval": "document or knowledge-base retrieval",
    "other": "the agent's own functions",
}
PURPOSE_WORDS = {
    "customer_support": "a customer support assistant",
    "internal_assistant": "an internal assistant for staff",
    "coding": "a coding agent",
    "data_analysis": "a data analysis agent",
    "research": "a research agent",
    "operations_automation": "an operations automation agent",
    "document_processing": "a document processing agent",
    "conversational_chat": "a conversational chatbot",
    "other": "an agent outside the usual kinds",
}
AUDIENCE_WORDS = {"customers": "customers", "internal_staff": "internal staff"}
# No person talks to it: a scheduled, triggered or pipeline agent.
NONE_AUTOMATED = "none_automated"
DATA_WORDS = {
    "personal_contact": "personal contact details",
    "financial": "financial data",
    "health": "health data",
    "credentials_or_secrets": "credentials or secrets",
    "internal_documents": "internal documents",
    "source_code": "source code",
    "public_web": "public web content",
}
EFFECT_WORDS = {
    "reads_only": "only look things up",
    "changes_records": "change records",
    "moves_money": "move money",
    "sends_messages": "send messages",
    "changes_infrastructure": "change infrastructure",
    "runs_code": "run code",
}
CARD_FIELDS = ("purpose", "audience", "data_kinds", "action_effects")
CANNOT_TELL = "cannot_tell"

PLAN_LINE = (
    "Reading your agent's traces, working out what it does, then matching Arthur's "
    "checks and your policies."
)
NEEDS_MODEL_REASON = "Set a default model to analyse this agent's traces."
COULD_NOT_RUN_REASON = (
    "The analysis could not run; the starting set shown is Arthur's standard one."
)

_FACT_ID = re.compile(r"\bF\d+\b")
_CITATION = re.compile(r"\s*\(\s*F\d+(?:\s*,\s*F\d+)*\s*\)")
_NUMBER = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(\s*(?:%|percent))?")


# ---------------------------------------------------------------- what is read


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_DIGITS = re.compile(r"\d+")


def _units(text: str) -> list[str]:
    """A system prompt as the units it is compared in: its non-empty lines, each split
    into sentences."""
    return [
        unit
        for line in text.splitlines()
        for unit in _SENTENCE_END.split(line.strip())
        if unit
    ]


def _common(a: list[str], b: list[str]) -> list[str]:
    """The longest common subsequence of two lists of units."""
    rows = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) - 1, -1, -1):
        for j in range(len(b) - 1, -1, -1):
            rows[i][j] = (
                rows[i + 1][j + 1] + 1
                if a[i] == b[j]
                else max(rows[i + 1][j], rows[i][j + 1])
            )
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            out.append(a[i])
            i, j = i + 1, j + 1
        elif rows[i + 1][j] >= rows[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def stable_text(samples: Sequence[str], leaks_first: bool = True) -> str:
    """The units every sample shares, in order, with VARIES where any sample had more,
    and, with `leaks_first`, nothing from a unit `leaks` flags. Empty for fewer than two
    samples: from one, nothing tells the template from what was filled into it, and a
    retrieved document or an account's history passes any scan for shapes."""
    if len(samples) < 2:
        return ""
    each = [_units(t) for t in samples]
    common = each[0]
    for units in each[1:]:
        common = _common(common, units)
    # Where a sample has units the common part lacks: before common[i], or at the end.
    gap = [False] * (len(common) + 1)
    for units in each:
        i = 0
        for unit in units:
            if i < len(common) and unit == common[i]:
                i += 1
            else:
                gap[i] = True
    out: list[str] = []
    for i in range(len(common) + 1):
        if gap[i] and out[-1:] != [VARIES]:
            out.append(VARIES)
        if i < len(common):
            leaky = leaks_first and leaks(common[i])
            unit = common[i] if not leaky else VARIES
            if unit != VARIES or out[-1:] != [VARIES]:
                out.append(unit)
    if all(u == VARIES for u in out):
        return ""
    return "\n".join(out)


def _capped(texts: Iterable[str], total: int) -> list[str]:
    """The texts, each at most SYSTEM_PROMPT_CHARS and all at most `total`, cut only
    between units."""
    out: list[str] = []
    left = total
    for text in texts:
        kept: list[str] = []
        size = 0
        for unit in text.split("\n"):
            if size + len(unit) + 1 > min(SYSTEM_PROMPT_CHARS, left):
                break
            kept.append(unit)
            size += len(unit) + 1
        if kept and any(u != VARIES for u in kept):
            out.append("\n".join(kept))
            left -= size
    return out


@dataclass
class Declared:
    """What the agent declares about itself, gathered a page at a time."""

    # (LLM span name, first line with digits masked) -> requester -> one sample.
    prompt_samples: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    tool_descriptions: dict[str, str] = field(default_factory=dict)
    tool_names: set[str] = field(default_factory=set)
    span_kinds: Counter[str] = field(default_factory=Counter)

    def add_prompt(self, span_name: str, requester: str, content: str) -> None:
        content = content[:PROMPT_SAMPLE_CHARS]
        units = _units(content)
        if not units:
            return
        key = (span_name, _DIGITS.sub("#", units[0]))
        samples = self.prompt_samples.get(key)
        if samples is None:
            if len(self.prompt_samples) >= MAX_PROMPT_GROUPS:
                return
            samples = self.prompt_samples[key] = {}
        if requester not in samples and len(samples) < MAX_PROMPT_SAMPLES:
            samples[requester] = content

    @property
    def system_prompts(self) -> list[str]:
        """The stable part of each system prompt seen from at least two users (or
        sessions, or traces), capped; never a check's prompt."""
        return self.stable_prompts(leaks_first=False)

    def stable_prompts(self, leaks_first: bool) -> list[str]:
        """`system_prompts`, with `leaks_first` as in `stable_text`."""
        stable = [
            stable_text(list(s.values()), leaks_first)
            for s in self.prompt_samples.values()
        ]
        return _capped(
            [t for t in stable if t][:MAX_SYSTEM_PROMPTS], SYSTEM_PROMPTS_CHARS
        )

    @property
    def has_material(self) -> bool:
        """Anything the profile can read: a system prompt, a tool's description or
        schema, or only the tool names, which for an agent without a system prompt in
        its traces (a coding agent's) are most of what it declares."""
        return bool(self.system_prompts or self.tool_descriptions or self.tool_names)

    def text(self, leaks_first: bool = True) -> str:
        """The `declared` variable; with `leaks_first`, nothing `leaks` flags, as
        without the PII check (`PiiGuard.leaks_where_built`)."""
        parts = ["SYSTEM PROMPTS"]
        parts += [f"---\n{p}" for p in self.stable_prompts(leaks_first)] or [
            "(none found)"
        ]
        parts.append("\nTOOL DESCRIPTIONS")
        parts += [
            f"- {name}: {desc}"
            for name, desc in sorted(self.tool_descriptions.items())
            if not (leaks_first and leaks(f"{name}: {desc}"))
        ] or ["(none found)"]
        parts.append("\nTOOL NAMES")
        parts.append(
            ", ".join(
                n for n in sorted(self.tool_names) if not (leaks_first and leaks(n))
            )
            or "(none)"
        )
        parts.append("\nSPAN KINDS")
        parts.append(", ".join(sorted(self.span_kinds)) or "(none)")
        return "\n".join(parts)


def _attrs(raw: Any) -> dict[str, Any]:
    attrs = raw.get("attributes") if isinstance(raw, dict) else None
    return attrs if isinstance(attrs, dict) else {}


def _get(data: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _messages(value: Any) -> list[dict[str, Any]]:
    """OpenInference messages, as `[{"message": {...}}]` or as the messages themselves."""
    out = []
    for item in value if isinstance(value, list) else []:
        message = item.get("message", item) if isinstance(item, dict) else None
        if isinstance(message, dict):
            out.append(message)
    return out


def _schema_tool(schema: Any) -> tuple[Optional[str], str]:
    """A tool's name and description from its JSON schema (OpenAI function style). A
    bare input schema, which is all some agents record, describes the tool by its
    parameters' names: `(parameters: command, timeout)`."""
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            return None, ""
    if not isinstance(schema, dict):
        return None, ""
    fn = schema.get("function", schema)
    if not isinstance(fn, dict):
        return None, ""
    desc = _text(fn.get("description"))
    params = _get(fn.get("parameters", fn), "properties")
    if not desc and isinstance(params, dict) and params:
        names = sorted(str(k) for k in params)[:MAX_PARAMETERS]
        desc = f"(parameters: {', '.join(names)})"
    return fn.get("name"), desc


# The share of a span name's spans that must carry an input the eval reads.
OUTPUT_VALUE_SHARE = 0.9


class Collector:
    """What one pass over the pages keeps: a record of every trace (labels only), the
    declared material, the span kinds of each tool and, unless the readers are off, the
    text of each trace the reader strategy could pick."""

    def __init__(
        self,
        read_raw: Callable[[Any], Any],
        keep_readers: bool,
        strategy: str = DEFAULT_STRATEGY,
        budget: int = 10,
    ) -> None:
        self.read_raw = read_raw
        self.keep_readers = keep_readers
        self.strategy = strategy
        self.budget = budget
        self.declared = Declared()
        self.records: list[TraceRecord] = []
        self.tool_kinds: dict[str, set[str]] = {}
        # The tools each span name records: one name (`mcp.call_tool`) can be many tools.
        self.span_tools: dict[str, set[str]] = {}
        # Span names whose spans record a model call, whatever their kind.
        self.model_call_names: set[str] = set()
        # The attribute paths to count, and per (span name, path): [traces holding the
        # span, of those whose first span of that name carries the path].
        self.eval_paths: tuple[str, ...] = ()
        self.path_counts: dict[tuple[str, str], list[int]] = {}
        # Per model-call span name: [spans, spans with an output value]. A model call
        # of another kind than LLM keeps the provider's response there, tool calls
        # included, which is what tool selection reads on it.
        self._model_call_outputs: dict[str, list[int]] = {}
        # For readers only: the arguments and results of a tool's first few calls.
        self.tool_calls: dict[str, list[str]] = {}
        self.texts: dict[str, str] = {}
        self._candidates: dict[tuple[Any, ...], set[str]] = {}
        self._sessions: set[str] = set()

    def add(self, rows: Iterable[Sequence[Any]]) -> None:
        for trace_id, session_id, user_id, spans in rows:
            spans = list(spans or [])
            # Who a system prompt was filled in for: what varies between them is
            # per-request content.
            requester = (
                f"user:{user_id}"
                if user_id
                else f"session:{session_id}" if session_id else f"trace:{trace_id}"
            )
            in_check = self._in_check(spans)
            given = declared_tools(spans, self.read_raw)
            if self.eval_paths:
                self._count_paths(spans)
            for i, s in enumerate(spans):
                attrs = _attrs(self.read_raw(s.get("raw_data")))
                tool = tool_identity(s, attrs, given)
                if is_model_call(s, attrs):
                    name = public_span_name(s.get("span_name") or "")
                    self.model_call_names.add(name)
                    seen = self._model_call_outputs.setdefault(name, [0, 0])
                    seen[0] += 1
                    seen[1] += _get(attrs, "output.value") not in (None, "")
                self._declared_from(s, tool, requester, in_check[i])
                if tool:
                    self.tool_kinds.setdefault(tool, set()).add(
                        s.get("span_kind") or "UNKNOWN"
                    )
                    self.span_tools.setdefault(
                        public_span_name(s.get("span_name") or ""), set()
                    ).add(tool)
                    if self.keep_readers:
                        self._keep_call(tool, s)
            record = record_trace(trace_id, session_id, user_id, spans, self.read_raw)
            self.records.append(record)
            if self.keep_readers and self._could_pick(record):
                self.texts[record.trace_id] = self._reader_text(spans)

    def _count_paths(self, spans: list[Mapping[str, Any]]) -> None:
        """For each span name in this trace, whether its first span carries each path:
        a transform reads the first span of a name it finds."""
        seen: set[str] = set()
        for s in spans:
            name = s.get("span_name") or ""
            if not name or name in seen:
                continue
            seen.add(name)
            raw = self.read_raw(s.get("raw_data"))
            for path in self.eval_paths:
                count = self.path_counts.setdefault((name, path), [0, 0])
                count[0] += 1
                count[1] += _get(raw, path) not in (None, "", [], {})

    @property
    def model_call_outputs(self) -> set[str]:
        """Model-call span names whose spans nearly all carry an output value."""
        return {
            name
            for name, (n, with_output) in self._model_call_outputs.items()
            if n and with_output >= OUTPUT_VALUE_SHARE * n
        }

    @property
    def guardrail_names(self) -> set[str]:
        return {g for r in self.records for g in r.guardrails | r.check_candidates}

    @property
    def model_names(self) -> set[str]:
        return {m for r in self.records for m, _ in r.model_cost}

    def _could_pick(self, r: TraceRecord) -> bool:
        """Whether the strategy could pick this trace, so its text must be kept. The
        grouping strategies pick only first traces of an exact tool set: the first with
        an error and the first without, whatever the tools turn out to be labelled."""
        if self.strategy == "newest":
            return len(self.records) <= self.budget
        if self.strategy == "risky_then_newest":
            # The newest traces, and what a reservation could pick: the first failing and
            # the first passing trace of each exact tool set.
            return self._first_of_set(r) or len(self.records) <= self.budget
        if self.strategy == "random":
            return len(self.texts) < MAX_RANDOM_TEXTS
        if self.strategy == "one_per_session":
            session = r.session_id or f"trace:{r.trace_id}"
            if session in self._sessions or len(self._sessions) >= self.budget:
                return False
            self._sessions.add(session)
            return True
        return self._first_of_set(r)

    def _first_of_set(self, r: TraceRecord) -> bool:
        group = (tool_set_key(r.tools), r.retrieval_spans)
        slots = self._candidates.get(group)
        if slots is None:
            if len(self._candidates) >= MAX_TEXT_GROUPS:
                return False
            slots = self._candidates[group] = set()
        slot = "failing" if r.failing else "ok"
        if slot in slots:
            return False
        slots.add(slot)
        return True

    def selection(self, labels: Labels) -> ReaderSelection:
        summaries = [
            TraceSummary(
                r.trace_id, r.tools, r.failing, r.retrieval_spans, r.session_id
            )
            for r in self.records
        ]
        return pick_reader_traces(summaries, self.budget, self.strategy, labels)

    def _in_check(self, spans: list[Mapping[str, Any]]) -> list[bool]:
        """For each span, whether it or a span above it is a check (CHECK_KINDS): its
        prompts are the check's, not the agent's."""
        ids: list[tuple[Any, Any]] = []
        for s in spans:
            if "span_id" in s:
                ids.append((s.get("span_id"), s.get("parent_span_id")))
            else:
                raw = self.read_raw(s.get("raw_data"))
                raw = raw if isinstance(raw, dict) else {}
                ids.append((raw.get("spanId"), raw.get("parentSpanId")))
        kinds = {sid: s.get("span_kind") for s, (sid, _) in zip(spans, ids) if sid}
        parents = {sid: parent for sid, parent in ids if sid}
        out = []
        for s, (sid, parent) in zip(spans, ids):
            check, seen = s.get("span_kind") in CHECK_KINDS, {sid}
            while not check and parent and parent not in seen:
                check = kinds.get(parent) in CHECK_KINDS
                seen.add(parent)
                parent = parents.get(parent)
            out.append(check)
        return out

    def _declared_from(
        self,
        s: Mapping[str, Any],
        tool: Optional[str],
        requester: str,
        in_check: bool,
    ) -> None:
        declared = self.declared
        kind = s.get("span_kind") or "UNKNOWN"
        declared.span_kinds[kind] += 1
        name = tool or ""
        if tool:
            declared.tool_names.add(tool)
        attrs = _attrs(self.read_raw(s.get("raw_data")))
        # A model call of any kind (a CHAIN span carrying llm.* attributes) declares
        # what an LLM span does.
        model_call = is_model_call(s, attrs)
        # A check's model call declares the check, not the agent.
        if (not model_call and not tool) or in_check:
            return
        if model_call:
            for message in _messages(_get(attrs, "llm.input_messages")):
                content = _text(message.get("content")).strip()
                if message.get("role") == "system" and content:
                    declared.add_prompt(
                        public_span_name(s.get("span_name") or ""), requester, content
                    )
            for tool in _get(attrs, "llm.tools") or []:
                schema = (
                    _get(tool, "tool.json_schema") if isinstance(tool, dict) else None
                )
                tool_name, desc = _schema_tool(schema)
                self._tool(tool_name, desc or "(schema only)")
        else:
            desc = _text(_get(attrs, "tool.description"))
            schema_name, schema_desc = _schema_tool(_get(attrs, "tool.json_schema"))
            if desc or schema_desc or schema_name:
                self._tool(name or schema_name, desc or schema_desc or "(schema only)")

    def _tool(self, name: Optional[str], desc: str) -> None:
        tools = self.declared.tool_descriptions
        if not name:
            return
        name = public_span_name(name)
        known = tools.get(name)
        if known is None and len(tools) >= MAX_DECLARED_TOOLS:
            return
        # "(schema only)" and "(parameters: …)" give way to a declared description.
        if known is None or (known.startswith("(") and not desc.startswith("(")):
            tools[name] = desc[:TOOL_DESCRIPTION_CHARS]

    def _keep_call(self, tool: str, s: Mapping[str, Any]) -> None:
        kept = self.tool_calls.setdefault(tool, [])
        if len(kept) >= TOOL_READER_CALLS:
            return
        attrs = _attrs(self.read_raw(s.get("raw_data")))
        call = _get(attrs, "ai.toolCall") or {}
        given = _text(_get(attrs, "input.value") or call.get("args"))
        got = _text(_get(attrs, "output.value") or call.get("result"))
        if given or got:
            kept.append(
                f"  in: {given[:TOOL_READER_FIELD_CHARS]}\n"
                f"  out: {got[:TOOL_READER_FIELD_CHARS]}"
            )

    def _reader_text(self, spans: list[Mapping[str, Any]]) -> str:
        """A few spans of one trace, each with the start of its input and output."""
        picked = [
            s
            for s in sorted(spans, key=lambda s: str(s.get("start_time") or ""))
            if s.get("span_kind") in ("AGENT", "LLM", "TOOL", "RETRIEVER", "CHAIN")
        ][:READER_SPANS]
        lines = []
        for s in picked:
            attrs = _attrs(self.read_raw(s.get("raw_data")))
            kind = s.get("span_kind")
            if kind == "LLM":
                messages = _messages(_get(attrs, "llm.input_messages"))
                given = next(
                    (
                        _text(m.get("content"))
                        for m in reversed(messages)
                        if m.get("role") == "user"
                    ),
                    "",
                )
                out = " ".join(
                    _text(m.get("content"))
                    for m in _messages(_get(attrs, "llm.output_messages"))
                )
            else:
                given = _text(_get(attrs, "input.value"))
                out = _text(_get(attrs, "output.value"))
            tool = attrs.get("tool")
            called = tool.get("name") if isinstance(tool, dict) else tool
            label = public_span_name(s.get("span_name") or "")
            if isinstance(called, str) and called.strip() and called.strip() != label:
                label += f" ({public_span_name(called.strip())})"
            lines.append(
                f"[{kind}] {label}\n"
                f"  in: {given[:READER_FIELD_CHARS]}\n"
                f"  out: {out[:READER_FIELD_CHARS]}"
            )
        return "\n".join(lines)


def readers_on() -> bool:
    return (os.environ.get(READERS_ENV) or "on").strip().lower() != "off"


# ---------------------------------------------------------------- facts


@dataclass(frozen=True)
class Fact:
    id: str
    label: str
    value: int
    names: tuple[str, ...] = ()
    # A behaviour the agent has or not: stated as present or absent first, with how
    # many traces show it after, so the count reads as a detail and not as its weight.
    presence: bool = False

    def line(self) -> str:
        names = f" ({', '.join(self.names[:MAX_NAMES_IN_FACT])}" + (
            ", …)" if len(self.names) > MAX_NAMES_IN_FACT else ")"
        )
        if self.presence:
            value = f"present, in {self.value} traces" if self.value else "absent"
        else:
            value = str(self.value)
        return f"{self.id} {self.label}: {value}" + (names if self.names else "")


TRACES_READ = "Traces read"


def build_facts(ev: Evidence, declared: Optional[Declared] = None) -> list[Fact]:
    """The facts the recommendation may cite: counts by the labeller's labels."""
    rows: list[
        tuple[str, int, tuple[str, ...]] | tuple[str, int, tuple[str, ...], bool]
    ] = [
        (TRACES_READ, ev.traces, ()),
        ("Sessions", ev.sessions, ()),
        ("Sessions with more than one trace", ev.multi_turn_sessions, ()),
        ("Traces in sessions with more than one trace", ev.multi_turn_traces, ()),
        ("Distinct user ids recorded", ev.users, ()),
        ("Agent spans", ev.agentic, (), True),
        ("Tool calls", ev.tool_traces, (), True),
        ("Two or more different tools called in one trace", ev.multi_tool, (), True),
        ("Distinct tools", ev.distinct_tools, ()),
    ]
    for fam, names in ev.tools_by_family.items():
        words = FAMILY_WORDS.get(fam, fam)
        rows.append((f"Tools labelled {words}", len(names), tuple(names)))
        rows.append(
            (
                f"Calls to a tool labelled {words}",
                ev.family_traces.get(fam, 0),
                (),
                True,
            )
        )
    rows += [
        ("Failed tool calls", ev.tool_errors, (), True),
        (
            "Retrieval (retriever spans or retrieval tools)",
            ev.retrieval,
            (),
            True,
        ),
        (
            "Output of a tool that brings in text written outside the organization (a "
            "web page, an inbound email, an outside document), read by a later model call",
            ev.untrusted_to_model,
            (),
            True,
        ),
        (
            "Calls to a tool reaching outside the organization",
            ev.reaches_outside,
            (),
            True,
        ),
        (
            "Tools labelled as reaching outside",
            len(ev.outside_tools),
            tuple(ev.outside_tools),
        ),
        ("Calls to a tool that touches records about people", ev.people_data, (), True),
        (
            "Tools labelled as touching people's data",
            len(ev.people_tools),
            tuple(ev.people_tools),
        ),
        ("Calls to a tool that changes things", ev.write_action_traces, (), True),
        (
            "Tools labelled as changing things",
            len(ev.write_tools),
            tuple(ev.write_tools),
        ),
    ]
    questions = {
        "touches_people_data": "touch people's data",
        "changes_things": "change things",
        "reaches_outside": "reach outside",
    }
    for question, names in ev.unsure_tools.items():
        rows.append(
            (
                f"Tools the labels could not tell whether they {questions[question]}",
                len(names),
                tuple(names),
            )
        )
    for name, n in list(ev.guardrail_traces.items())[:MAX_GUARDRAIL_FACTS]:
        rows.append((f"Guardrail or evaluator named {name}", n, (), True))
    for key, n in ev.already_has.items():
        rows.append(
            (
                f"An existing {key.split('.', 1)[1].replace('_', ' ')} "
                + ("eval" if key.startswith("eval.") else "guardrail"),
                n,
                (),
                True,
            )
        )
    if ev.evaluator_spans:
        rows.append(("Evaluator spans seen", ev.evaluator_spans, ()))
    models = sorted(ev.model_cost)
    if models:
        rows.append(("Models seen", len(models), tuple(models)))
    if ev.top_tier_share is not None:
        rows.append(
            (
                "Percent of model spend on models labelled top tier",
                int(round(100 * ev.top_tier_share)),
                tuple(ev.top_tier_models),
            )
        )
    if declared is not None:
        rows.append(("System prompts found", len(declared.system_prompts), ()))
        rows.append(
            (
                "Tools with a declared description or schema",
                len(declared.tool_descriptions),
                (),
            )
        )
    return [Fact(f"F{i}", *row) for i, row in enumerate(rows, 1)]


def facts_text(facts: Sequence[Fact]) -> str:
    return "\n".join(f.line() for f in facts)


def allowed_numbers(facts: Sequence[Fact]) -> set[str]:
    """Every number the facts state, ids aside."""
    out: set[str] = set()
    for f in facts:
        body = f.line()[len(f.id) :]
        out.update(_normalise(n) for n, _ in _NUMBER.findall(body))
    return out


def allowed_percents(facts: Sequence[Fact]) -> set[int]:
    """Every percentage of one fact's count over another's, give or take one."""
    values = {f.value for f in facts if f.value > 0}
    out: set[int] = set()
    for a in values:
        for b in values:
            if a <= b:
                p = round(100 * a / b)
                out.update({p - 1, p, p + 1})
    return out


def _normalise(number: str) -> str:
    return str(float(number)).rstrip("0").rstrip(".")


# ---------------------------------------------------------------- the card


@dataclass
class Card:
    purpose: str = CANNOT_TELL
    audience: str = CANNOT_TELL
    data_kinds: list[str] = field(default_factory=lambda: [CANNOT_TELL])
    action_effects: list[str] = field(default_factory=lambda: [CANNOT_TELL])

    @property
    def unsure(self) -> bool:
        return self.purpose == CANNOT_TELL or self.audience == CANNOT_TELL

    def text(self) -> str:
        return (
            f"purpose={self.purpose}; audience={self.audience}; "
            f"data_kinds={', '.join(self.data_kinds)}; "
            f"action_effects={', '.join(self.action_effects)}"
        )

    def words(self) -> str:
        """The card in plain words, for the agent's owner."""
        what = (
            f"Looks like {PURPOSE_WORDS[self.purpose]}"
            if self.purpose in PURPOSE_WORDS
            else "Could not tell what the agent is for"
        )
        who = AUDIENCE_WORDS.get(self.audience)
        if self.audience == NONE_AUTOMATED:
            parts = [
                what + ", run on a schedule or a trigger with no person talking to it."
            ]
        else:
            parts = [
                what + (f", used by {who}." if who else "; could not tell who uses it.")
            ]
        data = [DATA_WORDS[d] for d in self.data_kinds if d in DATA_WORDS]
        if data:
            parts.append(f"It handles {', '.join(data)}.")
        elif "none_seen" in self.data_kinds:
            parts.append("No sensitive kinds of data were seen.")
        named = [e for e in self.action_effects if e in EFFECT_WORDS]
        if len(named) > 1:
            # Tools that also change things do not "only look things up".
            named = [e for e in named if e != "reads_only"]
        effects = [EFFECT_WORDS[e] for e in named]
        if effects:
            parts.append(f"Its tools {', '.join(effects)}.")
        elif "none" in self.action_effects:
            parts.append("It has no tools.")
        return " ".join(parts)


def parse_card(content: str) -> Optional[Card]:
    body = _json(content)
    if not isinstance(body, dict):
        return None
    purpose, audience = body.get("purpose"), body.get("audience")
    data, effects = body.get("data_kinds"), body.get("action_effects")
    if not isinstance(purpose, str) or not isinstance(audience, str):
        return None
    if purpose not in PURPOSE_WORDS and purpose != CANNOT_TELL:
        return None
    if audience not in AUDIENCE_WORDS and audience not in (NONE_AUTOMATED, CANNOT_TELL):
        return None
    if not isinstance(data, list) or not isinstance(effects, list):
        return None
    # In the card's own order, so the same card reads the same to the recommend prompt
    # whatever order the model listed its choices in.
    data_order = [*DATA_WORDS, "none_seen", CANNOT_TELL]
    effect_order = [*EFFECT_WORDS, "none", CANNOT_TELL]
    data = [d for d in data_order if d in data]
    effects = [e for e in effect_order if e in effects]
    return Card(purpose, audience, data or [CANNOT_TELL], effects or [CANNOT_TELL])


def merge_readers(card: Card, readers: Sequence[Card]) -> Card:
    """The card, with what it cannot tell filled in by the readers' majority."""
    if not readers:
        return card
    half = len(readers) / 2

    def majority(values: list[str]) -> str:
        top = Counter(values).most_common(2)
        if len(top) > 1 and top[0][1] == top[1][1]:
            return CANNOT_TELL
        return top[0][0]

    def merged_list(own: list[str], lists: list[list[str]]) -> list[str]:
        counts = Counter(v for values in lists for v in set(values))
        voted = [v for v, n in counts.items() if n > half and v != CANNOT_TELL]
        known = [v for v in own if v != CANNOT_TELL]
        out = sorted(set(known) | set(voted))
        specific = [v for v in out if v not in ("none_seen", "none", "reads_only")]
        if specific and any(v in ("none_seen", "none") for v in out):
            out = [v for v in out if v not in ("none_seen", "none")]
        return out or [CANNOT_TELL]

    return Card(
        purpose=(
            card.purpose
            if card.purpose != CANNOT_TELL
            else majority([r.purpose for r in readers])
        ),
        audience=(
            card.audience
            if card.audience != CANNOT_TELL
            else majority([r.audience for r in readers])
        ),
        data_kinds=merged_list(card.data_kinds, [r.data_kinds for r in readers]),
        action_effects=merged_list(
            card.action_effects, [r.action_effects for r in readers]
        ),
    )


# ---------------------------------------------------------------- policies


@dataclass(frozen=True)
class PolicyRule:
    name: str
    metric_name: str
    measures: str


@dataclass(frozen=True)
class Policy:
    alias: str
    name: str
    description: str
    rules: tuple[PolicyRule, ...] = ()


def policies_text(policies: Sequence[Policy]) -> str:
    if not policies:
        return "(none)"
    lines = []
    for p in policies:
        lines.append(
            f"{p.alias} {p.name}" + (f": {p.description}" if p.description else "")
        )
        lines += [
            f"  - rule {r.name} (metric {r.metric_name})"
            + (f": {r.measures}" if r.measures else "")
            for r in p.rules
        ]
    return "\n".join(lines)


# ---------------------------------------------------------------- validation


@dataclass
class ItemDecision:
    key: str
    strength: int
    reason: str  # as the model wrote it, fact ids included; "" when dropped
    cited: list[str] = field(default_factory=list)
    cannot_tell: bool = False
    reason_dropped: bool = False


@dataclass
class PolicyDecision:
    alias: str
    strength: int
    covers: list[str]
    could_also_cover: Optional[str]
    reason: str
    cited: list[str] = field(default_factory=list)


@dataclass
class Checked:
    items: dict[str, ItemDecision]
    policies: list[PolicyDecision]
    # (key or alias, what failed)
    failures: list[tuple[str, str]] = field(default_factory=list)
    # Catalog items the model left out.
    missing: list[str] = field(default_factory=list)

    def grounding(self) -> dict[str, list[str]]:
        """The fact ids each shown reason cites, kept for the grounding check."""
        out = {k: d.cited for k, d in self.items.items() if d.cited}
        out.update(
            {f"policy.match.{p.alias}": p.cited for p in self.policies if p.cited}
        )
        return out


def _json(content: str) -> Any:
    match = re.search(r"\{.*\}", content or "", re.S)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except ValueError:
        return None


@dataclass(frozen=True)
class Grounds:
    """What a reason may rest on."""

    ids: set[str]
    numbers: set[str]
    percents: set[int]
    traces_read: int
    # Each fact's count by id, other than the number of traces read itself.
    values: dict[str, int] = field(default_factory=dict)

    @classmethod
    def of(cls, facts: Sequence[Fact], traces_read: int) -> "Grounds":
        # A fact that is a percentage already ("Percent of model spend ...") may be
        # quoted as one.
        stated = {f.value for f in facts if f.label.startswith("Percent")}
        return cls(
            {f.id for f in facts},
            allowed_numbers(facts),
            allowed_percents(facts) | stated,
            traces_read,
            {f.id: f.value for f in facts if f.label != TRACES_READ},
        )


def check_reason(
    reason: Any,
    grounds: Grounds,
    screened: Optional[Mapping[str, str]] = None,
    leaks_first: bool = True,
) -> Optional[str]:
    """What is wrong with a reason, or None. `screened` holds why the PII guard would
    not keep a reason (`onboarding_pii_guard.PiiGuard.flag`); `leaks_first`, whether
    `leaks` checks it here, as without the PII check."""
    if not isinstance(reason, str) or not reason.strip():
        return "empty_reason"
    if len(reason) > MAX_REASON_CHARS:
        return "reason_too_long"
    if leaks_first and leaks(reason):
        return "leak"
    if screened and reason in screened:
        return screened[reason]
    cited = set(_FACT_ID.findall(reason))
    if not cited:
        return "uncited_reason"
    if not cited <= grounds.ids:
        return "unknown_fact"
    for number, percent in _NUMBER.findall(_FACT_ID.sub("", reason)):
        if percent:
            if round(float(number)) not in grounds.percents:
                return "invented_number"
            continue
        if _normalise(number) == _normalise(str(grounds.traces_read)) and not any(
            # Another count the reason cites can equal it, e.g. one session a trace.
            f in grounds.values
            and _normalise(str(grounds.values[f])) == _normalise(number)
            for f in cited
        ):
            return "quotes_traces_read"
        if _normalise(number) not in grounds.numbers:
            return "invented_number"
    return None


_SAYS_NOT_NEEDED = re.compile(
    r"\b(not needed|no need|unnecessary|not warranted)\b", re.I
)
_SAYS_NEEDED = re.compile(
    r"\b(fits every application|should be (monitored|alerted|checked)|is warranted|is recommended)\b",
    re.I,
)


def contradicts(reason: str, strength_word: Any) -> bool:
    """Whether a reason argues for the opposite of its own strength: "not needed" on a
    recommended item, or a case for it ("fits every application") on one not needed."""
    if strength_word in ("recommended", "consider"):
        return bool(_SAYS_NOT_NEEDED.search(reason))
    if strength_word == "not_needed":
        return bool(_SAYS_NEEDED.search(reason))
    return False


def check_recommendation(
    content: str,
    facts: Sequence[Fact],
    aliases: Sequence[str],
    traces_read: int,
    guard: Optional[PiiGuard] = None,
) -> Optional[Checked]:
    """The model's recommendation checked against what it was given; None when it is
    not one at all. With a guard, every reason is screened for personal data in one
    call first; without one, by `leaks`, as without the PII check. A reason past
    MAX_REASON_CHARS is dropped, and not sent to the check."""
    body = _json(content)
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        return None
    grounds = Grounds.of(facts, traces_read)
    screened = (
        guard.flag(
            "reasons",
            [
                r["reason"]
                for r in [*body["items"], *(body.get("policies") or [])]
                if isinstance(r, dict)
                and isinstance(r.get("reason"), str)
                and len(r["reason"]) <= MAX_REASON_CHARS
            ],
        )
        if guard is not None
        else {}
    )
    # Asked after the PII check, which may have gone down on the reasons.
    leaks_first = guard is None or guard.builds_with_leaks("reasons")
    checked = Checked(items={}, policies=[])
    for item in body["items"]:
        if not isinstance(item, dict):
            checked.failures.append(("?", "not_an_item"))
            continue
        key, strength_word = item.get("key"), item.get("strength")
        if key not in CATALOG_KEYS:
            checked.failures.append((str(key)[:60], "unknown_key"))
            continue
        if key in checked.items:
            checked.failures.append((key, "repeated_key"))
            continue
        if strength_word not in MODEL_STRENGTH and strength_word != "cannot_tell":
            checked.failures.append((key, "unknown_strength"))
            continue
        used = item.get("facts_used")
        reason = item.get("reason")
        problem = check_reason(reason, grounds, screened, leaks_first)
        if problem is None and (
            not isinstance(used, list) or not {str(u) for u in used} <= grounds.ids
        ):
            problem = "unknown_fact"
        if problem is None and contradicts(str(reason), strength_word):
            problem = "reason_contradicts_strength"
        if problem:
            checked.failures.append((key, problem))
        cannot = strength_word == "cannot_tell"
        checked.items[key] = ItemDecision(
            key=key,
            strength=CANNOT_TELL_STRENGTH if cannot else MODEL_STRENGTH[strength_word],
            reason="" if problem else str(reason),
            cited=[] if problem else sorted(set(_FACT_ID.findall(str(reason)))),
            cannot_tell=cannot,
            reason_dropped=problem is not None,
        )
    for key in CATALOG_KEYS:
        if key not in checked.items:
            checked.failures.append((key, "missing_key"))
            checked.missing.append(key)
    seen: set[str] = set()
    for p in body.get("policies") or []:
        alias = p.get("alias") if isinstance(p, dict) else None
        if not isinstance(alias, str) or alias not in aliases or alias in seen:
            checked.failures.append((str(alias)[:20], "unknown_alias"))
            continue
        seen.add(alias)
        if p.get("strength") not in MODEL_STRENGTH:
            checked.failures.append((alias, "unknown_strength"))
            continue
        covers = [k for k in p.get("covers") or [] if k in CATALOG_KEYS]
        if len(covers) != len(p.get("covers") or []):
            checked.failures.append((alias, "unknown_key"))
        also = p.get("could_also_cover")
        if also is not None and also not in CATALOG_KEYS:
            checked.failures.append((alias, "unknown_key"))
            also = None
        if also is not None and (also.startswith("policy.") or also in covers):
            # A policy alerts on checks: what it could also cover is a guardrail or an
            # eval it does not cover yet, never a policy template (its own included).
            checked.failures.append((alias, "could_also_cover_not_a_check"))
            also = None
        reason = p.get("reason")
        problem = check_reason(reason, grounds, screened, leaks_first)
        if problem:
            checked.failures.append((alias, problem))
        checked.policies.append(
            PolicyDecision(
                alias,
                MODEL_STRENGTH[p["strength"]],
                covers,
                also,
                "" if problem else str(reason),
                [] if problem else sorted(set(_FACT_ID.findall(str(reason)))),
            )
        )
    for alias in aliases:
        if alias not in seen:
            checked.failures.append((alias, "missing_alias"))
    return checked


_INTERNAL = re.compile(r"\b(?:F\d+|[a-z_]+=[a-z_]+)\b")
_CITED_BRACKET = re.compile(r"\s*\([^()]*\bF\d+\b[^()]*\)")


def shown(reason: str) -> str:
    """A reason as the agent's owner reads it: the fact ids it cites (anywhere, not
    only in a bracket of their own) and the internal key=value labels taken out, with
    the brackets and commas they leave tidied. The ids stay in `Checked.grounding()` and
    in the recommend call's span in the system task.
    """
    # A bracket that cites a fact is the model's citation, whatever else it holds
    # ("(profile audience, F21, F16)"): it goes whole.
    text = _CITED_BRACKET.sub("", reason)
    text = _INTERNAL.sub("", text)
    text = re.sub(r"\(\s*[,;\s]*\)", "", text)  # a bracket left empty
    text = re.sub(r"\(\s*[,;]\s*", "(", text)
    text = re.sub(r"\s*[,;]\s*\)", ")", text)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"\s*,(\s*,)+", ",", text)
    text = re.sub(r"\s{2,}", " ", text)
    return re.sub(r"\s+([.,;])", r"\1", text).strip()


# ---------------------------------------------------------------- calls


class CallFailed(Exception):
    """A required prompt call that failed after its retry, was refused, or whose reply
    was not what the prompt asks for."""


# The variables each prompt's guard screens, and at which point.
SCREENED: dict[str, dict[str, str]] = {
    TOOL_LABELS_PROMPT: {"names": "declared"},
    PROFILE_PROMPT: {"declared": "declared"},
    READER_PROMPT: {"spans": "readers"},
    TOOL_READER_PROMPT: {"calls": "readers"},
    RECOMMEND_PROMPT: {"facts": "recommend", "policies": "recommend"},
}

# A call's variables, or what builds them: given whether to build them with `leaks`
# where they are built (`PiiGuard.leaks_where_built`), so they can be built again when
# the PII check goes down.
Variables = Union[Mapping[str, str], Callable[[bool], Mapping[str, str]]]


@dataclass
class Calls:
    """Runs required prompt calls and counts them; safe to share between threads."""

    client: InsightEngineClient
    logger: logging.Logger
    attempts: int = REQUIRED_ATTEMPTS
    # Waits out a retry's backoff; time.sleep, looked up when needed, by default.
    sleep: Optional[Callable[[float], None]] = None
    # Screens what each call sends for personal data (SCREENED); None sends it as built.
    guard: Optional[PiiGuard] = None
    calls: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def counts(self) -> dict[str, Any]:
        """What the calls so far cost, for a step's record."""
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost_usd, 4),
        }

    def child(self, attempts: Optional[int] = None) -> "Calls":
        """Calls counted on their own, for one step; `absorb` adds them back."""
        return Calls(
            self.client,
            self.logger,
            self.attempts if attempts is None else attempts,
            self.sleep,
            self.guard,
        )

    def absorb(self, other: "Calls") -> None:
        with self._lock:
            self.calls += other.calls
            self.cost_usd += other.cost_usd
            self.input_tokens += other.input_tokens
            self.output_tokens += other.output_tokens

    def screened(self, prompt: str, variables: Variables) -> Mapping[str, str]:
        """The variables as they may be sent (SCREENED). When the PII check goes down,
        declared material is built again with `leaks` and screened as in `leaks` mode;
        a trace excerpt is not sent (CallFailed)."""
        build = variables if callable(variables) else (lambda _leaks_first: variables)
        guard = self.guard
        if guard is None:
            return build(True)
        points = SCREENED.get(prompt, {})
        for _ in range(2):
            leaks_first = guard.leaks_where_built
            built = build(leaks_first)
            try:
                return {
                    name: (
                        guard.screen(points[name], value, leaks_first)
                        if name in points
                        else value
                    )
                    for name, value in built.items()
                }
            except CheckUnavailable as e:
                if leaks_first or not callable(variables):
                    raise CallFailed(
                        f"{prompt} not sent: the PII check is unavailable ({e})"
                    ) from None
        raise CallFailed(f"{prompt} not sent: the PII check is unavailable")

    def run(self, prompt: str, variables: Variables) -> PromptCompletion:
        variables = self.screened(prompt, variables)
        for attempt in range(self.attempts):
            try:
                with _ENGINE_CALLS:
                    completion = self.client.run_prompt_variables(prompt, variables)
            except PromptRejected as e:
                raise CallFailed(f"{prompt} refused ({e})") from None
            except Exception as e:
                if attempt == self.attempts - 1:
                    raise CallFailed(f"{prompt} failed ({type(e).__name__})") from None
                (self.sleep or time.sleep)(FIRST_BACKOFF_SECONDS * 2**attempt)
            else:
                with self._lock:
                    self.calls += 1
                    self.cost_usd += completion.cost_usd
                    self.input_tokens += completion.input_tokens
                    self.output_tokens += completion.output_tokens
                return completion
        raise CallFailed(prompt)


@dataclass(frozen=True)
class LabelInput:
    """What the labeller is sent, as read so far: a copy, so the read can go on while
    the labels are worked out."""

    tool_kinds: Mapping[str, set[str]]
    guardrail_names: set[str]
    model_names: set[str]
    tool_descriptions: Mapping[str, str]

    def names_sent(self) -> set[str]:
        """Every name sent as it is written: the tools, guardrail spans and models."""
        return set(self.tool_kinds) | self.guardrail_names | self.model_names

    def names(self) -> set[str]:
        """Every name sent, keyed by what it names."""
        return (
            {f"tool:{t}" for t in self.tool_kinds}
            | {f"guardrail:{g}" for g in self.guardrail_names}
            | {f"model:{m}" for m in self.model_names}
        )

    def without(self, sent: set[str]) -> Optional["LabelInput"]:
        """These names less those in `sent` (as `names` keys them); None if none are left."""
        left = LabelInput(
            {t: k for t, k in self.tool_kinds.items() if f"tool:{t}" not in sent},
            {g for g in self.guardrail_names if f"guardrail:{g}" not in sent},
            {m for m in self.model_names if f"model:{m}" not in sent},
            self.tool_descriptions,
        )
        return left if left.names() else None

    @classmethod
    def of(cls, collector: Collector) -> "LabelInput":
        return cls(
            {t: set(k) for t, k in collector.tool_kinds.items()},
            set(collector.guardrail_names),
            set(collector.model_names),
            dict(collector.declared.tool_descriptions),
        )


def label_names(
    calls: Calls,
    collector: Collector | LabelInput,
    cache: Optional[LabelCache],
    known: Optional[Labels] = None,
) -> tuple[Labels, list[tuple[str, str]], bool]:
    """Labels for every tool, guardrail span and model the traces name, from the cache
    or the labeller; with what failed the checks, and whether the cache answered. The
    tools go in batches (`label_batches`), run in parallel; a batch that still fails
    after its retry fails the whole labelling, as one call did. Tools left unlabelled
    by a batch's answer are asked once more, together. With `known` (labels worked out
    from the first pages while the rest were read), only the names it lacks are sent."""
    if isinstance(collector, Collector):
        collector = LabelInput.of(collector)
    key = cache_key(
        collector.tool_kinds, collector.guardrail_names, collector.model_names
    )
    if cache is not None and (hit := cache.get(key)) is not None:
        return hit, [], True
    known = known or Labels()
    tools = {t: k for t, k in collector.tool_kinds.items() if t not in known.tools}
    guardrails = collector.guardrail_names - set(known.guardrails)
    models = collector.model_names - set(known.models)
    if not (tools or guardrails or models) and known.tools:
        if cache is not None:
            cache.put(key, known)
        return known, [], False

    def label(
        i: int, chunk: list[str], calls: Calls = calls
    ) -> tuple[Labels, list[tuple[str, str]]]:
        # Guardrail spans and models go with the first batch only.
        g, m = (guardrails, models) if i == 0 else (set(), set())

        def names(leaks_first: bool) -> dict[str, str]:
            return {
                "names": labeller_input(
                    {t: tools[t] for t in chunk},
                    collector.tool_descriptions,
                    g,
                    m,
                    leaks_first,
                )
            }

        parsed = parse_labels(calls.run(TOOL_LABELS_PROMPT, names).content, chunk, g, m)
        if parsed is None:
            raise CallFailed(f"{TOOL_LABELS_PROMPT} reply was not a set of labels")
        return parsed

    def label_or_fail(i: int, chunk: list[str]) -> Any:
        try:
            return label(i, chunk)
        except CallFailed as e:
            return e

    batches = label_batches(list(tools))
    with ThreadPoolExecutor(max_workers=LABEL_PARALLEL_CALLS) as pool:
        replies = list(pool.map(label_or_fail, range(len(batches)), batches))
    # A batch that failed in parallel, after its own retry, is asked once more on its
    # own, one at a time; one that fails then fails the labelling.
    alone = calls.child(attempts=1)
    try:
        replies = [
            label(i, batches[i], alone) if isinstance(reply, CallFailed) else reply
            for i, reply in enumerate(replies)
        ]
    finally:
        calls.absorb(alone)
    labels = Labels(dict(known.tools), dict(known.guardrails), dict(known.models))
    failures: list[tuple[str, str]] = []
    for batch_labels, batch_failures in replies:
        labels.tools.update(batch_labels.tools)
        labels.guardrails.update(batch_labels.guardrails)
        labels.models.update(batch_labels.models)
        failures += batch_failures
    # A tool whose answer failed the check (a garbled code, a misspelt name) is asked
    # once more, all such tools in one call; what still fails stays unlabelled.
    again = sorted(set(tools) - set(labels.tools))
    if again and len(again) < len(tools):
        try:
            retried, retry_failures = label(len(batches), again)
        except CallFailed as e:
            calls.logger.debug(f"The second ask of the unlabelled tools failed: {e}")
        else:
            labels.tools.update(retried.tools)
            failures = [f for f in failures if f[0] not in tools] + retry_failures
    if cache is not None:
        cache.put(key, labels)
    return labels, failures, False


def read_unsure_tools(calls: Calls, collector: Collector, labels: Labels) -> int:
    """For each tool whose labels could not tell whether it touches people's data or
    changes things, a reader reads a few of its calls and answers all three questions;
    an answer it can give replaces a cannot_tell. In parallel,
    no retry: a reader that fails leaves the labels as they were. Returns how many tools
    were read."""
    # Every tool with calls kept, labelled or not: one the labeller's answer left out is
    # cannot_tell on every question, and a reader can still tell.
    unsure = [
        t
        for t in sorted(collector.tool_calls)
        if any(
            getattr(labels.tool(t), q) == "cannot_tell" for q in TOOL_READER_TRIGGERS
        )
    ]
    readers = calls.child(attempts=1)
    descriptions = collector.declared.tool_descriptions

    def read(tool: str) -> Optional[dict[str, str]]:
        text = (
            f"TOOL {tool}"
            + (f": {descriptions[tool]}" if tool in descriptions else "")
            + "\nCALLS\n"
            + "\n".join(collector.tool_calls[tool])
        )
        try:
            body = _json(readers.run(TOOL_READER_PROMPT, {"calls": text}).content)
        except CallFailed as e:
            calls.logger.debug(f"A tool reader was left out: {e}")
            return None
        return body if isinstance(body, dict) else None

    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CALLS) as pool:
        answers = list(pool.map(read, unsure))
    for tool, body in zip(unsure, answers):
        if not body:
            continue
        label = labels.tool(tool)
        filled = {
            q: body[q]
            for q in TOOL_QUESTIONS
            if getattr(label, q) == "cannot_tell" and body.get(q) in ("yes", "no")
        }
        labels.tools[tool] = replace(label, **filled)
    calls.absorb(readers)
    return len(unsure)


def run_readers(calls: Calls, texts: Sequence[str]) -> list[Card]:
    """One reader per trace, in parallel, with no retry; a reader that fails is left
    out: readers help, they are not required."""
    readers = calls.child(attempts=1)

    def read(text: str) -> Optional[Card]:
        try:
            return parse_card(readers.run(READER_PROMPT, {"spans": text}).content)
        except CallFailed as e:
            calls.logger.debug(f"A reader was left out: {e}")
            return None

    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CALLS) as pool:
        cards = [c for c in pool.map(read, texts) if c is not None]
    calls.absorb(readers)
    return cards


# ---------------------------------------------------------------- progress words


def humanise_tool(name: str) -> str:
    name = re.split(r"__|:", name)[-1]
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    return re.sub(r"[_\-]+", " ", name).strip().lower()


def tools_line(ev: Evidence) -> str:
    names = sorted({n for names in ev.tools_by_family.values() for n in names})
    if not names:
        return "Your agent calls its model without tools."
    pick = ev.write_tools[0] if ev.write_tools else names[0]
    if len(names) == 1:
        return f"Your agent uses one tool, {humanise_tool(pick)}."
    return f"Your agent uses {len(names)} tools, including {humanise_tool(pick)}."


def profile_line(card: Card) -> str:
    if card.purpose in PURPOSE_WORDS:
        return f"Looks like {PURPOSE_WORDS[card.purpose]}."
    return "Couldn't tell what your agent does from how it is set up."
