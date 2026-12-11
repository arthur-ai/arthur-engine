"""The onboarding analysis as one model that investigates the agent's traces with tools
and answers once: what the agent does and which checks it needs.

The first message holds no trace content: where the traces are, the window, the checks
already in place, the catalog, the organization's policies and the run's limits.
Everything the model learns about what the agent does, it reads through the trace and
catalog tools (`services.trace_tools`), several calls in one round, until it is sure or
a cap is reached. It says in words what it is about to look for and why, and then
answers.

The instructions are files (`services.internal_agent`): AGENT.md, how to work from
traces, and the recommend-monitoring skill, the job. With the first message's template
and the tools' definitions they are seeded as the saved prompt `onboarding_agent` of the
Arthur system task, and a run sends the version it is given, so what prompt management
shows is what the model receives. A version that no longer fits the code (`unusable`)
is not run: the run sends the text shipped here instead, on the saved model. The
instructions and the tools do not change between agents, so they come first in the
request and a provider's prompt cache holds them from one run to the next.

Helpers are off unless the engine setting turns them on. The seeded prompt lists a
seventh tool, delegate, after the six: with helpers off it is left out of the request,
which is then what it was before helpers existed; with them on, the model may hand
slices of the traces to helpers, each running the saved prompt `onboarding_trace_reader`
(AGENT.md and the read-traces skill, the four trace tools) within the caps set here.
"""

import json
import re
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence, cast

from arthur_common.models.llm_model_providers import LLMTool, MessageRole
from pydantic import BaseModel, ValidationError

from clients.trace_providers import TraceSource
from schemas.agentic_prompt_schemas import AgenticPrompt
from services.internal_agent.instruction_files import system_prompt
from services.internal_agent.internal_agent_loop import LoopLimits
from services.internal_agent.internal_tools import InternalToolSet
from services.internal_agent.sub_agent_tool import DELEGATE, delegate_tool
from services.trace_tools.catalog_tools import trace_and_catalog_definitions
from services.trace_tools.trace_tools import MAX_READ, TraceToolSet

EXPLORE_NAME = "onboarding_explore"
# The saved prompt of the Arthur system task the run sends: its messages, its tools'
# definitions, its model and its settings.
AGENT_PROMPT_NAME = "onboarding_agent"
SKILL_NAME = "recommend-monitoring"
# The saved prompt a helper runs (`delegate`, when helpers are on): its messages, its
# tools' definitions, its model and its settings.
READER_PROMPT_NAME = "onboarding_trace_reader"
READER_SKILL_NAME = "read-traces"
# The name a helper's model calls are recorded under.
READER_NAME = "onboarding_read_traces"

# The caps of one run. A run reads for as long as it needs and is stopped by what it
# spends: a whole run takes four to six model calls and ten cents at most, so a dollar
# stops only one that has lost its way. The rounds are a ceiling for a model so cheap
# that a dollar never stops it. Past either, the model answers from what it has.
# The oldest results it has read are cleared once the conversation passes 200,000
# characters (some 50,000 tokens): far past a whole run, and well within the window
# of any model a prompt runs on, with room for the results of one more round.
EXPLORE_LIMITS = LoopLimits(
    tool_rounds=40,
    max_cost_usd=1.0,
    clear_at_chars=200_000,
)
# Read-only tool calls of one reply run this many at once, each on a database
# session of its own (`EngineSource`), from a pool of 20 the model calls also hold.
EXPLORE_PARALLEL_TOOLS = 4
# Helpers, when they are on: each reads one slice of the traces with the trace tools
# and reports back (`services.internal_agent.sub_agent_tool`).
# A helper's rounds of tool calls: enough to search a slice and read a spread of it.
EXPLORE_HELPER_ROUNDS = 12
# What one helper may spend on model calls, or what the run has left if less.
EXPLORE_HELPER_MAX_COST_USD = 0.25
# A helper's conversation is cleared past the same size as the run's.
EXPLORE_HELPER_CLEAR_AT_CHARS = EXPLORE_LIMITS.clear_at_chars
# The most helpers one run starts; a delegate call past it is not run.
EXPLORE_HELPERS_PER_RUN = 6
# From this many traces in the window, the agent is told to hand slices to helpers.
EXPLORE_HELPERS_FROM_TRACES = 200
# The most helpers one reply starts: as many as run at once.
EXPLORE_HELPERS_PER_REPLY = EXPLORE_PARALLEL_TOOLS
# The most characters of a helper's report the run reads.
EXPLORE_HELPER_REPORT_CHARS = 4_000
EXPLORE_HELPER_LIMITS = LoopLimits(
    tool_rounds=EXPLORE_HELPER_ROUNDS,
    max_cost_usd=EXPLORE_HELPER_MAX_COST_USD,
    clear_at_chars=EXPLORE_HELPER_CLEAR_AT_CHARS,
)

# A model call of the loop is tried this many times, waiting longer each time: a run
# that has read traces is not thrown away for one bad minute at the provider.
EXPLORE_ATTEMPTS = 4

# The answer is the JSON between these, so the model can reason in words before it.
ANSWER_OPEN, ANSWER_CLOSE = "<answer>", "</answer>"

EXPLORE_SYSTEM_PROMPT = system_prompt(SKILL_NAME)

EXPLORE_USER_MESSAGE = (
    "WHERE THE TRACES ARE\n{{ source }}\n\n"
    "TIME WINDOW\n{{ window }}\n\n"
    "CHECKS ALREADY IN PLACE\n{{ already_in_place }}\n\n"
    "CHECKS ARTHUR OFFERS\n{{ catalog }}\n\n"
    "POLICIES\n{{ policies }}\n\n"
    "YOUR LIMITS\n{{ limits }}"
)
# The blanks of the first message, as `first_message` fills them.
USER_MESSAGE_VARIABLES = (
    "source",
    "window",
    "already_in_place",
    "catalog",
    "policies",
    "limits",
)

READER_SYSTEM_PROMPT = system_prompt(READER_SKILL_NAME)

READER_USER_MESSAGE = "YOUR TASK\n{{ task }}"
# The blank of a helper's first message.
READER_MESSAGE_VARIABLES = ("task",)


def agent_definitions() -> list[LLMTool]:
    """The agent prompt's tools as Arthur seeds them: the trace and catalog tools, then
    delegate. A run with helpers off sends them without delegate."""
    helpers = delegate_tool(
        lambda given: "",
        EXPLORE_HELPERS_PER_REPLY,
        EXPLORE_HELPERS_PER_RUN,
    )
    return [
        *trace_and_catalog_definitions(),
        *InternalToolSet([helpers]).definitions(),
    ]


def reader_definitions() -> list[LLMTool]:
    """A helper's tools: the four trace tools, with no catalog tool and no delegate.
    A definition never reads the source, so the set is made on none."""
    return TraceToolSet(cast(TraceSource, None)).definitions()


def without_delegate(tools: list[LLMTool]) -> list[LLMTool]:
    """`tools` as a run with helpers off sends them: in their order, without delegate."""
    return [t for t in tools if t.function.name != DELEGATE]


SOURCE_TEXT = (
    "This engine's own trace store: the traces of the one agent this analysis was "
    "started for. The tools read only that agent's traces."
)

STILL_UNSURE = (
    "You answered that you are not sure about this: {about}\n"
    "You still have rounds of tool calls left. If the agent's traces could settle "
    "it, settle it now: tool_calls_search shows what a tool was really given and "
    "returned, traces_search finds the traces that call a tool or that failed, and "
    "trace_read reads them. Then give your whole answer again, in the same form. If "
    "nothing in the traces could settle it, give your answer again and say so in "
    "not_sure_about."
)

STILL_OPEN = (
    "You marked these checks consider, which means a question about this agent "
    "is still open:\n{open}\n"
    "You still have rounds of tool calls left. For each one, if the agent's "
    "traces could answer the question, answer it now: tool_calls_search shows "
    "what a tool was really given and returned, traces_search finds the traces "
    "that call a tool or that failed, trace_read reads them, and catalog_read says "
    "what a check needs. Then give your whole answer again, in the same form, with "
    "each of these checks recommended or not_needed where what you read settles it. "
    "Keep consider only where no trace could answer the question, and say that in "
    "the reason."
)

UNREAD_CITED = (
    "Your answer cites traces you did not read with trace_read: {unread}\n"
    "The traces you read are: {read}\n"
    "Read the ones your answer depends on with trace_read, or leave them out, and "
    "then give your whole answer again, in the same form."
)


def first_message(
    start: datetime,
    end: datetime,
    widened: bool,
    already_in_place: str,
    catalog: str,
    policies: str,
    helpers: bool = False,
) -> dict[str, str]:
    """The values of the first message's blanks: nothing read from a trace. With
    `helpers`, the limits also say what the helpers may do."""
    days = max(round((end - start).total_seconds() / 86400), 1)
    window = (
        f"{start.isoformat()} to {end.isoformat()} ({days} days)."
        + (
            " The window asked for held no traces, so it reaches back to the oldest "
            "trace."
            if widened
            else ""
        )
        + " The tools search every trace unless you give start_time and end_time; "
        "give these to stay within the window."
    )
    limits = (
        f"At most {EXPLORE_LIMITS.tool_rounds} rounds of tool calls, and at most "
        f"${EXPLORE_LIMITS.max_cost_usd:.2f} spent on model calls. Past either, a "
        "tool call is not run and you answer from what you have. One trace_read "
        f"reads at most {MAX_READ} traces."
    )
    if helpers:
        limits += (
            f" At most {EXPLORE_HELPERS_PER_REPLY} helpers start in one reply and "
            f"{EXPLORE_HELPERS_PER_RUN} in this run; each has at most "
            f"{EXPLORE_HELPER_ROUNDS} rounds of tool calls and "
            f"${EXPLORE_HELPER_MAX_COST_USD:.2f}, and what they spend counts toward "
            "your own limit.\n\nHELPERS\nThis run has helpers (the delegate tool). "
            f"When agent_profile shows more than {EXPLORE_HELPERS_FROM_TRACES} traces "
            "in the window, your second reply must start helpers and nothing else: "
            "two to four delegate calls in that one reply, one for each slice, where "
            "the slices do not overlap and each is a different search filter (the "
            "failed runs, the normal runs of the busiest tool, the runs of the other "
            "tools, the slowest or longest runs). A few traces read by you alone do "
            "not represent that many. After the reports, read traces yourself only "
            "where a report leaves a doubt. With fewer traces, do not use helpers."
        )
    return {
        "source": SOURCE_TEXT,
        "window": window,
        "already_in_place": already_in_place,
        "catalog": catalog,
        "policies": policies,
        "limits": limits,
    }


def _arguments(tool: LLMTool) -> set[str]:
    parameters = tool.function.parameters
    return set(parameters.properties) if parameters else set()


def unusable(
    saved: AgenticPrompt,
    definitions: list[LLMTool],
    blanks: Sequence[str] = USER_MESSAGE_VARIABLES,
) -> Optional[str]:
    """Why a saved version of a prompt cannot run with this code's tools and first
    message, or None when it can: it must be a system message then a user message,
    the user message must keep every one of `blanks`, and its tools must be the
    code's tools by name, each taking the arguments the code reads."""
    roles = [getattr(m.role, "value", m.role) for m in saved.messages]
    if roles != [MessageRole.SYSTEM.value, MessageRole.USER.value] or not all(
        isinstance(m.content, str) and m.content.strip() for m in saved.messages
    ):
        return "its messages are not one system message and one user message"
    user = str(saved.messages[1].content)
    missing = [
        name for name in blanks if not re.search(r"\{\{\s*" + name + r"\s*\}\}", user)
    ]
    if missing:
        return "its user message has no blank for " + ", ".join(missing)
    code = {d.function.name: _arguments(d) for d in definitions}
    tools = saved.tools or []
    if sorted(t.function.name for t in tools) != sorted(code):
        return "its tools are not " + ", ".join(code)
    for tool in tools:
        if _arguments(tool) != code[tool.function.name]:
            return f"the arguments of its tool {tool.function.name} are not the code's"
    return None


# A model that writes the description and the checks as two objects in a row: the
# brace that closes the first, before the comma and the next field.
_CLOSED_EARLY = re.compile(r'\}\s*,\s*(?="(?:items|policies)"\s*:)')


def answer_of(content: str) -> str:
    """The JSON part of a reply: what is between the answer tags, or the whole reply
    when the model left them out. An answer written as two objects in a row, the
    description closed before the checks, is read as the one object it was meant
    to be."""
    start = content.rfind(ANSWER_OPEN)
    if start < 0:
        return content
    end = content.find(ANSWER_CLOSE, start)
    said = content[start + len(ANSWER_OPEN) : end if end >= 0 else len(content)]
    first, last = said.find("{"), said.rfind("}")
    try:
        json.loads(said[first : last + 1])
    except ValueError:
        return _CLOSED_EARLY.sub(",", said)
    return said


# What a trace id looks like where a reply cites one: 32 hex digits (OpenTelemetry),
# or a UUID.
_TRACE_ID = re.compile(
    r"\b(?:[0-9a-f]{32}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.I,
)


def unread_cited(content: str, read: Iterable[str]) -> list[str]:
    """The trace ids a reply cites that are not among those `read`, in order, once
    each."""
    known = {trace_id.lower() for trace_id in read}
    return list(
        dict.fromkeys(
            cited
            for cited in (m.group(0).lower() for m in _TRACE_ID.finditer(content))
            if cited not in known
        ),
    )


CONFIDENCES = ("high", "medium", "low")


class _ItemConfidence(BaseModel):
    key: Any = None
    confidence: Any = None


class AnswerExtras(BaseModel):
    """What an answer may add to the recommendation's shape: how sure the model is of
    each item's strength, and what more data would settle what it is least sure of."""

    items: list[_ItemConfidence] = []
    more_data: Any = None

    def confidence(self) -> dict[str, str]:
        return {
            item.key: item.confidence
            for item in self.items
            if isinstance(item.key, str) and item.confidence in CONFIDENCES
        }

    def more_data_text(self) -> Optional[str]:
        text = self.more_data
        if not isinstance(text, str) or not text.strip():
            return None
        return " ".join(text.split())


def answer_extras(said: str) -> AnswerExtras:
    """The optional additions of an answer; none when it has none or is not JSON."""
    first, last = said.find("{"), said.rfind("}")
    try:
        data = json.loads(said[first : last + 1])
    except ValueError:
        return AnswerExtras()
    if not isinstance(data, dict):
        return AnswerExtras()
    items = data.get("items")
    try:
        return AnswerExtras(
            items=(
                [
                    _ItemConfidence.model_validate(i)
                    for i in items
                    if isinstance(i, dict)
                ]
                if isinstance(items, list)
                else []
            ),
            more_data=data.get("more_data"),
        )
    except ValidationError:
        return AnswerExtras()
