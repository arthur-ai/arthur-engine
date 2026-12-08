"""A model that works in a loop with tools (`agent_tools`), for any service.

One run: the model is asked; when its reply calls tools, every call of the reply is
answered and the model is asked again with the results; when its reply calls none,
the reply is the answer. That is the loop a coding agent runs.

A service gives the loop three things and keeps everything else its own:

- `tools`: the `InternalToolSet` the model may call;
- `ask`: how one model call is made (which model, which prompt, how it is recorded);
- `accept`: what counts as an answer, turning the reply's text into the service's own
  result, or None when it is not one.

The loop owns what is the same for every service: the order of the messages, the caps,
what the model is told when a cap is reached or an answer does not fit, and a TOOL span
per tool call, written with the engine's own trace service, so a run reads in the trace
viewer as a coding agent's turn does: model call, tool calls, model call.

Messages are templates, as every prompt the engine runs is: text that comes from a
model or from a tool goes in as a variable, never as template text.
"""

from dataclasses import dataclass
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


class ModelTurn(Protocol):
    """One model reply: its text and the tool calls it made."""

    content: str
    tool_calls: Sequence[ToolCall]


@dataclass(frozen=True)
class LoopLimits:
    """The caps of one run. A round is every tool call of one model reply."""

    tool_rounds: int = 5
    # How many times a reply that is not an answer is sent back to be corrected.
    corrections: int = 1
    # How many times an answer is sent back because the service wants more work
    # first (`SendBack`), while rounds are left.
    send_backs: int = 1
    # What a run may spend on model calls before it is told to answer; None is no cap.
    max_cost_usd: Optional[float] = None

    @property
    def model_calls(self) -> int:
        """The most model calls a run makes: its rounds, its answer, and what is
        sent back."""
        return self.tool_rounds + 1 + self.corrections + self.send_backs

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


NOT_AN_ANSWER = (
    "That was not the answer asked for. Answer now in the form described above, and "
    "nothing else."
)


class SendBack(Exception, Generic[Answer]):
    """Raised by `accept` for a reply that is an answer the service does not want to
    stop on yet: the model is told `why` and the run goes on. `answer` is what the
    run ends with when nothing can be sent back any more."""

    def __init__(self, why: str, answer: Answer) -> None:
        super().__init__(why)
        self.why = why
        self.answer = answer


@dataclass
class LoopOutcome(Generic[Answer]):
    """How a run ended. `answer` is None when the caps were reached, or a correction
    was used up, without an accepted answer."""

    answer: Optional[Answer]
    model_calls: int = 0
    tool_rounds: int = 0
    tool_calls: int = 0
    sent_back: int = 0
    cost_usd: float = 0.0
    # A model call failed after an answer was already held: the run ended on that
    # answer instead of failing.
    ended_on_failure: bool = False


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

    def run(
        self,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
    ) -> LoopOutcome[Answer]:
        """Run to an answer or a cap. `messages` and `variables` are added to as the
        run goes: afterwards they hold everything the model was sent."""

        def kept(prefix: str, text: str) -> str:
            name = f"{prefix}_{len(variables)}"
            variables[name] = text
            return "{{ " + name + " }}"

        outcome: LoopOutcome[Answer] = LoopOutcome(answer=None)
        corrections = 0
        for _ in range(self.limits.model_calls):
            try:
                reply = self.ask(messages, variables)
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
            if not reply.tool_calls:
                try:
                    outcome.answer = self.accept(reply.content)
                except SendBack as back:
                    outcome.answer = back.answer
                    if (
                        outcome.sent_back < self.limits.send_backs
                        and outcome.tool_rounds < self.limits.tool_rounds
                        and not spent
                    ):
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
                    return outcome
                if outcome.answer is not None or corrections >= self.limits.corrections:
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
            allowed = outcome.tool_rounds < self.limits.tool_rounds and not spent
            if allowed:
                outcome.tool_rounds += 1
                self.on_round(outcome.tool_rounds)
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
            # Every call of the reply is answered, in the order asked, before the
            # model is asked again: a model that is answered one call at a time
            # learns to ask for one at a time.
            for call in reply.tool_calls:
                outcome.tool_calls += 1
                result = (
                    self._call(call)
                    if allowed
                    else InternalToolResult(
                        content=BUDGET_USED if spent else self.limits.rounds_used,
                        is_error=True,
                    )
                )
                messages.append(
                    OpenAIMessage(
                        role=MessageRole.TOOL,
                        content=kept("result", result.content),
                        tool_call_id=call.id,
                    ),
                )
        return outcome

    def _call(self, call: ToolCall) -> InternalToolResult:
        """Answer one tool call, recorded as a TOOL span."""
        arguments = call.function.arguments or "{}"
        tracer, parent = self.tracer, self.parent
        if tracer is None or parent is None:
            return self.tools.call(call.function.name, arguments)
        span = tracer.start_tool_span(parent, call.function.name)
        span.set_attribute(TOOL_CALL_ID, call.id)
        tracer.set_tool_input(span, arguments)
        result = self.tools.call(call.function.name, arguments)
        tracer.set_tool_output(span, result.content)
        if result.is_error:
            tracer.end_span_with_error(span, "tool error")
        else:
            tracer.end_span(span)
        return result
