"""The shared tool loop (`agent_loop`), with no service around it."""

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Generator, Optional
from unittest.mock import MagicMock, patch

import pytest
from arthur_common.models.llm_model_providers import (
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from pydantic import BaseModel, ValidationError

from services.internal_agent.internal_agent_loop import (
    CLEARED,
    NOT_AN_ANSWER,
    REPEATED_CALL,
    STILL_REPEATING,
    TOOL_CALL_ID,
    InternalAgentLoop,
    LoopLimit,
    LoopLimits,
    NotAnAnswer,
    SendBack,
)
from services.internal_agent.internal_tools import (
    InternalTool,
    InternalToolResult,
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
        # The shape each call asked its reply to take.
        self.formats: list[Optional[type[BaseModel]]] = []

    def __call__(
        self,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
        response_format: Optional[type[BaseModel]],
    ) -> _Turn:
        self.sent.append((list(messages), dict(variables)))
        self.formats.append(response_format)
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
def test_what_a_run_spends_is_counted_and_never_stops_it() -> None:
    model = _Model(
        [_Turn(tool_calls=[_call(f"c{n}", a=n, b=0)], cost_usd=5.0) for n in range(4)]
        + [_Turn("3", cost_usd=5.0)],
    )

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_number,
        limits=LoopLimits(tool_rounds=40),
    ).run([], {})

    # Every reply's calls run, however much the replies cost, and the model ends the
    # run on its own answer.
    assert (outcome.tool_rounds, outcome.answer, outcome.model_calls) == (4, 3, 5)
    assert outcome.cost_usd == pytest.approx(25.0)
    assert not outcome.partial and outcome.ended_by is None


@pytest.mark.unit_tests
def test_more_work_a_limit_keeps_from_being_asked_for_marks_the_answer_partial() -> (
    None
):
    def accept(content: str) -> Optional[int]:
        raise SendBack("Check it with sums_add.", _number(content))

    # Sent back as often as it may be: the run ends on its answer, not on a limit.
    used = InternalAgentLoop(
        tools=_tools(),
        ask=_Model([_Turn("3")]),
        accept=accept,
    ).run([], {})
    assert (used.answer, used.sent_back, used.partial) == (3, 1, False)
    # The answer it ends on is one `accept` still sent back.
    assert used.unsettled


@pytest.mark.unit_tests
def test_an_answer_held_survives_a_model_call_that_fails_afterwards() -> None:
    def accept(content: str) -> Optional[int]:
        raise SendBack("Look once more.", _number(content))

    replies = iter([_Turn("5")])

    def ask(
        messages: list[OpenAIMessage],
        variables: dict[str, str],
        response_format: Optional[type[BaseModel]],
    ) -> _Turn:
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
            ask=lambda m, v, f: (_ for _ in ()).throw(RuntimeError("provider down")),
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
    finished: list[str] = []

    def read(given: _Page) -> str:
        both_in.wait()
        return f"page {given.n}"

    class _SecondFirst(InternalAgentLoop[int]):
        """The first call's result is held until the second call's is complete."""

        def _finish(
            self,
            call: ToolCall,
            span: Optional[TraceSpanBuilder],
        ) -> InternalToolResult:
            result = super()._finish(call, span)
            if call.id == "c2":
                finished.append(call.id)
                second_done.set()
            else:
                assert second_done.wait(timeout=5)
                finished.append(call.id)
            return result

    model = _Model([_Turn(tool_calls=[_page("c1", 1), _page("c2", 2)]), _Turn("3")])
    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    _SecondFirst(
        tools=_pages(read),
        ask=model,
        accept=_number,
        parallel_tools=4,
    ).run(messages, variables)

    # The second call ends first; the results still answer the calls in order.
    assert finished == ["c2", "c1"]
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


class _Clock(datetime):
    """The time the loop and the tracer read: a millisecond later at every reading, so
    the order of the readings alone sets the span times."""

    _lock = threading.Lock()
    _ticks = 0

    @classmethod
    def now(cls, tz: Any = None) -> "_Clock":
        with cls._lock:
            cls._ticks += 1
            ticks = cls._ticks
        return cls(2026, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ticks)


@pytest.fixture
def clock() -> Generator[type[_Clock], None, None]:
    with (
        patch("services.internal_agent.internal_agent_loop.datetime", _Clock),
        patch("services.trace.internal_trace_service.datetime", _Clock),
    ):
        yield _Clock


def _attribute(span: TraceSpanBuilder, key: str) -> str:
    [value] = [a.value.string_value for a in span.attributes if a.key == key]
    return value


@pytest.mark.unit_tests
def test_tool_spans_run_together_sit_under_the_root_in_the_order_asked(
    clock: type[_Clock],
) -> None:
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
    assert all(isinstance(end, clock) for end in ends)
    assert max(s.start_time for s in spans) <= min(e for e in ends if e)


@pytest.mark.unit_tests
def test_a_tool_span_starts_when_its_call_runs_not_when_the_reply_is_read(
    clock: type[_Clock],
) -> None:
    tracer = InternalTraceService(MagicMock(), task_id="task", service_name="test")
    root = tracer.start_agent_span(name="run", agent_name="run")
    during_first: list[datetime] = []

    def read(given: _Page) -> str:
        if given.n == 1:
            during_first.append(clock.now(timezone.utc))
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
    assert all(isinstance(s.start_time, clock) for s in (first, second))
    # One at a time: the second starts once the first has run.
    assert second.start_time > during_first[0]
    assert first.end_time is not None and second.start_time >= first.end_time


# ------------------------------------------------------------- response format


class _Total(BaseModel):
    total: int


def _total(content: str) -> Optional[int]:
    """The total of a reply in `_Total`'s shape; what is wrong when it is not one."""
    try:
        total = _Total.model_validate_json(content).total
    except ValidationError:
        raise NotAnAnswer("Not a total: reply with one.") from None
    if total < 0:
        raise NotAnAnswer(f"Not taken: {total} is below zero.")
    return total


@pytest.mark.unit_tests
def test_every_model_call_asks_for_the_response_format() -> None:
    model = _Model([_Turn(tool_calls=[_call("c1", a=1, b=2)]), _Turn('{"total": 3}')])

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_total,
        response_format=_Total,
    ).run([], {})

    assert outcome.answer == 3
    assert model.formats == [_Total, _Total]
    # The call that reaches the limit, and the answer asked for after it.
    model = _Model([_Turn(tool_calls=[_call("c1", a=1, b=2)])])
    answer_now = _Model([_Turn('{"total": 3}')])
    InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_total,
        limits=LoopLimits(tool_rounds=0),
        answer_now=answer_now,
        response_format=_Total,
    ).run([], {})
    assert model.formats == [_Total] and answer_now.formats == [_Total]


@pytest.mark.unit_tests
def test_a_loop_with_no_response_format_asks_for_none() -> None:
    model = _Model([_Turn("7")])

    InternalAgentLoop(tools=_tools(), ask=model, accept=_number).run([], {})

    assert model.formats == [None]


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    ("first", "said"),
    [
        ('{"total": 3', "Not a total: reply with one."),
        ("", "Not a total: reply with one."),
        ('{"total": -1}', "Not taken: -1 is below zero."),
    ],
)
def test_what_accept_says_is_wrong_is_sent_back_once_and_corrected(
    first: str,
    said: str,
) -> None:
    model = _Model([_Turn(first), _Turn('{"total": 3}')])
    messages: list[OpenAIMessage] = []
    variables: dict[str, str] = {}

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_total,
        response_format=_Total,
    ).run(messages, variables)

    assert outcome.answer == 3
    assert outcome.model_calls == 2 and outcome.sent_back == 0
    # The reply, then what is wrong with it as a user message, held in a variable.
    _, sent = model.sent[1]
    assert _roles(messages) == ["assistant", "user"]
    assert variables[str(messages[1].content)[3:-3]] == said
    assert sent[str(messages[0].content)[3:-3]] == first


@pytest.mark.unit_tests
def test_replies_accept_refuses_past_the_corrections_end_the_run_without_one() -> None:
    model = _Model([_Turn('{"total": -1}')])

    outcome = InternalAgentLoop(
        tools=_tools(),
        ask=model,
        accept=_total,
        limits=LoopLimits(corrections=2),
        response_format=_Total,
    ).run([], {})

    assert outcome.answer is None and outcome.model_calls == 3


@pytest.mark.unit_tests
def test_a_tool_that_raises_is_logged_by_type_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tools = InternalToolSet(
        [
            InternalTool(
                "sums_add",
                "Add two numbers.",
                _Add,
                MagicMock(side_effect=RuntimeError("customer text from a trace")),
            ),
        ],
    )

    result = tools.call("sums_add", '{"a": 1, "b": 2}')

    assert result.content == "sums_add failed (RuntimeError). Go on without it."
    assert "Internal tool sums_add failed (RuntimeError)" in caplog.text
    assert "customer text" not in caplog.text
