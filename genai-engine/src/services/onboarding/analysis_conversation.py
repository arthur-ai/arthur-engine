"""The onboarding analysis as one conversation, for comparison with the three prompts.

The three saved prompts (`analysis_prompts`) each brief the model afresh: the follow-up
is handed a recap and the first answer as text, and the recommendation a description
"someone" worked out. Here the model is briefed once and the same instructions and
inputs arrive as turns of one conversation, so the model that recommends has read the
traces itself:

- system, once: the job, in up to three steps;
- turn 1: the understand prompt's inputs and how to answer;
- turn 2, only when the first answer was not sure: more traces;
- turn 3: the recommendation prompt's inputs and how to decide, without the
  description, which is the model's own answer above.

The instructions are the saved prompts' own text, cut where it introduces the job
again, so the two ways differ in how the model is told and not in what it is told.
Each turn runs with the saved prompt's model and answer format (`InProcessEngine.
run_conversation`). The model's earlier replies and each turn's inputs stay template
variables, rendered with the rest: trace text is never read as a template.
"""

from arthur_common.models.llm_model_providers import MessageRole, OpenAIMessage

from services.onboarding.analysis_prompts import (
    ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT,
    ONBOARDING_RECOMMENDATION_USER_MESSAGE,
    ONBOARDING_UNDERSTAND_SYSTEM_PROMPT,
    ONBOARDING_UNDERSTAND_USER_MESSAGE,
)

CONVERSATION_NAME = "onboarding_conversation"

CONVERSATION_SYSTEM_PROMPT = """You are helping set up monitoring for an AI agent in Arthur. This is one conversation in up to three steps. First you work out what the agent is and what it does, from a sample of its recent activity. If you say you are not sure, you are shown more of its traces and answer again. Last, you say which of Arthur's checks the agent needs, from what you worked out. Each message says what it gives you and how to answer it."""


def _after_introduction(prompt: str) -> str:
    """A saved system prompt without its first paragraph, which introduces the job."""
    _, _, rest = prompt.partition("\n\n")
    return rest


_DESCRIPTION_BULLET = (
    "- What the agent does: who uses it, what data it touches, what it can change, "
    "whether text written outside the organization reaches its model, how it answers, "
    "and what retrieved text its answers rely on.\n"
)
_DESCRIPTION_BLANK = "WHAT THE AGENT DOES\n{{ understanding }}\n\n"

_recommend_instructions = _after_introduction(ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT)
# The text below is cut from the saved prompts; fail at import if they change shape.
assert _recommend_instructions.startswith("You get six things:")
assert _DESCRIPTION_BULLET in _recommend_instructions
assert ONBOARDING_RECOMMENDATION_USER_MESSAGE.startswith(_DESCRIPTION_BLANK)

UNDERSTAND_TURN = (
    _after_introduction(ONBOARDING_UNDERSTAND_SYSTEM_PROMPT)
    + "\n\n"
    + ONBOARDING_UNDERSTAND_USER_MESSAGE
)

UNDERSTAND_MORE_TURN = (
    "You said you were not sure about part of it. Here are more of this agent's "
    "traces, picked because they show tools, errors, paths through the agents or entry "
    "points the first traces did not, outlined the same way.\n\n"
    "Give the whole answer again, in the same form, corrected and completed with what "
    "the new traces show. Keep what was already right; change only what the new traces "
    "show differently.\n\n"
    "MORE TRACES\n{{ more_traces }}"
)

RECOMMEND_TURN = (
    "Now say which of Arthur's checks this agent needs. What the agent does is what "
    "you worked out above.\n\n"
    + _recommend_instructions.replace(
        "You get six things:",
        "You get five things:",
    ).replace(_DESCRIPTION_BULLET, "")
    + "\n\n"
    + ONBOARDING_RECOMMENDATION_USER_MESSAGE[len(_DESCRIPTION_BLANK) :]
)


def answer_variable(turn: int) -> str:
    """The variable holding the model's reply to a turn, counted from 1."""
    return f"answer_{turn}"


class Conversation:
    """The messages sent so far, as templates, and the variables that fill them."""

    def __init__(self) -> None:
        self.messages: list[OpenAIMessage] = [
            OpenAIMessage(role=MessageRole.SYSTEM, content=CONVERSATION_SYSTEM_PROMPT),
        ]
        self.variables: dict[str, str] = {}
        self._turns = 0

    def asking(
        self,
        turn: str,
        variables: dict[str, str],
    ) -> tuple[list[OpenAIMessage], dict[str, str]]:
        """The conversation with one more turn asked, not yet kept: a turn whose call
        fails leaves the conversation as it was."""
        return (
            [*self.messages, OpenAIMessage(role=MessageRole.USER, content=turn)],
            {**self.variables, **variables},
        )

    def keep(self, turn: str, variables: dict[str, str], reply: str) -> None:
        """Keep a turn and the model's reply to it."""
        self._turns += 1
        name = answer_variable(self._turns)
        self.messages += [
            OpenAIMessage(role=MessageRole.USER, content=turn),
            OpenAIMessage(role=MessageRole.AI, content="{{ " + name + " }}"),
        ]
        self.variables.update(variables)
        self.variables[name] = reply
