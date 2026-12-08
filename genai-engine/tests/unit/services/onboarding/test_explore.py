"""The onboarding analysis as one model that explores the traces with tools
(`explore=True`), and the tools themselves."""

import json
from typing import Any, Mapping

import pytest
from arthur_common.models.llm_model_providers import (
    LLMTool,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from pydantic import BaseModel

from services.internal_agent.internal_tools import (
    InternalTool,
    InternalToolFailed,
    InternalToolSet,
)
from services.onboarding.analysis_explore import (
    EXPLORE_LIMITS,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    STILL_OPEN,
    answer_of,
)
from services.onboarding.analysis_service import PromptCompletion
from tests.unit.services.onboarding.analysis_fixtures import (
    SURE,
    ThreeStepEngine,
    _by_kind,
    _recommendation,
    _rows,
    _run,
)
from tests.unit.services.onboarding.test_three_step import _desks


def _call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(
        id=f"call_{name}_{len(arguments)}",
        type="function",
        function=ToolCallFunction(name=name, arguments=json.dumps(arguments)),
    )


class ExploreEngine(ThreeStepEngine):
    """A `ThreeStepEngine` that answers the tool loop: each entry of `replies` is the
    tool calls of one model reply; when they run out, it answers."""

    def __init__(self, rows: Any, replies: list[list[ToolCall]] | None = None) -> None:
        super().__init__(rows)
        self.replies = list(replies or [])
        self.sent: list[tuple[list[OpenAIMessage], dict[str, str], list[LLMTool]]] = []

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
    ) -> PromptCompletion:
        self.sent.append((list(messages), dict(variables), tools))
        if self.replies:
            return PromptCompletion(
                content="",
                cost_usd=0.01,
                tool_calls=self.replies.pop(0),
            )
        return PromptCompletion(
            content=json.dumps({**SURE, **json.loads(self.recommendation)}),
            cost_usd=0.01,
        )


def _roles(messages: list[OpenAIMessage]) -> list[str]:
    return [str(getattr(m.role, "value", m.role)) for m in messages]


@pytest.mark.unit_tests
def test_a_sure_answer_from_what_is_open_needs_no_tool() -> None:
    engine = ExploreEngine(_rows())

    result = _run(engine, explore=True)

    # No saved prompt runs by itself, and a sure answer from the traces that start
    # open is taken: looking further is the model's choice, not a rule.
    assert engine.calls == []
    assert len(engine.sent) == 1
    messages, variables, tools = engine.sent[0]
    assert _roles(messages) == ["system", "user"]
    assert messages[0].content == EXPLORE_SYSTEM_PROMPT
    assert messages[1].content == EXPLORE_USER_MESSAGE
    assert [t.function.name for t in tools] == [
        "traces_list",
        "traces_open",
        "traces_tool_calls",
    ]
    # Everything both decisions need is in the one message.
    assert {"declared", "activity", "tools", "traces", "counts", "catalog"} <= set(
        variables,
    )
    # Some traces start open, as outlines; the rest of the picked ones are listed.
    assert "OPEN ALREADY" in variables["traces"]
    assert "TRACE 1" in variables["traces"]
    assert "NOT OPEN" in variables["traces"]
    assert _by_kind(result)["profile"].detail == SURE["in_short"]
    assert len(_by_kind(result)) > 1


@pytest.mark.unit_tests
def test_a_check_left_at_consider_goes_back_to_the_traces_once() -> None:
    engine = ExploreEngine(_rows())
    engine.recommendation = _recommendation("consider")

    result = _run(engine, explore=True)

    # A check at consider is an open question the traces may answer: the answer is
    # returned once, naming the check, while trace reads are left. The same answer a
    # second time is taken.
    assert len(engine.sent) == 2
    opening = STILL_OPEN.split("{open}")[0]
    assert any(str(v).startswith(opening) for v in engine.sent[1][1].values())
    assert len(_by_kind(result)) > 1


@pytest.mark.unit_tests
def test_the_answer_is_what_is_between_the_tags() -> None:
    reasoned = 'The calls show {"ok": true} only.\n<answer>{"sure": true}</answer>'
    assert answer_of(reasoned) == '{"sure": true}'
    assert answer_of('{"sure": true}') == '{"sure": true}'
    # Two objects in a row, the first closed before the checks, are one answer.
    split = '<answer>{"sure": true}\n,"items": []}</answer>'
    assert json.loads(answer_of(split)) == {"sure": True, "items": []}


@pytest.mark.unit_tests
def test_tool_calls_of_one_reply_are_answered_together() -> None:
    rows = _desks(60)
    engine = ExploreEngine(
        rows,
        [[_call("traces_list"), _call("traces_open", trace_numbers=[55, 56])]],
    )

    result = _run(engine, rows, explore=True)

    assert len(engine.sent) == 2
    messages, variables, _ = engine.sent[1]
    # One assistant turn with both calls, then one result for each, in order.
    assert _roles(messages) == ["system", "user", "assistant", "tool", "tool"]
    assert len(messages[2].tool_calls or []) == 2
    listed, opened = (variables[str(m.content)[3:-3]] for m in messages[3:])
    assert "traces match and are not shown yet" in listed
    assert "TRACE 55" in opened and "TRACE 56" in opened
    assert "you can open" in opened
    # What a tool returned is never part of a template.
    assert all(str(m.content).startswith("{{ result_") for m in messages[3:])
    assert _by_kind(result)["profile"].detail == SURE["in_short"]


@pytest.mark.unit_tests
def test_the_rounds_are_capped() -> None:
    rows = _desks(60)
    engine = ExploreEngine(
        rows, [[_call("traces_list")]] * (EXPLORE_LIMITS.model_calls + 3)
    )

    result = _run(engine, rows, explore=True)

    assert len(engine.sent) == EXPLORE_LIMITS.model_calls
    _, variables, _ = engine.sent[-1]
    # Past the cap a call is not run: the model is told to answer.
    assert EXPLORE_LIMITS.rounds_used in variables.values()
    assert (
        sum("traces match" in v for v in variables.values())
        == EXPLORE_LIMITS.tool_rounds
    )
    assert [s.kind for s in result.report.skipped] == ["analysis_could_not_run"]
    assert result.report.findings == []


@pytest.mark.unit_tests
def test_a_wrong_tool_name_says_which_tools_exist() -> None:
    rows = _desks(60)
    engine = ExploreEngine(rows, [[_call("traces_tool_calls", tool_name="nope")]])

    _run(engine, rows, explore=True)

    _, variables, _ = engine.sent[1]
    error = next(v for k, v in variables.items() if k.startswith("result_"))
    assert "No tool named nope was seen" in error
    assert "The tools seen are:" in error


class _Echo(BaseModel):
    text: str = ""
    times: int = 1


def _echo(given: _Echo) -> str:
    if given.text == "fail":
        raise InternalToolFailed("Nothing to echo. Give a text.")
    if given.text == "boom":
        raise RuntimeError("secret detail")
    return given.text * given.times


@pytest.mark.unit_tests
def test_a_tool_call_never_raises() -> None:
    tools = InternalToolSet(
        [InternalTool("notes_echo", "Echo.", _Echo, _echo)], result_chars=300
    )

    assert tools.call("notes_echo", '{"text": "ab", "times": 2}').content == "abab"
    unknown = tools.call("other", "{}")
    assert unknown.is_error and "notes_echo" in unknown.content
    bad = tools.call("notes_echo", '{"times": "many"}')
    assert bad.is_error and "times" in bad.content
    assert tools.call("notes_echo", "not json").is_error
    told = tools.call("notes_echo", '{"text": "fail"}')
    assert told.is_error and told.content == "Nothing to echo. Give a text."
    # A failure's detail stays out of what the model reads.
    broke = tools.call("notes_echo", '{"text": "boom"}')
    assert broke.is_error and "secret detail" not in broke.content
    long = tools.call("notes_echo", '{"text": "x", "times": 5000}')
    assert len(long.content) <= 300 and "cut short" in long.content


@pytest.mark.unit_tests
def test_one_definition_serves_a_model_request_and_mcp() -> None:
    tools = InternalToolSet([InternalTool("notes_echo", "Echo.", _Echo, _echo)])

    (for_model,) = tools.definitions()
    assert for_model.function.name == "notes_echo"
    assert set(for_model.function.parameters.properties) == {"text", "times"}
    (for_mcp,) = tools.mcp_definitions()
    assert for_mcp["inputSchema"]["type"] == "object"
    assert for_mcp["inputSchema"]["properties"]["times"]["type"] == "integer"
    assert for_mcp["annotations"]["readOnlyHint"] is True
    results = tools.call_all(
        [_call("notes_echo", text="a"), _call("notes_echo", text="b")],
        parallel=True,
    )
    assert [r.content for r in results] == ["a", "b"]


@pytest.mark.unit_tests
def test_tool_text_is_never_read_as_a_template() -> None:
    assert EXPLORE_USER_MESSAGE.count("{{") == EXPLORE_USER_MESSAGE.count("}}") > 0
    assert "{{" not in EXPLORE_SYSTEM_PROMPT and "{%" not in EXPLORE_SYSTEM_PROMPT
