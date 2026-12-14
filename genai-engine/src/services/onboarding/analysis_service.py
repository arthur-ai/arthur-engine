"""The onboarding analysis: the trace analysis behind onboarding, run in the engine.

It reads the agent task's recent traces in-process, once, and hands one result back:

1. Read the window (the last 30 days unless the request says otherwise; a wider one when
   that held no traces): the trace list for the totals, and the light span rows of the
   newest traces for the tallies, the span names and the span profile (`TraceRead`).
2. With no traces, end `insufficient_traces`, still with the totals and the span
   names seen, so transforms can be built.
3. Recommendations, from one model that runs the saved `onboarding_agent` prompt of
   the Arthur system task (its messages, tools, model and settings) and reads the
   traces with the trace and catalog tools (`_explore`), then answers what the agent
   does and a strength and a sentence for each catalog item and organization policy.
   With no default model there are no findings, only a skipped `analysis_needs_model`;
   when a model call fails or no answer comes, only a skipped
   `analysis_could_not_run`. No rule stands in for the model.

Every trace read counts and is analysed, GUARDRAIL spans included. A validate call made
without a traceparent opens a trace of its own whose only spans are GUARDRAIL ones: a
validate-only agent has real traces to analyse, though no tool or retrieval spans.

A run is recorded as one trace in the Arthur system task, as the chatbot records a turn:
an AGENT root span for the whole analysis, with an LLM span per model call and a TOOL
span per tool call under it, written once when the analysis ends.

`OnboardingAnalysisExecutor` (`analysis_executor`) runs it in the background on a
database session of its own, and stores every progress line and its result on the
analysis's row, which the caller reads: the lines are what the wizard shows.
"""

import copy
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Protocol, cast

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
    ModelProvider,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
    ToolChoiceEnum,
)
from arthur_common.models.request_schemas import TraceQueryRequest
from fastapi import HTTPException
from litellm.llms.anthropic.common_utils import AnthropicModelInfo
from litellm.utils import (
    supports_native_structured_output,
    type_to_response_format_param,
)
from openinference.semconv.trace import SpanAttributes
from pydantic import BaseModel
from sqlalchemy.orm import Session

from catalog.checks import catalog_text
from clients.llm.llm_client import LLMClient
from clients.trace_providers import EngineSource, TraceSource
from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.continuous_evals_repository import ContinuousEvalsRepository
from repositories.metrics_repository import MetricRepository
from repositories.model_provider_repository import ModelProviderRepository
from repositories.span_repository import SpanRepository
from repositories.tasks_metrics_repository import TasksMetricsRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.internal_schemas import Task
from schemas.onboarding_schemas import (
    AnalysisWindow,
    Finding,
    OnboardingAnalysisRequest,
    OnboardingAnalysisResult,
    OnboardingOutcome,
    OnboardingReport,
    SampleSummary,
    SkippedInsight,
)
from schemas.request_schemas import PromptCompletionRequest
from schemas.response_schemas import SpanListResponse, TraceListResponse
from services.internal_agent.internal_agent_loop import (
    InternalAgentLoop,
    LoopOutcome,
    SendBack,
)
from services.internal_agent.sub_agent_tool import DELEGATE, SubAgents
from services.onboarding.analysis_explore import (
    AGENT_PROMPT_NAME,
    EXPLORE_ATTEMPTS,
    EXPLORE_LIMITS,
    EXPLORE_NAME,
    EXPLORE_PARALLEL_TOOLS,
    EXPLORE_SUB_AGENT_LIMITS,
    EXPLORE_SUB_AGENT_REPORT_CHARS,
    EXPLORE_SUB_AGENTS_PER_REPLY,
    EXPLORE_SUB_AGENTS_PER_RUN,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    READER_MESSAGE_VARIABLES,
    READER_NAME,
    READER_PROMPT_NAME,
    READER_SYSTEM_PROMPT,
    READER_USER_MESSAGE,
    STILL_OPEN,
    STILL_UNSURE,
    UNREAD_CITED,
    agent_definitions,
    first_message,
    reader_definitions,
    unread_cited,
    unusable,
)
from services.onboarding.answer import (
    AgentAnswer,
    cited_text,
    decisions_of,
    read_answer,
    understanding_of,
)
from services.onboarding.outline import (
    Decision,
)
from services.onboarding.outline import Declared as OutlineDeclared
from services.onboarding.outline import (
    already_in_place_text,
    can_block_text,
    read_declared,
)
from services.onboarding.report import (
    MAX_POLICIES_OFFERED,
    TraceRead,
    catalog_findings,
    checked_from,
    coverage_notes,
    lookup_caps,
    lookup_tools,
    mark_relied_on,
    read_line,
    session_verdict,
    span_gaps,
    understanding_summary,
)
from services.onboarding.result import (
    COULD_NOT_RUN_REASON,
    NEEDS_MODEL_REASON,
    PARTIAL_REASONS,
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
from services.trace_tools.catalog_tools import trace_and_catalog_tool_set
from services.trace_tools.trace_tools import TraceToolSet
from utils.constants import (
    ARTHUR_SYSTEM_TASK_ID,
    EMPTY_MODEL_PROVIDER,
    PRODUCTION_TAG,
    SYSTEM_ORG_ID,
)

# The name of the analysis's root span and agent in the system task.
ANALYSIS_NAME = "onboarding_analysis"

# What the engine logs about a run, apart from the lines the job is told.
engine_logger = logging.getLogger(__name__)

# The tool loop's first message when the traces show no check step and the task has
# no rule on.
NONE_IN_PLACE = (
    "None seen: no guardrail, evaluator, guard or rail steps in the traces, and no "
    "rules set on this agent in Arthur."
)
FIRST_BACKOFF_SECONDS = 3.0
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
# How a model whose request cannot carry the reply's shape is told it, at the end of
# the system message.
SHAPE_IN_WORDS = (
    "When you are done calling tools, reply with your answer as one JSON object in "
    "this shape and nothing else:\n{schema}"
)


class Progress:
    """The job's progress lines. A line equal to the last one said is not said again.
    Lines from any thread go through `logger`, at info."""

    def __init__(
        self,
        logger: logging.Logger,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.logger = logger
        self.clock = clock
        # (seconds since the analysis started, line): for the measurement report.
        self.lines: list[tuple[float, str]] = []
        self._started = clock()
        # The last line said.
        self._said: str | None = None
        self._lock = threading.Lock()

    def say(self, line: str) -> None:
        with self._lock:
            # Each page read says how far the read is, and several pages can fall in
            # the same words: the line is already showing.
            if line == self._said:
                return
            self._said = line
            self.lines.append((round(self.clock() - self._started, 1), line))
            # Logged under the lock: the lines are stored in the order they were said.
            self.logger.info(line)


class PromptCompletion(BaseModel):
    content: str
    cost_usd: float
    input_tokens: int = 0
    output_tokens: int = 0
    # The tool calls the model made instead of, or beside, answering.
    tool_calls: list[ToolCall] = []


class DefaultModel(BaseModel):
    """The default model provider, which the saved agent prompt runs on."""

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
    """A model call that failed on its last attempt or was refused; also raised when
    the agent prompt cannot be loaded or the tool loop gives no answer."""


class AnalysisEngine(Protocol):
    """What the analysis reads and runs: the agent task's traces through the addresses
    `read` takes and as a trace source for the tools, the default model, the task's
    rules, the saved agent and sub-agent prompts, and the tool loops' model calls: on the
    saved prompt named `saved`, recorded as `name` under `parent`, or under the
    engine's own `parent` when none is given."""

    # The span the next prompt run is recorded under.
    parent: Optional[TraceSpanBuilder]

    def get(self, path: str, params: Mapping[str, Any]) -> Any: ...

    def default_model(self) -> Optional[DefaultModel]: ...

    def task_rules(self, task_id: str) -> list[dict[str, Any]]: ...

    def task_evals(self, task_id: str) -> list[dict[str, Any]]: ...

    def trace_source(self) -> TraceSource: ...

    def agent_prompt(self) -> AgenticPrompt: ...

    def reader_prompt(self) -> AgenticPrompt: ...

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
        answer_only: bool = False,
        parent: Optional[TraceSpanBuilder] = None,
        saved: str = AGENT_PROMPT_NAME,
        name: str = EXPLORE_NAME,
        response_format: Optional[type[BaseModel]] = None,
    ) -> PromptCompletion: ...


class Calls:
    """Runs the tool loops' model calls, each tried up to `attempts` times with a
    growing wait between tries, and counts them; safe to share between threads."""

    def __init__(
        self,
        engine: AnalysisEngine,
        attempts: int,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.engine = engine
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
        messages: list[OpenAIMessage],
        tools: list[LLMTool],
        answer_only: bool = False,
        parent: Optional[TraceSpanBuilder] = None,
        saved: str = AGENT_PROMPT_NAME,
        response_format: Optional[type[BaseModel]] = None,
    ) -> PromptCompletion:
        """Run one model call of the tool loop named `prompt`, on the saved prompt
        `saved`, recorded under `parent` when given; with `answer_only`, one that may
        call none of `tools`; with `response_format`, one whose reply takes its
        shape."""
        for attempt in range(self.attempts):
            try:
                with _MODEL_CALLS:
                    completion = self.engine.run_tools(
                        messages,
                        variables,
                        tools,
                        answer_only=answer_only,
                        parent=parent,
                        saved=saved,
                        name=prompt,
                        response_format=response_format,
                    )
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
        task_id: str,
        logger: logging.Logger,
        tracer: Optional[InternalTraceService] = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.engine = engine
        self.task_id = task_id
        # The job's logger: what it is told goes to the Platform, and the wizard shows
        # the newest line.
        self.logger = logger
        self.tracer = tracer
        self.now = now
        self._calls: Optional[Calls] = None
        self._root: Optional[TraceSpanBuilder] = None
        self._progress = Progress(self.logger)
        # What the read counted, and what the tool loop's run counted: on the root.
        self._steps: dict[str, dict[str, Any]] = {}
        self._explored: dict[str, Any] = {}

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
            tracer.set_input_json(self._root, {"agent_task_id": self.task_id})
        result: Optional[OnboardingAnalysisResult] = None
        try:
            result = self._analyse(request)
            return result
        except BaseException as e:
            if tracer is not None and self._root is not None:
                tracer.end_span_with_error(self._root, type(e).__name__)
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
            **self._explored,
            **self._steps,
        }

    def _analyse(self, request: OnboardingAnalysisRequest) -> OnboardingAnalysisResult:
        """Every number the result carries comes from one read of the task's traces
        (`TraceRead`). That read is report data only: the model sees nothing taken
        from it, and reads the traces through its tools."""
        start, end = request.window(self.now())
        # Started with the run: its lines are timed from here, on the current logger.
        progress = self._progress = Progress(self.logger)
        progress.say(PLAN_LINE)
        # The tool loop's run is one agent turn: its model calls and tool calls sit
        # directly under the root, and what the read before them counted is on the root
        # itself.
        step: dict[str, Any] = {}
        self._steps["read"] = step
        read = TraceRead.of(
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
        # The tool loop runs on any traces at all: how many is the model's to weigh.
        if read.totals.traces < 1:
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
        findings, skipped, declared = self._recommend(
            request,
            read,
            window,
            widened=read.start < start,
        )
        progress.say("Done.")
        return OnboardingAnalysisResult(
            outcome=OnboardingOutcome.COMPLETED,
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

    def _recommend(
        self,
        request: OnboardingAnalysisRequest,
        read: TraceRead,
        window: Optional[AnalysisWindow] = None,
        widened: bool = False,
    ) -> tuple[list[Finding], list[SkippedInsight], OutlineDeclared]:
        """The recommendations, from one model that reads the traces with tools
        (`_explore`) over `window`.

        The profile's detail is the model's sentences. No default model: no findings,
        only `analysis_needs_model`. A model call that fails, or no answer: no
        findings, only `analysis_could_not_run`."""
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
        if default_model is None and not _names_its_model(client):
            self.logger.info(NEEDS_MODEL_REASON)
            return [], needs_model, declared

        calls = self._calls = Calls(client, attempts=EXPLORE_ATTEMPTS)
        progress = self._progress
        policies = list(request.policies)[:MAX_POLICIES_OFFERED]
        aliases = [p.alias for p in policies]
        try:
            progress.say("Working out what your agent does.")
            understanding, checked, rules, declared, outcome = self._explore(
                read,
                calls,
                progress,
                policies,
                aliases,
                window or AnalysisWindow(start=read.start, end=self.now()),
                widened,
            )
        except CallFailed as e:
            self.logger.warning(f"The analysis could not finish ({e}).")
            return [], could_not_run, declared
        skipped = [
            SkippedInsight(kind=key, reason="analysis_could_not_run")
            for key in checked.missing
        ]
        if outcome.ended_by is not None:
            # A limit ended the run: the recommendations are what it had by then.
            skipped.append(
                SkippedInsight(
                    kind="analysis_partial",
                    reason=PARTIAL_REASONS[outcome.ended_by.value],
                ),
            )
        elif outcome.unsettled:
            skipped.append(
                SkippedInsight(
                    kind="analysis_partial",
                    reason=PARTIAL_REASONS["unsettled"],
                ),
            )
        return (
            self._findings(read, understanding, checked, rules),
            skipped,
            declared,
        )

    def _findings(
        self,
        read: TraceRead,
        understanding: dict[str, Any],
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
        gaps = span_gaps(spans, read.calls_validate, read.model_call_outputs)
        return [
            Finding(
                kind="profile",
                title="Agent profile",
                detail=understanding_summary(understanding),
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
        read: TraceRead,
        calls: Calls,
        progress: Progress,
        policies: list[Any],
        aliases: list[str],
        window: AnalysisWindow,
        widened: bool,
    ) -> tuple[
        dict[str, Any],
        Any,
        list[dict[str, Any]],
        OutlineDeclared,
        LoopOutcome[Any],
    ]:
        """What the agent does and the checked recommendation, from one model that
        reads the traces with the trace and catalog tools, recorded under the run's
        AGENT span: an LLM span per model call and a TOOL span per tool call. Last,
        how the run ended: by a limit, or on an answer its checks still sent back,
        the answer is partial.

        The messages and the tools' definitions are the saved agent prompt's; when
        that version does not fit the code (`unusable`), the ones shipped with the code
        instead, which the run records. When the tools sent include delegate, the
        model may hand slices of the traces to sub-agents (`_sub_agents`), whose reads count
        as its own; a saved version without delegate fits, and runs without sub-agents.

        The first message holds nothing read from a trace. The checks already in
        place are the task's rules and the guardrail and guard steps the light read
        names. What the report says of the agent's model calls and declared tools is
        taken from the traces the model read."""
        client = self.engine
        source = client.trace_source()
        try:
            saved = client.agent_prompt()
        except Exception as e:
            detail = f": {e}" if isinstance(e, ValueError) else ""
            raise CallFailed(
                f"{AGENT_PROMPT_NAME} could not be loaded ({type(e).__name__}{detail})",
            ) from None
        step = self._explored
        step["prompt_version"] = saved.version
        problem = step["prompt_fallback"] = unusable(
            saved,
            agent_definitions(),
            optional=[DELEGATE],
        )
        if problem is None:
            messages = copy.deepcopy(saved.messages)
            sent = saved.tools or []
        else:
            engine_logger.warning(
                f"The saved prompt {AGENT_PROMPT_NAME} version {saved.version} is not "
                f"run: {problem}. The analysis sends the text and tools it shipped "
                "with, on that version's model and settings.",
            )
            messages = [
                OpenAIMessage(role=MessageRole.SYSTEM, content=EXPLORE_SYSTEM_PROMPT),
                OpenAIMessage(role=MessageRole.USER, content=EXPLORE_USER_MESSAGE),
            ]
            sent = agent_definitions()
        sub_agents_on = any(t.function.name == DELEGATE for t in sent)
        step["sub_agents"] = sub_agents_on
        sub_agents: Optional[SubAgents] = None
        if sub_agents_on:
            sub_agents = self._sub_agents(source, calls)
        tools = trace_and_catalog_tool_set(
            source,
            more=[sub_agents.tool()] if sub_agents is not None else [],
        )

        def read_ids() -> frozenset[str]:
            """The traces read in this run: by the model, and by its sub-agents."""
            return tools.read_trace_ids | (
                sub_agents.read if sub_agents else frozenset()
            )

        rules = client.task_rules(self.task_id)
        in_place = already_in_place_text(
            read.tallies,
            rules,
            client.task_evals(self.task_id),
        )
        variables = first_message(
            window.start,
            window.end,
            widened,
            already_in_place="\n".join(
                [
                    "Can a check stop a message as the agent runs: "
                    + can_block_text(bool(read.calls_validate)),
                    NONE_IN_PLACE if in_place == "(none)" else in_place,
                ],
            ),
            catalog=catalog_text(),
            policies=_policies_text(policies) or "(none)",
            sub_agents=sub_agents_on,
        )

        def accept(
            content: str,
        ) -> tuple[dict[str, Any], tuple[list[Decision], list[Decision]]]:
            # A reply that does not parse or is not complete is sent back as it is.
            given = read_answer(content, aliases)
            understanding = understanding_of(given)
            parsed = decisions_of(given)
            answer = understanding, parsed
            step["confidence"] = {
                i.key: i.confidence for i in given.items if i.confidence is not None
            }
            step["more_data_given"] = bool(given.more_data.strip())
            # The loop sends an answer back only while rounds of tool calls remain,
            # and only once: evidence first, then doubt, then open questions.
            read_so_far = read_ids()
            unread = unread_cited(cited_text(given), read_so_far)
            if unread:
                raise SendBack(
                    UNREAD_CITED.format(
                        unread=", ".join(unread),
                        read=", ".join(sorted(read_so_far)) or "(none)",
                    ),
                    answer,
                )
            if not understanding["sure"]:
                raise SendBack(
                    STILL_UNSURE.format(
                        about=understanding.get("not_sure_about") or "(not said)",
                    ),
                    answer,
                )
            # A check left at consider is an open question the traces may answer.
            still_open = [d for d in parsed[0] if d.strength == "consider"]
            if still_open:
                raise SendBack(
                    STILL_OPEN.format(
                        open="\n".join(f"- {d.name}: {d.reason}" for d in still_open),
                    ),
                    answer,
                )
            return answer

        def looking(round_number: int) -> None:
            if sub_agents is not None:
                sub_agents.new_reply()
            if round_number == 1:
                progress.say("Reading your agent's traces.")

        # No step of its own: the model calls and the tool calls sit directly under
        # the run's AGENT span, as a chatbot turn's and a coding agent's do.
        self.engine.parent = self._root
        loop = InternalAgentLoop(
            tools=tools,
            ask=lambda asked, filled, shape: calls.run(
                EXPLORE_NAME,
                filled,
                asked,
                sent,
                response_format=shape,
            ),
            accept=accept,
            limits=EXPLORE_LIMITS,
            tracer=self.tracer,
            parent=self._root,
            on_round=looking,
            # At a limit the same tools are sent, so the provider's cache of them
            # holds, and none may be called.
            answer_now=lambda asked, filled, shape: calls.run(
                EXPLORE_NAME,
                filled,
                asked,
                sent,
                answer_only=True,
                response_format=shape,
            ),
            # The trace source opens a database session per read (`trace_source`).
            parallel_tools=EXPLORE_PARALLEL_TOOLS,
            # Every model call asks for replies in the answer's shape: one that calls
            # no tool is the answer.
            response_format=AgentAnswer,
        )
        before = calls.counts()
        outcome = loop.run(messages, variables)
        step.update(_spent(before, calls.counts()))
        step["tool_rounds"] = outcome.tool_rounds
        step["tool_calls"] = outcome.tool_calls
        step["traces_opened"] = len(tools.read_trace_ids)
        if sub_agents is not None:
            step["sub_agents_run"] = len(sub_agents.runs)
            step["sub_agent_traces_read"] = len(sub_agents.read)
            step["sub_agent_cost_usd"] = round(sub_agents.cost_usd, 4)
        step["sent_back"] = outcome.sent_back
        step["ended_on_failed_call"] = outcome.ended_on_failure
        step["partial"] = outcome.partial
        step["ended_by"] = outcome.ended_by.value if outcome.ended_by else None
        step["repeated_calls"] = outcome.repeated_calls
        step["cleared_results"] = outcome.cleared_results
        if outcome.answer is None:
            raise CallFailed(
                f"{EXPLORE_NAME} gave no answer in {outcome.model_calls} model calls",
            )
        understanding, parsed = outcome.answer
        step["sure"] = understanding["sure"]
        checked = checked_from(*parsed)
        step["missing"] = len(checked.missing)
        whole_by_id = dict(tools.read_traces)
        for sub_agent_tools in sub_agents.tool_sets if sub_agents else []:
            whole_by_id.update(cast(TraceToolSet, sub_agent_tools).read_traces)
        whole = list(whole_by_id.values())
        read.add_model_calls(whole)
        read.add_read_lookups(whole)
        return understanding, checked, rules, read_declared(whole), outcome

    def _sub_agents(self, source: TraceSource, calls: Calls) -> SubAgents:
        """The run's sub-agents: each reads one slice of the traces with the trace tools
        alone, on the saved sub-agent prompt, and reports back to the model.

        The sub-agent prompt is read here, on the analysis's thread: the sub-agents run on
        the tool calls' threads, which must not use the engine's database session.
        A version that does not fit the code (`unusable`) is not run: the sub-agents send
        the text and tools shipped with the code on that version's model, or on the
        agent prompt's when the sub-agent prompt cannot be read; the run records which.
        A sub-agent's spend counts toward the run's budget; its limits set no cap of their
        own, so a sub-agent stops when what the run has left is spent."""
        client = self.engine
        step = self._explored
        shipped = [
            OpenAIMessage(role=MessageRole.SYSTEM, content=READER_SYSTEM_PROMPT),
            OpenAIMessage(role=MessageRole.USER, content=READER_USER_MESSAGE),
        ]
        runs_on = READER_PROMPT_NAME
        saved: Optional[AgenticPrompt] = None
        try:
            saved = client.reader_prompt()
        except Exception as e:
            runs_on = AGENT_PROMPT_NAME
            problem: Optional[str] = f"it could not be read ({type(e).__name__})"
        else:
            problem = unusable(saved, reader_definitions(), READER_MESSAGE_VARIABLES)
        step["reader_prompt_version"] = saved.version if saved else None
        step["reader_prompt_fallback"] = problem
        if saved is not None and problem is None:
            messages = saved.messages
            sent = saved.tools or []
        else:
            engine_logger.warning(
                f"The saved prompt {READER_PROMPT_NAME} is not run: {problem}. The "
                "sub-agents send the text and tools they shipped with.",
            )
            messages, sent = shipped, reader_definitions()
        budget = EXPLORE_LIMITS.max_cost_usd
        start = calls.cost_usd

        def budget_left() -> Optional[float]:
            return None if budget is None else budget - (calls.cost_usd - start)

        return SubAgents(
            tools=lambda: TraceToolSet(source),
            read_ids=lambda sub_agent_tools: cast(
                TraceToolSet,
                sub_agent_tools,
            ).read_trace_ids,
            messages=lambda task: (copy.deepcopy(messages), {"task": task}),
            ask=lambda asked, filled, parent, answer_only: calls.run(
                READER_NAME,
                filled,
                asked,
                sent,
                answer_only=answer_only,
                parent=parent,
                saved=runs_on,
            ),
            limits=EXPLORE_SUB_AGENT_LIMITS,
            per_reply=EXPLORE_SUB_AGENTS_PER_REPLY,
            per_run=EXPLORE_SUB_AGENTS_PER_RUN,
            report_chars=EXPLORE_SUB_AGENT_REPORT_CHARS,
            budget_left=budget_left,
            name=READER_PROMPT_NAME,
            caller=ANALYSIS_NAME,
            tracer=self.tracer,
        )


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

    Only the task the analysis was started for is read: a query naming another task
    is refused."""

    def __init__(self, db_session: Session, task: Task) -> None:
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
        raise ValueError(f"The analysis does not read {path}.")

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
    (`TaskTraceReader`), the default model, the task's rules, the saved agent prompt,
    and the tool loop's model calls on that prompt's model, each recorded as an LLM
    span under `parent`."""

    def __init__(
        self,
        db_session: Session,
        task: Task,
        tracer: InternalTraceService,
        versions: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.db_session = db_session
        self.task = task
        self.tracer = tracer
        self.reader = TaskTraceReader(db_session, task)
        self.prompts = AgenticPromptRepository(db_session)
        self.chat_completion_service = ChatCompletionService()
        # The version or tag to run, by prompt name; `production` for any not named.
        self.versions = dict(versions or {})
        self.parent: Optional[TraceSpanBuilder] = None
        # Each saved prompt as it runs, and its provider's client, by name: read once,
        # on the analysis's own thread, before any model call runs on another.
        self._runnable: dict[str, tuple[AgenticPrompt, LLMClient]] = {}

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

    def task_rules(self, task_id: str) -> list[dict[str, Any]]:
        """The task's own rules (type, enabled, where it applies): what the agent
        already runs through validate."""
        return [
            rule.model_dump(mode="json")
            for rule in self.task._to_response_model().rules
        ]

    def task_evals(self, task_id: str) -> list[dict[str, Any]]:
        """The evals Arthur already runs on the task's traces (name, the eval each
        runs, what it says it checks, enabled)."""
        evals, _ = ContinuousEvalsRepository(self.db_session).list_continuous_evals(
            task_id,
        )
        return [
            {
                "name": e.name,
                "eval_name": e.llm_eval_name,
                "description": e.description,
                "enabled": e.enabled,
            }
            for e in evals
        ]

    def trace_source(self) -> TraceSource:
        """The task's traces as the tool loop reads them: each read opens its own
        database session, so the tools may run beside one another."""
        return EngineSource(self.task.id, self.task.org_id)

    def agent_prompt(self) -> AgenticPrompt:
        """The version of the saved agent prompt this run is given (`production`
        unless the request names another), on the model it runs on. Read once: every
        model call of the run uses the same version."""
        return self._runnable_prompt(AGENT_PROMPT_NAME)[0]

    def reader_prompt(self) -> AgenticPrompt:
        """The version of the saved sub-agent prompt this run is given, as
        `agent_prompt` reads the agent's. Read before any sub-agent starts: the sub-agents
        run on other threads, which do not use this engine's database session."""
        return self._runnable_prompt(READER_PROMPT_NAME)[0]

    def _runnable_prompt(self, name: str) -> tuple[AgenticPrompt, LLMClient]:
        if name not in self._runnable:
            saved, llm_client, _ = self.prompts.runnable_prompt(
                ARTHUR_SYSTEM_TASK_ID,
                name,
                self.versions.get(name, PRODUCTION_TAG),
            )
            self._runnable[name] = saved, llm_client
        return self._runnable[name]

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
        answer_only: bool = False,
        parent: Optional[TraceSpanBuilder] = None,
        saved: str = AGENT_PROMPT_NAME,
        name: str = EXPLORE_NAME,
        response_format: Optional[type[BaseModel]] = None,
    ) -> PromptCompletion:
        """Run one model call of a tool loop: `messages` (templates) with `tools`, on
        the model and settings of the saved prompt `saved`, recorded as an LLM span
        named `name` under `parent` (the engine's own when None), holding everything
        sent. The request carries a cache breakpoint on its last message, which the
        next call of the loop reads back. With `answer_only` the model may call none of
        the tools: they stay on the request, so the cache of them still holds. Bedrock
        refuses a tool choice of none, so there the model is only asked to answer, with
        no saved tool choice forcing a call: a call its reply still makes is not run
        (`answer_now`). With `response_format` a
        reply that calls no tool is JSON in that class's shape."""
        try:
            prompt_as_saved, llm_client = self._runnable_prompt(saved)
            provider = prompt_as_saved.require_configured_provider()
        except Exception as e:
            raise _as_route_answers(e) from None
        none_callable = answer_only and provider != ModelProvider.BEDROCK
        saved_config = prompt_as_saved.config or LLMConfigSettings.model_validate({})
        # Bedrock refuses none, but a saved choice that forces a tool call is lifted
        # so the reply can be the answer.
        answer_choice = (
            ToolChoiceEnum.NONE
            if none_callable
            else (
                ToolChoiceEnum.AUTO
                if answer_only and saved_config.tool_choice is not None
                else None
            )
        )
        prompt = prompt_as_saved.model_copy(
            update={
                "name": name,
                "messages": copy.deepcopy(messages),
                "tools": tools,
                # The saved version's response format is never sent: the answer's
                # shape is the code's (`response_format`, below).
                "config": saved_config.model_copy(
                    update={
                        "response_format": None,
                        **({"tool_choice": answer_choice} if answer_choice else {}),
                    },
                ),
            },
        )
        return self._run(
            prompt,
            llm_client,
            lambda completion_params: apply_conversation_caching(
                _with_response_format(
                    completion_params,
                    response_format,
                    native=shape_is_native(provider, prompt.model_name),
                ),
                provider=provider,
                model_name=prompt.model_name,
                cache_key=system_prompt_cache_key(name),
            ),
            variables,
            parent or self.parent,
        )

    def _run(
        self,
        prompt: AgenticPrompt,
        llm_client: LLMClient,
        prepare_params: CompletionParamsHook | None,
        variables: Mapping[str, str],
        parent: Optional[TraceSpanBuilder],
    ) -> PromptCompletion:
        completion_request = PromptCompletionRequest(
            variables=[
                VariableTemplateValue(name=name, value=value)
                for name, value in variables.items()
            ],
            stream=False,
        )
        if parent is None:
            raise RuntimeError("A prompt runs within a step of the analysis.")
        tracer = self.tracer
        span = tracer.start_llm_span(
            parent,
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


def shape_is_native(provider: ModelProvider, model_name: str) -> bool:
    """Whether LiteLLM sends a response format beside tools as the provider's own
    structured output. Where it does not, on Claude (through Anthropic, Vertex AI or
    Bedrock) and on Bedrock's other models, it stands the format in as one more tool,
    `json_tool_call`, and forces the model to call it when the request names no tool
    choice: the model could then call none of its own. Asked of the model's
    `supports_native_structured_output`, as LiteLLM asks it; a model it cannot look up
    is taken as not native. Other providers take the format as it is sent."""
    try:
        if provider == ModelProvider.BEDROCK:
            return bool(supports_native_structured_output(model_name, provider.value))
        if provider == ModelProvider.ANTHROPIC or (
            provider == ModelProvider.VERTEX_AI and "claude" in model_name.lower()
        ):
            return bool(
                AnthropicModelInfo.supports_model_capability(
                    model_name,
                    "supports_native_structured_output",
                    provider.value,
                ),
            )
    except Exception:
        return False
    return True


def _with_response_format(
    completion_params: dict[str, Any],
    response_format: Optional[type[BaseModel]],
    native: bool = True,
) -> dict[str, Any]:
    """`completion_params` asking for replies in the shape of `response_format`, as
    the JSON schema LiteLLM builds from the class. Not the class itself: given the
    class, the client parses the reply and raises on one that does not fit, so a reply
    cut short or refused would be lost with its cost, where the loop sends it back to
    be corrected (`read_answer`). Unless `native` (`shape_is_native`), no response
    format is sent: the schema is told in words at the end of the system message, on
    the messages built for this one request."""
    if response_format is None:
        return completion_params
    shape = type_to_response_format_param(response_format)
    if native or shape is None:
        completion_params["response_format"] = shape
        return completion_params
    words = SHAPE_IN_WORDS.format(schema=json.dumps(shape["json_schema"]["schema"]))
    messages = completion_params.setdefault("messages", [])
    system = [m for m in messages if m.get("role") == MessageRole.SYSTEM.value]
    if not system:
        messages.insert(0, {"role": MessageRole.SYSTEM.value, "content": words})
    elif isinstance(content := system[-1].get("content"), list):
        content.append({"type": "text", "text": words})
    else:
        system[-1]["content"] = f"{content or ''}\n\n{words}".lstrip()
    return completion_params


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


def _names_its_model(client: AnalysisEngine) -> bool:
    """The saved agent prompt names its own model, so it runs without a default one; a
    version saved with the 'empty' placeholder, or one that cannot be read, does not."""
    try:
        return bool(client.agent_prompt().model_provider != EMPTY_MODEL_PROVIDER)
    except Exception:
        return False


class OnboardingAnalysisService:
    """Builds the analysis of `task` for one request, on `db_session`, which the
    analysis uses until it ends: the session of the thread that runs it."""

    def __init__(self, db_session: Session, task: Task) -> None:
        self.db_session = db_session
        self.task = task

    def analysis(
        self,
        request: OnboardingAnalysisRequest,
        logger: logging.Logger,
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
            ),
            self.task.id,
            logger,
            tracer=tracer,
        )
