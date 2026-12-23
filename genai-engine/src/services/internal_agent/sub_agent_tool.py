"""Sub-agents: a tool (`delegate`) with which a model in a loop hands one slice of its
reading to a sub-agent, a second loop that reads with tools of its own and reports back.

A sub-agent starts with a fresh conversation: the sub-agent's instructions and the task the
model wrote, nothing of the model's own conversation. It has a fixed set of read-only
tools, which never includes `delegate`, so a sub-agent cannot start sub-agents of its own.
Only its final text comes back, cut to a stated length, followed by a footer the
harness writes, not the sub-agent: what it read, how many calls it made, and whether a
limit stopped it.

`delegate` is read-only, so the sub-agents a reply asks for run beside one another, as
any read-only calls of one reply do. The harness caps them: so many per reply, so many
per run, and each sub-agent's rounds. What a sub-agent spends is returned with its
result (`InternalToolResult.cost_usd`), so the loop that called it adds it to its own
spend.

Each sub-agent's run is recorded as one AGENT span, named for the sub-agent, under the TOOL
span of the call that started it (`current_tool_span`); the sub-agent's model calls and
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
    RESULT_CHARS,
    InternalTool,
    InternalToolResult,
    InternalToolSet,
)
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)

DELEGATE = "delegate"

# What a delegate call past the caps, or one whose sub-agent failed, is answered with.
PER_RUN_USED = (
    "Not run: this run has started the {most} sub-agents it may. Read this slice "
    "yourself with the trace tools, or answer from what you have."
)
PER_REPLY_USED = (
    "Not run: at most {most} sub-agents start in one reply. Ask for this one in your "
    "next reply, if you still need it."
)
SUB_AGENT_FAILED = (
    "The sub-agent could not finish ({error}). Read this slice yourself with the trace "
    "tools, or answer from what you have."
)
NO_REPORT = (
    "The sub-agent gave no report. Read this slice yourself with the trace tools, or "
    "answer from what you have."
)
NO_TASK = "delegate needs a task: the goal, the slice to read and what to return."
CUT = "\n(The sub-agent's report was cut to {chars} characters.)"
# What ends the footer's list of trace ids when not all fit in the tool's result.
MORE_READ = " and {more} more not listed"


def description(per_reply: int, per_run: int) -> str:
    """What the model is told `delegate` is: when to use it and when not."""
    return (
        "Hand one slice of the traces to a sub-agent. A sub-agent is a separate reader with "
        "its own conversation and the trace tools only (agent_profile, "
        "traces_search, trace_read, tool_calls_search): it searches and reads the "
        "slice you give it and returns a short report, which is all you see of its "
        "work. Its reading does not fill your conversation, so sub-agents let you cover "
        "far more traces than you could read yourself, and several asked for in one "
        "reply read at the same time. It is worth it when the overview shows more "
        "traces than you can sample well alone, roughly more than 200: split the "
        "traces into slices that do not overlap, each a different search filter, "
        "such as the failed runs, the normal runs of the busiest tool, the runs of "
        "the other tools, and the slowest or longest runs. It is not worth it for a "
        "small set, a single look-up, or anything the overview already answers: a "
        "sub-agent costs several model calls, so reading yourself is cheaper and "
        "quicker there. A sub-agent does not see this conversation, so the task must "
        "say everything it needs: the goal, the slice (the filter and the time "
        "window to search), about how many traces to read, and what to return. "
        "Traces a sub-agent read count as read by you, and its result lists their ids. "
        f"At most {per_reply} sub-agents start in one reply, and {per_run} in this run."
    )


class Delegate(BaseModel):
    task: str = Field(
        description="The sub-agent's whole task: the goal, the slice of traces to read "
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
class SubAgentRun:
    """What one sub-agent did, as the harness counted it."""

    task: str
    read: list[str] = field(default_factory=list)
    model_calls: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    # The limit that ended it, when one did; "failed" when it raised.
    stopped_by: Optional[str] = None


class SubAgents:
    """The sub-agents of one run: the `delegate` tool, its caps, and what each sub-agent
    did (`runs`).

    `tools` makes each sub-agent's tool set, `read_ids` says which traces a set has read
    (for the footer and for the caller's evidence check), `messages` makes a sub-agent's
    first messages and their variables from its task, and `ask` makes one model call
    of a sub-agent: the messages, their variables, the span to record it under, and
    whether it may call no tool.
    `name` names each sub-agent's AGENT span, and `caller` is the name of the agent whose
    tool starts the sub-agents, recorded as that span's parent node."""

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
        self.name = name
        self.caller = caller
        self.tracer = tracer
        # One per sub-agent started, in the order started.
        self.runs: list[SubAgentRun] = []
        # Each sub-agent's tool set, in the same order.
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
        """Every trace any sub-agent has read."""
        with self._lock:
            return frozenset(i for run in self.runs for i in run.read)

    @property
    def cost_usd(self) -> float:
        with self._lock:
            return sum(run.cost_usd for run in self.runs)

    def run(self, given: Delegate) -> InternalToolResult:
        """Run one sub-agent on `given.task`; never raises."""
        task = given.task.strip()
        if not task:
            return InternalToolResult(content=NO_TASK, is_error=True)
        with self._lock:
            if len(self.runs) >= self.per_run:
                refused: Optional[str] = PER_RUN_USED.format(most=self.per_run)
            elif self._this_reply >= self.per_reply:
                refused = PER_REPLY_USED.format(most=self.per_reply)
            else:
                refused = None
                self._this_reply += 1
                sub_agent = SubAgentRun(task=task)
                tools = self.tools()
                self.runs.append(sub_agent)
                self.tool_sets.append(tools)
        if refused is not None:
            return InternalToolResult(content=refused, is_error=True)
        tracer = self.tracer
        parent = current_tool_span()
        span = self._start(tracer, parent, task) if tracer is not None else None
        # The sub-agent's calls are recorded under its AGENT span.
        under = span if span is not None else parent

        def ask(answer_only: bool) -> Callable[..., ModelTurn]:
            def asked(
                messages: list[OpenAIMessage],
                variables: dict[str, str],
                response_format: Optional[type[BaseModel]],
            ) -> ModelTurn:
                # A sub-agent's loop has no response format: it reports in words.
                reply = self.ask(messages, variables, under, answer_only)
                # Counted here, as each call returns, so a sub-agent that fails later
                # still reports what it spent.
                with self._lock:
                    sub_agent.model_calls += 1
                    sub_agent.cost_usd += float(getattr(reply, "cost_usd", 0.0) or 0.0)
                    # A reply asked for an answer is read as one whatever it calls.
                    if not answer_only:
                        sub_agent.tool_calls += len(reply.tool_calls)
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
            # The calls counted as each reply returned stand.
            tool_calls: Optional[int] = None
        else:
            report = outcome.answer
            stopped_by = outcome.ended_by.value if outcome.ended_by else None
            tool_calls = outcome.tool_calls
        with self._lock:
            sub_agent.read = sorted(self.read_ids(tools))
            if tool_calls is not None:
                sub_agent.tool_calls = tool_calls
            sub_agent.stopped_by = stopped_by
        if error is not None:
            content = SUB_AGENT_FAILED.format(error=error)
        elif report is None:
            content = NO_REPORT
        else:
            if len(report) > self.report_chars:
                note = CUT.format(chars=self.report_chars)
                report = report[: self.report_chars - len(note)] + note
            content = report
        if tracer is not None and span is not None:
            # The sub-agent's report as the tool returns it, without the harness's footer.
            tracer.set_tool_output(span, content)
            if report is None:
                tracer.end_span_with_error(span, error or "no report")
            else:
                tracer.end_span(span)
        return InternalToolResult(
            content=content
            + "\n\n"
            + self._footer(sub_agent, RESULT_CHARS - len(content) - 2),
            is_error=report is None,
            cost_usd=sub_agent.cost_usd,
            model_calls=sub_agent.model_calls,
            tool_calls=sub_agent.tool_calls,
        )

    def _start(
        self,
        tracer: InternalTraceService,
        parent: Optional[TraceSpanBuilder],
        task: str,
    ) -> Optional[TraceSpanBuilder]:
        """The AGENT span of one sub-agent's run, under the TOOL span of the call that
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

    def _footer(self, sub_agent: SubAgentRun, chars: int) -> str:
        """What the harness says of a sub-agent's run, apart from its report, in at
        most `chars` when it can be: the calling tool's result is cut at its end, so
        trace ids past what fits are counted, not listed, and the rest is kept."""
        ended = {
            None: "it finished by itself",
            "failed": "it failed",
        }.get(sub_agent.stopped_by, f"it stopped at a limit ({sub_agent.stopped_by})")

        def footer(read: str) -> str:
            return (
                f"(From the harness, not the sub-agent: {read}; it made "
                f"{sub_agent.model_calls} model calls and {sub_agent.tool_calls} tool "
                f"calls; {ended}.)"
            )

        if not sub_agent.read:
            return footer("it read no traces")
        listed = len(sub_agent.read)
        while True:
            more = len(sub_agent.read) - listed
            read = f"it read {len(sub_agent.read)} traces: " + ", ".join(
                sub_agent.read[:listed],
            )
            if more:
                read += MORE_READ.format(more=more)
            if listed == 0 or len(footer(read)) <= chars:
                return footer(read)
            # Drop roughly what is over, at least one id.
            over = len(footer(read)) - chars
            listed = max(0, listed - max(1, over // (len(sub_agent.read[0]) + 2)))
