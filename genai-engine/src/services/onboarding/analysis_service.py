"""The onboarding analysis: the trace analysis behind onboarding, run in the engine.

It reads the agent task's recent traces in-process, once, and hands one result back:

1. Read the window (the last 30 days unless the request says otherwise; a wider one when
   that held no traces): the trace list for the totals, and the light span rows of the
   newest traces for the tallies, the span names and the span profile (`ThreeStepRead`).
2. Below `min_traces` traces, end `insufficient_traces`, still with the totals and the
   span names seen, so transforms can be built.
3. Recommendations, as three saved prompts of the Arthur system task on the default
   model (`_three_step`): `onboarding_understand` over an outline of a few traces
   (`outline`), `onboarding_understand_more` over more of them only when the first
   answer is not sure, then `onboarding_recommendation`, a strength and a sentence for
   each catalog item and organization policy.
   With no default model there are no findings, only a skipped `analysis_needs_model`;
   when a required call fails, only a skipped `analysis_could_not_run`. No rule stands
   in for the model.

Every trace read counts and is analysed, GUARDRAIL spans included. A validate call made
without a traceparent opens a trace of its own whose only spans are GUARDRAIL ones: a
validate-only agent has real traces to analyse, though no tool or retrieval spans.

A run is recorded as one trace in the Arthur system task, as the chatbot records a turn:
an AGENT root span for the whole analysis, a CHAIN span per step and an LLM span per
prompt run under the step that made it, written once when the analysis ends.

`OnboardingAnalysisService.stream` runs it in a worker thread and streams its progress
lines, its heartbeats and its result as server-sent events. The ML engine's job relays
them to the Platform: the lines are what the wizard shows.
"""

import asyncio
import copy
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Iterator, Mapping, Optional, Protocol

import anyio
import litellm
from arthur_common.models.common_schemas import (
    PaginationParameters,
    VariableTemplateValue,
)
from arthur_common.models.enums import PaginationSortMethod
from arthur_common.models.llm_model_providers import (
    LLMConfigSettings,
    LLMTool,
    MessageRole,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from arthur_common.models.request_schemas import TraceQueryRequest
from fastapi import HTTPException
from openinference.semconv.trace import SpanAttributes
from pydantic import BaseModel
from sqlalchemy.orm import Session

from clients.llm.llm_client import LLMClient
from db_models.telemetry_models import DatabaseTraceMetadata
from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.metrics_repository import MetricRepository
from repositories.model_provider_repository import ModelProviderRepository
from repositories.span_repository import SpanRepository
from repositories.tasks_metrics_repository import TasksMetricsRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.internal_schemas import Span, Task
from schemas.onboarding_schemas import (
    AnalysisWindow,
    Finding,
    OnboardingAnalysisEventType,
    OnboardingAnalysisRequest,
    OnboardingAnalysisResult,
    OnboardingErrorEvent,
    OnboardingHeartbeatEvent,
    OnboardingOutcome,
    OnboardingProgressEvent,
    OnboardingReport,
    SampleSummary,
    SkippedInsight,
)
from schemas.request_schemas import PromptCompletionRequest
from schemas.response_schemas import SpanListResponse, TraceListResponse
from services.internal_agent.internal_agent_loop import InternalAgentLoop, SendBack
from services.onboarding.analysis_conversation import (
    CONVERSATION_NAME,
    RECOMMEND_TURN,
    UNDERSTAND_MORE_TURN,
    UNDERSTAND_TURN,
    Conversation,
)
from services.onboarding.analysis_explore import (
    EXPLORE_ATTEMPTS,
    EXPLORE_LIMITS,
    EXPLORE_NAME,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    STILL_OPEN,
    STILL_UNSURE,
    answer_of,
)
from services.onboarding.analysis_tools import TraceExplorer
from services.onboarding.outline import (
    CATALOG_TEXT,
    NO_FURTHER_TRACES,
    NOT_ENOUGH_ACTIVITY,
)
from services.onboarding.outline import Declared as OutlineDeclared
from services.onboarding.outline import (
    already_in_place_text,
    can_block_text,
    choose,
    counts_text,
    fit_outlines,
    more_to_show,
    nothing_to_show,
    parse_recommendation,
    parse_understanding,
    read_declared,
    recommend_blanks,
    understand_blanks,
    understand_more_blanks,
)
from services.onboarding.read import read_whole_traces
from services.onboarding.report import (
    MAX_POLICIES_OFFERED,
    MODEL_KEYS,
    NOT_ENOUGH_ACTIVITY_SKIPPED,
    ThreeStepRead,
    catalog_findings,
    coverage_notes,
    lookup_caps,
    lookup_tools,
    mark_relied_on,
    read_line,
    session_verdict,
    span_gaps,
    three_step_checked,
    understanding_summary,
)
from services.onboarding.result import (
    COULD_NOT_RUN_REASON,
    NEEDS_MODEL_REASON,
    PLAN_LINE,
    Policy,
    PolicyRule,
    enabled_rule_keys,
    policies_text,
)
from services.prompt.chat_completion_service import (
    ChatCompletionService,
    CompletionParamsHook,
)
from services.prompt.prompt_caching import (
    apply_conversation_caching,
    system_prompt_cache_key,
)
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)
from services.trace.tree_building_service import TreeBuildingService
from utils.constants import ARTHUR_SYSTEM_TASK_ID, SYSTEM_ORG_ID
from utils.sse_events import format_sse

UNDERSTAND_PROMPT = "onboarding_understand"
UNDERSTAND_MORE_PROMPT = "onboarding_understand_more"
RECOMMENDATION_PROMPT = "onboarding_recommendation"
# The name of the analysis's root span and agent in the system task.
ANALYSIS_NAME = "onboarding_analysis"
# The root span's status message when the caller stopped listening.
CALLER_DISCONNECTED = "caller disconnected"

# What the engine logs about a run, apart from the lines the job is told.
engine_logger = logging.getLogger(__name__)

# The wizard shows the newest line the job logged, and the Platform times out an
# analysis whose job goes quiet, so the analysis says something at least this often
# while it works: a line per page read, before and after each step, and a heartbeat
# while one call or page runs long.
HEARTBEAT_SECONDS = 8.0
# Said before the few traces picked are read in full, and the few more for the follow-up.
OUTLINE_LINE = "Reading a few of them in full to work out what your agent does."
MORE_LINE = "Reading a few more in full to be sure what your agent does."

FIRST_BACKOFF_SECONDS = 3.0
# A required call is retried once.
REQUIRED_ATTEMPTS = 2
# Prompt calls in flight at once, across every analysis in this process. Each holds a
# database connection while the model runs, from a pool of 20.
MAX_MODEL_CALLS_ENV = "ONBOARDING_MAX_MODEL_CALLS"
# At least one: with none, every call would wait forever.
_MODEL_CALLS = threading.BoundedSemaphore(
    max(1, int(os.environ.get(MAX_MODEL_CALLS_ENV) or 3)),
)
# Client errors that a retry can get past, and a prompt too long for the model's window,
# which the completions route answers 413 and the analysis has always retried.
_RETRYABLE_CLIENT_ERRORS = {408, 413, 429}


def heartbeat_line(line: str, seconds: float) -> str:
    """`line` again, marked as the job still on it after `seconds`: never the same text
    twice, and the wizard strips the mark to keep showing the line it has."""
    minutes, secs = divmod(int(seconds), 60)
    return f"{line} (still working, {minutes}:{secs:02d})"


class Progress:
    """The job's progress lines, and the heartbeat that keeps a long wait from going
    silent. A line equal to the last one said is not said again, and a heartbeat repeats
    the last line with how long the job has been on it, so no line logged is the same as
    the one before it. Lines from any thread go through `logger`, at info; a heartbeat
    is marked `heartbeat` on its record."""

    def __init__(
        self,
        logger: logging.Logger,
        every: float = HEARTBEAT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.logger = logger
        self.every = every
        self.clock = clock
        self.last = clock()
        # (seconds since the analysis started, line): for the measurement report.
        self.lines: list[tuple[float, str]] = []
        self._started = self.last
        # The last line said and when: what a heartbeat repeats.
        self._said: str | None = None
        self._said_at = self.last
        self._beat_line: str | None = None
        self._lock = threading.Lock()

    def say(self, line: str) -> None:
        with self._lock:
            # Each page read says how far the read is, and several pages can fall in
            # the same words: the line is already showing.
            if line == self._said:
                return
            self.last = self._said_at = self.clock()
            self._said = line
            self.lines.append((round(self.last - self._started, 1), line))
            # Logged under the lock, as the heartbeat is: the log, whose last line the
            # wizard shows, keeps the order the lines were said in.
            self.logger.info(line)

    def _beat(self) -> None:
        with self._lock:
            if self._said is None or self.clock() - self.last < self.every:
                return
            line = heartbeat_line(self._said, self.clock() - self._said_at)
            # Under a second after the last heartbeat it reads the same: nothing new.
            if line == self._beat_line:
                return
            self.last = self.clock()
            self._beat_line = line
            self.logger.info(line, extra={"heartbeat": True})

    @contextmanager
    def waiting(self) -> Iterator[None]:
        """While the block runs, logs a heartbeat each time `every` seconds pass
        without a line."""
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(min(1.0, self.every)):
                self._beat()

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()


class PromptCompletion(BaseModel):
    content: str
    cost_usd: float
    input_tokens: int = 0
    output_tokens: int = 0
    # The tool calls the model made instead of, or beside, answering.
    tool_calls: list[ToolCall] = []


class DefaultModel(BaseModel):
    """The default model provider, which runs the saved prompts."""

    provider: str
    model_name: str


class PromptRejected(Exception):
    """The call was refused (as the completions route answers a 4xx other than a
    timeout, a rate limit or a prompt too long): the same call would be refused again.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class CallFailed(Exception):
    """A required prompt call that failed after its retry, was refused, or whose reply
    was not what the prompt asks for."""


class AnalysisCancelled(BaseException):
    """The caller stopped listening: the analysis stops at the next step or call.

    A BaseException, like asyncio's CancelledError, so that the steps that go on past a
    failed call (the follow-up's `except Exception`) do not go on past this."""


class AnalysisEngine(Protocol):
    """What the analysis reads and runs: the agent task's traces through the addresses
    `read` takes, the default model, the task's rules, and the saved prompts."""

    # The span the next prompt run is recorded under.
    parent: Optional[TraceSpanBuilder]

    def get(self, path: str, params: Mapping[str, Any]) -> Any: ...

    def default_model(self) -> Optional[DefaultModel]: ...

    def task_rules(self, task_id: Optional[str]) -> list[dict[str, Any]]: ...

    def run_prompt_variables(
        self,
        prompt_name: str,
        variables: Mapping[str, str],
    ) -> PromptCompletion: ...

    def run_conversation(
        self,
        prompt_name: str,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
    ) -> PromptCompletion: ...

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
    ) -> PromptCompletion: ...


class Calls:
    """Runs required prompt calls and counts them; safe to share between threads."""

    def __init__(
        self,
        engine: AnalysisEngine,
        check: Callable[[], None] = lambda: None,
        attempts: int = REQUIRED_ATTEMPTS,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.engine = engine
        # Raises AnalysisCancelled when the caller is gone: no call is started then.
        self.check = check
        self.attempts = attempts
        # Waits out a retry's backoff; time.sleep, looked up when needed, by default.
        self.sleep = sleep
        self.calls = 0
        self.cost_usd = 0.0
        self.input_tokens = 0
        self.output_tokens = 0
        self._lock = threading.Lock()

    def counts(self) -> dict[str, Any]:
        """What the calls so far cost, for a step's record."""
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost_usd, 4),
        }

    def run(
        self,
        prompt: str,
        variables: Mapping[str, str],
        messages: Optional[list[OpenAIMessage]] = None,
        tools: Optional[list[LLMTool]] = None,
    ) -> PromptCompletion:
        """Run a saved prompt, or with `messages` one turn of a conversation that
        takes the prompt's model and answer format, or with `tools` one model call of
        a tool loop."""
        for attempt in range(self.attempts):
            self.check()
            try:
                with _MODEL_CALLS:
                    if messages is None:
                        completion = self.engine.run_prompt_variables(
                            prompt,
                            variables,
                        )
                    elif tools is None:
                        completion = self.engine.run_conversation(
                            prompt,
                            messages,
                            variables,
                        )
                    else:
                        completion = self.engine.run_tools(messages, variables, tools)
            except PromptRejected as e:
                raise CallFailed(f"{prompt} refused ({e})") from None
            except Exception as e:
                if attempt == self.attempts - 1:
                    raise CallFailed(f"{prompt} failed ({type(e).__name__})") from None
                (self.sleep or time.sleep)(FIRST_BACKOFF_SECONDS * 2**attempt)
            else:
                with self._lock:
                    self.calls += 1
                    self.cost_usd += completion.cost_usd
                    self.input_tokens += completion.input_tokens
                    self.output_tokens += completion.output_tokens
                return completion
        raise CallFailed(prompt)


def _spent(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """What the calls between two `Calls.counts()` cost."""
    return {
        k: round(after[k] - before[k], 4) if k == "cost_usd" else after[k] - before[k]
        for k in after
    }


class OnboardingAnalysis:
    """One run of the analysis of one task, recorded in `tracer` when there is one."""

    def __init__(
        self,
        engine: AnalysisEngine,
        task_id: Optional[str],
        logger: logging.Logger,
        tracer: Optional[InternalTraceService] = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        cancelled: Optional[threading.Event] = None,
    ) -> None:
        self.engine = engine
        self.task_id = task_id
        # The job's logger: what it is told goes to the Platform, and the wizard shows
        # the newest line.
        self.logger = logger
        self.tracer = tracer
        self.now = now
        self.cancelled = cancelled or threading.Event()
        self._calls: Optional[Calls] = None
        self._root: Optional[TraceSpanBuilder] = None

    def _check(self) -> None:
        if self.cancelled.is_set():
            raise AnalysisCancelled()

    def run(self, request: OnboardingAnalysisRequest) -> OnboardingAnalysisResult:
        """Run the analysis, recorded as one trace written once it ends, however it
        ends. Counts and verdicts only on the root span: nothing read from the traces.
        """
        tracer = self.tracer
        if tracer is not None:
            self._root = tracer.start_agent_span(
                name=ANALYSIS_NAME,
                agent_name=ANALYSIS_NAME,
                session_id=request.session_id,
            )
            tracer.set_input_json(
                self._root,
                {
                    "agent_task_id": self.task_id,
                    "connector_id": request.connector_id,
                    "sample_size": request.sample_size,
                },
            )
        result: Optional[OnboardingAnalysisResult] = None
        try:
            result = self._analyse(request)
            return result
        except BaseException as e:
            if tracer is not None and self._root is not None:
                tracer.end_span_with_error(
                    self._root,
                    (
                        CALLER_DISCONNECTED
                        if isinstance(e, AnalysisCancelled)
                        else type(e).__name__
                    ),
                )
            raise
        finally:
            if tracer is not None and self._root is not None:
                tracer.set_output_json(self._root, self._session_output(result))
                if self._root.end_time is None:
                    tracer.end_span(self._root)
                tracer.flush()

    def _session_output(
        self,
        result: Optional[OnboardingAnalysisResult],
    ) -> dict[str, Any]:
        report = result.report if result else None
        return {
            "outcome": result.outcome.value if result else "failed",
            "traces_read": report.totals.traces if report else 0,
            "findings": {
                f.kind: verdict
                for f in (report.findings if report else [])
                if (verdict := session_verdict(f)) is not None
            },
            "skipped": [
                f"{s.kind}: {s.reason}" for s in (report.skipped if report else [])
            ],
            "llm_calls": self._calls.calls if self._calls else 0,
            "cost_usd": round(self._calls.cost_usd if self._calls else 0.0, 4),
            **getattr(self, "_explored", {}),
            **getattr(self, "_steps", {}),
        }

    @contextmanager
    def _step(self, name: str) -> Iterator[dict[str, Any]]:
        """One step, recorded as a CHAIN span with the counts the caller adds; a prompt
        run inside it is recorded under it. The caller being gone stops the analysis
        here."""
        self._check()
        counts: dict[str, Any] = {}
        tracer, root = self.tracer, self._root
        if tracer is None or root is None:
            yield counts
            return
        if getattr(self, "_flat", False):
            # The tool loop's run is one agent turn: its model calls and tool calls
            # sit directly under the root, and what the steps before them counted is
            # on the root itself.
            self._steps[name] = counts
            yield counts
            return
        span = tracer.start_chain_span(root, name)
        self.engine.parent = span
        try:
            yield counts
        except BaseException as e:
            tracer.set_output_json(span, counts)
            tracer.end_span_with_error(span, type(e).__name__)
            raise
        else:
            tracer.set_output_json(span, counts)
            tracer.end_span(span)
        finally:
            self.engine.parent = root

    def _analyse(self, request: OnboardingAnalysisRequest) -> OnboardingAnalysisResult:
        """Every number the result carries comes from one read of the task's traces
        (`ThreeStepRead`)."""
        start, end = request.window(self.now())
        self._flat, self._steps = request.explore, {}
        progress = self._progress = Progress(self.logger)
        progress.say(PLAN_LINE)
        with progress.waiting(), self._step("read") as step:
            read = ThreeStepRead.of(
                self.engine.get,
                self.task_id,
                start,
                end,
                request.eval_paths,
            )
            step["traces"] = read.totals.traces
            step["analysed"] = len(read.traces)
            step["spans"] = len(read.rows)
            step["tool_sets"] = len(read.tallies.tool_sets)
            step["window_days"] = round((end - read.start).total_seconds() / 86400)
        # A wider window than asked when the one asked for held no traces.
        window = AnalysisWindow(start=read.start, end=end)
        progress.say(
            read_line(
                read.totals,
                round((end - read.start).total_seconds() / 86400),
                len(read.traces),
            ),
        )
        if read.totals.traces < request.min_traces:
            return OnboardingAnalysisResult(
                outcome=OnboardingOutcome.INSUFFICIENT_TRACES,
                report=OnboardingReport(
                    window=window,
                    totals=read.totals,
                    calls_validate=read.calls_validate,
                    span_names=read.span_names,
                    spans=read.spans,
                ),
            )
        findings, skipped, declared = self._three_step(request, read)
        progress.say("Done.")
        return OnboardingAnalysisResult(
            # Traces, but nothing in them to tell what the agent does.
            outcome=(
                OnboardingOutcome.INSUFFICIENT_TRACES
                if NOT_ENOUGH_ACTIVITY_SKIPPED in skipped
                else OnboardingOutcome.COMPLETED
            ),
            report=OnboardingReport(
                window=window,
                totals=read.totals,
                sample=SampleSummary(traces=len(read.traces)),
                calls_validate=read.calls_validate,
                span_names=read.span_names,
                spans=read.spans,
                lookup_tools=lookup_tools(
                    read.spans,
                    read.span_tools,
                    declared.tool_descriptions,
                ),
                findings=findings,
                skipped=skipped,
            ),
        )

    def _three_step(
        self,
        request: OnboardingAnalysisRequest,
        read: ThreeStepRead,
    ) -> tuple[list[Finding], list[SkippedInsight], OutlineDeclared]:
        """The recommendations as three saved prompts, over what `read` holds:

        - outline: a few of the traces read, picked (`choose`) and read whole;
        - understand: what the agent does, in four plain sentences, and whether the
          model is sure;
        - understand_more: only when it is not, and traces not shown yet add a tool,
          an error, an agent path or an entry point: at most twenty of them, with a
          recap of the first input and the first answer; its answer replaces the
          first, sure or not. Not sure with no such trace left: no call, and
          NO_FURTHER_TRACES is recorded on the understand step and leads the profile;
        - recommend: a strength and a sentence for each catalog item and policy.

        The profile's detail is the model's sentences. No default model: no findings,
        only `analysis_needs_model`. A required call that fails: no findings, only
        `analysis_could_not_run`."""
        client = self.engine
        declared = OutlineDeclared()
        needs_model = [
            SkippedInsight(kind="analysis_needs_model", reason=NEEDS_MODEL_REASON),
        ]
        could_not_run = [
            SkippedInsight(kind="analysis_could_not_run", reason=COULD_NOT_RUN_REASON),
        ]
        try:
            default_model = client.default_model()
        except Exception as e:
            self.logger.warning(
                f"Could not read the default model ({type(e).__name__}). "
                + COULD_NOT_RUN_REASON,
            )
            return [], could_not_run, declared
        if default_model is None:
            self.logger.info(NEEDS_MODEL_REASON)
            return [], needs_model, declared

        calls = self._calls = Calls(
            client,
            self._check,
            attempts=EXPLORE_ATTEMPTS if request.explore else REQUIRED_ATTEMPTS,
        )
        # One conversation instead of three prompts: the turns kept so far.
        talk = Conversation() if request.conversation else None
        progress = getattr(self, "_progress", None) or Progress(self.logger)
        policies = list(request.policies)[:MAX_POLICIES_OFFERED]
        aliases = [p.alias for p in policies]
        get = client.get
        tallies = read.tallies
        try:
            progress.say(OUTLINE_LINE)
            with self._step("outline") as step, progress.waiting():
                try:
                    chosen = choose(tallies)
                    picked = [trace_id for trace_id, _ in chosen]
                    whole = list(read_whole_traces(get, picked).values())
                except Exception as e:
                    raise CallFailed(f"reading the traces failed ({type(e).__name__})")
                declared = read_declared(whole)
                read.add_model_calls(whole)
                blanks = understand_blanks(
                    tallies,
                    declared,
                    whole,
                    [why for _, why in chosen],
                )
                step["outlined"] = len(whole)
                step["chars"] = sum(len(v) for v in blanks.values())
                empty = step["nothing_to_show"] = nothing_to_show(
                    tallies,
                    declared,
                    whole,
                )
            if empty:
                # No model is asked about an agent no one could describe.
                self.logger.info(NOT_ENOUGH_ACTIVITY)
                return [], [NOT_ENOUGH_ACTIVITY_SKIPPED], declared
            progress.say("Working out what your agent does.")
            if request.explore:
                understanding, checked, rules = self._explore(
                    read,
                    calls,
                    progress,
                    blanks,
                    dict(zip(picked, whole)),
                    dict(chosen),
                    policies,
                    aliases,
                )
                return (
                    self._findings(read, understanding, False, checked, rules),
                    [
                        SkippedInsight(kind=key, reason="analysis_could_not_run")
                        for key in checked.missing
                    ],
                    declared,
                )
            with self._step("understand") as step, progress.waiting():
                before = calls.counts()
                if talk is None:
                    content = calls.run(UNDERSTAND_PROMPT, blanks).content
                else:
                    messages, variables = talk.asking(UNDERSTAND_TURN, blanks)
                    content = calls.run(UNDERSTAND_PROMPT, variables, messages).content
                    talk.keep(UNDERSTAND_TURN, blanks, content)
                step.update(_spent(before, calls.counts()))
                understanding = parse_understanding(content)
                if understanding is None:
                    raise CallFailed(
                        f"{UNDERSTAND_PROMPT} reply was not an understanding",
                    )
                step["sure"] = understanding["sure"]
                # The traces the first input showed; the budget may have left some out.
                shown = len(fit_outlines(whole, reasons=[why for _, why in chosen]))
                # The follow-up runs only when not sure and when traces not shown yet
                # add a tool, an error, an agent path or an entry point.
                chosen_more = (
                    []
                    if understanding["sure"]
                    else more_to_show(tallies, picked[:shown])
                )
                no_further = not understanding["sure"] and not chosen_more
                if no_further:
                    # Said plainly, in the step and in the profile, not passed over.
                    self.logger.info(NO_FURTHER_TRACES)
                    step["follow_up"] = NO_FURTHER_TRACES
            more: list[list[dict[str, Any]]] = []
            if chosen_more:
                progress.say(MORE_LINE)
                with self._step("understand_more") as step, progress.waiting():
                    before = calls.counts()
                    # The follow-up only improves the first answer: when its read or
                    # its call fails, or its reply is not an understanding, the first
                    # answer stands.
                    second = None
                    try:
                        more = list(
                            read_whole_traces(
                                get,
                                [trace_id for trace_id, _ in chosen_more],
                            ).values(),
                        )
                        step["outlined"] = len(more)
                        more_blanks = understand_more_blanks(
                            tallies,
                            shown,
                            content.strip(),
                            more,
                            reasons=[why for _, why in chosen_more],
                        )
                        if talk is None:
                            reply = calls.run(UNDERSTAND_MORE_PROMPT, more_blanks)
                        else:
                            # The first input and answer are in the conversation.
                            turn = {"more_traces": more_blanks["more_traces"]}
                            messages, variables = talk.asking(
                                UNDERSTAND_MORE_TURN,
                                turn,
                            )
                            reply = calls.run(
                                UNDERSTAND_MORE_PROMPT,
                                variables,
                                messages,
                            )
                        second = parse_understanding(reply.content)
                        if talk is not None and second is not None:
                            # A reply that replaced nothing is not kept either.
                            talk.keep(UNDERSTAND_MORE_TURN, turn, reply.content)
                    except Exception as e:
                        self.logger.warning(
                            f"The follow-up could not run ({type(e).__name__}); "
                            "the first answer stands.",
                        )
                    step.update(_spent(before, calls.counts()))
                    step["replaced"] = second is not None
                    if second is not None:
                        understanding = second
                    step["sure"] = understanding["sure"]
            progress.say(
                "Matching your policies." if aliases else "Matching Arthur's checks.",
            )
            # The task's own rules: checks already in place, told to the model and
            # counted in the findings.
            rules = (
                client.task_rules(self.task_id) if hasattr(client, "task_rules") else []
            )
            with self._step("recommend") as step, progress.waiting():
                before = calls.counts()
                recommend = recommend_blanks(
                    understanding,
                    tallies,
                    bool(read.calls_validate),
                    _policies_text(policies),
                    rules,
                    [*whole, *more],
                )
                if talk is None:
                    content = calls.run(RECOMMENDATION_PROMPT, recommend).content
                else:
                    # What the agent does is the model's own answer above.
                    recommend.pop("understanding")
                    messages, variables = talk.asking(RECOMMEND_TURN, recommend)
                    content = calls.run(
                        RECOMMENDATION_PROMPT,
                        variables,
                        messages,
                    ).content
                step.update(_spent(before, calls.counts()))
                parsed = parse_recommendation(content, MODEL_KEYS, aliases)
                if parsed is None:
                    raise CallFailed(
                        f"{RECOMMENDATION_PROMPT} reply was not a recommendation",
                    )
                checked = three_step_checked(*parsed)
                step["missing"] = len(checked.missing)
                step["reasons_withheld"] = sum(
                    d.reason_dropped for d in checked.items.values()
                ) + sum(not p.reason for p in checked.policies)
        except CallFailed as e:
            self.logger.warning(f"The analysis could not finish ({e}).")
            return [], could_not_run, declared
        skipped = [
            SkippedInsight(kind=key, reason="analysis_could_not_run")
            for key in checked.missing
        ]
        return (
            self._findings(read, understanding, no_further, checked, rules),
            skipped,
            declared,
        )

    def _findings(
        self,
        read: ThreeStepRead,
        understanding: dict[str, Any],
        no_further: bool,
        checked: Any,
        rules: list[dict[str, Any]],
    ) -> list[Finding]:
        """The profile and one finding per catalog item, from what the model said."""
        # The checks already in place are the task's own enabled rules, which the agent
        # runs through validate: on the traces with a guardrail span, or every trace in
        # the window when none has one.
        traces = len(read.window_traces)
        rule_keys = enabled_rule_keys(rules)
        already = {key: read.guardrail_traces or traces for key in rule_keys}
        spans = read.spans
        # The tools or retrieval steps the model said the answers rest on are look-ups.
        mark_relied_on(
            spans,
            read.span_tools,
            understanding.get("answers_rely_on") or [],
        )
        gaps = span_gaps(
            spans,
            read.calls_validate,
            read.model_call_outputs,
            stored=self.task_id is not None,
        )
        return [
            Finding(
                kind="profile",
                title="Agent profile",
                detail=understanding_summary(understanding, no_further),
                basis="sample",
            ),
            *catalog_findings(
                traces,
                already,
                checked,
                gaps,
                coverage_notes(spans, gaps, read.calls_validate),
                lookup_caps(spans, read.calls_validate),
            ),
        ]

    def _explore(
        self,
        read: ThreeStepRead,
        calls: Calls,
        progress: Progress,
        blanks: Mapping[str, str],
        whole: Mapping[str, list[dict[str, Any]]],
        reasons: Mapping[str, str],
        policies: list[Any],
        aliases: list[str],
    ) -> tuple[dict[str, Any], Any, list[dict[str, Any]]]:
        """What the agent does and the checked recommendation, from one model that
        reads the traces with tools, recorded under the run's AGENT span: an LLM span
        per model call and a TOOL span per tool call."""
        client = self.engine
        tallies = read.tallies
        explorer = TraceExplorer(tallies, client.get, whole, reasons)
        tools = explorer.tools()
        definitions = tools.definitions()
        rules = client.task_rules(self.task_id) if hasattr(client, "task_rules") else []
        variables: dict[str, str] = {
            "declared": blanks["declared"],
            "activity": blanks["activity"],
            "tools": blanks["tools"],
            "traces": explorer.index(),
            "counts": counts_text(tallies),
            "can_block": can_block_text(bool(read.calls_validate)),
            "already_in_place": already_in_place_text(
                tallies,
                rules,
                list(whole.values()),
            ),
            "catalog": CATALOG_TEXT,
            "policies": _policies_text(policies) or "(none)",
        }
        messages = [
            OpenAIMessage(role=MessageRole.SYSTEM, content=EXPLORE_SYSTEM_PROMPT),
            OpenAIMessage(role=MessageRole.USER, content=EXPLORE_USER_MESSAGE),
        ]

        def accept(content: str) -> Optional[tuple[dict[str, Any], Any]]:
            said = answer_of(content)
            understanding = parse_understanding(said)
            parsed = parse_recommendation(said, MODEL_KEYS, aliases)
            if understanding is None or parsed is None:
                return None
            answer = understanding, parsed
            # An answer is not stopped on while the tools could still improve it.
            if not understanding["sure"]:
                raise SendBack(
                    STILL_UNSURE.format(
                        about=understanding.get("not_sure_about") or "(not said)",
                    ),
                    answer,
                )
            # A check left at consider is an open question: one the traces may
            # answer, while the model can still read them.
            still_open = [d for d in parsed[0] if d.strength == "consider"]
            if still_open and explorer.left > 0:
                raise SendBack(
                    STILL_OPEN.format(
                        open="\n".join(f"- {d.name}: {d.reason}" for d in still_open),
                    ),
                    answer,
                )
            return answer

        def looking(round_number: int) -> None:
            if round_number == 1:
                progress.say("Reading your agent's traces.")

        # No step of its own: the model calls and the tool calls sit directly under
        # the run's AGENT span, as a chatbot turn's and a coding agent's do.
        self._check()
        self.engine.parent = self._root
        step = self._explored = {}
        loop = InternalAgentLoop(
            tools=tools,
            ask=lambda sent, filled: calls.run(EXPLORE_NAME, filled, sent, definitions),
            accept=accept,
            limits=EXPLORE_LIMITS,
            tracer=self.tracer,
            parent=self._root,
            on_round=looking,
        )
        with progress.waiting():
            before = calls.counts()
            outcome = loop.run(messages, variables)
            step.update(_spent(before, calls.counts()))
            step["tool_rounds"] = outcome.tool_rounds
            step["tool_calls"] = outcome.tool_calls
            step["traces_opened"] = explorer.opened
            step["sent_back"] = outcome.sent_back
            step["ended_on_failed_call"] = outcome.ended_on_failure
            if outcome.answer is None:
                raise CallFailed(
                    f"{EXPLORE_NAME} gave no answer in {outcome.model_calls} model calls",
                )
            understanding, parsed = outcome.answer
            step["sure"] = understanding["sure"]
            checked = three_step_checked(*parsed)
            step["missing"] = len(checked.missing)
        return understanding, checked, rules


def _policies_text(policies: list[Any]) -> str:
    return policies_text(
        [
            Policy(
                p.alias,
                p.name,
                p.description or "",
                tuple(
                    PolicyRule(r.name, r.metric_name, r.measures or "") for r in p.rules
                ),
            )
            for p in policies
        ],
    )


# The trace addresses `read` asks for, and the query parameters it sends them.
TRACES_PATH = "/api/v1/traces"
SPANS_PATH = "/api/v1/traces/spans"
_TRACE_PATH = re.compile(r"^/api/v1/traces/([^/]+)$")
_QUERY_PARAMS = {
    "task_ids",
    "page",
    "page_size",
    "start_time",
    "end_time",
    "status_code",
    "span_types",
}


class TaskTraceReader:
    """The trace addresses `read` asks for, answered in-process for one task: the same
    repository calls and response models as the trace routes, as their JSON.

    Only the task the analysis was started for is read: a query naming another task,
    or a trace of another task, is refused."""

    def __init__(self, db_session: Session, task: Task) -> None:
        self.db_session = db_session
        self.task = task
        self.span_repo = SpanRepository(
            db_session,
            TasksMetricsRepository(db_session),
            MetricRepository(db_session),
        )

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        if path == TRACES_PATH:
            filters, pagination = self._query(params)
            count, traces = self.span_repo.get_traces_metadata(
                filters=filters,
                pagination_parameters=pagination,
                user_ids=filters.user_ids,
                include_spans=False,
            )
            return TraceListResponse(
                count=count,
                traces=[t._to_metadata_response_model() for t in traces],
            ).model_dump(mode="json", exclude_none=True)
        if path == SPANS_PATH:
            filters, pagination = self._query(params)
            spans, count = self.span_repo.query_spans(
                sort=pagination.sort or PaginationSortMethod.DESCENDING,
                page=pagination.page,
                page_size=pagination.page_size,
                include_metrics=False,
                compute_new_metrics=False,
                filters=filters,
            )
            return SpanListResponse(
                count=count,
                spans=[s._to_metadata_response_model() for s in spans],
            ).model_dump(mode="json", exclude_none=True)
        match = _TRACE_PATH.match(path)
        if match is None or params:
            raise ValueError(f"The analysis does not read {path}.")
        trace_id = match.group(1)
        if not self._in_task(trace_id):
            raise LookupError("Trace not found in the task analysed.")
        trace = self.span_repo.get_trace_by_id(
            trace_id=trace_id,
            include_metrics=True,
            compute_new_metrics=False,
            org_scope=self.task.org_id,
        )
        if trace is None:
            raise LookupError("Trace not found in the task analysed.")
        return trace.model_dump(mode="json", exclude_none=True)

    def _query(
        self,
        params: Mapping[str, Any],
    ) -> tuple[TraceQueryRequest, PaginationParameters]:
        unknown = set(params) - _QUERY_PARAMS
        if unknown:
            raise ValueError(f"The analysis does not filter on {sorted(unknown)}.")
        if str(params.get("task_ids")) != self.task.id:
            raise PermissionError(
                "The analysis reads only the task it was started for."
            )
        filters = TraceQueryRequest.model_validate(
            {
                "task_ids": [self.task.id],
                "start_time": params.get("start_time"),
                "end_time": params.get("end_time"),
                "status_code": (
                    [params["status_code"]] if params.get("status_code") else None
                ),
                "span_types": (
                    [params["span_types"]] if params.get("span_types") else None
                ),
            },
        )
        return filters, PaginationParameters(
            sort=PaginationSortMethod.DESCENDING,
            page=int(params.get("page", 0)),
            page_size=int(params["page_size"]),
        )

    def _in_task(self, trace_id: str) -> bool:
        return (
            self.db_session.query(DatabaseTraceMetadata.trace_id)
            .filter(
                DatabaseTraceMetadata.trace_id == trace_id,
                DatabaseTraceMetadata.task_id == self.task.id,
            )
            .first()
            is not None
        )


class ExternalTraceReader:
    """Reads an external agent's traces, which the ML engine sends in the request."""

    def __init__(self, traces: list[dict[str, Any]]) -> None:
        self.traces = sorted(
            ({k: v for k, v in trace.items() if k != "spans"} for trace in traces),
            key=lambda trace: self._time(trace.get("start_time")),
            reverse=True,
        )
        self.spans = sorted(
            (
                Span.model_validate(span)
                for trace in traces
                for span in trace.get("spans") or []
            ),
            key=lambda span: span.start_time,
            reverse=True,
        )

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        if path not in (TRACES_PATH, SPANS_PATH):
            return self._trace(path, params)
        unknown = set(params) - _QUERY_PARAMS
        if unknown:
            raise ValueError(f"The analysis does not filter on {sorted(unknown)}.")
        start = self._time(params.get("start_time"))
        end = self._time(params.get("end_time"), default=datetime.max)
        if path == TRACES_PATH:
            traces = [
                trace
                for trace in self.traces
                if start <= self._time(trace.get("start_time")) <= end
                and self._matches(trace["trace_id"], params)
            ]
            return {
                "count": len(traces),
                "traces": [
                    {k: v for k, v in trace.items() if v is not None}
                    for trace in self._page(traces, params)
                ],
            }
        spans = [span for span in self.spans if start <= span.start_time <= end]
        return SpanListResponse(
            count=len(spans),
            spans=[
                span._to_metadata_response_model() for span in self._page(spans, params)
            ],
        ).model_dump(mode="json", exclude_none=True)

    def _trace(self, path: str, params: Mapping[str, Any]) -> dict[str, Any]:
        match = _TRACE_PATH.match(path)
        if match is None or params:
            raise ValueError(f"The analysis does not read {path}.")
        spans = [span for span in self.spans if span.trace_id == match.group(1)]
        if not spans:
            raise LookupError("Trace not found in the traces analysed.")
        [trace] = TreeBuildingService().group_spans_into_traces(
            spans,
            PaginationSortMethod.DESCENDING,
        )
        return trace.model_dump(mode="json", exclude_none=True)

    def _time(self, value: Any, default: datetime = datetime.min) -> datetime:
        if not value:
            return default.replace(tzinfo=timezone.utc)
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    def _matches(self, trace_id: str, params: Mapping[str, Any]) -> bool:
        spans = [span for span in self.spans if span.trace_id == trace_id]
        if params.get("status_code") and not any(
            span.status_code == params["status_code"] for span in spans
        ):
            return False
        return not params.get("span_types") or any(
            span.span_kind == params["span_types"] for span in spans
        )

    def _page(self, rows: list[Any], params: Mapping[str, Any]) -> list[Any]:
        page, page_size = int(params.get("page", 0)), int(params["page_size"])
        return rows[page * page_size : (page + 1) * page_size]


def recorded_input_messages(
    renderer: ChatCompletionService,
    messages: list[OpenAIMessage],
    variables: Optional[list[VariableTemplateValue]],
) -> list[OpenAIMessage]:
    """The prompt's messages as a span records them: rendered by the renderer the run
    itself uses, on a copy, so the span shows what the provider is sent, each variable
    in full. A template that does not render is recorded as it is written: recording
    never fails the run."""
    if not variables:
        return copy.deepcopy(messages)
    try:
        return renderer.replace_variables(
            {v.name: v.value for v in variables},
            copy.deepcopy(messages),
        )
    except Exception:
        engine_logger.exception("Failed to render the prompt's messages for its span")
        return copy.deepcopy(messages)


class InProcessEngine:
    """The analysis's engine, in the engine itself: the task's traces
    (`TaskTraceReader`), or the traces sent with the request when there is no task
    (`ExternalTraceReader`), the default model, the task's rules, and the saved prompts
    of the Arthur system task, each run recorded as an LLM span under `parent`."""

    def __init__(
        self,
        db_session: Session,
        task: Optional[Task],
        tracer: InternalTraceService,
        versions: Optional[Mapping[str, str]] = None,
        reader: Optional[TaskTraceReader | ExternalTraceReader] = None,
    ) -> None:
        if reader is None:
            if task is None:
                raise ValueError("The analysis reads a task's traces or traces sent.")
            reader = TaskTraceReader(db_session, task)

        self.db_session = db_session
        self.task = task
        self.tracer = tracer
        self.reader = reader
        self.prompts = AgenticPromptRepository(db_session)
        self.chat_completion_service = ChatCompletionService()
        # The version or tag to run, by prompt name; `production` for any not named.
        self.versions = dict(versions or {})
        self.parent: Optional[TraceSpanBuilder] = None

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        return self.reader.get(path, params)

    def default_model(self) -> Optional[DefaultModel]:
        default = ModelProviderRepository(self.db_session).get_default_model_provider()
        if not default.provider or not default.model_name:
            return None
        return DefaultModel(
            provider=default.provider.value,
            model_name=default.model_name,
        )

    def task_rules(self, task_id: Optional[str]) -> list[dict[str, Any]]:
        """The task's own rules (type, enabled, where it applies): what the agent
        already runs through validate. None for an external agent, which has no task."""
        if self.task is None:
            return []
        return [
            rule.model_dump(mode="json")
            for rule in self.task._to_response_model().rules
        ]

    def run_prompt_variables(
        self,
        prompt_name: str,
        variables: Mapping[str, str],
    ) -> PromptCompletion:
        """Run the `production` version of a system-task prompt with these variables,
        or the version or tag asked for it, recorded as an LLM span.

        The span holds the prompt's name and version, the model, the messages sent,
        the reply, the tokens, the cost, the latency and, for a failed call, the
        error's type. A failure is raised as the completions route would answer it: a
        call it would refuse is `PromptRejected`."""
        try:
            prompt, llm_client, prepare_params = self.prompts.runnable_prompt(
                ARTHUR_SYSTEM_TASK_ID,
                prompt_name,
                self.versions.get(prompt_name, "production"),
            )
        except Exception as e:
            raise _as_route_answers(e) from None
        return self._run(prompt, llm_client, prepare_params, variables)

    def run_conversation(
        self,
        prompt_name: str,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
    ) -> PromptCompletion:
        """Run one turn of a conversation: `messages` (templates, the turn asked last)
        with the model and answer format of the saved prompt `prompt_name`, recorded
        as an LLM span holding the whole conversation sent.

        The request carries a cache breakpoint on its last message, which the next
        turn reads back: it sends the same messages with more appended."""
        try:
            saved, llm_client, _ = self.prompts.runnable_prompt(
                ARTHUR_SYSTEM_TASK_ID,
                prompt_name,
                self.versions.get(prompt_name, "production"),
            )
            provider = saved.require_configured_provider()
        except Exception as e:
            raise _as_route_answers(e) from None
        prompt = saved.model_copy(update={"messages": copy.deepcopy(messages)})
        return self._run(
            prompt,
            llm_client,
            lambda completion_params: apply_conversation_caching(
                completion_params,
                provider=provider,
                model_name=prompt.model_name,
                cache_key=system_prompt_cache_key(CONVERSATION_NAME),
            ),
            variables,
        )

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
    ) -> PromptCompletion:
        """Run one model call of the tool loop: `messages` (templates) with `tools`,
        on the model of the saved recommendation prompt, recorded as an LLM span holding everything
        sent. The request carries a cache breakpoint on its last message, which the
        next call of the loop reads back."""
        try:
            saved, llm_client, _ = self.prompts.runnable_prompt(
                ARTHUR_SYSTEM_TASK_ID,
                RECOMMENDATION_PROMPT,
                self.versions.get(RECOMMENDATION_PROMPT, "production"),
            )
            provider = saved.require_configured_provider()
        except Exception as e:
            raise _as_route_answers(e) from None
        prompt = saved.model_copy(
            update={
                "name": EXPLORE_NAME,
                "messages": copy.deepcopy(messages),
                "tools": tools,
                # No answer format on the request: a client that turns one into a
                # forced tool call would keep the model from calling these tools.
                # The answer's shape is asked for in the prompt and checked here.
                "config": (saved.config or LLMConfigSettings()).model_copy(
                    update={"response_format": None},
                ),
            },
        )
        return self._run(
            prompt,
            llm_client,
            lambda completion_params: apply_conversation_caching(
                completion_params,
                provider=provider,
                model_name=prompt.model_name,
                cache_key=system_prompt_cache_key(EXPLORE_NAME),
            ),
            variables,
        )

    def _run(
        self,
        prompt: AgenticPrompt,
        llm_client: LLMClient,
        prepare_params: CompletionParamsHook | None,
        variables: Mapping[str, str],
    ) -> PromptCompletion:
        completion_request = PromptCompletionRequest(
            variables=[
                VariableTemplateValue(name=name, value=value)
                for name, value in variables.items()
            ],
            stream=False,
        )
        if self.parent is None:
            raise RuntimeError("A prompt runs within a step of the analysis.")
        tracer = self.tracer
        span = tracer.start_llm_span(
            self.parent,
            model_name=prompt.model_name,
            model_provider=str(prompt.model_provider),
        )
        span.name = prompt.name
        span.set_attribute(SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION, prompt.version)
        span.set_attribute(
            SpanAttributes.METADATA,
            json.dumps({"prompt_name": prompt.name, "prompt_version": prompt.version}),
        )
        tracer.set_llm_input_messages(
            span,
            recorded_input_messages(
                self.chat_completion_service,
                prompt.messages,
                completion_request.variables,
            ),
        )
        if prompt.tools:
            tracer.set_llm_tools(span, prompt.tools)
        try:
            response = self.chat_completion_service.run_chat_completion(
                prompt,
                llm_client,
                completion_request,
                org_id=SYSTEM_ORG_ID,
                prepare_params=prepare_params,
            )
        except Exception as e:
            status = f" {e.status_code}" if isinstance(e, HTTPException) else ""
            tracer.end_span_with_error(span, f"{type(e).__name__}{status}")
            raise _as_route_answers(e) from None
        for attribute, tokens in (
            (SpanAttributes.LLM_TOKEN_COUNT_PROMPT, response.input_tokens),
            (SpanAttributes.LLM_TOKEN_COUNT_COMPLETION, response.output_tokens),
            (SpanAttributes.LLM_TOKEN_COUNT_TOTAL, response.total_tokens),
            (
                SpanAttributes.LLM_TOKEN_COUNT_PROMPT_DETAILS_CACHE_READ,
                response.cache_read_tokens,
            ),
            (
                SpanAttributes.LLM_TOKEN_COUNT_PROMPT_DETAILS_CACHE_WRITE,
                response.cache_write_tokens,
            ),
        ):
            if tokens is not None:
                span.set_attribute(attribute, tokens)
        content = response.content or ""
        tool_calls = [
            ToolCall(
                id=call.id,
                type="function",
                function=ToolCallFunction(
                    name=call.function.name or "",
                    arguments=call.function.arguments or "{}",
                ),
            )
            for call in response.tool_calls or []
        ]
        tracer.set_llm_response(
            span,
            content=content,
            tool_calls=tool_calls,
            output_envelope="raw" if content.lstrip().startswith("{") else "text",
        )
        try:
            cost = float(response.cost)
        except (TypeError, ValueError):
            cost = 0.0
        else:
            span.set_attribute(SpanAttributes.LLM_COST_TOTAL, cost)
        tracer.end_span(span)
        return PromptCompletion(
            content=content,
            cost_usd=cost,
            input_tokens=response.input_tokens or 0,
            output_tokens=response.output_tokens or 0,
            tool_calls=tool_calls,
        )


def _as_route_answers(error: Exception) -> Exception:
    """`error` as the saved-prompt completions route answers it: what it answers with a
    4xx other than a timeout, a rate limit or a prompt too long is refused, and the
    same call would be refused again; anything else can be retried."""
    if isinstance(error, HTTPException):
        code = error.status_code
        if 400 <= code < 500 and code not in _RETRYABLE_CLIENT_ERRORS:
            return PromptRejected(code)
        return error
    if isinstance(error, (litellm.AuthenticationError, ValueError)):
        return PromptRejected(400)
    return error


class _EventHandler(logging.Handler):
    """Turns what the analysis tells the job into the stream's events."""

    def __init__(self, emit: Callable[[OnboardingAnalysisEventType, BaseModel], None]):
        super().__init__(level=logging.INFO)
        self.emit_event = emit

    def emit(self, record: logging.LogRecord) -> None:
        line = record.getMessage()
        if getattr(record, "heartbeat", False):
            self.emit_event(
                OnboardingAnalysisEventType.HEARTBEAT,
                OnboardingHeartbeatEvent(line=line),
            )
            return
        self.emit_event(
            OnboardingAnalysisEventType.PROGRESS,
            OnboardingProgressEvent(
                line=line,
                level="warning" if record.levelno >= logging.WARNING else "info",
            ),
        )


def job_logger(
    emit: Callable[[OnboardingAnalysisEventType, BaseModel], None],
) -> logging.Logger:
    """A logger of its own for one run, whose lines become the stream's events."""
    logger = logging.Logger(ANALYSIS_NAME, level=logging.INFO)
    logger.propagate = False
    logger.addHandler(_EventHandler(emit))
    return logger


class OnboardingAnalysisService:
    """Runs the analysis of `task`, or of the traces sent with the request when the
    agent's traces are in another tool, for one request and streams it."""

    def __init__(
        self,
        db_session: Session,
        task: Optional[Task],
        traces: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.db_session = db_session
        self.task = task
        self.reader = ExternalTraceReader(traces) if traces is not None else None

    def analysis(
        self,
        request: OnboardingAnalysisRequest,
        logger: logging.Logger,
        cancelled: Optional[threading.Event] = None,
    ) -> OnboardingAnalysis:
        tracer = InternalTraceService(
            self.db_session,
            task_id=ARTHUR_SYSTEM_TASK_ID,
            service_name=ANALYSIS_NAME,
        )
        return OnboardingAnalysis(
            InProcessEngine(
                self.db_session,
                self.task,
                tracer,
                versions=request.prompt_versions,
                reader=self.reader,
            ),
            self.task.id if self.task else None,
            logger,
            tracer=tracer,
            cancelled=cancelled,
        )

    async def stream(self, request: OnboardingAnalysisRequest) -> AsyncIterator[str]:
        """The analysis as server-sent events: `progress` and `heartbeat` lines as they
        come, then one `result`, or one `error` naming only the exception's type.

        It runs in a worker thread, since its reads and model calls block. When the
        caller stops listening, the analysis stops at its next step or call, records
        its trace as ended by the caller, and the stream ends once it has."""
        loop = asyncio.get_running_loop()
        events: asyncio.Queue[tuple[OnboardingAnalysisEventType, BaseModel] | None] = (
            asyncio.Queue()
        )

        def emit(kind: OnboardingAnalysisEventType, payload: BaseModel) -> None:
            loop.call_soon_threadsafe(events.put_nowait, (kind, payload))

        cancelled = threading.Event()
        analysis = self.analysis(request, job_logger(emit), cancelled)

        def work() -> None:
            try:
                emit(OnboardingAnalysisEventType.RESULT, analysis.run(request))
            except AnalysisCancelled:
                engine_logger.info("Onboarding analysis stopped: caller disconnected")
            except Exception as e:
                engine_logger.exception("Onboarding analysis failed")
                emit(
                    OnboardingAnalysisEventType.ERROR,
                    OnboardingErrorEvent(message=type(e).__name__),
                )
            finally:
                loop.call_soon_threadsafe(events.put_nowait, None)

        worker = threading.Thread(target=work, name=ANALYSIS_NAME, daemon=True)
        worker.start()
        try:
            while (event := await events.get()) is not None:
                kind, payload = event
                yield format_sse(kind, payload.model_dump_json())
        finally:
            cancelled.set()
            # The analysis uses the request's database session until it ends, so the
            # request waits for it, even when its caller has gone.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(worker.join)
