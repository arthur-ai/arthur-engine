"""The onboarding analysis as one conversation (`conversation=True`): the same steps
as the three prompts, each a turn that carries the turns before it."""

import json
from typing import Any, Mapping

import pytest
from arthur_common.models.llm_model_providers import OpenAIMessage

from services.onboarding.analysis_conversation import (
    CONVERSATION_SYSTEM_PROMPT,
    RECOMMEND_TURN,
    UNDERSTAND_MORE_TURN,
    UNDERSTAND_TURN,
)
from services.onboarding.analysis_service import PromptCompletion
from tests.unit.services.onboarding.analysis_fixtures import (
    SURE,
    ThreeStepEngine,
    _by_kind,
    _rows,
    _run,
)
from tests.unit.services.onboarding.test_three_step import (
    NOT_SURE,
    SURE_AFTER_MORE,
    _desks,
)


class ConversationEngine(ThreeStepEngine):
    """A `ThreeStepEngine` that also answers a conversation's turns, keeping what each
    was sent."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.turns: list[tuple[str, list[OpenAIMessage], dict[str, str]]] = []

    def run_conversation(
        self,
        prompt_name: str,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
    ) -> PromptCompletion:
        self.turns.append((prompt_name, list(messages), dict(variables)))
        if prompt_name == "onboarding_recommendation":
            content = self.recommendation
        else:
            content = json.dumps(self.answers.pop(0))
        return PromptCompletion(content=content, cost_usd=0.01)


def _roles(messages: list[OpenAIMessage]) -> list[str]:
    return [str(getattr(m.role, "value", m.role)) for m in messages]


@pytest.mark.unit_tests
def test_a_sure_first_answer_is_two_turns_of_one_conversation() -> None:
    engine = ConversationEngine(_rows())

    result = _run(engine, conversation=True)

    # No saved prompt is run by itself: every model call is a turn.
    assert engine.calls == []
    assert [name for name, _, _ in engine.turns] == [
        "onboarding_understand",
        "onboarding_recommendation",
    ]
    _, first, first_variables = engine.turns[0]
    assert _roles(first) == ["system", "user"]
    assert first[0].content == CONVERSATION_SYSTEM_PROMPT
    assert first[1].content == UNDERSTAND_TURN
    assert set(first_variables) == {"declared", "activity", "tools", "traces"}
    # The recommendation is sent after the traces and the model's own answer.
    _, last, variables = engine.turns[1]
    assert _roles(last) == ["system", "user", "assistant", "user"]
    assert last[:2] == first
    assert last[2].content == "{{ answer_1 }}"
    assert json.loads(variables["answer_1"]) == SURE
    assert last[3].content == RECOMMEND_TURN
    assert variables["traces"] == first_variables["traces"]
    # The description is not handed over again: it is the answer above.
    assert "understanding" not in variables
    assert "WHAT THE AGENT DOES" not in RECOMMEND_TURN
    assert _by_kind(result)["profile"].detail == SURE["in_short"]


@pytest.mark.unit_tests
def test_not_sure_adds_a_turn_with_more_traces_only() -> None:
    rows = _desks(60)
    engine = ConversationEngine(rows, [NOT_SURE, SURE_AFTER_MORE])

    result = _run(engine, rows, conversation=True)

    assert [name for name, _, _ in engine.turns] == [
        "onboarding_understand",
        "onboarding_understand_more",
        "onboarding_recommendation",
    ]
    _, more, more_variables = engine.turns[1]
    assert _roles(more) == ["system", "user", "assistant", "user"]
    assert more[3].content == UNDERSTAND_MORE_TURN
    # No recap and no pasted first answer: both are in the conversation.
    assert "first_shown" not in more_variables
    assert "first_answer" not in more_variables
    assert more_variables["more_traces"].startswith("20 more traces\nTRACE 21 ")
    _, last, variables = engine.turns[2]
    assert _roles(last) == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    assert json.loads(variables["answer_1"]) == NOT_SURE
    assert json.loads(variables["answer_2"]) == SURE_AFTER_MORE
    assert _by_kind(result)["profile"].detail == SURE_AFTER_MORE["in_short"]


@pytest.mark.unit_tests
def test_the_three_prompts_run_as_before_without_the_flag() -> None:
    engine = ConversationEngine(_rows())

    _run(engine)

    assert engine.turns == []
    assert engine.prompts() == ["onboarding_understand", "onboarding_recommendation"]


@pytest.mark.unit_tests
def test_trace_text_is_never_read_as_a_template() -> None:
    # The turns hold only the blanks' names; what fills them arrives as variables.
    for turn in (UNDERSTAND_TURN, UNDERSTAND_MORE_TURN, RECOMMEND_TURN):
        assert turn.count("{{") == turn.count("}}") > 0
    assert "{{" not in CONVERSATION_SYSTEM_PROMPT
