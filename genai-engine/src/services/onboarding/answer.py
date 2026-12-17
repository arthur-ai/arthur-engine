"""The onboarding agent's answer: the reply with no tool call it finishes its run with.

Every model call of the run asks for replies in the shape of `AgentAnswer` (the
request's response format, or its schema in words where the provider cannot take one
beside tools): what the agent is, the evidence that decided it, a
strength for every check the model decides and for every policy given, and what more
data would settle. A reply that calls tools is read as its calls; one that calls none
is the answer. The schema lists the catalog keys the model may use and the strengths
and confidences it may give; what it cannot say, such as which policies this run was
given or that every check is decided once, is checked here (`answer_problems`). A reply
that does not parse or does not hold together is sent back saying what is wrong
(`read_answer`), and the model answers again.

Every object of the schema lists all its properties as required and allows no
others, the one value that may be absent, an item's confidence, is typed nullable,
and no property carries a default: the shape strict structured outputs ask for. A
provider that does not hold a reply to the schema may still leave a value out: a text
or list left out is read as empty, a confidence as not given.
"""

import re
from typing import Any, Literal, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.config import JsonDict

from services.internal_agent.internal_agent_loop import NotAnAnswer
from services.onboarding.outline import Decision, readable_name
from services.onboarding.report import MODEL_KEYS

# What a reply that is not the answer's JSON is sent back with.
NOT_READ = (
    "Your reply is not an answer: {problems}. Reply with your whole answer again, in "
    "the shape asked for."
)

# What an answer that does not hold together is sent back with.
NOT_TAKEN = (
    "Your answer was not taken: {problems}. Reply with your whole answer again, "
    "corrected."
)

# How many of a reply's problems with the schema it is told.
MOST_PROBLEMS = 5

# A reply that is one Markdown code fence, with or without a language, and its body.
_FENCED = re.compile(r"```[\w-]*[ \t]*\n(.*)\n[ \t]*```", re.DOTALL)

Strength = Literal["recommended", "consider", "not_needed"]
Confidence = Literal["high", "medium", "low"]

# The description fields that may not be empty.
DESCRIBED = ("what_it_does", "who_uses_it", "data_it_touches", "what_it_can_change")


def _all_required(schema: JsonDict) -> None:
    """Every property of the object is listed as required, and none has a default."""
    properties = schema.get("properties")
    schema["required"] = list(properties) if isinstance(properties, dict) else []
    for spec in properties.values() if isinstance(properties, dict) else ():
        if isinstance(spec, dict):
            spec.pop("default", None)


_STRICT = ConfigDict(extra="forbid", json_schema_extra=_all_required)

_STRENGTH = (
    "recommended: the agent does the thing this is for. not_needed: it does not. "
    "consider: one real open question about this agent decides it."
)
_REASON = (
    "One plain sentence saying why, for someone who has not seen the traces. No "
    "trace ids, and nothing quoted from the traces."
)


class ItemAnswer(BaseModel):
    model_config = _STRICT

    key: str = Field(
        description="The check's key, as the first message lists it. Each key once.",
        json_schema_extra={"enum": list(MODEL_KEYS)},
    )
    strength: Strength = Field(description=_STRENGTH)
    reason: str = Field(description=_REASON)
    confidence: Optional[Confidence] = Field(
        default=None,
        description="How sure you are of this strength; null when you do not say.",
    )


class PolicyAnswer(BaseModel):
    model_config = _STRICT

    alias: str = Field(
        description="The policy's short name, as the first message gives it. Each "
        "policy once.",
    )
    strength: Strength = Field(description=_STRENGTH)
    reason: str = Field(description=_REASON)


class AgentAnswer(BaseModel):
    model_config = _STRICT

    evidence: str = Field(
        description="A short paragraph: what you saw that decides the checks, naming "
        "the trace ids you read and the tools whose calls you looked at. Trace ids "
        "belong here, never in a reason.",
    )
    cited_traces: list[str] = Field(
        default=[],
        description="The id of every trace your evidence, reasons or answers above "
        "depend on, written exactly as trace_read takes it. Only traces you read. "
        "Empty when none.",
    )
    in_short: str = Field(
        default="",
        description="One sentence of at most about 25 words: what the agent is and "
        "who uses it.",
    )
    what_it_does: str = Field(
        description="What the agent is for and the kind of work it carries out.",
    )
    who_uses_it: str = Field(description="Who uses the agent, or that nobody does.")
    data_it_touches: str = Field(
        description="What information it reads or handles, and whether any of it is "
        "about people or otherwise sensitive.",
    )
    what_it_can_change: str = Field(
        description="What its tools can change in the world, or that it only looks "
        "things up.",
    )
    outside_content: str = Field(
        default="",
        description="Whether free text written outside the organization reaches or "
        "can reach the model, and through what.",
    )
    how_it_answers: str = Field(
        default="",
        description="Whether its answers restate retrieved text, pass on values "
        "from records, come from the model alone, or a mix.",
    )
    answers_rely_on: list[str] = Field(
        default=[],
        description="The tools or retrieval steps that return text its answers "
        "restate, written exactly as the tools name them. Empty when none.",
    )
    sure: bool = Field(
        description="false only when reading more of the traces could settle "
        "something you had to guess.",
    )
    not_sure_about: str = Field(
        default="",
        description="A few words on what you could not tell. Empty when there is "
        "nothing.",
    )
    items: list[ItemAnswer] = Field(
        description="One entry for every check the first message offers.",
    )
    policies: list[PolicyAnswer] = Field(
        default=[],
        description="One entry for every policy given; empty when none are given.",
    )
    more_data: str = Field(
        default="",
        description="What more data would settle what you are least sure of. Empty "
        "when nothing would.",
    )


def _twice(names: Sequence[str]) -> list[str]:
    return sorted({name for name in names if names.count(name) > 1})


def answer_problems(
    given: AgentAnswer,
    aliases: Sequence[str],
    items: Sequence[str] = MODEL_KEYS,
) -> list[str]:
    """What keeps an answer that fits the schema from being taken: an empty
    description, a check or policy that is not offered, left out, or decided twice."""
    problems = [
        f"{name} is empty" for name in DESCRIBED if not getattr(given, name).strip()
    ]
    for named, given_names, offered in (
        ("items", [i.key for i in given.items], tuple(items)),
        ("policies", [p.alias for p in given.policies], tuple(aliases)),
    ):
        unknown = sorted(set(given_names) - set(offered))
        if unknown:
            problems.append(
                f"{named} names what is not offered: {', '.join(unknown)} (offered: "
                + (", ".join(offered) or "none")
                + ")",
            )
        left_out = [name for name in offered if name not in given_names]
        if left_out:
            problems.append(f"{named} leaves out: {', '.join(left_out)}")
        twice = _twice(given_names)
        if twice:
            problems.append(f"{named} decides more than once: {', '.join(twice)}")
    return problems


def read_answer(
    content: str,
    aliases: Sequence[str],
    items: Sequence[str] = MODEL_KEYS,
) -> AgentAnswer:
    """The answer a reply with no tool call gives, in a run given the policies
    `aliases`. Raises `NotAnAnswer` saying what is wrong when the reply does not parse
    (a refusal, or a reply cut short) or does not hold together. One Markdown code
    fence around the whole reply is read past: a model told the shape in words, not
    held to it, may write its JSON in one."""
    fenced = _FENCED.fullmatch(content.strip())
    if fenced is not None and "```" not in fenced.group(1):
        content = fenced.group(1)
    try:
        given = AgentAnswer.model_validate_json(content)
    except ValidationError as e:
        problems = [
            (
                ".".join(str(at) for at in error["loc"]) + ": " + error["msg"]
                if error["loc"]
                else error["msg"]
            )
            for error in e.errors(include_url=False)
        ]
        raise NotAnAnswer(
            NOT_READ.format(problems="; ".join(problems[:MOST_PROBLEMS])),
        ) from None
    problems = answer_problems(given, aliases, items)
    if problems:
        raise NotAnAnswer(NOT_TAKEN.format(problems="; ".join(problems)))
    return given


def _line(text: str) -> Optional[str]:
    """`text` on one line, or None when it is empty."""
    return " ".join(text.split()) or None


def understanding_of(given: AgentAnswer) -> dict[str, Any]:
    """What the run and the report read of the answer: each sentence on one line,
    None where the answer left one empty, and the tools its answers rely on by
    readable name only, each once."""
    return {
        "in_short": _line(given.in_short),
        "what_it_does": _line(given.what_it_does),
        "sure": given.sure,
        "not_sure_about": _line(given.not_sure_about),
        # An opaque id in a name is neither used nor shown.
        "answers_rely_on": list(
            dict.fromkeys(
                readable
                for name in given.answers_rely_on
                if (readable := readable_name(name))
            ),
        ),
    }


def decisions_of(given: AgentAnswer) -> tuple[list[Decision], list[Decision]]:
    """The strengths on the checks and on the policies, as `checked_from` reads them."""
    return (
        [Decision(i.key, i.strength, " ".join(i.reason.split())) for i in given.items],
        [
            Decision(p.alias, p.strength, " ".join(p.reason.split()))
            for p in given.policies
        ],
    )


def cited_text(given: AgentAnswer) -> str:
    """The parts of an answer that may cite a trace: its evidence and its reasons."""
    return "\n".join(
        [
            given.evidence,
            *(i.reason for i in given.items),
            *(p.reason for p in given.policies),
        ],
    )
