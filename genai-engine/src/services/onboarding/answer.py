"""The onboarding agent's answer: the submit_answer tool it finishes its run with.

The tool's arguments are the answer (`SubmitAnswer`): what the agent is, the evidence
that decided it, a strength for every check the model decides and for every policy
given, and what more data would settle. The schema the model is shown lists the
catalog keys it may use and the strengths and confidences it may give; what the
schema cannot say, such as which policies this run was given or that every check is
decided once, the tool checks (`answer_problems`). An answer that does not fit is
answered with what is wrong, as the tool's error, and the model calls it again.

Every object of the schema lists all its properties as required and allows no
others, and the one value that may be absent, an item's confidence, is typed
nullable: the shape strict tool schemas ask for. The tool is not sent as strict
(`LLMTool` has no place for it that a provider reads), so a model may still leave a
value out: a text or list left out is read as empty, a confidence as not given.
"""

from typing import Any, Literal, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field
from pydantic.config import JsonDict

from services.internal_agent.internal_tools import InternalTool, InternalToolFailed
from services.onboarding.outline import Decision, readable_name
from services.onboarding.report import MODEL_KEYS

ANSWER_TOOL = "submit_answer"

# What an answer the tool takes is answered with.
ANSWER_TAKEN = "Answer received."

Strength = Literal["recommended", "consider", "not_needed"]
Confidence = Literal["high", "medium", "low"]

# The description fields that may not be empty.
DESCRIBED = ("what_it_does", "who_uses_it", "data_it_touches", "what_it_can_change")


def _all_required(schema: JsonDict) -> None:
    """Every property of the object is listed as required."""
    properties = schema.get("properties")
    schema["required"] = list(properties) if isinstance(properties, dict) else []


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


class SubmitAnswer(BaseModel):
    model_config = _STRICT

    evidence: str = Field(
        description="A short paragraph: what you saw that decides the checks, naming "
        "the trace ids you read and the tools whose calls you looked at. Trace ids "
        "belong here, never in a reason.",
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
        description="Whether free text written outside the organization is seen "
        "reaching the model, and through what.",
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


def answer_problems(given: SubmitAnswer, aliases: Sequence[str]) -> list[str]:
    """What keeps an answer that fits the schema from being taken: an empty
    description, a check or policy that is not offered, left out, or decided twice."""
    problems = [
        f"{name} is empty" for name in DESCRIBED if not getattr(given, name).strip()
    ]
    for named, given_names, offered in (
        ("items", [i.key for i in given.items], MODEL_KEYS),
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


def answer_tool(aliases: Sequence[str] = ()) -> InternalTool:
    """The tool that takes the answer of a run given the policies `aliases`."""

    def submit(given: SubmitAnswer) -> str:
        problems = answer_problems(given, aliases)
        if problems:
            raise InternalToolFailed(
                f"Not taken: {'; '.join(problems)}. Call {ANSWER_TOOL} again with "
                "your whole answer, corrected.",
            )
        return ANSWER_TAKEN

    return InternalTool(
        name=ANSWER_TOOL,
        description=(
            "Give your answer, once, when you have finished looking: what the agent "
            "is, and a strength for every check and every policy. A result that says "
            "the answer was not taken says what to correct; call it again with your "
            "whole answer."
        ),
        arguments=SubmitAnswer,
        run=submit,
        read_only=False,
    )


def _line(text: str) -> Optional[str]:
    """`text` on one line, or None when it is empty."""
    return " ".join(text.split()) or None


def understanding_of(given: SubmitAnswer) -> dict[str, Any]:
    """What the agent is, as the report reads it: each sentence on one line, None
    where the answer left one empty, and the tools its answers rely on by readable
    name only, each once."""
    return {
        "in_short": _line(given.in_short),
        **{name: _line(getattr(given, name)) for name in DESCRIBED},
        "outside_content": _line(given.outside_content),
        "how_it_answers": _line(given.how_it_answers),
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


def decisions_of(given: SubmitAnswer) -> tuple[list[Decision], list[Decision]]:
    """The strengths on the checks and on the policies, as `checked_from` reads them."""
    return (
        [Decision(i.key, i.strength, " ".join(i.reason.split())) for i in given.items],
        [
            Decision(p.alias, p.strength, " ".join(p.reason.split()))
            for p in given.policies
        ],
    )


def cited_text(given: SubmitAnswer) -> str:
    """The parts of an answer that may cite a trace: its evidence and its reasons."""
    return "\n".join(
        [
            given.evidence,
            *(i.reason for i in given.items),
            *(p.reason for p in given.policies),
        ],
    )
