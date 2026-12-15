"""Sub-agents (`sub_agent_tool`): a model hands a task to a sub-agent loop with tools of its
own, and reads back its report and a footer the harness writes."""

import json
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from unittest.mock import MagicMock

import pytest
from arthur_common.models.llm_model_providers import (
    MessageRole,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from pydantic import BaseModel

from services.internal_agent.internal_agent_loop import (
    InternalAgentLoop,
    LoopLimits,
)
from services.internal_agent.internal_tools import (
    RESULT_CHARS,
    InternalTool,
    InternalToolSet,
)
from services.internal_agent.sub_agent_tool import (
    DELEGATE,
    PER_REPLY_USED,
    PER_RUN_USED,
    SubAgents,
    description,
)
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)

pytestmark = pytest.mark.unit_tests


class _Read(BaseModel):
    trace_id: str


class _Notes(InternalToolSet):
    """A sub-agent's tools: one read-only tool that reads a trace by id, and what it read."""

    def __init__(self) -> None:
        self.read: list[str] = []
        super().__init__(
            [InternalTool("trace_read", "Read a trace.", _Read, self._read)],
        )

    def _read(self, given: _Read) -> str:
        self.read.append(given.trace_id)
        return f"trace {given.trace_id}: the refund failed"


def _call(call_id: str, name: str, **arguments: Any) -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function=ToolCallFunction(name=name, arguments=json.dumps(arguments)),
    )


@dataclass
class _Turn:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    cost_usd: float = 0.0


class _Parent:
    """The calling model: each scripted turn in order, then the last one again."""

    def __init__(self, turns: list[_Turn]) -> None:
        self.turns = list(turns)
        self.sent: list[dict[str, str]] = []

    def __call__(
        self,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
        response_format: Any,
    ) -> Any:
        self.sent.append(dict(variables))
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]


class _SubAgentModel:
    """What every sub-agent is asked, and how it replies: `reply(task, n)` for its n-th
    model call; by default it reads the trace its task names, then reports."""

    def __init__(
        self,
        reply: Optional[Callable[[str, int, bool], _Turn]] = None,
    ) -> None:
        self.reply = reply or self._read_then_report
        self.asked: list[tuple[str, list[OpenAIMessage], Optional[TraceSpanBuilder]]]
        self.asked = []
        self.tool_sets: list[InternalToolSet] = []
        self._lock = threading.Lock()

    @staticmethod
    def _read_then_report(task: str, n: int, answer_only: bool) -> _Turn:
        if n == 0 and not answer_only:
            return _Turn(
                tool_calls=[_call("h1", "trace_read", trace_id=task.split()[-1])],
                cost_usd=0.05,
            )
        return _Turn(f"- The refund failed in {task.split()[-1]}.", cost_usd=0.05)

    def tools(self) -> InternalToolSet:
        tools = _Notes()
        with self._lock:
            self.tool_sets.append(tools)
        return tools

    def ask(
        self,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
        parent: Optional[TraceSpanBuilder],
        answer_only: bool,
    ) -> _Turn:
        task = variables["task"]
        with self._lock:
            n = sum(1 for t, _, _ in self.asked if t == task)
            self.asked.append((task, list(messages), parent))
        return self.reply(task, n, answer_only)


def _sub_agents(
    sub_agent_model: _SubAgentModel,
    per_reply: int = 4,
    per_run: int = 6,
    limits: LoopLimits = LoopLimits(tool_rounds=3),
    tracer: Optional[InternalTraceService] = None,
    report_chars: int = 2_000,
) -> SubAgents:
    return SubAgents(
        tools=sub_agent_model.tools,
        read_ids=lambda tools: getattr(tools, "read"),
        messages=lambda task: (
            [
                OpenAIMessage(role=MessageRole.SYSTEM, content="You read traces."),
                OpenAIMessage(role=MessageRole.USER, content="{{ task }}"),
            ],
            {"task": task},
        ),
        ask=sub_agent_model.ask,
        limits=limits,
        per_reply=per_reply,
        per_run=per_run,
        report_chars=report_chars,
        name="reader",
        caller="run",
        tracer=tracer,
    )


def _delegate(call_id: str, task: str) -> ToolCall:
    return _call(call_id, DELEGATE, task=task)


def _run_parent(
    sub_agents: SubAgents,
    turns: list[_Turn],
    limits: LoopLimits = LoopLimits(),
    tracer: Optional[InternalTraceService] = None,
    parent: Optional[TraceSpanBuilder] = None,
) -> tuple[Any, _Parent]:
    model = _Parent(turns)
    loop: InternalAgentLoop[str] = InternalAgentLoop(
        tools=InternalToolSet([sub_agents.tool()]),
        ask=model,
        accept=lambda text: text.strip() or None,
        limits=limits,
        tracer=tracer,
        parent=parent,
        on_round=lambda n: sub_agents.new_reply(),
        parallel_tools=4,
    )
    return loop.run([], {}), model


def _results(variables: dict[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("result_")]


def test_the_description_says_when_a_sub_agent_is_worth_it_and_gives_the_caps() -> None:
    said = description(4, 6)

    assert "roughly more than 200" in said
    assert "It is not worth it for a small set" in said
    assert "about how many traces to read" in said
    assert said.endswith(
        "At most 4 sub-agents start in one reply, and 6 in this run.",
    )


def test_a_sub_agent_starts_fresh_with_only_its_task_and_its_own_tools() -> None:
    sub_agent_model = _SubAgentModel()
    sub_agents = _sub_agents(sub_agent_model)

    outcome, model = _run_parent(
        sub_agents,
        [
            _Turn(tool_calls=[_delegate("d1", "Read the failed refunds, as in t1")]),
            _Turn("done"),
        ],
    )

    assert outcome.answer == "done"
    task, messages, _ = sub_agent_model.asked[0]
    # A fresh conversation: its instructions and the task, nothing of the parent's.
    assert task == "Read the failed refunds, as in t1"
    assert [m.content for m in messages] == ["You read traces.", "{{ task }}"]
    [result] = _results(model.sent[1])
    report, footer = result.split("\n\n")
    assert report == "- The refund failed in t1."
    # The footer is the harness's, from what the sub-agent's tools really read.
    assert footer == (
        "(From the harness, not the sub-agent: it read 1 traces: t1; it made 2 model "
        "calls and 1 tool calls; it finished by itself.)"
    )
    assert sub_agents.read == frozenset({"t1"})


def test_a_sub_agent_cannot_start_sub_agents_of_its_own() -> None:
    def tries_to_delegate(task: str, n: int, answer_only: bool) -> _Turn:
        if n == 0:
            return _Turn(tool_calls=[_delegate("h1", "another slice")])
        return _Turn("- nothing more")

    sub_agent_model = _SubAgentModel(tries_to_delegate)

    _, model = _run_parent(
        _sub_agents(sub_agent_model),
        [_Turn(tool_calls=[_delegate("d1", "slice t1")]), _Turn("done")],
    )

    # Only the one sub-agent ran; its delegate call was answered as a tool it lacks.
    assert {task for task, _, _ in sub_agent_model.asked} == {"slice t1"}
    [sub_agent_tools] = sub_agent_model.tool_sets
    assert DELEGATE not in sub_agent_tools.tools
    [result] = _results(model.sent[1])
    assert result.startswith("- nothing more")


def test_two_sub_agents_asked_for_in_one_reply_both_run_and_both_report() -> None:
    both_in = threading.Barrier(2)

    def together(task: str, n: int, answer_only: bool) -> _Turn:
        if n == 0:
            # Each waits for the other: they run beside one another.
            both_in.wait(timeout=5)
        return _SubAgentModel._read_then_report(task, n, answer_only)

    sub_agent_model = _SubAgentModel(together)

    outcome, model = _run_parent(
        _sub_agents(sub_agent_model),
        [
            _Turn(
                tool_calls=[
                    _delegate("d1", "failed runs, as in t1"),
                    _delegate("d2", "normal runs, as in t2"),
                ],
            ),
            _Turn("done"),
        ],
    )

    first, second = _results(model.sent[1])
    assert first.startswith("- The refund failed in t1.")
    assert second.startswith("- The refund failed in t2.")
    assert outcome.tool_calls == 2 + 2


def test_a_sub_agents_spend_counts_toward_the_run_and_never_stops_it() -> None:
    sub_agent_model = _SubAgentModel()
    sub_agents = _sub_agents(sub_agent_model)

    outcome, _ = _run_parent(
        sub_agents,
        [
            _Turn(tool_calls=[_delegate("d1", "slice t1")], cost_usd=1.0),
            _Turn(tool_calls=[_delegate("d2", "slice t2")], cost_usd=1.0),
            _Turn("done", cost_usd=1.0),
        ],
    )

    # The parent's three calls and each sub-agent's two are counted; however much
    # was spent before it, the second sub-agent starts, and the model ends the run.
    assert outcome.cost_usd == pytest.approx(3.0 + 0.1 + 0.1)
    assert outcome.model_calls == 3 + 2 + 2
    assert outcome.ended_by is None
    assert {task for task, _, _ in sub_agent_model.asked} == {"slice t1", "slice t2"}


def test_past_the_sub_agents_a_run_may_start_a_call_is_not_run() -> None:
    sub_agent_model = _SubAgentModel()
    sub_agents = _sub_agents(sub_agent_model, per_run=1)

    _, model = _run_parent(
        sub_agents,
        [
            _Turn(tool_calls=[_delegate("d1", "slice t1")]),
            _Turn(tool_calls=[_delegate("d2", "slice t2")]),
            _Turn("done"),
        ],
    )

    assert _results(model.sent[2])[-1] == PER_RUN_USED.format(most=1)
    assert len(sub_agents.runs) == 1


def test_past_the_sub_agents_one_reply_may_start_a_call_is_not_run() -> None:
    sub_agent_model = _SubAgentModel()
    sub_agents = _sub_agents(sub_agent_model, per_reply=1)

    _, model = _run_parent(
        sub_agents,
        [
            _Turn(
                tool_calls=[_delegate("d1", "slice t1"), _delegate("d2", "slice t2")],
            ),
            _Turn(tool_calls=[_delegate("d3", "slice t3")]),
            _Turn("done"),
        ],
    )

    # One of the two takes the reply's one slot, whichever starts first.
    results = _results(model.sent[1])
    assert len(results) == 2
    assert results.count(PER_REPLY_USED.format(most=1)) == 1
    [report] = [r for r in results if r != PER_REPLY_USED.format(most=1)]
    assert report.startswith(
        ("- The refund failed in t1.", "- The refund failed in t2.")
    )
    # The next reply may start one again.
    assert _results(model.sent[2])[-1].startswith("- The refund failed in t3.")


def test_a_sub_agent_that_fails_or_gives_no_report_is_a_result_not_an_error() -> None:
    def fails(task: str, n: int, answer_only: bool) -> _Turn:
        if task == "breaks":
            raise RuntimeError("provider down")
        return _Turn("   ")

    sub_agent_model = _SubAgentModel(fails)
    sub_agents = _sub_agents(sub_agent_model)

    broke = sub_agents.run(sub_agents.tool().arguments(task="breaks"))  # type: ignore[arg-type]
    silent = sub_agents.run(sub_agents.tool().arguments(task="silent"))  # type: ignore[arg-type]

    assert broke.is_error
    assert broke.content.startswith("The sub-agent could not finish (RuntimeError).")
    assert "it failed." in broke.content
    assert silent.is_error
    assert silent.content.startswith("The sub-agent gave no report.")


def test_a_sub_agent_that_fails_still_counts_the_tool_calls_it_made() -> None:
    def reads_then_fails(task: str, n: int, answer_only: bool) -> _Turn:
        if n < 2:
            return _Turn(
                tool_calls=[
                    _call(f"h{n}a", "trace_read", trace_id=f"t{n}a"),
                    _call(f"h{n}b", "trace_read", trace_id=f"t{n}b"),
                ],
            )
        raise RuntimeError("provider down")

    sub_agents = _sub_agents(_SubAgentModel(reads_then_fails))

    broke = sub_agents.run(sub_agents.tool().arguments(task="slice"))  # type: ignore[arg-type]

    assert broke.is_error
    assert broke.model_calls == 2 and broke.tool_calls == 4
    assert "it made 2 model calls and 4 tool calls; it failed." in broke.content


def test_a_footer_with_more_ids_than_fit_counts_the_rest_and_keeps_its_status() -> None:
    ids = [f"{n:032x}" for n in range(400)]

    def reads_all(task: str, n: int, answer_only: bool) -> _Turn:
        if n == 0 and not answer_only:
            return _Turn(
                tool_calls=[
                    _call(f"h{i}", "trace_read", trace_id=trace_id)
                    for i, trace_id in enumerate(ids)
                ],
            )
        return _Turn("- " + "x" * 3_000)

    sub_agents = _sub_agents(_SubAgentModel(reads_all))
    parent_tools = InternalToolSet([sub_agents.tool()])

    result = parent_tools.call(DELEGATE, json.dumps({"task": "slice"}))

    assert len(result.content) <= RESULT_CHARS
    assert (
        "(From the harness, not the sub-agent: it read 400 traces: " in result.content
    )
    assert result.content.endswith(
        "not listed; it made 2 model calls and 400 tool calls; it finished by "
        "itself.)",
    )
    listed, more = re.findall(
        r"it read 400 traces: (.*) and (\d+) more not listed;",
        result.content,
    )[0]
    assert len(listed.split(", ")) + int(more) == 400


def test_a_long_report_is_cut_to_the_length_set() -> None:
    sub_agent_model = _SubAgentModel(lambda task, n, answer_only: _Turn("x" * 500))
    sub_agents = _sub_agents(sub_agent_model, report_chars=100)

    result = sub_agents.run(sub_agents.tool().arguments(task="slice"))  # type: ignore[arg-type]

    report = result.content.split("\n\n(From the harness")[0]
    assert len(report) == 100
    assert report.endswith("(The sub-agent's report was cut to 100 characters.)")


def _attributes(span: TraceSpanBuilder) -> dict[str, str]:
    return {a.key: a.value.string_value for a in span.attributes}


def test_a_sub_agents_run_is_an_agent_span_under_the_delegate_calls_span() -> None:
    tracer = InternalTraceService(MagicMock(), task_id="task", service_name="test")
    root = tracer.start_agent_span(name="run", agent_name="run")
    sub_agent_model = _SubAgentModel()

    _run_parent(
        _sub_agents(sub_agent_model, tracer=tracer),
        [
            _Turn(
                tool_calls=[_delegate("d1", "slice t1"), _delegate("d2", "slice t2")],
            ),
            _Turn("done"),
        ],
        tracer=tracer,
        parent=root,
    )

    def under(span: TraceSpanBuilder) -> list[TraceSpanBuilder]:
        return [s for s in tracer.spans if s.parent_span_id == span.span_id]

    delegates = [s for s in tracer.spans if s.name == DELEGATE]
    assert [s.parent_span_id for s in delegates] == [root.span_id] * 2
    for delegate in delegates:
        # AGENT run -> TOOL delegate -> AGENT sub-agent -> its own TOOL spans.
        [sub_agent] = under(delegate)
        attributes = _attributes(sub_agent)
        assert sub_agent.name == "reader"
        assert attributes["openinference.span.kind"] == "AGENT"
        assert attributes["agent.name"] == "reader"
        assert attributes["graph.node.id"] == "reader"
        assert attributes["graph.node.parent_id"] == "run"
        task = attributes["input.value"]
        assert (
            attributes["output.value"] == f"- The refund failed in {task.split()[-1]}."
        )
        assert sub_agent.status.code == sub_agent.status.STATUS_CODE_OK
        assert sub_agent.end_time is not None
        assert [s.name for s in under(sub_agent)] == ["trace_read"]
    # Each sub-agent's model calls are asked to record under its AGENT span.
    sub_agent_spans = {s.span_id for d in delegates for s in under(d)}
    assert {
        p.span_id for _, _, p in sub_agent_model.asked if p is not None
    } == sub_agent_spans
    assert all(p is not None for _, _, p in sub_agent_model.asked)


def test_a_failed_sub_agents_agent_span_ends_in_error() -> None:
    def fails(task: str, n: int, answer_only: bool) -> _Turn:
        raise RuntimeError("provider down")

    tracer = InternalTraceService(MagicMock(), task_id="task", service_name="test")
    root = tracer.start_agent_span(name="run", agent_name="run")

    _run_parent(
        _sub_agents(_SubAgentModel(fails), tracer=tracer),
        [_Turn(tool_calls=[_delegate("d1", "slice t1")]), _Turn("done")],
        tracer=tracer,
        parent=root,
    )

    [delegate] = [s for s in tracer.spans if s.name == DELEGATE]
    [sub_agent] = [s for s in tracer.spans if s.parent_span_id == delegate.span_id]
    assert sub_agent.status.code == sub_agent.status.STATUS_CODE_ERROR
    assert sub_agent.status.message == "RuntimeError"
    assert delegate.status.code == delegate.status.STATUS_CODE_ERROR
    assert "output.value" in _attributes(sub_agent)


def test_an_agent_span_with_no_parent_is_a_root_span_as_before() -> None:
    tracer = InternalTraceService(MagicMock(), task_id="task", service_name="test")

    span = tracer.start_agent_span(name="agent", agent_name="chatbot")

    assert span.parent_span_id == b""
    assert span.to_proto().parent_span_id == b""
    assert _attributes(span) == {
        "openinference.span.kind": "AGENT",
        "agent.name": "chatbot",
    }
