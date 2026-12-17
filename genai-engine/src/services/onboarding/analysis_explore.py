"""The onboarding analysis as one model that investigates the agent's traces with tools
and answers once: what the agent does and which checks it needs.

The first message holds no trace content: where the traces are, the window, the checks
already in place, the catalog, the organization's policies and the run's limits.
Everything the model learns about what the agent does, it reads through the trace and
catalog tools (`services.trace_tools`), several calls in one round, until it is sure or
a cap is reached, and then answers with a reply that calls no tool: the answer's
JSON, in the shape every call of the run asks for (`services.onboarding.answer`).

The instructions are files (`services.internal_agent`): AGENT.md, how to work from
traces, and the recommend-monitoring skill, the job. With the first message's template
and the tools' definitions they are seeded as the saved prompt `onboarding_agent` of the
Arthur system task, and a run sends the version it is given, so what prompt management
shows is what the model receives. A version that no longer fits the code (`unusable`)
is not run: the run sends the text shipped here instead, on the saved model. The
instructions and the tools do not change between agents, so they come first in the
request and a provider's prompt cache holds them from one run to the next.

The seeded prompt lists delegate after the trace and catalog tools. With delegate, the
model may hand slices of the traces to sub-agents, each running the saved prompt
`onboarding_trace_reader` (AGENT.md and the read-traces skill, the four trace tools)
within the caps set here. A saved version without delegate still
fits, and its runs have no sub-agents.
"""

import re
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence, cast

from arthur_common.models.llm_model_providers import LLMTool, MessageRole

from clients.trace_providers import TraceSource
from schemas.agentic_prompt_schemas import AgenticPrompt
from services.internal_agent.instruction_files import system_prompt
from services.internal_agent.internal_agent_loop import LoopLimits
from services.internal_agent.internal_tools import InternalToolSet
from services.internal_agent.sub_agent_tool import delegate_tool
from services.trace_tools.catalog_tools import trace_and_catalog_definitions
from services.trace_tools.trace_tools import MAX_READ, TraceToolSet

EXPLORE_NAME = "onboarding_explore"
# The saved prompt of the Arthur system task the run sends: its messages, its tools'
# definitions, its model and its settings.
AGENT_PROMPT_NAME = "onboarding_agent"
SKILL_NAME = "recommend-monitoring"
# The saved prompt a sub-agent runs (`delegate`): its messages, its
# tools' definitions, its model and its settings.
READER_PROMPT_NAME = "onboarding_trace_reader"
READER_SKILL_NAME = "read-traces"
# The name a sub-agent's model calls are recorded under.
READER_NAME = "onboarding_read_traces"

# The caps of one run. A run reads for as long as it needs and is stopped by its rounds
# of tool calls: the cap is set well above what a run needs, so it stops only one that
# has lost its way. Past it, the model answers from what it has.
# The oldest results it has read are cleared once the conversation passes 200,000
# characters (some 50,000 tokens): far past a whole run, and well within the window
# of any model a prompt runs on, with room for the results of one more round.
# A reply that is not a whole answer is sent back with what is wrong twice: a third
# that is not one ends the run with no answer.
EXPLORE_LIMITS = LoopLimits(
    tool_rounds=40,
    corrections=2,
    clear_at_chars=200_000,
)
# Read-only tool calls of one reply run this many at once, each on a database
# session of its own (`EngineSource`), from a pool of 20 the model calls also hold.
EXPLORE_PARALLEL_TOOLS = 4
# Sub-agents: each reads one slice of the traces with the trace tools
# and reports back (`services.internal_agent.sub_agent_tool`).
# A sub-agent's rounds of tool calls: enough to search a slice and read a spread of it.
EXPLORE_SUB_AGENT_ROUNDS = 12
# A sub-agent's conversation is cleared past the same size as the run's.
EXPLORE_SUB_AGENT_CLEAR_AT_CHARS = EXPLORE_LIMITS.clear_at_chars
# The most sub-agents one run starts; a delegate call past it is not run.
EXPLORE_SUB_AGENTS_PER_RUN = 6
# The most sub-agents one reply starts: as many as run at once.
EXPLORE_SUB_AGENTS_PER_REPLY = EXPLORE_PARALLEL_TOOLS
# The most characters of a sub-agent's report the run reads.
EXPLORE_SUB_AGENT_REPORT_CHARS = 4_000
EXPLORE_SUB_AGENT_LIMITS = LoopLimits(
    tool_rounds=EXPLORE_SUB_AGENT_ROUNDS,
    clear_at_chars=EXPLORE_SUB_AGENT_CLEAR_AT_CHARS,
)

# A model call of the loop is tried this many times, waiting longer each time: a run
# that has read traces is not thrown away for one bad minute at the provider.
EXPLORE_ATTEMPTS = 4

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
# The blank of a sub-agent's first message.
READER_MESSAGE_VARIABLES = ("task",)


def agent_definitions() -> list[LLMTool]:
    """The agent prompt's tools as Arthur seeds them: the trace and catalog tools, then
    delegate."""
    sub_agents = delegate_tool(
        lambda given: "",
        EXPLORE_SUB_AGENTS_PER_REPLY,
        EXPLORE_SUB_AGENTS_PER_RUN,
    )
    return [
        *trace_and_catalog_definitions(),
        *InternalToolSet([sub_agents]).definitions(),
    ]


def reader_definitions() -> list[LLMTool]:
    """A sub-agent's tools: the four trace tools, with no catalog tool and no delegate.
    A definition never reads the source, so the set is made on none."""
    return TraceToolSet(cast(TraceSource, None)).definitions()


SOURCE_TEXT = (
    "This engine's own trace store: the traces of the one agent this analysis was "
    "started for. The tools read only that agent's traces."
)

EXTERNAL_SOURCE_TEXT = (
    "An external trace provider (e.g. Google Cloud Trace or AWS X-Ray) that was connected to the Arthur platform"
)

STILL_UNSURE = (
    "You answered that you are not sure about this: {about}\n"
    "You still have rounds of tool calls left. If the agent's traces could settle "
    "it, settle it now: tool_calls_search shows what a tool was really given and "
    "returned, traces_search finds the traces that call a tool or that failed, and "
    "trace_read reads them. Then give your whole answer again. If nothing in the "
    "traces could settle it, give your answer again and say so in not_sure_about."
)

STILL_OPEN = (
    "You marked these checks consider, which means a question about this agent "
    "is still open:\n{open}\n"
    "You still have rounds of tool calls left. For each one, if the agent's "
    "traces could answer the question, answer it now: tool_calls_search shows "
    "what a tool was really given and returned, traces_search finds the traces "
    "that call a tool or that failed, trace_read reads them, and catalog_read says "
    "what a check needs. Then give your whole answer again, with each of these "
    "checks recommended or not_needed where what you read settles it. Keep consider "
    "only where no trace could answer the question, and say that in the reason."
)

UNREAD_CITED = (
    "Your answer cites traces you did not read with trace_read: {unread}\n"
    "The traces you read are: {read}\n"
    "Read the ones your answer depends on with trace_read, or leave them out, and "
    "then give your whole answer again."
)


def first_message(
    start: datetime,
    end: datetime,
    widened: bool,
    already_in_place: str,
    catalog: str,
    policies: str,
    sub_agents: bool = False,
    external: bool = False,
) -> dict[str, str]:
    """The values of the first message's blanks: nothing read from a trace. With
    `sub_agents`, the limits also say what the sub-agents may do."""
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
        f"At most {EXPLORE_LIMITS.tool_rounds} rounds of tool calls. Past them, a "
        "tool call is not run and you answer from what you have. One trace_read "
        f"reads at most {MAX_READ} traces."
    )
    if sub_agents:
        limits += (
            " Sub-agents (the delegate tool): at most "
            f"{EXPLORE_SUB_AGENTS_PER_REPLY} start in one reply and "
            f"{EXPLORE_SUB_AGENTS_PER_RUN} in this run; each has at most "
            f"{EXPLORE_SUB_AGENT_ROUNDS} rounds of tool calls."
        )
    return {
        "source": EXTERNAL_SOURCE_TEXT if external else SOURCE_TEXT,
        "window": window,
        "already_in_place": already_in_place,
        "catalog": catalog,
        "policies": policies,
        "limits": limits,
    }


def _shape(schema: Any) -> Any:
    """A JSON schema without its descriptions, required names in order: what a call
    must send. A property is still kept when its name is `description`."""
    if isinstance(schema, list):
        return [_shape(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: (
            {name: _shape(s) for name, s in value.items()}
            if key == "properties"
            else sorted(value) if key == "required" else _shape(value)
        )
        for key, value in schema.items()
        if key != "description"
    }


def _arguments(tool: LLMTool) -> Any:
    parameters = tool.function.parameters
    return _shape(
        parameters.model_dump(mode="json", exclude_none=True) if parameters else {},
    )


def unusable(
    saved: AgenticPrompt,
    definitions: list[LLMTool],
    blanks: Sequence[str] = USER_MESSAGE_VARIABLES,
    optional: Sequence[str] = (),
) -> Optional[str]:
    """Why a saved version of a prompt cannot run with this code's tools and first
    message, or None when it can: it must be a system message then a user message,
    the user message must keep every one of `blanks`, and its tools must be the
    code's tools by name, each taking the arguments the code reads, of the same types
    and required alike. A tool named in
    `optional` may be left out."""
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
    names = sorted(t.function.name for t in tools)
    if names not in (sorted(code), sorted(set(code) - set(optional))):
        return "its tools are not " + ", ".join(code)
    for tool in tools:
        if _arguments(tool) != code[tool.function.name]:
            return f"the arguments of its tool {tool.function.name} are not the code's"
    return None


# What a trace id looks like where an answer cites one: 32 hex digits (OpenTelemetry),
# or a UUID.
_TRACE_ID = re.compile(
    r"\b(?:[0-9a-f]{32}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.I,
)


# The shortest id of the source's own that is found wherever it stands as a whole
# token. A shorter one (`1`, `a7`, `run`) is also an order number or a word that cites
# nothing, so it counts only where the text says it is a trace: `trace t1`,
# `traces t1, t2 and t3`, `trace id: t1`.
MIN_SOURCE_ID_LENGTH = 8
_NAMED_TRACES = re.compile(r"\btraces?\b(?:\s+ids?\b)?", re.I)
_LIST_GAP = re.compile(r"(?:[\s,;:=#()\[\]`'\"]|\b(?:and|or)\b)*", re.I)
_TOKEN = re.compile(r"[\w.-]*\w")


def _cited_source_ids(content: str, ids: Iterable[str]) -> list[tuple[int, str]]:
    """Where each of the source's ids is cited in `content`: a long one as a whole
    token, not part of a longer word, number or hyphenated name; a short one where it
    is named as a trace."""
    text = content.lower()
    own = {i.lower() for i in ids if i}
    found: list[tuple[int, str]] = []
    for trace_id in {i for i in own if len(i) >= MIN_SOURCE_ID_LENGTH}:
        at = text.find(trace_id)
        while at != -1:
            end = at + len(trace_id)
            if not _joins(text, at - 1) and not _joins(text, end):
                found.append((at, trace_id))
                break
            at = text.find(trace_id, at + 1)
    short = {i for i in own if len(i) < MIN_SOURCE_ID_LENGTH}
    if short:
        for named in _NAMED_TRACES.finditer(text):
            at = named.end()
            # the ids listed after the word, of either shape, up to the first token
            # that is not one; the long ones are found above
            while True:
                at = _LIST_GAP.match(text, at).end()  # type: ignore[union-attr]
                token = _TOKEN.match(text, at)
                if token is None:
                    break
                listed = token.group(0)
                if listed in short:
                    found.append((token.start(), listed))
                elif listed not in own and not _TRACE_ID.fullmatch(listed):
                    break
                at = token.end()
    return found


def _joins(text: str, at: int) -> bool:
    return 0 <= at < len(text) and (text[at].isalnum() or text[at] in "_-")


def unread_listed(listed: Iterable[str], read: Iterable[str]) -> list[str]:
    """The trace ids an answer lists as cited that are not among those `read`, in
    order, once each. The list is the answer's own field, so nothing is searched for."""
    known = {trace_id.lower() for trace_id in read}
    return list(
        dict.fromkeys(
            trace_id
            for given in listed
            if (trace_id := given.strip().lower()) and trace_id not in known
        ),
    )


def unread_cited(
    content: str,
    read: Iterable[str],
    source_ids: Iterable[str] = (),
) -> list[str]:
    """The trace ids a text cites that are not among those `read`, in order, once
    each. A trace id is one shaped like the engine's, or one of `source_ids`: the ids
    a source that names its traces its own way holds."""
    known = {trace_id.lower() for trace_id in read}
    cited = [(m.start(), m.group(0).lower()) for m in _TRACE_ID.finditer(content)]
    return list(
        dict.fromkeys(
            trace_id
            for _, trace_id in sorted(cited + _cited_source_ids(content, source_ids))
            if trace_id not in known
        ),
    )
