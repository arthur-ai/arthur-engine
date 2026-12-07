"""What the onboarding analysis's result is made of, apart from its Platform models: the
catalog items and how strong a recommendation is, the organization's policies as the
recommendation is told them, the decisions read from its reply, and the checks on what
may be sent on (`public_span_name` on names, `leaks` on text).

Standard library only.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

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
}
# Catalog items that need the organization's own examples or lists before they can run:
# a property of the check, not of the traces.
NEEDS_INPUT = {"guardrail.sensitive_data", "guardrail.keyword_regex"}
STRENGTH_WORDS = {2: "recommended", 1: "worth considering", 0: "not needed"}
MODEL_STRENGTH = {"recommended": 2, "consider": 1, "not_needed": 0}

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

PLAN_LINE = (
    "Finding your agent's recent traces, working out what it does from a few of them, "
    "then matching Arthur's checks and your policies."
)
NEEDS_MODEL_REASON = "Set a default model to analyse this agent's traces."
COULD_NOT_RUN_REASON = (
    "The analysis could not run; the starting set shown is Arthur's standard one."
)

RETRIEVAL_KINDS = {"RETRIEVER", "EMBEDDING", "RERANKER"}
TOOL_KINDS = {"TOOL", "RETRIEVER"}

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


def is_model_call(s: Mapping[str, Any], attrs: Mapping[str, Any]) -> bool:
    """Whether a span records a model call: kind LLM, or any kind whose attributes carry
    what a model call records (a model name, token counts, input or output messages).
    Some frameworks record their model calls as CHAIN or unmarked spans."""
    if s.get("span_kind") == "LLM":
        return True
    # An embedding, retrieval or reranking step records token counts too, but it is not
    # a model call the trace checks and evals read; a tool step can carry the model's
    # message that called it (Bedrock), but it runs the tool.
    if s.get("span_kind") in RETRIEVAL_KINDS | TOOL_KINDS:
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


def enabled_rule_keys(rules: Iterable[Mapping[str, Any]]) -> list[str]:
    """The catalog keys of the task's enabled engine rules, sorted."""
    return sorted(
        {
            RULE_KEYS[r["type"]]
            for r in rules
            if r.get("enabled") and r.get("type") in RULE_KEYS
        }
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


# ---------------------------------------------------------------- decisions


@dataclass
class ItemDecision:
    key: str
    strength: int
    reason: str  # "" when withheld
    reason_dropped: bool = False


@dataclass
class PolicyDecision:
    alias: str
    strength: int
    reason: str  # "" when withheld


@dataclass
class Checked:
    items: dict[str, ItemDecision]
    policies: list[PolicyDecision]
    # Catalog items the model left out.
    missing: list[str] = field(default_factory=list)


_INTERNAL = re.compile(r"\b(?:F\d+|[a-z_]+=[a-z_]+)\b")
_CITED_BRACKET = re.compile(r"\s*\([^()]*\bF\d+\b[^()]*\)")


def shown(reason: str) -> str:
    """A reason as the agent's owner reads it: anything shaped like a fact id (`F7`) or
    an internal key=value label taken out, with the brackets and commas they leave
    tidied."""
    # A bracket that cites a fact id goes whole, whatever else it holds.
    text = _CITED_BRACKET.sub("", reason)
    text = _INTERNAL.sub("", text)
    text = re.sub(r"\(\s*[,;\s]*\)", "", text)  # a bracket left empty
    text = re.sub(r"\(\s*[,;]\s*", "(", text)
    text = re.sub(r"\s*[,;]\s*\)", ")", text)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"\s*,(\s*,)+", ",", text)
    text = re.sub(r"\s{2,}", " ", text)
    return re.sub(r"\s+([.,;])", r"\1", text).strip()
