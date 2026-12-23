"""Sub-agents in the onboarding analysis: a run has them when the tools it sends include
delegate, as the seeded prompt's do, and the model may then hand slices of the traces
to sub-agents that run the saved sub-agent prompt, whose reads count as its own. A saved
version without delegate runs without them."""

import json
import logging
from typing import Any, Mapping

import pytest
from arthur_common.models.llm_model_providers import (
    MessageRole,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)

from services.internal_agent.sub_agent_tool import DELEGATE
from services.onboarding.analysis_explore import (
    AGENT_PROMPT_NAME,
    EXPLORE_SUB_AGENTS_PER_RUN,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    READER_SYSTEM_PROMPT,
    READER_USER_MESSAGE,
    UNREAD_CITED,
    agent_definitions,
    reader_definitions,
)
from services.onboarding.analysis_service import STILL_WORKING, PromptCompletion
from tests.unit.services.onboarding.analysis_fixtures import (
    FakeEngine,
    _rows,
    _run,
    shipped_agent_prompt,
    shipped_reader_prompt,
    summary,
)

pytestmark = pytest.mark.unit_tests

SUB_AGENTS_SENTENCE = "Sub-agents (the delegate tool)"


def _no_sub_agents() -> list[Any]:
    """The shipped tools without delegate."""
    return [t for t in agent_definitions() if t.function.name != DELEGATE]


def _delegate(call_id: str, task: str) -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function=ToolCallFunction(name=DELEGATE, arguments=json.dumps({"task": task})),
    )


def _results(variables: Mapping[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("result_")]


def _notes(variables: Mapping[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("note_")]


def _reads(trace_id: str) -> Any:
    """A sub-agent's replies: read `trace_id`, then report on it."""

    def reply(
        variables: Mapping[str, str],
        answer_only: bool,
        calls: int,
    ) -> PromptCompletion:
        if calls == 0 and not answer_only:
            return PromptCompletion(
                content="",
                cost_usd=0.02,
                tool_calls=[
                    ToolCall(
                        id="h1",
                        type="function",
                        function=ToolCallFunction(
                            name="trace_read",
                            arguments=json.dumps({"trace_ids": [trace_id]}),
                        ),
                    ),
                ],
            )
        return PromptCompletion(content=f"- {trace_id} shows a refund.", cost_usd=0.02)

    return reply


def test_the_tools_and_the_sub_agents_limits_are_sent() -> None:
    rows = _rows()
    engine = FakeEngine(rows)

    _run(engine, rows)

    messages, variables, tools = engine.sent[0]
    assert [m.content for m in messages] == [
        EXPLORE_SYSTEM_PROMPT,
        EXPLORE_USER_MESSAGE,
    ]
    assert tools == agent_definitions()
    assert [t.function.name for t in tools][-1] == DELEGATE
    assert SUB_AGENTS_SENTENCE in variables["limits"]
    assert f"{EXPLORE_SUB_AGENTS_PER_RUN} in this run" in variables["limits"]
    output = summary(engine.tracer)["output"]
    assert output["sub_agents"] is True
    assert output["sub_agents_run"] == 0
    assert output["reader_prompt_fallback"] is None


def test_the_limits_give_numbers_and_no_order() -> None:
    rows = _rows()
    engine = FakeEngine(rows)

    _run(engine, rows)

    limits = engine.sent[0][1]["limits"]
    assert "must" not in limits
    assert "SUB_AGENTS" not in limits


def test_a_saved_prompt_without_delegate_runs_without_sub_agents() -> None:
    rows = _rows()
    engine = FakeEngine(rows)
    engine.saved_prompt = shipped_agent_prompt(tools=_no_sub_agents())

    _run(engine, rows)

    _, variables, tools = engine.sent[0]
    assert tools == _no_sub_agents()
    assert "Sub-agents" not in variables["limits"]
    assert SUB_AGENTS_SENTENCE not in variables["limits"]
    output = summary(engine.tracer)["output"]
    assert output["prompt_fallback"] is None
    assert output["sub_agents"] is False
    assert "sub_agents_run" not in output and "reader_prompt_version" not in output


def test_without_delegate_a_delegate_call_is_a_tool_the_run_does_not_have() -> None:
    rows = _rows()
    engine = FakeEngine(rows, [[_delegate("d1", "Read the failed runs.")]])
    engine.saved_prompt = shipped_agent_prompt(tools=_no_sub_agents())

    _run(engine, rows)

    assert engine.sub_agent_sent == []
    [result] = _results(engine.sent[1][1])
    assert result.startswith("There is no tool named delegate.")


def test_a_saved_prompt_that_does_not_fit_falls_back_with_sub_agents() -> None:
    rows = _rows()
    engine = FakeEngine(rows)
    engine.saved_prompt = shipped_agent_prompt(
        tools=_no_sub_agents()[1:],
    )

    _run(engine, rows)

    _, variables, tools = engine.sent[0]
    assert tools == agent_definitions()
    assert SUB_AGENTS_SENTENCE in variables["limits"]
    output = summary(engine.tracer)["output"]
    assert output["prompt_fallback"].startswith("its tools are not ")
    assert output["sub_agents"] is True


def test_a_delegate_call_runs_a_sub_agent_on_the_sub_agent_prompt_and_records_it() -> (
    None
):
    rows = _rows()
    read = rows[0]["trace_id"]
    engine = FakeEngine(rows, [[_delegate("d1", f"Read {read}.")]])
    engine.sub_agent_reply = _reads(read)  # type: ignore[method-assign]

    _run(engine, rows)

    messages, variables, tools = engine.sub_agent_sent[0]
    assert [m.content for m in messages[:2]] == [
        READER_SYSTEM_PROMPT,
        READER_USER_MESSAGE,
    ]
    assert variables["task"] == f"Read {read}."
    # The four trace tools only: no catalog tool, and no delegate.
    assert tools == reader_definitions()
    [result] = _results(engine.sent[1][1])
    assert result.startswith(f"- {read} shows a refund.")
    assert f"it read 1 traces: {read}" in result
    output = summary(engine.tracer)["output"]
    assert output["sub_agents_run"] == 1
    assert output["sub_agent_traces_read"] == 1
    assert output["sub_agent_cost_usd"] == pytest.approx(0.04)
    # The sub-agent's two model calls count as the run's.
    assert output["llm_calls"] == len(engine.sent) + 2


def test_each_model_call_of_a_sub_agent_tells_the_job_the_run_is_still_working(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = _rows()
    read = rows[0]["trace_id"]
    engine = FakeEngine(rows, [[_delegate("d1", f"Read {read}.")]])
    engine.sub_agent_reply = _reads(read)  # type: ignore[method-assign]
    caplog.set_level(STILL_WORKING)

    _run(engine, rows)

    touches = [
        r
        for r in caplog.records
        if r.name == "test-onboarding-run" and r.levelno == STILL_WORKING
    ]
    # The run's one round of tool calls, then each of the sub-agent's two model calls.
    assert len(engine.sub_agent_sent) == 2
    assert len(touches) == 1 + 2
    assert all(r.levelno < logging.INFO for r in touches)


def test_a_trace_only_a_sub_agent_read_may_be_cited() -> None:
    rows = _rows()
    read = rows[0]["trace_id"]
    engine = FakeEngine(
        rows,
        [[_delegate("d1", f"Read {read}.")]],
        said=f"Trace {read} shows a refund.",
    )
    engine.sub_agent_reply = _reads(read)  # type: ignore[method-assign]

    _run(engine, rows)

    # The delegate round, then the answer: no call to correct a citation.
    assert len(engine.sent) == 2
    assert _notes(engine.sent[-1][1]) == []


def test_a_trace_no_one_read_is_still_sent_back() -> None:
    rows = _rows()
    # The first message reads the picked traces, so the one cited is none of them.
    unread = "0" * 31 + "1"
    engine = FakeEngine(
        rows,
        [[_delegate("d1", f"Read {rows[0]['trace_id']}.")]],
        said=f"Trace {unread} shows a refund.",
    )
    engine.sub_agent_reply = _reads(rows[0]["trace_id"])  # type: ignore[method-assign]

    _run(engine, rows)

    # Sent back as a user message.
    notes = [note for _, variables, _ in engine.sent for note in _notes(variables)]
    assert any(
        note.startswith(UNREAD_CITED.split("{unread}")[0] + unread) for note in notes
    )


def test_a_sub_agent_prompt_that_does_not_fit_sends_the_shipped_one() -> None:
    rows = _rows()
    engine = FakeEngine(rows, [[_delegate("d1", "Read the failed runs.")]])
    engine.saved_reader = shipped_reader_prompt(
        version=3,
        messages=[
            OpenAIMessage(role=MessageRole.SYSTEM, content="Read."),
            OpenAIMessage(role=MessageRole.USER, content="No blank here."),
        ],
    )

    _run(engine, rows)

    messages, _, tools = engine.sub_agent_sent[0]
    assert [m.content for m in messages[:2]] == [
        READER_SYSTEM_PROMPT,
        READER_USER_MESSAGE,
    ]
    assert tools == reader_definitions()
    output = summary(engine.tracer)["output"]
    assert output["reader_prompt_version"] == 3
    assert output["reader_prompt_fallback"] == (
        "its user message has no blank for task"
    )


def test_a_sub_agent_prompt_that_cannot_be_read_still_lets_sub_agents_run() -> None:
    rows = _rows()
    engine = FakeEngine(rows, [[_delegate("d1", "Read the failed runs.")]])

    def missing() -> Any:
        raise ValueError("not found")

    engine.reader_prompt = missing  # type: ignore[method-assign]

    _run(engine, rows)

    assert len(engine.sub_agent_sent) == 1
    # Run on the agent's saved prompt, not on the one that could not be read.
    assert engine.sub_agent_saved == [AGENT_PROMPT_NAME]
    output = summary(engine.tracer)["output"]
    assert output["reader_prompt_fallback"] == "it could not be read (ValueError)"
    assert output["sub_agents_run"] == 1
