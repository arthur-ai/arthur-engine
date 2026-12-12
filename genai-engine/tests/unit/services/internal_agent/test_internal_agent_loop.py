"""The shared tool loop (`agent_loop`), with no service around it."""

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest
from arthur_common.models.llm_model_providers import (
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from pydantic import BaseModel

from services.internal_agent.internal_agent_loop import (
    ANSWER_ALONE,
    ANSWER_BY,
    BUDGET_USED,
    CLEARED,
    NOT_AN_ANSWER,
    NOT_CALLED,
    REPEATED_CALL,
    STILL_REPEATING,
    TOOL_CALL_ID,
    InternalAgentLoop,
    LoopLimit,
    LoopLimits,
    SendBack,
)
from services.internal_agent.internal_tools import (
    InternalTool,
    InternalToolFailed,
    InternalToolSet,
)
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)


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


def _results(variables: dict[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("result_")]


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
def test_past_the_ceiling_the_model_answers_once_with_no_tool_and_it_is_partial() -> (
    None
):
    limits = LoopLimits(tool_rounds=2)
    model = _Model([_Turn(tool_calls=[_call(f"c{n}", a=n, b=1)]) for n in range(9)])
    answer_now = _Model([_Turn("2")])
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_number,
        limits=limits,
        answer_now=answer_now,
    ).run([], variables)

    # Two rounds run; the third reply's call is not run, and the model is asked once
    # for its answer with no tool to call.
    assert (outcome.answer, outcome.tool_rounds, outcome.tool_calls) == (2, 2, 3)
    assert (len(model.sent), len(answer_now.sent)) == (3, 1)
    assert outcome.partial and outcome.ended_by == LoopLimit.TOOL_ROUNDS
    assert sorted(_results(variables)) == sorted(["1", "2", limits.rounds_used])
    assert outcome.model_calls == 4 <= limits.model_calls


@pytest.mark.unit_tests
def test_an_answer_that_does_not_fit_even_then_ends_the_run_without_one() -> None:
    limits = LoopLimits(tool_rounds=1)
    model = _Model([_Turn(tool_calls=[_call(f"c{n}", a=n, b=1)]) for n in range(9)])
    # Still calling a tool: a call made once a limit is reached is not run.
    answer_now = _Model([_Turn("no", tool_calls=[_call("late", a=5, b=5)])])
    messages: list[OpenAIMessage] = []

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_number,
        limits=limits,
        answer_now=answer_now,
    ).run(messages, {})

    # Corrected once, as any reply that is not an answer is, then the run ends.
    assert outcome.answer is None
    assert outcome.ended_by == LoopLimit.TOOL_ROUNDS
    assert (len(answer_now.sent), outcome.tool_calls) == (2, 2)
    assert messages[-1].content == NOT_AN_ANSWER
    assert outcome.model_calls == limits.model_calls - 1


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
    assert outcome.partial and outcome.ended_by == LoopLimit.BUDGET


@pytest.mark.unit_tests
def test_the_budget_not_the_rounds_ends_a_run_that_keeps_reading() -> None:
    model = _Model(
        [_Turn(tool_calls=[_call(f"c{n}", a=n, b=0)], cost_usd=0.1) for n in range(9)],
    )

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_number,
        limits=LoopLimits(tool_rounds=40, max_cost_usd=0.45),
        answer_now=_Model([_Turn("8", cost_usd=0.1)]),
    ).run([], {})

    # Four replies' calls run; the fifth reply crosses the budget and is not run.
    assert (outcome.tool_rounds, outcome.ended_by) == (4, LoopLimit.BUDGET)
    assert (outcome.answer, outcome.model_calls) == (8, 6)


@pytest.mark.unit_tests
def test_more_work_a_limit_keeps_from_being_asked_for_marks_the_answer_partial() -> (
    None
):
    def accept(content: str) -> Optional[int]:
        raise SendBack("Check it with sums_add.", _number(content))

    spent = InternalAgentLoop(
        tools=_tools(),
        ask=_Model([_Turn("3", cost_usd=1.0)]),
        accept=accept,
        limits=LoopLimits(max_cost_usd=0.5),
    ).run([], {})
    assert (spent.answer, spent.sent_back, spent.ended_by) == (3, 0, LoopLimit.BUDGET)

    # Sent back as often as it may be: the run ends on its answer, not on a limit.
    used = InternalAgentLoop(
        tools=_tools(),
        ask=_Model([_Turn("3")]),
        accept=accept,
    ).run([], {})
    assert (used.answer, used.sent_back, used.partial) == (3, 1, False)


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


@pytest.mark.unit_tests
def test_an_answer_held_survives_replies_after_it_that_are_not_answers() -> None:
    def accept(content: str) -> Optional[int]:
        number = _number(content)
        if number == 5:
            raise SendBack("Look once more.", number)
        return number

    model = _Model([_Turn("5"), _Turn("not sure"), _Turn("still not sure")])

    outcome = InternalAgentLoop(tools=_tools(), ask=model, accept=accept).run([], {})

    assert (outcome.answer, outcome.sent_back, outcome.model_calls) == (5, 1, 3)


class _Counted:
    """sums_add that keeps the arguments of each call it ran."""

    def __init__(self) -> None:
        self.ran: list[tuple[int, int]] = []

    def __call__(self, given: _Add) -> str:
        self.ran.append((given.a, given.b))
        return str(given.a + given.b)


@pytest.mark.unit_tests
def test_a_repeated_call_is_nudged_once_then_the_run_is_told_to_answer() -> None:
    add = _Counted()
    tools = InternalToolSet([InternalTool("sums_add", "Add.", _Add, add)])
    again = ToolCall(
        id="c2",
        type="function",
        # The same call, with its arguments spaced and ordered otherwise.
        function=ToolCallFunction(name="sums_add", arguments='{"b": 2,  "a": 1}'),
    )
    model = _Model(
        [
            _Turn(tool_calls=[_call("c1", a=1, b=2)]),
            _Turn(tool_calls=[again, _call("c3", a=5, b=5)]),
            _Turn(tool_calls=[_call("c4", a=5, b=5)]),
        ],
    )
    answer_now = _Model([_Turn("3")])
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(
        tools=tools,
        ask=model,
        accept=_number,
        answer_now=answer_now,
    ).run([], variables)

    # The repeat is not run and the model is told so; the new call beside it is run.
    assert add.ran == [(1, 2), (5, 5)]
    assert _results(variables) == ["3", REPEATED_CALL, "10", STILL_REPEATING]
    assert (outcome.repeated_calls, outcome.tool_rounds) == (1, 2)
    assert (outcome.answer, outcome.ended_by) == (3, LoopLimit.REPEATED_CALLS)
    assert len(answer_now.sent) == 1


@pytest.mark.unit_tests
def test_a_call_that_is_not_read_only_may_be_made_again() -> None:
    add = _Counted()
    tools = InternalToolSet(
        [InternalTool("sums_add", "Add.", _Add, add, read_only=False)],
    )
    model = _Model([_Turn(tool_calls=[_call(f"c{n}", a=1, b=1)]) for n in range(3)])
    model.turns.append(_Turn("2"))

    outcome = InternalAgentLoop(tools=tools, ask=model, accept=_number).run([], {})

    assert add.ran == [(1, 1)] * 3
    assert (outcome.answer, outcome.repeated_calls, outcome.partial) == (2, 0, False)


class _Page(BaseModel):
    n: int


def _pages(read: Any = None) -> InternalToolSet:
    return InternalToolSet(
        [
            InternalTool(
                "pages_read",
                "Read a page.",
                _Page,
                read or (lambda given: "x" * 1000 + str(given.n)),
            ),
        ],
    )


def _page(call_id: str, n: int) -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function=ToolCallFunction(name="pages_read", arguments=json.dumps({"n": n})),
    )


@pytest.mark.unit_tests
def test_past_the_size_set_the_oldest_results_read_are_cleared_in_one_sweep() -> None:
    def run(limits: LoopLimits) -> tuple[Any, _Model, list[str]]:
        model = _Model(
            [_Turn(tool_calls=[_page(f"c{n}", n)]) for n in (1, 2, 3)]
            # The first page again, once its result was cleared.
            + [_Turn(tool_calls=[_page("c4", 1)]), _Turn("7")],
        )
        ran: list[int] = []

        def read(given: _Page) -> str:
            ran.append(given.n)
            return "x" * 1000 + str(given.n)

        messages = [OpenAIMessage(role="system", content="Read the pages.")]
        outcome = InternalAgentLoop(
            tools=_pages(read),
            ask=model,
            accept=_number,
            limits=limits,
        ).run(messages, {})
        assert messages[0].content == "Read the pages."
        return outcome, model, [str(n) for n in ran]

    outcome, model, ran = run(LoopLimits(clear_at_chars=2500))

    # Three pages are past 2,500 characters: the two oldest are cleared, down to half
    # of it, and the newest is kept. Nothing is cleared again on the next call.
    cleared = CLEARED.format(tool="pages_read")
    _, sent = model.sent[3]
    assert [v[-1] if v != cleared else v for v in _results(sent)] == [
        cleared,
        cleared,
        "3",
    ]
    assert _results(model.sent[4][1])[:3] == _results(sent)
    assert outcome.cleared_results == 2
    # A call whose result was cleared is run again, not refused as a repeat.
    assert (ran, outcome.repeated_calls, outcome.answer) == (["1", "2", "3", "1"], 0, 7)

    # Off unless the service sets a size.
    outcome, _, ran = run(LoopLimits())
    assert (outcome.cleared_results, outcome.repeated_calls) == (0, 1)
    assert ran == ["1", "2", "3"]


@pytest.mark.unit_tests
def test_a_result_the_model_has_not_read_is_never_cleared() -> None:
    model = _Model(
        [_Turn(tool_calls=[_page(f"c{n}", n) for n in (1, 2, 3)]), _Turn("7")],
    )

    outcome = InternalAgentLoop(
        tools=_pages(),
        ask=model,
        accept=_number,
        limits=LoopLimits(clear_at_chars=1500),
    ).run([], {})

    # One round alone is past the size: the model still reads all of it.
    _, sent = model.sent[1]
    assert [len(r) for r in _results(sent)] == [1001] * 3
    assert outcome.cleared_results == 0


@pytest.mark.unit_tests
def test_read_only_calls_of_one_reply_run_together_and_answer_in_order() -> None:
    # Either read waits for the other to start: run one at a time, the first waits
    # until the barrier gives up and fails.
    both_in = threading.Barrier(2, timeout=5)
    second_done = threading.Event()

    def read(given: _Page) -> str:
        both_in.wait()
        if given.n == 1:
            assert second_done.wait(timeout=5)
        else:
            second_done.set()
        return f"page {given.n}"

    model = _Model([_Turn(tool_calls=[_page("c1", 1), _page("c2", 2)]), _Turn("3")])
    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    InternalAgentLoop(
        tools=_pages(read),
        ask=model,
        accept=_number,
        parallel_tools=4,
    ).run(messages, variables)

    # The second read ends first; the results still answer the calls in order.
    assert [m.tool_call_id for m in messages[1:]] == ["c1", "c2"]
    assert _results(variables) == ["page 1", "page 2"]


@pytest.mark.unit_tests
def test_a_call_that_is_not_read_only_runs_alone_in_its_place() -> None:
    lock = threading.Lock()
    events: list[str] = []
    both_in = threading.Barrier(2, timeout=5)

    def read(given: _Page) -> str:
        with lock:
            events.append(f"start {given.n}")
        if given.n in (1, 2):
            both_in.wait()
        with lock:
            events.append(f"end {given.n}")
        return f"page {given.n}"

    def write(given: _Page) -> str:
        with lock:
            events.append("write")
        return "written"

    tools = InternalToolSet(
        [
            InternalTool("pages_read", "Read a page.", _Page, read),
            InternalTool("pages_write", "Write.", _Page, write, read_only=False),
        ],
    )
    written = ToolCall(
        id="w",
        type="function",
        function=ToolCallFunction(name="pages_write", arguments='{"n": 9}'),
    )
    model = _Model(
        [
            _Turn(tool_calls=[_page("c1", 1), _page("c2", 2), written, _page("c3", 3)]),
            _Turn("3"),
        ],
    )
    variables: dict[str, str] = {}

    InternalAgentLoop(
        tools=tools,
        ask=model,
        accept=_number,
        parallel_tools=4,
    ).run([], variables)

    # The reads before the write end before it; the read after it starts after it.
    write_at = events.index("write")
    assert sorted(events[:write_at]) == ["end 1", "end 2", "start 1", "start 2"]
    assert events[write_at + 1 :] == ["start 3", "end 3"]
    assert _results(variables) == ["page 1", "page 2", "written", "page 3"]


def _attribute(span: TraceSpanBuilder, key: str) -> str:
    [value] = [a.value.string_value for a in span.attributes if a.key == key]
    return value


@pytest.mark.unit_tests
def test_tool_spans_run_together_sit_under_the_root_in_the_order_asked() -> None:
    tracer = InternalTraceService(MagicMock(), task_id="task", service_name="test")
    root = tracer.start_agent_span(name="run", agent_name="run")
    both_in = threading.Barrier(2, timeout=5)

    def read(given: _Page) -> str:
        both_in.wait()
        return f"page {given.n}"

    model = _Model([_Turn(tool_calls=[_page("c1", 1), _page("c2", 2)]), _Turn("3")])

    InternalAgentLoop(
        tools=_pages(read),
        ask=model,
        accept=_number,
        tracer=tracer,
        parent=root,
        parallel_tools=2,
    ).run([], {})

    spans = [s for s in tracer.spans if s is not root]
    assert [s.parent_span_id for s in spans] == [root.span_id] * 2
    assert [_attribute(s, TOOL_CALL_ID) for s in spans] == ["c1", "c2"]
    # Each is timed by its own call, and the two calls were in flight together.
    ends = [s.end_time for s in spans]
    assert all(end is not None for end in ends)
    assert max(s.start_time for s in spans) <= min(e for e in ends if e)


@pytest.mark.unit_tests
def test_a_tool_span_starts_when_its_call_runs_not_when_the_reply_is_read() -> None:
    tracer = InternalTraceService(MagicMock(), task_id="task", service_name="test")
    root = tracer.start_agent_span(name="run", agent_name="run")
    during_first: list[datetime] = []

    def read(given: _Page) -> str:
        if given.n == 1:
            # Run until the clock has moved past this moment.
            now = datetime.now(timezone.utc)
            during_first.append(now)
            while datetime.now(timezone.utc) <= now:
                pass
        return f"page {given.n}"

    model = _Model([_Turn(tool_calls=[_page("c1", 1), _page("c2", 2)]), _Turn("3")])

    InternalAgentLoop(
        tools=_pages(read),
        ask=model,
        accept=_number,
        tracer=tracer,
        parent=root,
    ).run([], {})

    first, second = [s for s in tracer.spans if s is not root]
    # One at a time: the second starts once the first has run.
    assert second.start_time > during_first[0]
    assert first.end_time is not None and second.start_time >= first.end_time


# ---------------------------------------------------------------- answer tool


class _Total(BaseModel):
    total: int


def _check_total(given: _Total) -> str:
    if given.total < 0:
        raise InternalToolFailed("Not taken: total is below zero.")
    return "Taken."


def _with_answer() -> InternalToolSet:
    return InternalToolSet(
        [
            *_tools().tools.values(),
            InternalTool(
                "sums_answer",
                "Give the total.",
                _Total,
                _check_total,
                read_only=False,
            ),
        ],
    )


def _answer(call_id: str, total: Any) -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function=ToolCallFunction(
            name="sums_answer",
            arguments=json.dumps({"total": total}),
        ),
    )


def _total(arguments: str) -> Optional[int]:
    return _Total.model_validate(json.loads(arguments)).total


def _answer_loop(model: _Model, **kwargs: Any) -> InternalAgentLoop[int]:
    return InternalAgentLoop(
        tools=_with_answer(),
        ask=model,
        accept=_total,
        answer_tool="sums_answer",
        **kwargs,
    )


@pytest.mark.unit_tests
def test_a_call_to_the_answer_tool_is_the_answer() -> None:
    model = _Model(
        [
            _Turn(tool_calls=[_call("c1", a=1, b=2)]),
            _Turn(tool_calls=[_answer("a", 3)]),
        ],
    )
    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    outcome = _answer_loop(model).run(messages, variables)

    assert (outcome.answer, outcome.tool_rounds, outcome.tool_calls) == (3, 1, 2)
    assert _roles(messages) == ["assistant", "tool", "assistant", "tool"]
    assert _results(variables) == ["3", "Taken."]


@pytest.mark.unit_tests
def test_an_answer_the_tool_refuses_is_its_error_result_and_may_be_corrected() -> None:
    model = _Model(
        [
            _Turn(tool_calls=[_answer("a1", "many")]),
            _Turn(tool_calls=[_answer("a2", -1)]),
            _Turn(tool_calls=[_answer("a3", 4)]),
        ],
    )
    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    outcome = _answer_loop(model, limits=LoopLimits(corrections=2)).run(
        messages,
        variables,
    )

    assert outcome.answer == 4
    assert outcome.tool_rounds == 0 and outcome.model_calls == 3
    bad_shape, below_zero, taken = _results(variables)
    assert bad_shape.startswith("sums_answer could not read its arguments (total:")
    assert below_zero == "Not taken: total is below zero."
    assert taken == "Taken."
    assert [m.tool_call_id for m in messages if m.tool_call_id] == ["a1", "a2", "a3"]


@pytest.mark.unit_tests
def test_answers_refused_past_the_corrections_end_the_run_without_one() -> None:
    model = _Model([_Turn(tool_calls=[_answer("a", -1)])])

    outcome = _answer_loop(model, limits=LoopLimits(corrections=1)).run([], {})

    assert outcome.answer is None and outcome.model_calls == 2


@pytest.mark.unit_tests
def test_words_where_the_answer_tool_was_asked_for_are_corrected() -> None:
    model = _Model([_Turn("It is 3."), _Turn(tool_calls=[_answer("a", 3)])])
    messages: list[OpenAIMessage] = []

    outcome = _answer_loop(model).run(messages, {})

    assert outcome.answer == 3
    assert messages[1].content == NOT_CALLED.format(tool="sums_answer")


@pytest.mark.unit_tests
def test_an_answer_beside_other_calls_is_not_taken_and_the_others_run() -> None:
    model = _Model(
        [
            _Turn(tool_calls=[_call("c1", a=1, b=2), _answer("a1", 3)]),
            _Turn(tool_calls=[_answer("a2", 3)]),
        ],
    )
    variables: dict[str, str] = {}

    outcome = _answer_loop(model).run([], variables)

    assert (outcome.answer, outcome.tool_rounds) == (3, 1)
    assert _results(variables)[:2] == ["3", ANSWER_ALONE.format(tool="sums_answer")]


@pytest.mark.unit_tests
def test_a_send_back_is_the_answer_tools_result_once() -> None:
    model = _Model([_Turn(tool_calls=[_answer("a", n)]) for n in (1, 2)])
    told: list[int] = []

    def wants_more(arguments: str) -> Optional[int]:
        total = _total(arguments)
        assert total is not None
        told.append(total)
        raise SendBack(f"Check {total} again.", total)

    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(
        tools=_with_answer(),
        ask=model,
        accept=wants_more,
        answer_tool="sums_answer",
    ).run(messages, variables)

    # Sent back once, as the call's result; the next answer is the one kept.
    assert (outcome.answer, outcome.sent_back, told) == (2, 1, [1, 2])
    assert _roles(messages)[:2] == ["assistant", "tool"]
    assert messages[1].tool_call_id == "a"
    assert _results(variables)[0] == "Check 1 again."


@pytest.mark.unit_tests
def test_past_a_limit_only_the_answer_tools_call_is_taken() -> None:
    limits = LoopLimits(tool_rounds=1)
    model = _Model([_Turn(tool_calls=[_call(f"c{n}", a=n, b=1)]) for n in range(9)])
    answer_now = _Model(
        [
            _Turn(tool_calls=[_call("late", a=5, b=5)]),
            _Turn(tool_calls=[_answer("a", 6)]),
        ],
    )
    variables: dict[str, str] = {}

    outcome = _answer_loop(model, limits=limits, answer_now=answer_now).run(
        [],
        variables,
    )

    assert (outcome.answer, outcome.ended_by) == (6, LoopLimit.TOOL_ROUNDS)
    assert len(answer_now.sent) == 2
    refused = limits.rounds_used + ANSWER_BY.format(tool="sums_answer")
    # The call that reached the limit and the one made after it are not run.
    assert _results(variables) == ["1", refused, refused, "Taken."]


@pytest.mark.unit_tests
def test_the_answer_tool_must_be_one_of_the_tools() -> None:
    with pytest.raises(ValueError):
        InternalAgentLoop(
            tools=_tools(),
            ask=_Model([_Turn("1")]),
            accept=_number,
            answer_tool="sums_answer",
        )
