"""The onboarding analysis as one model that explores the traces with
tools (`analysis_tools`) and answers once: what the agent does and which checks it needs.

The model starts from what the agent declares, its activity, every tool seen with
counts and one example, a few picked traces already open and an index of the rest (one
line each), and everything the recommendation is decided from. It reads further
through tools when a check turns on something it has not seen, several calls in one
round, as a coding agent reads files: until it is sure or a cap is reached. It says in
words what it is about to look for and why, and then answers.

The instructions are the saved prompts' own. Everything that does not change between agents (the tools and the
system prompt) comes first in the request, so a provider's prompt cache holds it from
one run to the next.
"""

import json
import re
from typing import Any

from arthur_common.models.llm_model_providers import (
    LLMResponseFormat,
    LLMResponseFormatEnum,
    LLMResponseSchema,
)

from services.internal_agent.internal_agent_loop import LoopLimits
from services.onboarding.analysis_conversation import (
    _DESCRIPTION_BLANK,
    _DESCRIPTION_BULLET,
    _after_introduction,
    _recommend_instructions,
)
from services.onboarding.analysis_prompts import (
    ONBOARDING_RECOMMENDATION_USER_MESSAGE,
    ONBOARDING_UNDERSTAND_SYSTEM_PROMPT,
    ONBOARDING_UNDERSTAND_USER_MESSAGE,
    onboarding_recommendation_response_format,
    onboarding_understanding_response_format,
)
from services.onboarding.analysis_tools import MAX_OPENED, OPEN_AT_ONCE

EXPLORE_NAME = "onboarding_explore"

# The caps of one run: at most this many rounds of tool calls, then the answer.
EXPLORE_LIMITS = LoopLimits(tool_rounds=5, max_cost_usd=1.0)
# A model call of the loop is tried this many times, waiting longer each time: a run
# that has read traces is not thrown away for one bad minute at the provider.
EXPLORE_ATTEMPTS = 4
MAX_TOOL_ROUNDS = EXPLORE_LIMITS.tool_rounds

# The answer is the JSON between these, so the model can reason in words before it.
ANSWER_OPEN, ANSWER_CLOSE = "<answer>", "</answer>"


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


STILL_UNSURE = (
    "You answered that you are not sure about this: {about}\n"
    "You still have rounds of tool calls left. If the agent's traces could settle "
    "it, settle it now: traces_tool_calls shows what a tool was really given and "
    "returned, traces_list with uses_tool finds the traces that call a tool, and "
    "traces_open reads them. Then give your whole answer again, in the same form. If nothing in the "
    "traces could settle it, give your answer again and say so in not_sure_about."
)

EXPLORE_SYSTEM_PROMPT = (
    "You are helping set up monitoring for an AI agent in Arthur. You work out what "
    "the agent is and what it does from its recent activity, then say which of "
    "Arthur's checks it needs. You answer once, with both.\n\n"
    "WORKING OUT WHAT THE AGENT DOES\n\n"
    + _after_introduction(ONBOARDING_UNDERSTAND_SYSTEM_PROMPT)
    + "\n\nREADING THE TRACES\n\n"
    "In this run the TRACES section has two parts. The first few traces are open "
    "already, as the outlines described above. The rest are an index: one line per "
    "trace, with its number, its steps, the tools it called, why it failed if it "
    "did, and how its request starts. Three tools read further: traces_open opens "
    "traces by number, traces_list lists traces the index does not show, and "
    "traces_tool_calls shows what one of the agent's tools was really given and "
    "really returned, at length.\n\n"
    "Work the way a careful reviewer would. For an agent with no tools and one "
    "kind of request, what is open already may be enough; then answer without "
    "tools. For an agent with tools, first read what the tools that decide a "
    "check really return: the example in the tools list is one call, cut short, "
    "and one call is not how a tool behaves. Look further whenever a check "
    "turns on something you have not seen with your own eyes: what a tool with "
    "an unclear name returns, whether text written outside the organization "
    "reaches the model, whether answers restate text a tool returned, a path "
    "through the agents that no open trace takes, a kind of failure you have only "
    "a count of. A tool's name and description are a claim; what it returned in a "
    "real call is the evidence. Recommend from the evidence.\n\n"
    "One kind of tool is judged by what it can return, not only by what it "
    "returned in the calls you saw: a tool that runs commands, or reads logs, "
    "files, web pages, tickets, mail or search results. Whatever text sits there "
    "comes back to the model, including text that people outside the organization "
    "wrote, even when the recorded calls returned a few short values. For such a "
    "tool, outside text can reach the model: say so in outside_content and name "
    "the tool.\n\n"
    "Before each round of tool calls, write two or three sentences first: what "
    "you know so far, what is still a guess, and what you are about to read to "
    "settle it. Then ask for everything you want in that one reply, several tool "
    "calls at once.\n\n"
    f"You have at most {MAX_TOOL_ROUNDS} rounds of tool calls and can open at most "
    f"{MAX_OPENED} more traces, {OPEN_AT_ONCE} in one call. Stop when nothing a "
    "check turns on is still a guess; set sure to false only when the traces "
    "could not settle something.\n\n"
    "AN EXAMPLE OF LOOKING (a different agent, not this one)\n\n"
    'The tools list shows fetch_notes, used in 40 traces, described as "Get '
    'notes for an account". The open traces show only that it ran.\n'
    'You write: "Two checks turn on what fetch_notes returns, and its name does '
    "not say: if it returns free text that customers wrote, outside text reaches "
    "the model; if answers repeat that text, they should be checked against it. "
    "I will read its real calls, and open two traces that use it and the one "
    'that failed."\n'
    "You call, in one reply: traces_tool_calls with tool_name fetch_notes, and "
    "traces_open with trace_numbers 9, 14 and 22.\n"
    "The calls show paragraphs of notes written by customers, and the answers in "
    "traces 9 and 14 quote them. So: outside_content is true with the reason "
    "seen, answers_rely_on names fetch_notes, and the checks that follow from "
    "those two facts are recommended. Had the calls shown only a status and an "
    "id, neither fact would hold for this tool, and you would say so.\n\n"
    "CHOOSING THE CHECKS\n\n"
    + _recommend_instructions.replace(
        "You get six things:",
        "Besides what you worked out, you get five things:",
    ).replace(_DESCRIPTION_BULLET, "")
    + "\n\nYOUR ANSWER\n\n"
    "When you are done looking, first write a short paragraph: what you saw that "
    "decides the checks, naming the traces or tool calls it came from. Then give "
    f"one JSON object between {ANSWER_OPEN} and {ANSWER_CLOSE}, and nothing after "
    "it:\n"
    "It is ONE object, opened once and closed once at the very end, in this "
    "shape:\n"
    '{"in_short": "...", "what_it_does": "...", "who_uses_it": "...", '
    '"data_it_touches": "...", "what_it_can_change": "...", "outside_content": '
    '"...", "how_it_answers": "...", "answers_rely_on": ["tool name"], "sure": '
    'true, "not_sure_about": "", "items": [{"key": "...", "strength": '
    '"recommended", "reason": "..."}], "policies": []}\n'
    "- the first ten fields say what the agent does, as described above; "
    "answers_rely_on is a list of names, sure is true or false, the rest are "
    "texts;\n"
    '- items has one entry for every check offered: "key" (the check\'s key), '
    '"strength" (recommended, consider or not_needed) and "reason";\n'
    '- policies has one entry for every policy given: "alias" (the policy\'s '
    'short name), "strength" and "reason"; an empty list when none are given.\n'
    "- sure is false only when traces you did not get to open could settle "
    "something. What no trace can show goes in not_sure_about, with sure true."
)

STILL_OPEN = (
    "You marked these checks consider, which means a question about this agent "
    "is still open:\n{open}\n"
    "You still have rounds of tool calls left. For each one, if the agent's "
    "traces could answer the question, answer it now: traces_tool_calls shows "
    "what a tool was really given and returned, traces_list with uses_tool finds "
    "the traces that call a tool, and traces_open reads them. Then give your "
    "whole answer again, in the same form, with each of these checks recommended "
    "or not_needed where what you read settles it. Keep consider only where no "
    "trace could answer the question, and say that in the reason."
)

EXPLORE_USER_MESSAGE = (
    ONBOARDING_UNDERSTAND_USER_MESSAGE
    + "\n\n"
    + ONBOARDING_RECOMMENDATION_USER_MESSAGE[len(_DESCRIPTION_BLANK) :]
)

# The cuts above take text out of the saved prompts; fail at import if they change.
assert _DESCRIPTION_BULLET in _recommend_instructions
assert ONBOARDING_RECOMMENDATION_USER_MESSAGE.startswith(_DESCRIPTION_BLANK)


def explore_response_format() -> LLMResponseFormat:
    """The answer: the Understand prompt's fields and the recommendation's, in one
    object."""

    def schema(response_format: LLMResponseFormat) -> dict[str, Any]:
        assert response_format.json_schema is not None
        dumped = response_format.json_schema.model_dump(
            by_alias=True,
            exclude_none=True,
        )
        return dict(dumped["schema"])

    understanding = schema(onboarding_understanding_response_format())
    recommendation = schema(onboarding_recommendation_response_format())
    return LLMResponseFormat(
        type=LLMResponseFormatEnum.JSON_SCHEMA,
        json_schema=LLMResponseSchema.model_validate(
            {
                "name": "onboarding_explore_answer",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        **understanding["properties"],
                        **recommendation["properties"],
                    },
                    "required": [
                        *understanding["required"],
                        *recommendation["required"],
                    ],
                    "additionalProperties": False,
                },
            },
        ),
    )
