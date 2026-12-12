"""A model that works in a loop with tools (`agent_tools`), for any service.

One run: the model is asked; when its reply calls tools, every call of the reply is
answered and the model is asked again with the results; when its reply calls none,
the reply is the answer. That is the loop a coding agent runs.

A service gives the loop three things and keeps everything else its own:

- `tools`: the `InternalToolSet` the model may call;
- `ask`: how one model call is made (which model, which prompt, how it is recorded);
- `accept`: what counts as an answer, turning the reply's text into the service's own
  result, or None when it is not one.

A service may also name one of its tools as the answer (`answer_tool`): the run then
ends on a call to that tool instead of on a reply with no call. The tool checks the
call's arguments as any tool does, and a call it refuses is answered with what is
wrong, as its error result, so the model can call it again; `accept` then reads the
call's arguments, the JSON the model wrote, instead of a reply's text.

The loop owns what is the same for every service: the order of the messages, the caps,
what the model is told when a cap is reached or an answer does not fit, and a TOOL span
per tool call, written with the engine's own trace service, so a run reads in the trace
viewer as a coding agent's turn does: model call, tool calls, model call.

No count of rounds is what a run is meant to stop on: the model stops when it has its
answer, and what a run may spend (`LoopLimits.max_cost_usd`) stops one that does not.
A run that reaches a limit, or that keeps making the same call, is asked once more,
with no tool to call but the answer tool, if any, to answer from what it has: it ends
on an answer marked partial (`LoopOutcome.ended_by`), not on an error.

Messages are templates, as every prompt the engine runs is: text that comes from a
model or from a tool goes in as a variable, never as template text.
"""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Generic, Optional, Protocol, Sequence, TypeVar

from arthur_common.models.llm_model_providers import (
    MessageRole,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)

from services.internal_agent.internal_tools import (
    InternalToolResult,
    InternalToolSet,
    arguments_json,
)
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)

Answer = TypeVar("Answer")

# The attribute that ties a TOOL span to the model's call that asked for it.
TOOL_CALL_ID = "tool_call.id"

# The TOOL span of the call being answered, in the thread answering it, while it is
# answered: a tool that does recorded work of its own, such as a sub-agent's run
# (`sub_agent_tool`), records that work under it.
_TOOL_SPAN: ContextVar[Optional[TraceSpanBuilder]] = ContextVar(
    "tool_span",
    default=None,
)


def current_tool_span() -> Optional[TraceSpanBuilder]:
    """The TOOL span of the call this thread is answering, when the run is recorded."""
    return _TOOL_SPAN.get()


class ModelTurn(Protocol):
    """One model reply: its text and the tool calls it made. Both are read-only, so a
    reply that holds its calls in a list satisfies the protocol."""

    @property
    def content(self) -> str: ...

    @property
    def tool_calls(self) -> Sequence[ToolCall]: ...


class LoopLimit(str, Enum):
    """What ended a run before the model chose to answer."""

    # What the run may spend on model calls is spent.
    BUDGET = "budget"
    # The ceiling on rounds of tool calls is reached.
    TOOL_ROUNDS = "tool_rounds"
    # The model kept making calls it had already made.
    REPEATED_CALLS = "repeated_calls"


@dataclass(frozen=True)
class LoopLimits:
    """The caps of one run. A round is every tool call of one model reply.

    A run that does not answer by itself is ended by its budget (`max_cost_usd`);
    `tool_rounds` is a ceiling far above what a run needs, for a model whose calls cost
    too little for the budget to stop it."""

    tool_rounds: int = 5
    # How many times a reply that is not an answer, or a call to the answer tool that
    # it refuses, is sent back to be corrected.
    corrections: int = 1
    # How many times an answer is sent back because the service wants more work
    # first (`SendBack`), while rounds are left.
    send_backs: int = 1
    # What a run may spend on model calls before it is told to answer; None is no cap.
    max_cost_usd: Optional[float] = None
    # How many replies that repeat a read already made (same tool, same arguments)
    # are answered with a nudge to do something else; the next one ends the run.
    repeat_nudges: int = 1
    # The conversation's size in characters past which the oldest tool results the
    # model has read are cleared; None never clears.
    clear_at_chars: Optional[int] = None

    @property
    def model_calls(self) -> int:
        """The most model calls a run makes: its rounds, the reply that reaches a
        limit and the answer asked for after it, and what is sent back."""
        return self.tool_rounds + 2 + self.corrections + self.send_backs

    @property
    def rounds_used(self) -> str:
        """What a tool call past the cap is answered with."""
        return (
            f"Not run: this run has used its {self.tool_rounds} rounds of tool "
            "calls. Answer now from what you have."
        )


BUDGET_USED = (
    "Not run: this run has spent what it may on model calls. Answer now from what "
    "you have."
)

REPEATED_CALL = (
    "Not run: this run already made this call, with the same arguments, and its "
    "result is above. Make a different call, or answer from what you have."
)

STILL_REPEATING = (
    "Not run: this run keeps making calls it has already made. Answer now from what "
    "you have."
)

# What a cleared tool result reads as.
CLEARED = (
    "(The result of this {tool} call was cleared to make room. Call it again if you "
    "need it.)"
)

NOT_AN_ANSWER = (
    "That was not the answer asked for. Answer now in the form described above, and "
    "nothing else."
)

# What a reply with no tool call is told when the answer is a tool call.
NOT_CALLED = (
    "That was not the answer asked for. Give your answer now by calling {tool}."
)

# What a call to the answer tool is answered with when the reply makes other calls.
ANSWER_ALONE = (
    "Not taken: {tool} is called alone, in a reply of its own, once you have read the "
    "results of your other calls."
)

# What a call to the answer tool is answered with when `accept` finds no answer in it.
NOT_TAKEN = (
    "Not taken: that is not an answer. Call {tool} again with your whole answer."
)

# What a limit's refusal adds when the answer is a tool call.
ANSWER_BY = " Give it by calling {tool}."


class SendBack(Exception, Generic[Answer]):
    """Raised by `accept` for a reply that is an answer the service does not want to
    stop on yet: the model is told `why`, as the answer tool's result when the answer
    is a call, and the run goes on. `answer` is what the run ends with when nothing
    can be sent back any more."""

    def __init__(self, why: str, answer: Answer) -> None:
        super().__init__(why)
        self.why = why
        self.answer = answer


@dataclass
class LoopOutcome(Generic[Answer]):
    """How a run ended. `answer` is None when no reply was an answer the service
    accepted, even the one asked for once a limit was reached."""

    answer: Optional[Answer]
    model_calls: int = 0
    tool_rounds: int = 0
    tool_calls: int = 0
    sent_back: int = 0
    cost_usd: float = 0.0
    # A model call failed after an answer was already held: the run ended on that
    # answer instead of failing.
    ended_on_failure: bool = False
    # The limit that ended the run before the model chose to answer: `answer` is then
    # what it answered from what it had.
    ended_by: Optional[LoopLimit] = None
    # Calls not run because the run had made them already.
    repeated_calls: int = 0
    # Tool results cleared to make room.
    cleared_results: int = 0

    @property
    def partial(self) -> bool:
        """The run was ended by a limit, not by the model."""
        return self.ended_by is not None


@dataclass
class _Result:
    """A tool result the conversation holds: its variable, its tool, what its call
    asked (`_asks`), and the round it came in."""

    variable: str
    tool: str
    asks: str
    round: int
    cleared: bool = False


def _asks(call: ToolCall) -> str:
    """What a call asks for: its tool and its arguments, however they are spaced or
    ordered."""
    arguments = call.function.arguments or "{}"
    try:
        arguments = json.dumps(json.loads(arguments), sort_keys=True)
    except ValueError:
        pass
    return f"{call.function.name} {arguments}"


def _size(messages: list[OpenAIMessage], variables: dict[str, str]) -> int:
    """The conversation's size in characters: its messages and what fills them."""
    return sum(len(str(m.content or "")) for m in messages) + sum(
        len(text) for text in variables.values()
    )


class InternalAgentLoop(Generic[Answer]):
    def __init__(
        self,
        *,
        tools: InternalToolSet,
        ask: Callable[[list[OpenAIMessage], dict[str, str]], ModelTurn],
        accept: Callable[[str], Optional[Answer]],
        limits: LoopLimits = LoopLimits(),
        tracer: Optional[InternalTraceService] = None,
        parent: Optional[TraceSpanBuilder] = None,
        on_round: Callable[[int], None] = lambda number: None,
        answer_now: Optional[
            Callable[[list[OpenAIMessage], dict[str, str]], ModelTurn]
        ] = None,
        parallel_tools: int = 1,
        answer_tool: Optional[str] = None,
    ) -> None:
        self.tools = tools
        self.ask = ask
        self.accept = accept
        self.limits = limits
        # Where the TOOL spans go: under `parent`, beside the caller's LLM spans.
        self.tracer = tracer
        self.parent = parent
        # Told the number of each round of tool calls as it starts, from 1.
        self.on_round = on_round
        # How the model is asked for its answer once a limit is reached: with no tool
        # it may call. `ask` when None; a call the reply still makes is not run.
        self.answer_now = answer_now
        # How many read-only calls of one reply run at once. More than one only for
        # tools that share nothing one thread at a time must hold, such as a
        # database session.
        self.parallel_tools = parallel_tools
        # The tool of `tools` whose call is the answer; None when the answer is a reply
        # with no call.
        self.answer_tool = answer_tool
        if answer_tool is not None and answer_tool not in tools.tools:
            raise ValueError(f"There is no tool named {answer_tool} to answer with.")

    def run(
        self,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
    ) -> LoopOutcome[Answer]:
        """Run to an answer or a limit. `messages` and `variables` are added to as the
        run goes: afterwards they hold everything the model was last sent."""

        def kept(prefix: str, text: str) -> str:
            name = f"{prefix}_{len(variables)}"
            variables[name] = text
            return "{{ " + name + " }}"

        def answered(call: ToolCall, content: str) -> None:
            messages.append(
                OpenAIMessage(
                    role=MessageRole.TOOL,
                    content=kept("result", content),
                    tool_call_id=call.id,
                ),
            )

        outcome: LoopOutcome[Answer] = LoopOutcome(answer=None)
        corrections = 0
        nudges = 0
        # The calls run so far, by what they asked, and the results they left.
        made: Counter[str] = Counter()
        results: list[_Result] = []
        answer_tool = self.answer_tool
        for _ in range(self.limits.model_calls):
            answering = outcome.ended_by is not None
            ask = (self.answer_now or self.ask) if answering else self.ask
            outcome.cleared_results += self._clear(
                messages,
                variables,
                results,
                made,
                outcome.tool_rounds,
            )
            try:
                reply = ask(messages, variables)
            except Exception:
                # An answer that was sent back for more work is still an answer: a
                # model call that fails afterwards does not throw it away.
                if outcome.answer is None:
                    raise
                outcome.ended_on_failure = True
                return outcome
            outcome.model_calls += 1
            outcome.cost_usd += float(getattr(reply, "cost_usd", 0.0) or 0.0)
            cap = self.limits.max_cost_usd
            spent = cap is not None and outcome.cost_usd >= cap
            # Once a limit is reached, a reply is read as an answer whatever it calls.
            if answer_tool is None and (answering or not reply.tool_calls):
                try:
                    accepted = self.accept(reply.content)
                except SendBack as back:
                    outcome.answer = back.answer
                    if outcome.sent_back >= self.limits.send_backs:
                        return outcome
                    limit = outcome.ended_by or self._limit(outcome, spent)
                    if limit is not None:
                        # More work was wanted, and a limit is what stopped it.
                        outcome.ended_by = limit
                        return outcome
                    outcome.sent_back += 1
                    messages += [
                        OpenAIMessage(
                            role=MessageRole.AI,
                            content=kept("said", reply.content),
                        ),
                        OpenAIMessage(
                            role=MessageRole.USER,
                            content=kept("note", back.why),
                        ),
                    ]
                    continue
                if accepted is not None:
                    outcome.answer = accepted
                    return outcome
                # A reply that is not an answer keeps any answer sent back before it.
                if corrections >= self.limits.corrections:
                    return outcome
                corrections += 1
                messages += [
                    OpenAIMessage(
                        role=MessageRole.AI,
                        content=kept("said", reply.content),
                    ),
                    OpenAIMessage(role=MessageRole.USER, content=NOT_AN_ANSWER),
                ]
                continue
            if answer_tool is not None and not reply.tool_calls:
                # Words where the answer tool's call was asked for.
                if corrections >= self.limits.corrections:
                    return outcome
                corrections += 1
                messages += [
                    OpenAIMessage(
                        role=MessageRole.AI,
                        content=kept("said", reply.content),
                    ),
                    OpenAIMessage(
                        role=MessageRole.USER,
                        content=NOT_CALLED.format(tool=answer_tool),
                    ),
                ]
                continue
            messages.append(
                OpenAIMessage(
                    role=MessageRole.AI,
                    content=(
                        kept("said", reply.content) if reply.content.strip() else None
                    ),
                    tool_calls=[
                        ToolCall(
                            id=call.id,
                            type="function",
                            function=ToolCallFunction(
                                name=call.function.name,
                                arguments=arguments_json(call.function.arguments),
                            ),
                        )
                        for call in reply.tool_calls
                    ],
                ),
            )
            names = [call.function.name for call in reply.tool_calls]
            if answer_tool is not None and names == [answer_tool]:
                [call] = reply.tool_calls
                outcome.tool_calls += 1
                arguments = call.function.arguments or "{}"
                span = self._start(call)
                # The tool checks the arguments; `accept` reads the ones it takes.
                result = self.tools.call(answer_tool, arguments)
                accepted = None
                wanted: Optional[SendBack[Answer]] = None
                if not result.is_error:
                    try:
                        accepted = self.accept(arguments)
                    except SendBack as more:
                        wanted = more
                    if accepted is None and wanted is None:
                        result = InternalToolResult(
                            content=NOT_TAKEN.format(tool=answer_tool),
                            is_error=True,
                        )
                content = wanted.why if wanted is not None else result.content
                self._end(span, content, result.is_error)
                answered(call, content)
                if accepted is not None:
                    outcome.answer = accepted
                    return outcome
                if wanted is not None:
                    outcome.answer = wanted.answer
                    if outcome.sent_back >= self.limits.send_backs:
                        return outcome
                    limit = outcome.ended_by or self._limit(outcome, spent)
                    if limit is not None:
                        # More work was wanted, and a limit is what stopped it.
                        outcome.ended_by = limit
                        return outcome
                    outcome.sent_back += 1
                    continue
                # A refused answer keeps any answer sent back before it.
                if corrections >= self.limits.corrections:
                    return outcome
                corrections += 1
                continue
            if outcome.ended_by is not None:
                # Past a limit no call is run but the answer tool's, made alone.
                for call in reply.tool_calls:
                    outcome.tool_calls += 1
                    answered(call, self._refusal(outcome.ended_by))
                if corrections >= self.limits.corrections:
                    return outcome
                corrections += 1
                continue
            # Calls to the answer tool beside other calls are not taken.
            alone = {at for at, name in enumerate(names) if name == answer_tool}
            asks = [_asks(call) for call in reply.tool_calls]
            repeated = {
                at
                for at, call in enumerate(reply.tool_calls)
                if at not in alone
                and self._read_only(call)
                and (made[asks[at]] or asks[at] in asks[:at])
            }
            limit = self._limit(outcome, spent)
            if limit is None and repeated and nudges >= self.limits.repeat_nudges:
                limit = LoopLimit.REPEATED_CALLS
            if limit is not None:
                # No call of this reply is run: each one says why, and the model is
                # asked for its answer next.
                outcome.ended_by = limit
                for call in reply.tool_calls:
                    outcome.tool_calls += 1
                    answered(call, self._refusal(limit))
                continue
            outcome.tool_rounds += 1
            self.on_round(outcome.tool_rounds)
            if repeated:
                nudges += 1
                outcome.repeated_calls += len(repeated)
            ran = iter(
                self._call_all(
                    [
                        c
                        for at, c in enumerate(reply.tool_calls)
                        if at not in repeated and at not in alone
                    ],
                ),
            )
            # Every call of the reply is answered, in the order asked, before the
            # model is asked again: a model that is answered one call at a time
            # learns to ask for one at a time.
            for at, call in enumerate(reply.tool_calls):
                outcome.tool_calls += 1
                if at in alone:
                    result = InternalToolResult(
                        content=ANSWER_ALONE.format(tool=answer_tool),
                        is_error=True,
                    )
                elif at in repeated:
                    result = InternalToolResult(content=REPEATED_CALL, is_error=True)
                else:
                    result = next(ran)
                    made[asks[at]] += 1
                    # What the call spent on model calls of its own counts as the
                    # run's, against its budget.
                    outcome.cost_usd += result.cost_usd
                    outcome.model_calls += result.model_calls
                    outcome.tool_calls += result.tool_calls
                content = kept("result", result.content)
                messages.append(
                    OpenAIMessage(
                        role=MessageRole.TOOL,
                        content=content,
                        tool_call_id=call.id,
                    ),
                )
                if at not in repeated and at not in alone:
                    results.append(
                        _Result(
                            variable=content.strip("{} "),
                            tool=call.function.name,
                            asks=asks[at],
                            round=outcome.tool_rounds,
                        ),
                    )
        return outcome

    def _refusal(self, limit: LoopLimit) -> str:
        """What a call not run because of `limit` is answered with."""
        refused = {
            LoopLimit.BUDGET: BUDGET_USED,
            LoopLimit.TOOL_ROUNDS: self.limits.rounds_used,
            LoopLimit.REPEATED_CALLS: STILL_REPEATING,
        }[limit]
        if self.answer_tool is None:
            return refused
        return refused + ANSWER_BY.format(tool=self.answer_tool)

    def _limit(self, outcome: LoopOutcome[Answer], spent: bool) -> Optional[LoopLimit]:
        """The limit a run has reached, budget first."""
        if spent:
            return LoopLimit.BUDGET
        if outcome.tool_rounds >= self.limits.tool_rounds:
            return LoopLimit.TOOL_ROUNDS
        return None

    def _read_only(self, call: ToolCall) -> bool:
        tool = self.tools.tools.get(call.function.name)
        return tool is None or tool.read_only

    def _clear(
        self,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
        results: list[_Result],
        made: Counter[str],
        latest_round: int,
    ) -> int:
        """Once the conversation is past `clear_at_chars`, clears the oldest tool
        results, each to a line naming its tool, until it is down to half that. The
        first messages and the latest round's results, which the model has not read
        yet, are kept. A call whose result is cleared may be made again.

        Clearing changes the conversation from the first result cleared on, so a
        provider's prompt cache holds nothing past it: one sweep frees a good amount
        at once, and the next is far off."""
        most = self.limits.clear_at_chars
        if most is None:
            return 0
        size = _size(messages, variables)
        if size <= most:
            return 0
        cleared = 0
        for result in results:
            if size <= most // 2 or result.round >= latest_round:
                break
            text = variables[result.variable]
            note = CLEARED.format(tool=result.tool)
            if result.cleared or len(note) >= len(text):
                continue
            variables[result.variable] = note
            size -= len(text) - len(note)
            result.cleared = True
            made[result.asks] -= 1
            cleared += 1
        return cleared

    def _call_all(self, calls: Sequence[ToolCall]) -> list[InternalToolResult]:
        """Answer `calls` in the order asked. Read-only calls next to one another run
        beside each other, up to `parallel_tools` at once; any other call runs alone,
        after the calls before it and before those after it."""
        results: list[InternalToolResult] = []
        group: list[ToolCall] = []

        def run_group() -> None:
            # Started here, in the order asked, so the trace lists them in that order.
            spans = [self._start(call) for call in group]
            if len(group) < 2 or self.parallel_tools < 2:
                results.extend(map(self._finish, group, spans))
            else:
                with ThreadPoolExecutor(
                    max_workers=min(len(group), self.parallel_tools),
                ) as pool:
                    results.extend(pool.map(self._finish, group, spans))
            group.clear()

        for call in calls:
            if not self._read_only(call):
                run_group()
            group.append(call)
            if not self._read_only(call):
                run_group()
        run_group()
        return results

    def _start(self, call: ToolCall) -> Optional[TraceSpanBuilder]:
        """The TOOL span of one call, when the run is recorded."""
        tracer, parent = self.tracer, self.parent
        if tracer is None or parent is None:
            return None
        span = tracer.start_tool_span(parent, call.function.name)
        span.set_attribute(TOOL_CALL_ID, call.id)
        tracer.set_tool_input(span, call.function.arguments or "{}")
        return span

    def _finish(
        self,
        call: ToolCall,
        span: Optional[TraceSpanBuilder],
    ) -> InternalToolResult:
        """Answer one call, recorded on `span` when there is one."""
        if span is not None:
            # Timed from when the call runs, not from when its reply was read.
            span.start_time = datetime.now(timezone.utc)
        token = _TOOL_SPAN.set(span)
        try:
            result = self.tools.call(
                call.function.name,
                call.function.arguments or "{}",
            )
        finally:
            _TOOL_SPAN.reset(token)
        self._end(span, result.content, result.is_error)
        return result

    def _end(
        self,
        span: Optional[TraceSpanBuilder],
        content: str,
        is_error: bool,
    ) -> None:
        """End a call's span, when there is one, with what the call was answered."""
        tracer = self.tracer
        if span is None or tracer is None:
            return
        tracer.set_tool_output(span, content)
        if is_error:
            tracer.end_span_with_error(span, "tool error")
        else:
            tracer.end_span(span)
