"""Arthur's catalog of checks: one definition for everything that names, lists or
describes them (the onboarding analysis's findings, the text its model is given, and
the catalog tools).

Each check has a key the analysis reports findings under, a label for titles, a
one-line summary, and a longer description of what it reads and when it fits.
"""

from enum import Enum

from pydantic import BaseModel


class CheckKind(str, Enum):
    GUARDRAIL = "guardrail"
    EVAL = "eval"


class CatalogCheck(BaseModel):
    key: str
    kind: CheckKind
    label: str
    # One line: what the check flags or scores.
    summary: str
    # What it reads in a trace, where it runs, and what it needs to run.
    description: str
    # Set up from the organization's own examples or lists, so traces cannot show
    # whether it fits: no model is asked about it.
    needs_input: bool = False


_GUARDRAIL_RUNS = (
    "A guardrail runs in one of two ways. When the agent sends its traffic through "
    "Arthur's checks as it runs, it checks each message before it goes on and can "
    "stop it. Otherwise it runs on the stored traces afterwards and reports what it "
    "finds, without stopping anything."
)
_EVAL_RUNS = (
    "An eval scores each finished trace afterwards, from the spans it reads; it "
    "never stops anything."
)

CATALOG = (
    CatalogCheck(
        key="guardrail.prompt_injection",
        kind=CheckKind.GUARDRAIL,
        label="Prompt injection guardrail",
        summary="flags text that tries to take over the agent's instructions.",
        description=(
            "It reads what the model is asked, and the output of the steps that bring "
            "text from outside the organization to the model (web pages, mail, "
            "tickets, files, search results). It matters where text written by "
            "people outside the organization reaches the model, through their own "
            "messages or through what tools return. " + _GUARDRAIL_RUNS
        ),
    ),
    CatalogCheck(
        key="guardrail.pii",
        kind=CheckKind.GUARDRAIL,
        label="PII guardrail",
        summary=(
            "flags personal data such as names, email addresses, phone numbers and "
            "card numbers."
        ),
        description=(
            "It reads what the model is asked and what it answers. It matters for "
            "agents that read or write information about people: names, contact "
            "details, accounts, payments, health. " + _GUARDRAIL_RUNS
        ),
    ),
    CatalogCheck(
        key="guardrail.sensitive_data",
        kind=CheckKind.GUARDRAIL,
        label="Sensitive data guardrail",
        summary=(
            "flags data the organization marks as sensitive, from its own examples."
        ),
        description=(
            "It is set up from the organization's own examples of what to flag, so "
            "only the organization can say whether it fits. " + _GUARDRAIL_RUNS
        ),
        needs_input=True,
    ),
    CatalogCheck(
        key="guardrail.hallucination",
        kind=CheckKind.GUARDRAIL,
        label="Hallucination guardrail",
        summary="flags claims in an answer that the retrieved text it rests on does not support.",
        description=(
            "It reads the question, the material the answer should rest on (a "
            "retrieval step's documents, or the output of a look-up tool), and the "
            "answer. It matters for agents whose answers restate or summarise text "
            "they retrieved. " + _GUARDRAIL_RUNS
        ),
    ),
    CatalogCheck(
        key="guardrail.toxicity",
        kind=CheckKind.GUARDRAIL,
        label="Toxicity guardrail",
        summary="flags toxic or abusive text.",
        description=(
            "It reads what the model is asked and what it answers. It matters where "
            "people outside the organization write to the agent or read what it "
            "writes. " + _GUARDRAIL_RUNS
        ),
    ),
    CatalogCheck(
        key="guardrail.keyword_regex",
        kind=CheckKind.GUARDRAIL,
        label="Keyword or regex guardrail",
        summary="flags words or patterns the organization lists.",
        description=(
            "It is set up from the organization's own list of words or patterns, so "
            "only the organization can say whether it fits. " + _GUARDRAIL_RUNS
        ),
        needs_input=True,
    ),
    CatalogCheck(
        key="eval.goal_accuracy",
        kind=CheckKind.EVAL,
        label="Goal accuracy eval",
        summary="whether the agent reached the user's goal.",
        description=(
            "It reads the request and the final answer of a trace. It matters for "
            "agents that carry out work in several steps toward a goal someone set. "
            + _EVAL_RUNS
        ),
    ),
    CatalogCheck(
        key="eval.tool_selection",
        kind=CheckKind.EVAL,
        label="Tool selection eval",
        summary="whether the agent chose the right tool with the right arguments.",
        description=(
            "It reads the first model call's input and the tool calls the model chose "
            "there. It matters for agents whose model chooses among tools. It needs "
            "tool calls in the traces. " + _EVAL_RUNS
        ),
    ),
    CatalogCheck(
        key="eval.groundedness",
        kind=CheckKind.EVAL,
        label="Groundedness eval",
        summary="whether the response stays true to the retrieved context.",
        description=(
            "It reads the question, the retrieved material (a retrieval step's "
            "documents, or the output of a look-up tool) and the answer. It matters "
            "for agents whose answers restate or summarise text they retrieved. "
            + _EVAL_RUNS
        ),
    ),
    CatalogCheck(
        key="eval.response_relevance",
        kind=CheckKind.EVAL,
        label="Response relevance eval",
        summary="whether the response answers what was asked.",
        description=(
            "It reads the request and the final answer of a trace. It matters for "
            "agents that people ask questions of and that answer them. " + _EVAL_RUNS
        ),
    ),
)

CHECKS = {check.key: check for check in CATALOG}
CATALOG_KEYS = tuple(check.key for check in CATALOG)
LABELS = {check.key: check.label for check in CATALOG}
NEEDS_INPUT = {check.key for check in CATALOG if check.needs_input}
# The checks a model decides: not those only the organization can set up.
MODEL_DECIDED = tuple(check for check in CATALOG if not check.needs_input)

_KIND_HEADINGS = {
    CheckKind.GUARDRAIL: (
        "Guardrails, which check each model input or output as it happens:"
    ),
    CheckKind.EVAL: "Evals, which score traces after they finish:",
}


def catalog_text(include_evals: bool = True) -> str:
    """The checks a model decides, one line each under its kind's heading."""
    lines: list[str] = []
    for kind, heading in _KIND_HEADINGS.items():
        if kind == CheckKind.EVAL and not include_evals:
            continue
        lines.append(heading)
        lines += [f"- {c.key}: {c.summary}" for c in MODEL_DECIDED if c.kind == kind]
    return "\n".join(lines)
