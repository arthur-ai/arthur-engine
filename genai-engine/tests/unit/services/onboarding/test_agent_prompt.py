"""The analysis runs the saved agent prompt: its messages and its tools' definitions,
unless the version no longer fits the code, when it sends the ones shipped with it."""

import logging
from typing import Any

import pytest
from arthur_common.models.llm_model_providers import (
    JsonPropertySchema,
    LLMTool,
    MessageRole,
    OpenAIMessage,
)

from schemas.agentic_prompt_schemas import AgenticPrompt
from services.onboarding.analysis_explore import (
    AGENT_PROMPT_NAME,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    agent_definitions,
    unusable,
)
from services.onboarding.result import COULD_NOT_RUN_REASON
from tests.unit.services.onboarding.analysis_fixtures import (
    FakeEngine,
    _rows,
    _Run,
    _skipped,
    shipped_agent_prompt,
    summary,
)

pytestmark = pytest.mark.unit_tests

SHIPPED = [
    OpenAIMessage(role=MessageRole.SYSTEM, content=EXPLORE_SYSTEM_PROMPT),
    OpenAIMessage(role=MessageRole.USER, content=EXPLORE_USER_MESSAGE),
]


def _tools(**changes: Any) -> list[LLMTool]:
    """The shipped tools, with the tool named by each key changed by its function."""
    tools = [t.model_copy(deep=True) for t in agent_definitions()]
    for tool in tools:
        change = changes.get(tool.function.name)
        if change is not None:
            change(tool)
    return tools


def _without(name: str) -> list[LLMTool]:
    """The shipped tools without the one named."""
    return [t for t in _tools() if t.function.name != name]


def _described(tool: LLMTool) -> None:
    tool.function.description = "Read one check, as the editor wrote it."


def _renamed(tool: LLMTool) -> None:
    tool.function.name = "checks_read"


def _argument_retyped(tool: LLMTool) -> None:
    assert tool.function.parameters is not None
    for prop in tool.function.parameters.properties.values():
        prop.type = "integer"


def _required_changed(tool: LLMTool) -> None:
    assert tool.function.parameters is not None
    tool.function.parameters.required = []


def _arguments_described(tool: LLMTool) -> None:
    assert tool.function.parameters is not None
    for prop in tool.function.parameters.properties.values():
        prop.description = "As the editor wrote it."


def _argument_renamed(tool: LLMTool) -> None:
    assert tool.function.parameters is not None
    tool.function.parameters.properties = {
        "check": JsonPropertySchema(type="string"),
    }


def _with_submit_answer() -> list[LLMTool]:
    """The shipped tools and a tool the code no longer has: an answer tool, as a
    version saved before the answer was the reply's shape lists it."""
    answer = _tools()[0].model_copy(deep=True)
    answer.function.name = "submit_answer"
    return [*_tools(), answer]


def _sent(engine: FakeEngine, saved: AgenticPrompt) -> tuple[Any, dict[str, Any]]:
    engine.saved_prompt = saved
    run = _Run(_rows(), engine_client=engine)
    run()
    messages, _, tools = engine.sent[0]
    return (messages[:2], tools), summary(run.tracer)["output"]


def test_the_shipped_prompt_fits_the_code() -> None:
    assert unusable(shipped_agent_prompt(), agent_definitions()) is None


def test_an_edited_version_that_fits_is_sent_as_it_is() -> None:
    edited = [
        OpenAIMessage(role=MessageRole.SYSTEM, content="The editor's instructions."),
        OpenAIMessage(role=MessageRole.USER, content=EXPLORE_USER_MESSAGE),
    ]
    tools = _tools(catalog_read=_described)

    (messages, sent), output = _sent(
        FakeEngine(_rows()),
        shipped_agent_prompt(messages=edited, tools=tools, version=4),
    )

    assert messages == edited
    assert sent == tools
    [read] = [t for t in sent if t.function.name == "catalog_read"]
    assert read.function.description == "Read one check, as the editor wrote it."
    assert output["prompt_version"] == 4
    assert output["prompt_fallback"] is None


def test_an_edit_to_argument_descriptions_only_fits() -> None:
    edited = shipped_agent_prompt(tools=_tools(delegate=_arguments_described))

    assert unusable(edited, agent_definitions()) is None


def test_the_tools_may_come_in_another_order() -> None:
    tools = list(reversed(_tools()))

    (_, sent), output = _sent(FakeEngine(_rows()), shipped_agent_prompt(tools=tools))

    assert sent == tools
    assert output["prompt_fallback"] is None


def test_a_version_without_delegate_fits_and_is_sent_as_it_is() -> None:
    tools = _without("delegate")

    (_, sent), output = _sent(FakeEngine(_rows()), shipped_agent_prompt(tools=tools))

    assert sent == tools
    assert output["prompt_fallback"] is None
    assert output["sub_agents"] is False


def test_only_an_optional_tool_may_be_left_out() -> None:
    no_sub_agents = shipped_agent_prompt(tools=_without("delegate"))
    old_answer = shipped_agent_prompt(tools=_with_submit_answer())

    assert unusable(no_sub_agents, agent_definitions(), optional=["delegate"]) is None
    assert unusable(no_sub_agents, agent_definitions()) is not None
    assert unusable(old_answer, agent_definitions(), optional=["delegate"]) is not None


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        (
            {"messages": SHIPPED[:1]},
            "its messages are not one system message and one user message",
        ),
        (
            {"messages": [SHIPPED[1], SHIPPED[0]]},
            "its messages are not one system message and one user message",
        ),
        (
            {"messages": [*SHIPPED, OpenAIMessage(role=MessageRole.USER, content="x")]},
            "its messages are not one system message and one user message",
        ),
        (
            {
                "messages": [
                    OpenAIMessage(role=MessageRole.SYSTEM, content=" "),
                    SHIPPED[1],
                ],
            },
            "its messages are not one system message and one user message",
        ),
        (
            {
                "messages": [
                    SHIPPED[0],
                    OpenAIMessage(
                        role=MessageRole.USER,
                        content=EXPLORE_USER_MESSAGE.replace("{{ limits }}", ""),
                    ),
                ],
            },
            "its user message has no blank for limits",
        ),
        ({"tools": _tools()[1:]}, "its tools are not "),
        ({"tools": _tools()[1:-1]}, "its tools are not "),
        ({"tools": _with_submit_answer()}, "its tools are not "),
        ({"tools": [*_tools(), _tools()[0]]}, "its tools are not "),
        ({"tools": _tools(catalog_read=_renamed)}, "its tools are not "),
        (
            {"tools": _tools(catalog_read=_argument_renamed)},
            "the arguments of its tool catalog_read are not the code's",
        ),
        (
            {"tools": _tools(delegate=_argument_renamed)},
            "the arguments of its tool delegate are not the code's",
        ),
        (
            {"tools": _tools(delegate=_argument_retyped)},
            "the arguments of its tool delegate are not the code's",
        ),
        (
            {"tools": _tools(delegate=_required_changed)},
            "the arguments of its tool delegate are not the code's",
        ),
    ],
)
def test_a_version_that_does_not_fit_sends_the_shipped_prompt_and_says_why(
    changes: dict[str, Any],
    said: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        (messages, sent), output = _sent(
            FakeEngine(_rows()),
            shipped_agent_prompt(version=2, **changes),
        )

    assert messages == SHIPPED
    assert sent == agent_definitions()
    assert output["prompt_version"] == 2
    assert output["prompt_fallback"].startswith(said)
    assert any(
        r.levelno == logging.WARNING
        and f"{AGENT_PROMPT_NAME} version 2 is not run: {said}" in r.getMessage()
        for r in caplog.records
    )


def test_a_saved_prompt_that_cannot_be_read_makes_no_model_call() -> None:
    engine = FakeEngine(_rows())

    def missing() -> AgenticPrompt:
        raise ValueError(f"'{AGENT_PROMPT_NAME}' (version '7') not found")

    engine.agent_prompt = missing  # type: ignore[method-assign]
    result = _Run(_rows(), engine_client=engine)()

    assert engine.sent == []
    assert _skipped(result) == [("analysis_could_not_run", COULD_NOT_RUN_REASON)]
