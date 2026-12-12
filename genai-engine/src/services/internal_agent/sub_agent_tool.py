"""Helpers: a tool (`delegate`) with which a model in a loop hands one slice of its
reading to a helper, a second loop that reads with tools of its own and reports back.

A helper starts with a fresh conversation: the helper's instructions and the task the
model wrote, nothing of the model's own conversation. It has a fixed set of read-only
tools, which never includes `delegate`, so a helper cannot start helpers of its own.
Only its final text comes back, cut to a stated length, followed by a footer the
harness writes, not the helper: what it read, how many calls it made, and whether a
limit stopped it.

`delegate` is read-only, so the helpers a reply asks for run beside one another, as
any read-only calls of one reply do. The harness caps them: so many per reply, so many
per run, and each helper's rounds and spend. What a helper spends is returned with its
result (`InternalToolResult.cost_usd`), so the loop that called it adds it to its own
spend and its budget counts it.

Each helper's run is recorded as one AGENT span, named for the helper, under the TOOL
span of the call that started it (`current_tool_span`); the helper's model calls and
tool calls are recorded under that AGENT span.
"""

import threading
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from arthur_common.models.llm_model_providers import OpenAIMessage
from openinference.semconv.trace import SpanAttributes
from pydantic import BaseModel, Field

from services.internal_agent.internal_agent_loop import (
    InternalAgentLoop,
    LoopLimits,
    ModelTurn,
    current_tool_span,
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

DELEGATE = "delegate"

# What a delegate call past the caps, or one whose helper failed, is answered with.
PER_RUN_USED = (
    "Not run: this run has started the {most} helpers it may. Read this slice "
    "yourself with the trace tools, or answer from what you have."
)
PER_REPLY_USED = (
    "Not run: at most {most} helpers start in one reply. Ask for this one in your "
    "next reply, if you still need it."
)
NO_BUDGET = "Not run: what this run may spend is spent. Answer from what you have."
HELPER_FAILED = (
    "The helper could not finish ({error}). Read this slice yourself with the trace "
    "tools, or answer from what you have."
)
NO_REPORT = (
    "The helper gave no report. Read this slice yourself with the trace tools, or "
    "answer from what you have."
)
NO_TASK = "delegate needs a task: the goal, the slice to read and what to return."
CUT = "\n(The helper's report was cut to {chars} characters.)"


def description(per_reply: int, per_run: int) -> str:
    """What the model is told `delegate` is: when to use it and when not."""
    return (
        "Hand one slice of the traces to a helper. A helper is a separate reader with "
        "its own conversation and the trace tools only (agent_profile, "
        "traces_search, trace_read, tool_calls_search): it searches and reads the "
        "slice you give it and returns a short report, which is all you see of its "
        "work. Its reading does not fill your conversation, so helpers let you cover "
        "far more traces than you could read yourself, and several asked for in one "
        "reply read at the same time. It is worth it when the overview shows more "
        "traces than you can sample well alone, roughly more than 200: split the "
        "traces into slices that do not overlap, each a different search filter, "
        "such as the failed runs, the normal runs of the busiest tool, the runs of "
        "the other tools, and the slowest or longest runs. It is not worth it for a "
        "small set, a single look-up, or anything the overview already answers: a "
        "helper costs several model calls, so reading yourself is cheaper and "
        "quicker there. A helper does not see this conversation, so the task must "
        "say everything it needs: the goal, the slice (the filter and the time "
        "window to search), about how many traces to read, and what to return. "
        "Traces a helper read count as read by you, and its result lists their ids. "
        f"At most {per_reply} helpers start in one reply, and {per_run} in this run; "
        "what they spend counts toward your own limit."
    )


class Delegate(BaseModel):
    task: str = Field(
        description="The helper's whole task: the goal, the slice of traces to read "
        "(the filter and the time window), about how many to read, and what to "
        "return.",
    )


def delegate_tool(
    run: Callable[[Delegate], "str | InternalToolResult"],
    per_reply: int,
    per_run: int,
) -> InternalTool:
    """The `delegate` tool, answered by `run`."""
    return InternalTool(
        name=DELEGATE,
        description=description(per_reply, per_run),
        arguments=Delegate,
        run=run,
        read_only=True,
    )


@dataclass
class HelperRun:
    """What one helper did, as the harness counted it."""

    task: str
    read: list[str] = field(default_factory=list)
    model_calls: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    # The limit that ended it, when one did; "failed" when it raised.
    stopped_by: Optional[str] = None


class SubAgents:
    """The helpers of one run: the `delegate` tool, its caps, and what each helper
    did (`runs`).

    `tools` makes each helper's tool set, `read_ids` says which traces a set has read
    (for the footer and for the caller's evidence check), `messages` makes a helper's
    first messages and their variables from its task, and `ask` makes one model call
    of a helper: the messages, their variables, the span to record it under, and
    whether it may call no tool. `budget_left` is what the calling run may still spend,
    None for no cap: a helper stops when it is spent, or sooner at
    `limits.max_cost_usd` when the limits set one.
    `name` names each helper's AGENT span, and `caller` is the name of the agent whose
    tool starts the helpers, recorded as that span's parent node."""

    def __init__(
        self,
        *,
        tools: Callable[[], InternalToolSet],
        read_ids: Callable[[InternalToolSet], Iterable[str]],
        messages: Callable[[str], tuple[list[OpenAIMessage], dict[str, str]]],
        ask: Callable[
            [
                list[OpenAIMessage],
                dict[str, str],
                Optional[TraceSpanBuilder],
                bool,
            ],
            ModelTurn,
        ],
        limits: LoopLimits,
        per_reply: int,
        per_run: int,
        report_chars: int,
        budget_left: Callable[[], Optional[float]] = lambda: None,
        name: str,
        caller: Optional[str] = None,
        tracer: Optional[InternalTraceService] = None,
    ) -> None:
        self.tools = tools
        self.read_ids = read_ids
        self.messages = messages
        self.ask = ask
        self.limits = limits
        self.per_reply = per_reply
        self.per_run = per_run
        self.report_chars = report_chars
        self.budget_left = budget_left
        self.name = name
        self.caller = caller
        self.tracer = tracer
        # One per helper started, in the order started.
        self.runs: list[HelperRun] = []
        # Each helper's tool set, in the same order.
        self.tool_sets: list[InternalToolSet] = []
        self._this_reply = 0
        self._lock = threading.Lock()

    def tool(self) -> InternalTool:
        return delegate_tool(self.run, self.per_reply, self.per_run)

    def new_reply(self) -> None:
        """Called as each round of tool calls starts: the per-reply count restarts."""
        with self._lock:
            self._this_reply = 0

    @property
    def read(self) -> frozenset[str]:
        """Every trace any helper has read."""
        with self._lock:
            return frozenset(i for run in self.runs for i in run.read)

    @property
    def cost_usd(self) -> float:
        with self._lock:
            return sum(run.cost_usd for run in self.runs)

    def run(self, given: Delegate) -> InternalToolResult:
        """Run one helper on `given.task`; never raises."""
        task = given.task.strip()
        if not task:
            return InternalToolResult(content=NO_TASK, is_error=True)
        left = self.budget_left()
        with self._lock:
            if len(self.runs) >= self.per_run:
                refused: Optional[str] = PER_RUN_USED.format(most=self.per_run)
            elif self._this_reply >= self.per_reply:
                refused = PER_REPLY_USED.format(most=self.per_reply)
            elif left is not None and left <= 0:
                refused = NO_BUDGET
            else:
                refused = None
                self._this_reply += 1
                helper = HelperRun(task=task)
                tools = self.tools()
                self.runs.append(helper)
                self.tool_sets.append(tools)
        if refused is not None:
            return InternalToolResult(content=refused, is_error=True)
        cap = self.limits.max_cost_usd
        if left is not None:
            cap = left if cap is None else min(cap, left)
        tracer = self.tracer
        parent = current_tool_span()
        span = self._start(tracer, parent, task) if tracer is not None else None
        # The helper's calls are recorded under its AGENT span.
        under = span if span is not None else parent

        def ask(answer_only: bool) -> Callable[..., ModelTurn]:
            def asked(
                messages: list[OpenAIMessage],
                variables: dict[str, str],
            ) -> ModelTurn:
                reply = self.ask(messages, variables, under, answer_only)
                # Counted here, as each call returns, so a helper that fails later
                # still reports what it spent.
                with self._lock:
                    helper.model_calls += 1
                    helper.cost_usd += float(getattr(reply, "cost_usd", 0.0) or 0.0)
                return reply

            return asked

        loop: InternalAgentLoop[str] = InternalAgentLoop(
            tools=tools,
            ask=ask(False),
            accept=lambda text: text.strip() or None,
            limits=LoopLimits(
                tool_rounds=self.limits.tool_rounds,
                corrections=self.limits.corrections,
                send_backs=self.limits.send_backs,
                max_cost_usd=cap,
                repeat_nudges=self.limits.repeat_nudges,
                clear_at_chars=self.limits.clear_at_chars,
            ),
            tracer=tracer if span is not None else None,
            parent=span,
            answer_now=ask(True),
        )
        messages, variables = self.messages(task)
        report: Optional[str] = None
        error: Optional[str] = None
        try:
            outcome = loop.run(messages, variables)
        except Exception as e:
            error = type(e).__name__
            stopped_by: Optional[str] = "failed"
            tool_calls = 0
        else:
            report = outcome.answer
            stopped_by = outcome.ended_by.value if outcome.ended_by else None
            tool_calls = outcome.tool_calls
        with self._lock:
            helper.read = sorted(self.read_ids(tools))
            helper.tool_calls = tool_calls
            helper.stopped_by = stopped_by
        if error is not None:
            content = HELPER_FAILED.format(error=error)
        elif report is None:
            content = NO_REPORT
        else:
            if len(report) > self.report_chars:
                note = CUT.format(chars=self.report_chars)
                report = report[: self.report_chars - len(note)] + note
            content = report
        if tracer is not None and span is not None:
            # The helper's report as the tool returns it, without the harness's footer.
            tracer.set_tool_output(span, content)
            if report is None:
                tracer.end_span_with_error(span, error or "no report")
            else:
                tracer.end_span(span)
        return InternalToolResult(
            content=content + "\n\n" + self._footer(helper),
            is_error=report is None,
            cost_usd=helper.cost_usd,
            model_calls=helper.model_calls,
            tool_calls=helper.tool_calls,
        )

    def _start(
        self,
        tracer: InternalTraceService,
        parent: Optional[TraceSpanBuilder],
        task: str,
    ) -> Optional[TraceSpanBuilder]:
        """The AGENT span of one helper's run, under the TOOL span of the call that
        started it; none when that call is not recorded."""
        if parent is None:
            return None
        span = tracer.start_agent_span(
            name=self.name,
            agent_name=self.name,
            parent=parent,
        )
        tracer.set_tool_input(span, task)
        span.set_attribute(SpanAttributes.GRAPH_NODE_ID, self.name)
        if self.caller is not None:
            span.set_attribute(SpanAttributes.GRAPH_NODE_PARENT_ID, self.caller)
        return span

    def _footer(self, helper: HelperRun) -> str:
        """What the harness says of a helper's run, apart from its report."""
        read = (
            f"it read {len(helper.read)} traces: {', '.join(helper.read)}"
            if helper.read
            else "it read no traces"
        )
        ended = {
            None: "it finished by itself",
            "failed": "it failed",
        }.get(helper.stopped_by, f"it stopped at a limit ({helper.stopped_by})")
        return (
            f"(From the harness, not the helper: {read}; it made "
            f"{helper.model_calls} model calls and {helper.tool_calls} tool calls; "
            f"{ended}.)"
        )
