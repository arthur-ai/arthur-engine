"""The shared tool loop (`agent_loop`), with no service around it."""

import json
from dataclasses import dataclass, field
from typing import Any, Optional

import pytest
from arthur_common.models.llm_model_providers import (
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from pydantic import BaseModel

from services.internal_agent.internal_agent_loop import (
    BUDGET_USED,
    NOT_AN_ANSWER,
    InternalAgentLoop,
    LoopLimits,
    SendBack,
)
from services.internal_agent.internal_tools import InternalTool, InternalToolSet


class _Add(BaseModel):
    a: int
    b: int


def _tools() -> InternalToolSet:
    return InternalToolSet(
        [InternalTool("sums_add", "Add two numbers.", _Add, lambda g: str(g.a + g.b))],
    )


def _call(call_id: str, **arguments: Any) -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function=ToolCallFunction(name="sums_add", arguments=json.dumps(arguments)),
    )


@dataclass
class _Turn:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    cost_usd: float = 0.0


class _Model:
    """Replies with each scripted turn in order, keeping what it was sent."""

    def __init__(self, turns: list[_Turn]) -> None:
        self.turns = list(turns)
        self.sent: list[tuple[list[OpenAIMessage], dict[str, str]]] = []

    def __call__(
        self,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
    ) -> _Turn:
        self.sent.append((list(messages), dict(variables)))
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]


def _number(content: str) -> Optional[int]:
    return int(content) if content.strip().isdigit() else None


def _roles(messages: list[OpenAIMessage]) -> list[str]:
    return [str(getattr(m.role, "value", m.role)) for m in messages]


@pytest.mark.unit_tests
def test_a_reply_with_no_tool_call_is_the_answer() -> None:
    model = _Model([_Turn("7")])

    outcome = InternalAgentLoop(tools=_tools(), ask=model, accept=_number).run([], {})

    assert (outcome.answer, outcome.model_calls, outcome.tool_calls) == (7, 1, 0)


@pytest.mark.unit_tests
def test_every_call_of_a_reply_is_answered_before_the_model_is_asked_again() -> None:
    model = _Model(
        [_Turn(tool_calls=[_call("c1", a=1, b=2), _call("c2", a=3, b=4)]), _Turn("10")],
    )
    rounds: list[int] = []
    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_number,
        on_round=rounds.append,
    ).run(messages, variables)

    assert (outcome.answer, outcome.tool_rounds, outcome.tool_calls) == (10, 1, 2)
    assert rounds == [1]
    assert _roles(messages) == ["assistant", "tool", "tool"]
    assert [m.tool_call_id for m in messages[1:]] == ["c1", "c2"]
    # What the tools returned went in as variables, not as template text.
    assert sorted(variables.values()) == ["3", "7"]
    assert all(str(m.content).startswith("{{ result_") for m in messages[1:])


@pytest.mark.unit_tests
def test_past_the_cap_calls_are_refused_and_the_run_ends_without_an_answer() -> None:
    limits = LoopLimits(tool_rounds=2)
    model = _Model([_Turn(tool_calls=[_call("c", a=1, b=1)])])
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_number,
        limits=limits,
    ).run([], variables)

    assert outcome.answer is None
    assert outcome.model_calls == limits.model_calls == 5
    assert outcome.tool_rounds == 2
    assert list(variables.values()).count("2") == 2
    assert limits.rounds_used in variables.values()


@pytest.mark.unit_tests
def test_a_reply_that_is_not_an_answer_is_sent_back_once() -> None:
    model = _Model([_Turn("about seven"), _Turn("7")])
    messages: list[OpenAIMessage] = []

    outcome = InternalAgentLoop(tools=_tools(), ask=model, accept=_number).run(
        messages, {}
    )

    assert (outcome.answer, outcome.model_calls) == (7, 2)
    assert _roles(messages) == ["assistant", "user"]
    assert messages[1].content == NOT_AN_ANSWER

    again = InternalAgentLoop(
        tools=_tools(),
        ask=_Model([_Turn("no")]),
        accept=_number,
    ).run([], {})
    assert (again.answer, again.model_calls) == (None, 2)


@pytest.mark.unit_tests
def test_an_answer_can_be_sent_back_for_more_work_while_rounds_are_left() -> None:
    def accept(content: str) -> Optional[int]:
        number = _number(content)
        if number == 0:
            raise SendBack("Zero is a guess. Use sums_add first.", number)
        return number

    model = _Model([_Turn("0"), _Turn(tool_calls=[_call("c", a=2, b=2)]), _Turn("4")])
    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(tools=_tools(), ask=model, accept=accept).run(
        messages,
        variables,
    )

    assert (outcome.answer, outcome.sent_back, outcome.tool_rounds) == (4, 1, 1)
    assert "Zero is a guess. Use sums_add first." in variables.values()
    assert _roles(messages) == ["assistant", "user", "assistant", "tool"]
    # Sent back once only: a second such answer ends the run with it.
    stuck = InternalAgentLoop(
        tools=_tools(), ask=_Model([_Turn("0")]), accept=accept
    ).run(
        [],
        {},
    )
    assert (stuck.answer, stuck.sent_back, stuck.model_calls) == (0, 1, 2)


@pytest.mark.unit_tests
def test_a_run_that_has_spent_its_budget_is_told_to_answer() -> None:
    model = _Model(
        [
            _Turn(tool_calls=[_call("c", a=1, b=1)], cost_usd=0.6),
            _Turn("2", cost_usd=0.1),
        ],
    )
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_number,
        limits=LoopLimits(max_cost_usd=0.5),
    ).run([], variables)

    # The call that crossed the cap is not run: the model is told why and answers.
    assert BUDGET_USED in variables.values()
    assert (outcome.answer, outcome.tool_rounds) == (2, 0)
    assert round(outcome.cost_usd, 2) == 0.7


@pytest.mark.unit_tests
def test_an_answer_held_survives_a_model_call_that_fails_afterwards() -> None:
    def accept(content: str) -> Optional[int]:
        raise SendBack("Look once more.", _number(content))

    replies = iter([_Turn("5")])

    def ask(messages: list[OpenAIMessage], variables: dict[str, str]) -> _Turn:
        try:
            return next(replies)
        except StopIteration:
            raise RuntimeError("provider down") from None

    outcome = InternalAgentLoop(tools=_tools(), ask=ask, accept=accept).run([], {})

    assert (outcome.answer, outcome.ended_on_failure) == (5, True)
    # With no answer held, the failure is the caller's to handle.
    with pytest.raises(RuntimeError):
        InternalAgentLoop(
            tools=_tools(),
            ask=lambda m, v: (_ for _ in ()).throw(RuntimeError("provider down")),
            accept=accept,
        ).run([], {})
