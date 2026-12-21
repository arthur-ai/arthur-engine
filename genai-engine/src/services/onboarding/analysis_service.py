"""The onboarding analysis: reads an agent task's recent traces once and returns one
result.

1. Read the window, widened when it held no traces (`TraceRead`).
2. With no traces, end `insufficient_traces`, still with the totals and span names.
3. Otherwise one model runs the saved `onboarding_agent` prompt of the Arthur system
   task and reads the traces with the trace and catalog tools (`_explore`). With no
   model to run there are no findings, only `analysis_needs_model`; when a call fails or
   no answer comes, only `analysis_could_not_run`. No rule stands in for the model.

GUARDRAIL spans count: a validate call made without a traceparent opens a trace whose
only spans are GUARDRAIL ones, so a validate-only agent still has traces to analyse.

A run is recorded as one trace in the Arthur system task: an AGENT root span with an LLM
span per model call and a TOOL span per tool call, written when the analysis ends.
`OnboardingAnalysisExecutor` runs it in the background on its own database session.
"""

import copy
import logging
import os
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, cast

import litellm
from arthur_common.models.llm_model_providers import (
    LLMTool,
    MessageRole,
    OpenAIMessage,
)
from pydantic import BaseModel
from sqlalchemy.orm import Session

from catalog.checks import CATALOG_KEYS, catalog_text
from clients.trace_providers import TraceSource
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.internal_schemas import Task
from schemas.onboarding_schemas import (
    AnalysisWindow,
    Finding,
    OnboardingAnalysisRequest,
    OnboardingAnalysisResult,
    OnboardingOutcome,
    OnboardingPolicy,
    OnboardingReport,
    SampleSummary,
    SkippedInsight,
)
from services.internal_agent.internal_agent_loop import (
    InternalAgentLoop,
    LoopOutcome,
    SendBack,
)
from services.internal_agent.internal_tools import RESULT_CHARS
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
    RECONSIDER,
    STILL_UNSURE,
    UNREAD_CITED,
    agent_definitions,
    first_message,
    reader_definitions,
    unread_cited,
    unusable,
)
from services.onboarding.answer import (
    build_answer_shape,
    build_ratings_shape,
    cited_text,
    decisions_of,
    read_answer,
    read_ratings,
    understanding_of,
)
from services.onboarding.in_process_engine import (
    DefaultModel,
    ExternalTraceReader,
    InProcessEngine,
    PromptCompletion,
    PromptRejected,
    TaskEval,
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
    MODEL_KEYS,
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
from services.onboarding.trace_picks import pick_traces
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)
from services.trace_tools.catalog_tools import trace_and_catalog_tool_set
from services.trace_tools.trace_tools import AgentProfile
from services.trace_tools.trace_tools import TraceRead as TraceReadArguments
from services.trace_tools.trace_tools import TraceToolSet
from utils.constants import (
    ARTHUR_SYSTEM_TASK_ID,
    EMPTY_MODEL_PROVIDER,
)

ANALYSIS_NAME = "onboarding_analysis"

# How much of the model's context one tool result may fill, and how full the
# conversation may get before its oldest tool results are cleared.
READ_SHARE = 0.25
CLEAR_SHARE = 0.6
CHARS_PER_TOKEN = 4
PICKED_TRACES_HEADING = (
    "Traces picked to cover failures, each tool, the slowest and longest runs and "
    "a few sessions, already read:"
)
PROFILE_NOT_READ = "(The profile could not be read here: call agent_profile.)"

# The engine's own log, apart from the job's logger, whose lines the wizard shows.
engine_logger = logging.getLogger(__name__)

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


# The level `Progress.touch` logs at: below info, so it is never a progress line. The
# job's logger takes it as word that the run is still working.
STILL_WORKING = logging.INFO - 1


class Progress:
    """The job's progress lines, logged at info. A line equal to the last one said is
    not said again."""

    def __init__(
        self,
        logger: logging.Logger,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.logger = logger
        self.clock = clock
        # (seconds since the analysis started, line)
        self.lines: list[tuple[float, str]] = []
        self._started = clock()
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

    def touch(self) -> None:
        """Tells the job the run is still working, with no line to show."""
        self.logger.log(STILL_WORKING, "Still working.")


class CallFailed(Exception):
    """A model call that failed on its last attempt or was refused; also raised when
    the agent prompt cannot be loaded or the tool loop gives no answer."""


class AnalysisEngine(Protocol):
    """What the analysis reads and runs. `run_tools` makes one model call on the saved
    prompt `saved`, recorded as `name` under `parent`, or under the engine's own
    `parent` when none is given."""

    parent: Optional[TraceSpanBuilder]

    def get(self, path: str, params: Mapping[str, Any]) -> Any: ...

    def default_model(self) -> Optional[DefaultModel]: ...

    def task_rules(self, task_id: Optional[str]) -> list[dict[str, Any]]: ...

    def task_evals(self, task_id: Optional[str]) -> list[TaskEval]: ...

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
        # None looks up time.sleep at each retry, so a patched one is honoured.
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
        task_id: Optional[str],
        logger: logging.Logger,
        tracer: Optional[InternalTraceService] = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.engine = engine
        self.task_id = task_id
        # The job's logger: its lines go to the Platform, and the wizard shows the
        # newest one.
        self.logger = logger
        self.tracer = tracer
        self.now = now
        self._calls: Optional[Calls] = None
        self._root: Optional[TraceSpanBuilder] = None
        self._progress = Progress(self.logger)
        # What the read and the tool loop counted, recorded on the root span.
        self._steps: dict[str, dict[str, Any]] = {}
        self._explored: dict[str, Any] = {}

    def run(self, request: OnboardingAnalysisRequest) -> OnboardingAnalysisResult:
        """The root span holds counts and verdicts only, nothing read from the traces."""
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
        (`TraceRead`). The model sees nothing taken from that read: it reads the traces
        through its tools."""
        start, end = request.window(self.now())
        # Lines are timed from the start of the run, not of the object.
        progress = self._progress = Progress(self.logger)
        progress.say(PLAN_LINE)
        step: dict[str, Any] = {}
        self._steps["read"] = step
        read = TraceRead.of(
            self.engine.get,
            self.task_id,
            start,
            end,
            request.eval_paths,
        )
        days = round((end - read.start).total_seconds() / 86400)
        step["traces"] = read.totals.traces
        step["analysed"] = len(read.traces)
        step["spans"] = len(read.rows)
        step["tool_sets"] = len(read.tallies.tool_sets)
        step["window_days"] = days
        window = AnalysisWindow(start=read.start, end=end)
        progress.say(
            read_line(read.totals, days, len(read.traces), len(read.window_traces)),
        )
        # Any trace at all is enough to run the model: how many is the model's to weigh.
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
        window: AnalysisWindow,
        widened: bool,
    ) -> tuple[list[Finding], list[SkippedInsight], OutlineDeclared]:
        client = self.engine
        declared = OutlineDeclared()
        needs_model = [
            SkippedInsight(kind="analysis_needs_model", reason=NEEDS_MODEL_REASON),
        ]
        could_not_run = [
            SkippedInsight(kind="analysis_could_not_run", reason=COULD_NOT_RUN_REASON),
        ]
        # The default model is needed only by a saved prompt that names no model.
        if not _names_its_model(client):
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

        calls = self._calls = Calls(client, attempts=EXPLORE_ATTEMPTS)
        progress = self._progress
        policies = list(request.policies)[:MAX_POLICIES_OFFERED]
        try:
            progress.say("Working out what your agent does.")
            understanding, checked, rules, declared, outcome = self._explore(
                read,
                calls,
                progress,
                policies,
                window,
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
        # The task's enabled rules run through validate: on the traces with a guardrail
        # span, or on every trace in the window when none has one.
        traces = len(read.window_traces)
        rule_keys = enabled_rule_keys(rules)
        already = {key: read.guardrail_traces or traces for key in rule_keys}
        spans = read.spans
        mark_relied_on(
            spans,
            read.span_tools,
            understanding.get("answers_rely_on") or [],
        )
        gaps = span_gaps(
            spans,
            read.calls_validate,
            read.model_call_outputs,
            complete=read.spans_complete,
        )
        findings = catalog_findings(
            traces,
            already,
            checked,
            gaps,
            coverage_notes(spans, gaps, read.calls_validate),
            lookup_caps(spans, read.calls_validate),
            keys=self._catalog_keys(CATALOG_KEYS),
        )
        return [
            Finding(
                kind="profile",
                title="Agent profile",
                detail=understanding_summary(understanding),
                basis="sample",
            ),
            *findings,
        ]

    @staticmethod
    def _describe_traces(
        tools: TraceToolSet,
        source: TraceSource,
        start: datetime,
        end: datetime,
    ) -> str:
        """The agent's profile, and the traces picked to cover it, read as trace_read
        reads them, so the model's first reply needs no search. A read that fails here
        is left to the model's own tool calls, as a tool call that fails is: the
        profile is kept when it was read, and no trace is counted as read."""
        try:
            profile = tools.agent_profile(
                AgentProfile(start_time=start.isoformat(), end_time=end.isoformat()),
            )
        except Exception as e:
            # The type, not the message: a message can quote the traces.
            engine_logger.warning(
                f"The agent's profile could not be read for the first message "
                f"({type(e).__name__}); the model reads it with its tools.",
            )
            profile = PROFILE_NOT_READ
        try:
            picked = pick_traces(source, start, end)
            if not picked:
                return profile
            read = tools.trace_read(TraceReadArguments(trace_ids=picked))
        except Exception as e:
            engine_logger.warning(
                f"The picked traces could not be read for the first message "
                f"({type(e).__name__}); the model reads traces with its tools.",
            )
            return profile
        return f"{profile}\n\n{PICKED_TRACES_HEADING}\n{read}"

    def _get_context_window_chars(self, saved: AgenticPrompt) -> int:
        """The context window of the model the prompt runs on, in characters, or 0
        when litellm does not know the model or the default model cannot be read."""
        if saved.model_provider != EMPTY_MODEL_PROVIDER:
            model = DefaultModel(
                provider=getattr(saved.model_provider, "value", saved.model_provider),
                model_name=saved.model_name,
            )
        else:
            try:
                default = self.engine.default_model()
            except Exception:
                return 0
            if default is None:
                return 0
            model = default
        try:
            info = litellm.get_model_info(
                model=model.model_name,
                custom_llm_provider=model.provider,
            )
        except Exception:
            return 0
        return (info.get("max_input_tokens") or 0) * CHARS_PER_TOKEN

    def _catalog_keys(self, keys: Sequence[str]) -> tuple[str, ...]:
        """The catalog items this run decides: no evals for traces sent from another
        tool, since Create can't set evals on them."""
        if self.task_id is not None:
            return tuple(keys)
        return tuple(key for key in keys if not key.startswith("eval."))

    def _explore(
        self,
        read: TraceRead,
        calls: Calls,
        progress: Progress,
        policies: list[OnboardingPolicy],
        window: AnalysisWindow,
        widened: bool,
    ) -> tuple[
        dict[str, Any],
        Any,
        list[dict[str, Any]],
        OutlineDeclared,
        LoopOutcome[Any],
    ]:
        """What the agent does and the checked recommendation, and how the run ended.

        The messages and tools are the saved agent prompt's; when that version does not
        fit the code (`unusable`), the ones shipped with the code, which the run
        records. A saved version without delegate fits, and runs without sub-agents.

        The first message holds nothing read from a trace. What the report says of the
        agent's model calls and declared tools comes from the traces the model read."""
        aliases = [p.alias for p in policies]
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
        context_chars = self._get_context_window_chars(saved)
        tools = trace_and_catalog_tool_set(
            source,
            result_chars=max(RESULT_CHARS, int(context_chars * READ_SHARE)),
            more=[sub_agents.tool()] if sub_agents is not None else [],
        )
        limits = replace(
            EXPLORE_LIMITS,
            clear_at_chars=max(
                EXPLORE_LIMITS.clear_at_chars or 0,
                int(context_chars * CLEAR_SHARE),
            ),
        )

        def read_ids() -> frozenset[str]:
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
            catalog=catalog_text(include_evals=self.task_id is not None),
            policies=_policies_text(policies) or "(none)",
            overview=self._describe_traces(tools, source, window.start, window.end),
            sub_agents=sub_agents_on,
            external=self.task_id is None,
        )

        answered: list[str] = []

        def accept(
            content: str,
        ) -> tuple[dict[str, Any], tuple[list[Decision], list[Decision]]]:
            # A reply that does not parse or is not complete is sent back as it is.
            given = read_answer(content, aliases, self._catalog_keys(MODEL_KEYS))
            understanding = understanding_of(given)
            parsed = decisions_of(given)
            answer = understanding, parsed
            # The loop sends an answer back only while rounds of tool calls remain,
            # and only once: unread traces first, then doubt.
            read_so_far = read_ids()
            unread = unread_cited(
                cited_text(given),
                read_so_far,
                source.own_trace_ids(),
            )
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
            answered.append(content)
            return answer

        def looking(round_number: int) -> None:
            if sub_agents is not None:
                sub_agents.new_reply()
            # Every round, so a long loop is not read as lost between its lines.
            progress.touch()
            if round_number == 1:
                progress.say("Reading your agent's traces.")

        # The model calls and tool calls sit directly under the run's AGENT span, as a
        # chatbot turn's do.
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
            limits=limits,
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
            response_format=build_answer_shape(
                self._catalog_keys(MODEL_KEYS),
                aliases,
            ),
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
        considered = [d for d in parsed[0] if d.strength == "consider"]
        if considered and answered:
            parsed = (
                self._reconsider(
                    calls,
                    messages,
                    variables,
                    sent,
                    answered[-1],
                    considered,
                    parsed[0],
                    lambda reason: unread_cited(
                        reason,
                        read_ids(),
                        source.own_trace_ids(),
                    ),
                ),
                parsed[1],
            )
            # The rating call is spent after the loop: counted with the loop's.
            step.update(_spent(before, calls.counts()))
        step["sure"] = understanding["sure"]
        checked = checked_from(*parsed, keys=self._catalog_keys(CATALOG_KEYS))
        step["missing"] = len(checked.missing)
        whole_by_id = dict(tools.read_traces)
        for sub_agent_tools in sub_agents.tool_sets if sub_agents else []:
            whole_by_id.update(cast(TraceToolSet, sub_agent_tools).read_traces)
        whole = list(whole_by_id.values())
        read.add_model_calls(whole)
        read.add_read_lookups(whole)
        return understanding, checked, rules, read_declared(whole), outcome

    def _reconsider(
        self,
        calls: Calls,
        messages: list[OpenAIMessage],
        variables: dict[str, str],
        sent: list[LLMTool],
        answer: str,
        considered: list[Decision],
        decisions: list[Decision],
        unread: Callable[[str], list[str]],
    ) -> list[Decision]:
        """The checks' strengths, with the ones left at consider asked about once more
        in a short reply that rates only them. Kept as they were if that call fails,
        and each one whose new reason cites a trace no one read (`unread`) is kept as
        it was: the reply cannot be sent back to read it."""
        keys = [d.name for d in considered]
        variables["reconsidered_answer"] = answer
        variables["reconsider"] = RECONSIDER.format(
            open="\n".join(f"- {d.name}: {d.reason}" for d in considered),
        )
        asked = [
            *messages,
            OpenAIMessage(role=MessageRole.AI, content="{{ reconsidered_answer }}"),
            OpenAIMessage(role=MessageRole.USER, content="{{ reconsider }}"),
        ]
        try:
            completion = calls.run(
                EXPLORE_NAME,
                variables,
                asked,
                sent,
                answer_only=True,
                response_format=build_ratings_shape(keys),
            )
        except CallFailed:
            return decisions
        rated = {
            d.name: d
            for d in read_ratings(completion.content, keys)
            if not unread(d.reason)
        }
        self._explored["reconsidered"] = {key: d.strength for key, d in rated.items()}
        return [rated.get(d.name, d) for d in decisions]

    def _sub_agents(self, source: TraceSource, calls: Calls) -> SubAgents:
        """The run's sub-agents: each reads one slice of the traces with the trace tools
        alone, on the saved sub-agent prompt, and reports back to the model.

        The sub-agent prompt is read here, on the analysis's thread: the sub-agents run on
        the tool calls' threads, which must not use the engine's database session.
        A version that does not fit the code is not run: the sub-agents send the text and
        tools shipped with the code, on the agent prompt's model when the sub-agent
        prompt cannot be read. A sub-agent's spend counts toward the run's."""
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
        progress = self._progress

        def ask(
            asked: list[OpenAIMessage],
            filled: dict[str, str],
            parent: Optional[TraceSpanBuilder],
            answer_only: bool,
        ) -> PromptCompletion:
            # The run's round of tool calls waits on its sub-agents: each of their
            # model calls tells the job the run is still working.
            progress.touch()
            return calls.run(
                READER_NAME,
                filled,
                asked,
                sent,
                answer_only=answer_only,
                parent=parent,
                saved=runs_on,
            )

        return SubAgents(
            tools=lambda: TraceToolSet(source),
            read_ids=lambda sub_agent_tools: cast(
                TraceToolSet,
                sub_agent_tools,
            ).read_trace_ids,
            messages=lambda task: (copy.deepcopy(messages), {"task": task}),
            ask=ask,
            limits=EXPLORE_SUB_AGENT_LIMITS,
            per_reply=EXPLORE_SUB_AGENTS_PER_REPLY,
            per_run=EXPLORE_SUB_AGENTS_PER_RUN,
            report_chars=EXPLORE_SUB_AGENT_REPORT_CHARS,
            name=READER_PROMPT_NAME,
            caller=ANALYSIS_NAME,
            tracer=self.tracer,
        )


def _policies_text(policies: list[OnboardingPolicy]) -> str:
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


def _names_its_model(client: AnalysisEngine) -> bool:
    """Whether the saved agent prompt names its own model, so it runs without a default
    one."""
    try:
        return bool(client.agent_prompt().model_provider != EMPTY_MODEL_PROVIDER)
    except Exception:
        return False


class OnboardingAnalysisService:
    """Builds the analysis of `task`, or of the traces sent with the request when the
    agent's traces are in another tool, for one request. `db_session` is the session
    of the thread that runs it, used until it ends."""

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
        )
