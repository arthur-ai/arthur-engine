"""Executor for the ONBOARDING_ANALYSIS job: the trace analysis behind onboarding.

The job runs before the application exists, so it loads no model and computes, uploads
or queues no metrics. It reads the agent's recent traces from the GenAI Engine through
its trace addresses (`onboarding_read`), once, and hands one result back:

1. Read the window (the last 30 days unless the spec says otherwise; a wider one when
   that held no traces): the trace list for the totals, and the light span rows of the
   newest traces for the tallies, the span names and the span profile (`ThreeStepRead`).
2. Below `min_traces` traces, end `insufficient_traces`, still with the totals and the
   span names seen, so transforms can be built.
3. Recommendations, as three saved prompts of the GenAI Engine's system task on its
   default model (`_three_step`): `onboarding_understand` over an outline of a few
   traces (`onboarding_outline`), `onboarding_understand_more` over more of them only
   when the first answer is not sure, then `onboarding_recommendation`, a strength and
   a sentence for each catalog item and organization policy.
   With no default model there are no findings, only a skipped `analysis_needs_model`;
   when a required call fails, only a skipped `analysis_could_not_run`. No rule stands
   in for the model.
4. Upload the one result.

FETCH_RAW_DATA_ENABLED does not stop the analysis: the traces are read and analysed on
this engine, and only the result, which carries no trace content, goes to the Platform.

Every trace read counts and is analysed, GUARDRAIL spans included. A validate call made
without a traceparent opens a trace of its own whose only spans are GUARDRAIL ones: a
validate-only agent has real traces to analyse, though no tool or retrieval spans.

The job spec is modelled here, because the pinned arthur-client predates the kind. The
upload goes through `OnboardingResultUploader`; its Platform implementation looks the
result route up in the installed client when it runs, so this module still loads under a
client without it, and the engine declares the kind on dequeue only when it is there.
"""

import logging
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    Protocol,
    Self,
    Sequence,
)

import arthur_client.api_bindings as api_bindings
from arthur_client.api_bindings import ApiClient
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from arthur_client_support import (
    ONBOARDING_RESULT_API,
    ONBOARDING_RESULT_METHOD,
    ONBOARDING_RESULT_MODEL,
)
from job_executors.onboarding_engine_client import CallFailed, Calls
from job_executors.onboarding_outline import Decision as ThreeStepDecision
from job_executors.onboarding_outline import Declared as OutlineDeclared
from job_executors.onboarding_outline import (
    NOT_ENOUGH_ACTIVITY,
    NO_FURTHER_TRACES,
    ORGANIZATION_ONLY_REASON,
    Tallies,
    choose,
    fit_outlines,
    kind_of,
    more_to_show,
    nothing_to_show,
    parse_recommendation,
    parse_understanding,
    read_declared,
    readable_name,
    recommend_blanks,
    row_tool,
    tally,
    understand_blanks,
    understand_more_blanks,
)
from job_executors.onboarding_read import (
    MAX_TRACES as THREE_STEP_TRACES,
)
from job_executors.onboarding_read import (
    count_traces,
    read_span_rows,
    read_whole_traces,
    read_widening_window,
    window_line,
)
from job_executors.onboarding_result import (
    CATALOG_KEYS,
    COULD_NOT_RUN_REASON,
    LABELS,
    MODEL_STRENGTH,
    NEEDS_INPUT,
    NEEDS_MODEL_REASON,
    PLAN_LINE,
    RETRIEVAL_KINDS,
    STRENGTH_WORDS,
    TOOL_KINDS,
    Checked,
    ItemDecision,
    Policy,
    PolicyDecision,
    PolicyRule,
    enabled_rule_keys,
    is_model_call,
    leaks,
    policies_text,
    public_span_name,
    shown,
)

ONBOARDING_WINDOW = timedelta(days=30)
UNDERSTAND_PROMPT = "onboarding_understand"
UNDERSTAND_MORE_PROMPT = "onboarding_understand_more"
RECOMMENDATION_PROMPT = "onboarding_recommendation"

# Not the job's logger, which sends what it logs to the Platform: a traceback logged here
# stays in the engine's own log.
engine_logger = logging.getLogger(__name__)

# The OpenInference span kind the GenAI Engine gives the span around a validate call.
GUARDRAIL_SPAN_KIND = "GUARDRAIL"

# The Platform's bounds on `span_names`: it refuses an upload with more names, or with a
# longer one. A transform matches a span by its exact name, so a name too long to send
# is dropped rather than cut, and past the count the most frequent names are kept.
MAX_SPAN_NAMES = 2000
MAX_SPAN_NAME_LENGTH = 512


class OnboardingAddress(BaseModel):
    """Where the traces are, on the source side: a GenAI Engine task, or a provider's
    project. The Platform sets exactly one."""

    task_id: str | None = None
    provider_project: str | None = None


class OnboardingPolicyRule(BaseModel):
    name: str
    metric_name: str
    measures: str | None = None


class OnboardingPolicy(BaseModel):
    """An organization policy the user can attach, as the Platform names it to the
    analysis: by alias (P1, P2, …), never by id. The Platform maps a
    `policy.match.<alias>` finding back to the policy and drops an alias it did not send.
    """

    alias: str
    name: str
    description: str | None = None
    rules: list[OnboardingPolicyRule] = Field(default_factory=list)

    @field_validator("rules", mode="before")
    @classmethod
    def _no_rules_if_null(cls, value: Any) -> Any:
        return [] if value is None else value


class OnboardingAnalysisJobSpec(BaseModel):
    """The ONBOARDING_ANALYSIS job spec, until arthur-client publishes its own.

    The traces are read from the GenAI Engine's trace addresses, not through the
    connector: `connector_id`, `sample_size`, `sample` and `max_spans` are still taken,
    since the Platform sends them, but nothing reads them but the job's own trace,
    which records the connector and the sample size asked for.
    """

    connector_id: str
    address: OnboardingAddress
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    min_traces: int = Field(default=10, ge=1)
    sample_size: int = Field(default=500, ge=1)
    sample: Literal["spread", "newest"] = "spread"
    max_spans: int = Field(default=10_000, ge=1)
    policies: list[OnboardingPolicy] = Field(default_factory=list)
    # The attribute paths the Platform's eval catalog reads. The analysis counts, per
    # span it reports, how many traces carry each; empty from a Platform that does not
    # send them, and then nothing is counted.
    eval_paths: list[str] = Field(default_factory=list)

    @field_validator("start_timestamp", "end_timestamp")
    @classmethod
    def _utc_if_naive(cls, value: datetime | None) -> datetime | None:
        # The window's other end may be the engine's aware clock, and the two are
        # subtracted: a timestamp without an offset is read as UTC.
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        end = self.end_timestamp or now
        start = self.start_timestamp or end - ONBOARDING_WINDOW
        return start, end


# The result below mirrors the Platform's `PutOnboardingAnalysisResult`, which refuses
# any field it does not declare: the result is saved on the Platform, and an undeclared
# field is the easiest way for trace content to reach it. A field added here must be
# added there first.


class _EngineReport(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OnboardingOutcome(str, Enum):
    COMPLETED = "completed"
    INSUFFICIENT_TRACES = "insufficient_traces"
    FAILED = "failed"


class OnboardingErrorCode(str, Enum):
    PROVIDER_ERROR = "provider_error"
    INTERNAL = "internal"


class OnboardingError(_EngineReport):
    code: OnboardingErrorCode
    message: str


class AnalysisWindow(_EngineReport):
    start: datetime
    end: datetime


class TracesOnDay(_EngineReport):
    date: date
    traces: int


class TracesInHour(_EngineReport):
    hour_utc: int
    traces: float


class Totals(_EngineReport):
    """Counts over every trace read in the window."""

    basis: Literal["window"] = "window"
    traces: int
    sessions: int
    end_users: int
    error_rate: float | None
    p95_latency_ms: float | None
    token_cost: float | None
    # TODO: the currency the engine reports; agentic data retrieval does not carry it yet,
    # and the analysis must never assume USD.
    currency: str | None = None
    traces_per_day: list[TracesOnDay]
    traces_per_hour_avg: list[TracesInHour]
    quietest_hour_utc: int | None


class SampleSummary(_EngineReport):
    basis: Literal["sample"] = "sample"
    traces: int


class Finding(_EngineReport):
    kind: str
    title: str
    detail: str | None = None
    basis: Literal["window", "sample"]
    values: dict[str, float] = Field(default_factory=dict)


class SkippedInsight(_EngineReport):
    kind: str
    reason: str


class SpanPath(_EngineReport):
    """On how many of the traces holding a span the first span of that name, which is
    the one a transform reads, carries an attribute path."""

    path: str
    present: int
    total: int


class SpanProfile(_EngineReport):
    """A span name with its kind and its average place in a trace by start time (0
    for the first span), so the Platform can wire a transform to, say, the agent's
    last LLM span. Names and kinds only, never content."""

    name: str
    kind: str
    position: float
    traces: int
    # A TOOL or RETRIEVER span whose output comes from outside the organization, which
    # prompt injection reads. The analysis does not tell this, so it is never set; the
    # Platform still takes the field.
    reaches_outside: bool = False
    # A retriever: reference material the answer can be checked against, which
    # hallucination and groundedness read.
    reference: bool = False
    # A tool span the model said the agent's answers rely on, and not reference
    # material: a look-up (a snow report, a product, a bill) whose result an answer may
    # repeat. The report lists them (`lookup_tools`) for the user to tick at Create; the
    # flag itself stays in the analysis.
    lookup: bool = Field(default=False, exclude=True)
    # Kind LLM, or a span of another kind whose attributes record a model call (a
    # framework that records its model calls as CHAIN spans): what the trace checks and
    # evals read. The Platform's catalog must read the same field.
    model_call: bool = False
    # Kind TOOL, or another kind the analysis found recording a tool step (an UNKNOWN
    # span whose attributes name the tool): what tool selection reads.
    tool_call: bool = False
    # Per path the job spec named, how many of the traces holding the span carry it.
    # None when the spec named none: the Platform then wires as before.
    paths: list[SpanPath] | None = None

    @model_serializer(mode="wrap")
    def _no_paths_key_without_counts(self, handler: Any) -> Any:
        # A Platform that sends no paths refuses any field it does not declare, a null
        # one included: without counts, the key is left out.
        data = handler(self)
        if isinstance(data, dict) and data.get("paths") is None:
            data.pop("paths", None)
        return data


class LookupTool(_EngineReport):
    """A look-up tool the user can tick at Create, so hallucination or groundedness
    checks each answer against what it returned: the tools a TOOL span records, and
    the span's name, which the check reads."""

    name: str
    span_name: str
    # What the tool declares it does, for the tick list: whitespace collapsed, at most
    # MAX_LOOKUP_DESCRIPTION characters; None when it declares nothing, or when
    # `leaks` flags it.
    description: str | None = None


# The longest look-up tool description the report carries.
MAX_LOOKUP_DESCRIPTION = 160


def lookup_description(texts: Iterable[str]) -> str | None:
    """The declared descriptions of a look-up span's tools, as the tick list shows them."""
    text = "; ".join(" ".join(t.split()) for t in texts if t and t.strip())
    if not text or leaks(text):
        return None
    if len(text) > MAX_LOOKUP_DESCRIPTION:
        text = text[: MAX_LOOKUP_DESCRIPTION - 1].rstrip() + "…"
    return text


class OnboardingReport(_EngineReport):
    """The facts a run found. Nothing here is trace content."""

    window: AnalysisWindow
    totals: Totals
    sample: SampleSummary | None = None
    calls_validate: bool | None = None
    span_names: list[str] = Field(default_factory=list)
    spans: list[SpanProfile] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    skipped: list[SkippedInsight] = Field(default_factory=list)
    baselines: dict[str, dict[str, dict[str, float]]] = Field(default_factory=dict)
    lookup_tools: list[LookupTool] = Field(default_factory=list)


class OnboardingAnalysisResult(_EngineReport):
    """The one result a run uploads: how it ended, and what it found unless it failed."""

    outcome: OnboardingOutcome
    error: OnboardingError | None = None
    report: OnboardingReport | None = None

    @model_validator(mode="after")
    def matches_outcome(self) -> Self:
        failed = self.outcome == OnboardingOutcome.FAILED
        if failed != (self.error is not None):
            raise ValueError("error is set when, and only when, outcome is failed.")
        if failed != (self.report is None):
            raise ValueError(
                f"A {self.outcome.value} result {'carries no' if failed else 'needs a'} report.",
            )
        return self


class OnboardingResultUploader(Protocol):
    def upload(
        self,
        job_id: str,
        job_run_id: str,
        result: OnboardingAnalysisResult,
    ) -> None: ...


class OnboardingResultNotSent(Exception):
    """The result could not be prepared for upload, so nothing reached the Platform for
    this attempt and a failed result may still be sent in its place."""


class OnboardingAnalysisFailed(Exception):
    """An onboarding analysis failed. Names only the original exception's type: the
    job's logger sends what it logs to the Platform, and a message can quote the traces.
    """


class PlatformOnboardingResultUploader:
    """Uploads the result to the Platform's onboarding result route for this attempt:
    PUT /api/v1/jobs/{job_id}/runs/{job_run_id}/onboarding_result.

    Only the engine the job was handed to may call it. An identical upload for the same
    attempt is a no-op there and a different one is a 409, so a retried call is safe.

    The route and its body model are looked up in the installed client when the upload
    runs, not imported: the pinned client predates them, and this module is imported at
    engine start whatever the client.
    """

    def __init__(self, api_client: ApiClient) -> None:
        self.api_client = api_client

    def upload(
        self,
        job_id: str,
        job_run_id: str,
        result: OnboardingAnalysisResult,
    ) -> None:
        result_api = getattr(api_bindings, ONBOARDING_RESULT_API, None)
        body_model = getattr(api_bindings, ONBOARDING_RESULT_MODEL, None)
        if result_api is None or body_model is None:
            raise NotImplementedError(
                "This engine's arthur-client has no onboarding result route; "
                "the onboarding analysis result cannot be uploaded.",
            )
        # The client's model is built from the same JSON the Platform receives, so a
        # field the Platform does not declare fails here, before anything is sent.
        try:
            body = body_model.from_dict(result.model_dump(mode="json"))
        except Exception as e:
            raise OnboardingResultNotSent(type(e).__name__) from e
        getattr(result_api(self.api_client), ONBOARDING_RESULT_METHOD)(
            job_id=job_id,
            job_run_id=job_run_id,
            put_onboarding_analysis_result=body,
        )


# The wizard shows the newest line the job logged, and the Platform times out an
# analysis whose job goes quiet, so the job logs something at least this often while it
# works: a line per page read, before and after each step, and a heartbeat while one
# call or page runs long.
HEARTBEAT_SECONDS = 8.0
# Said before the few traces picked are read in full, and the few more for the follow-up.
OUTLINE_LINE = "Reading a few of them in full to work out what your agent does."
MORE_LINE = "Reading a few more in full to be sure what your agent does."


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"


def read_line(totals: Totals, days: float, analysed: int) -> str:
    """What the read found: how many traces the window of `days` holds, every one
    counted, and how many of the newest are looked at closely (`analysed`, their
    steps tallied), which can be fewer."""
    if not totals.traces:
        return f"Found no traces from the last {days:g} days."
    parts = [
        _count(n, noun)
        for n, noun in ((totals.sessions, "session"), (totals.end_users, "user"))
        if n
    ]
    found = f"Found {_count(totals.traces, 'trace')} from the last {days:g} days"
    if parts:
        found += f" ({', '.join(parts)})"
    if analysed >= totals.traces:
        closely = "it" if totals.traces == 1 else "all of them"
    else:
        closely = f"the newest {analysed:,}"
    return f"{found}; looking closely at {closely}."


def heartbeat_line(line: str, seconds: float) -> str:
    """`line` again, marked as the job still on it after `seconds`: never the same text
    twice, and the wizard strips the mark to keep showing the line it has."""
    minutes, secs = divmod(int(seconds), 60)
    return f"{line} (still working, {minutes}:{secs:02d})"



class Progress:
    """The job's progress lines, and the heartbeat that keeps a long wait from going
    silent. A line equal to the last one said is not said again, and a heartbeat repeats
    the last line with how long the job has been on it, so no line logged is the same as
    the one before it. Lines from any thread go through the job's logger, at info."""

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
            self.logger.info(line)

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



class OnboardingEngineMissing(Exception):
    """No GenAI Engine to read the traces from: this engine has no
    GENAI_ENGINE_INTERNAL_HOST and GENAI_ENGINE_INTERNAL_API_KEY."""


class OnboardingAnalysisExecutor:
    def __init__(
        self,
        uploader: OnboardingResultUploader,
        logger: logging.Logger,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        engine_client: Any = None,
    ) -> None:
        self.uploader = uploader
        self.logger = logger
        self.now = now
        # The GenAI Engine the traces are read from and the saved prompts run on
        # (`HttpEngineClient`); None when this engine has none configured, and
        # the analysis then fails.
        self.engine_client = engine_client

    def execute(
        self,
        job_id: str,
        job_run_id: str,
        spec: OnboardingAnalysisJobSpec | dict[str, Any],
    ) -> OnboardingAnalysisResult:
        """Run the analysis and upload its result.

        `spec` may be the job spec as the Platform sent it: it is validated here, so a
        malformed one is also reported to the wizard as a failed result.
        """
        started = self.now()
        self._steps: list[dict[str, Any]] = []
        self._calls: Calls | None = None
        parsed: OnboardingAnalysisJobSpec | None = None
        try:
            parsed = OnboardingAnalysisJobSpec.model_validate(spec)
            result = self._analyse(parsed)
        except Exception as e:
            self._report_session(started, parsed, None, e)
            self._report_failure(job_id, job_run_id, e)
            raise
        self.logger.info(f"Onboarding analysis {job_id} ended {result.outcome.value}")
        try:
            self.uploader.upload(job_id, job_run_id, result)
        except OnboardingResultNotSent as e:
            # Nothing was sent for this attempt. After a send that failed the Platform
            # may hold the result already, so only this case reports a different one.
            self._report_session(started, parsed, None, e)
            self._report_failure(job_id, job_run_id, e)
            raise
        except Exception as e:
            self._report_session(started, parsed, result, e)
            raise
        # Recorded once the upload is settled, so the trace says what the wizard got.
        self._report_session(started, parsed, result, None)
        return result

    @contextmanager
    def _step(self, name: str) -> Iterator[dict[str, Any]]:
        """Time one step for the analysis's trace; the caller adds its counts."""
        started = self.now()
        counts: dict[str, Any] = {}
        yield counts
        self._steps.append(
            {
                "name": name,
                "started_at": started.isoformat(),
                "ended_at": self.now().isoformat(),
                "attributes": counts,
            },
        )

    def _report_session(
        self,
        started: datetime,
        spec: OnboardingAnalysisJobSpec | None,
        result: OnboardingAnalysisResult | None,
        error: Exception | None,
    ) -> None:
        """Best effort: record the whole analysis in the engine's system task, so the
        trace of its prompt calls covers the job from start to end, like the chatbot's
        trace of a turn. Counts and verdicts only: nothing read from the traces."""
        report = getattr(self.engine_client, "report_session", None)
        if report is None:
            return
        report_body = result.report if result else None
        summary: dict[str, Any] = {
            "started_at": started.isoformat(),
            "ended_at": self.now().isoformat(),
            "status": (
                "error"
                if error or (result and result.outcome == OnboardingOutcome.FAILED)
                else "ok"
            ),
            "status_message": f"{type(error).__name__}" if error else None,
            "input": (
                {
                    "agent_task_id": spec.address.task_id,
                    "connector_id": spec.connector_id,
                    "sample_size": spec.sample_size,
                }
                if spec
                else {}
            ),
            "output": {
                "outcome": result.outcome.value if result else "failed",
                "traces_read": report_body.totals.traces if report_body else 0,
                "findings": {
                    f.kind: verdict
                    for f in (report_body.findings if report_body else [])
                    if (verdict := _session_verdict(f)) is not None
                },
                "skipped": [
                    f"{s.kind}: {s.reason}"
                    for s in (report_body.skipped if report_body else [])
                ],
                "llm_calls": self._calls.calls if self._calls else 0,
                "cost_usd": round(self._calls.cost_usd if self._calls else 0.0, 4),
            },
            "steps": self._steps,
        }
        try:
            report(summary)
        except Exception as e:
            self.logger.warning(
                f"Could not record the analysis in the engine's system task ({type(e).__name__})",
            )

    def _report_failure(self, job_id: str, job_run_id: str, error: Exception) -> None:
        """Best effort: tell the wizard the run failed, so it need not wait out its timeout.

        The message names the exception type only: a message can echo what was read.
        """
        # TODO: report a source or model provider that refused or failed as
        # `provider_error`, once the read and the prompt calls say which they were.
        result = OnboardingAnalysisResult(
            outcome=OnboardingOutcome.FAILED,
            error=OnboardingError(
                code=OnboardingErrorCode.INTERNAL,
                message=f"The analysis failed ({type(error).__name__}).",
            ),
        )
        try:
            self.uploader.upload(job_id, job_run_id, result)
        except Exception as upload_error:
            # Its traceback carries `error` as context, and so what `error` quoted.
            self.logger.error(
                f"Could not upload the failed result of onboarding analysis {job_id} "
                f"({type(upload_error).__name__})",
            )
            engine_logger.error(
                f"Could not upload the failed result of onboarding analysis {job_id}",
                exc_info=True,
            )

    def _analyse(self, spec: OnboardingAnalysisJobSpec) -> OnboardingAnalysisResult:
        """Every number the result carries comes from one read of the GenAI Engine's
        trace addresses (`ThreeStepRead`)."""
        start, end = spec.window(self.now())
        progress = self._progress = Progress(self.logger)
        progress.say(PLAN_LINE)
        if spec.address.task_id is None:
            # TODO: read a provider's project.
            raise NotImplementedError(
                "Onboarding analysis reads only traces in a GenAI Engine task so far.",
            )
        client = self.engine_client
        if getattr(client, "get", None) is None:
            raise OnboardingEngineMissing()
        with progress.waiting(), self._step("read") as step:
            read = ThreeStepRead.of(
                client.get,
                str(spec.address.task_id),
                start,
                end,
                spec.eval_paths,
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
        if read.totals.traces < spec.min_traces:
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
        findings, skipped, declared = self._three_step(spec, read)
        progress.say("Done.")
        return OnboardingAnalysisResult(
            # Traces, but nothing in them to tell what the agent does.
            outcome=OnboardingOutcome.INSUFFICIENT_TRACES
            if NOT_ENOUGH_ACTIVITY_SKIPPED in skipped
            else OnboardingOutcome.COMPLETED,
            report=OnboardingReport(
                window=window,
                totals=read.totals,
                sample=SampleSummary(traces=len(read.traces)),
                calls_validate=read.calls_validate,
                span_names=read.span_names,
                spans=read.spans,
                lookup_tools=lookup_tools(
                    read.spans, read.span_tools, declared.tool_descriptions
                ),
                findings=findings,
                skipped=skipped,
            ),
        )

    def _three_step(
        self,
        spec: OnboardingAnalysisJobSpec,
        read: "ThreeStepRead",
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
        client = self.engine_client
        declared = OutlineDeclared()
        needs_model = [
            SkippedInsight(kind="analysis_needs_model", reason=NEEDS_MODEL_REASON)
        ]
        could_not_run = [
            SkippedInsight(kind="analysis_could_not_run", reason=COULD_NOT_RUN_REASON)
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

        calls = self._calls = Calls(client, self.logger)
        progress = getattr(self, "_progress", None) or Progress(self.logger)
        policies = list(spec.policies)[:MAX_POLICIES_OFFERED]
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
                    tallies, declared, whole, [why for _, why in chosen]
                )
                step["outlined"] = len(whole)
                step["chars"] = sum(len(v) for v in blanks.values())
                empty = step["nothing_to_show"] = nothing_to_show(
                    tallies, declared, whole
                )
            if empty:
                # No model is asked about an agent no one could describe.
                self.logger.info(NOT_ENOUGH_ACTIVITY)
                return [], [NOT_ENOUGH_ACTIVITY_SKIPPED], declared
            progress.say("Working out what your agent does.")
            with self._step("understand") as step, progress.waiting():
                before = calls.counts()
                content = calls.run(UNDERSTAND_PROMPT, blanks).content
                step.update(_spent(before, calls.counts()))
                understanding = parse_understanding(content)
                if understanding is None:
                    raise CallFailed(
                        f"{UNDERSTAND_PROMPT} reply was not an understanding"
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
                                get, [trace_id for trace_id, _ in chosen_more]
                            ).values()
                        )
                        step["outlined"] = len(more)
                        second = parse_understanding(
                            calls.run(
                                UNDERSTAND_MORE_PROMPT,
                                understand_more_blanks(
                                    tallies,
                                    shown,
                                    content.strip(),
                                    more,
                                    reasons=[why for _, why in chosen_more],
                                ),
                            ).content,
                        )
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
                client.task_rules(spec.address.task_id)
                if hasattr(client, "task_rules")
                else []
            )
            with self._step("recommend") as step, progress.waiting():
                before = calls.counts()
                content = calls.run(
                    RECOMMENDATION_PROMPT,
                    recommend_blanks(
                        understanding,
                        tallies,
                        bool(read.calls_validate),
                        policies_text(
                            [
                                Policy(
                                    p.alias,
                                    p.name,
                                    p.description or "",
                                    tuple(
                                        PolicyRule(
                                            r.name, r.metric_name, r.measures or ""
                                        )
                                        for r in p.rules
                                    ),
                                )
                                for p in policies
                            ],
                        ),
                        rules,
                        [*whole, *more],
                    ),
                ).content
                step.update(_spent(before, calls.counts()))
                parsed = parse_recommendation(content, MODEL_KEYS, aliases)
                if parsed is None:
                    raise CallFailed(
                        f"{RECOMMENDATION_PROMPT} reply was not a recommendation"
                    )
                checked = _three_step_checked(*parsed)
                step["missing"] = len(checked.missing)
                step["reasons_withheld"] = sum(
                    d.reason_dropped for d in checked.items.values()
                ) + sum(not p.reason for p in checked.policies)
        except CallFailed as e:
            self.logger.warning(f"The analysis could not finish ({e}).")
            return [], could_not_run, declared
        # The checks already in place are the task's own enabled rules, which the agent
        # runs through validate: on the traces with a guardrail span, or every trace in
        # the window when none has one.
        traces = len(read.window_traces)
        rule_keys = enabled_rule_keys(rules)
        already = {key: read.guardrail_traces or traces for key in rule_keys}
        spans = read.spans
        # The tools or retrieval steps the model said the answers rest on are look-ups.
        mark_relied_on(spans, read.span_tools, understanding.get("answers_rely_on") or [])
        gaps = span_gaps(spans, read.calls_validate, read.model_call_outputs)
        findings = [
            Finding(
                kind="profile",
                title="Agent profile",
                detail=understanding_summary(understanding, no_further),
                basis="sample",
            ),
            *_findings(
                traces,
                already,
                checked,
                gaps,
                coverage_notes(spans, gaps, read.calls_validate),
                lookup_caps(spans, read.calls_validate),
            ),
        ]
        skipped = [
            SkippedInsight(kind=key, reason="analysis_could_not_run")
            for key in checked.missing
        ]
        return findings, skipped, declared


def _session_verdict(finding: Finding) -> str | None:
    """A finding's verdict for the job's trace: yes or no, and None for a finding that
    gives none."""
    if "fired" in finding.values:
        return "yes" if finding.values["fired"] else "no"
    return None


MAX_TITLE_LENGTH = 300
MAX_DETAIL_LENGTH = 2000

# Every outlined trace and the tallies are empty: no model call is made.
NOT_ENOUGH_ACTIVITY_SKIPPED = SkippedInsight(
    kind="analysis_not_enough_activity", reason=NOT_ENOUGH_ACTIVITY
)
# The organization's policies the recommendation matches, at most.
MAX_POLICIES_OFFERED = 20


def _spent(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """What the calls between two `Calls.counts()` cost."""
    return {
        k: round(after[k] - before[k], 4) if k == "cost_usd" else after[k] - before[k]
        for k in after
    }


LLM_SPAN_KIND = "LLM"
TOOL_SPAN_KIND = "TOOL"
RETRIEVER_SPAN_KIND = "RETRIEVER"
NO_LLM_SPANS = "Arthur couldn't find the model calls in this agent's traces"
NO_RETRIEVAL_SPANS = (
    "Arthur couldn't find retrieved or looked-up material in this agent's traces"
)
NO_TOOL_SPANS = "Arthur couldn't find tool calls in this agent's traces"
# The most a grounding check shows when its only reference material is look-up tools,
# none ticked yet: worth considering.
LOOKUP_ONLY_STRENGTH = 1
# Tool selection reads the tool calls a model call returned, which only an LLM span
# records where the eval looks for them (its output messages).
NO_READABLE_TOOL_CHOICE = (
    "This agent's traces record its model calls as generic steps, so Arthur can't yet "
    "read which tool the model chose"
)
# The catalog checks that, run as continuous evals, read the agent's LLM spans.
_TRACE_CHECKS = (
    "guardrail.prompt_injection",
    "guardrail.pii",
    "guardrail.toxicity",
    "guardrail.hallucination",
)


def mark_retrievers(spans: list[SpanProfile]) -> None:
    """Marks each RETRIEVER span as reference material: what it returns is what the
    answer can be checked against, which hallucination and groundedness read."""
    for s in spans:
        s.reference = s.kind == RETRIEVER_SPAN_KIND

def lookup_tools(
    spans: list[SpanProfile],
    span_tools: Mapping[str, set[str]] | None = None,
    descriptions: Mapping[str, str] | None = None,
) -> list[LookupTool]:
    """The look-up spans, by name, each with the tools it records and what they
    declare they do."""
    out = []
    for s in sorted(spans, key=lambda s: s.name):
        if not s.lookup:
            continue
        tools = sorted((span_tools or {}).get(s.name) or {s.name})
        out.append(
            LookupTool(
                name=", ".join(tools),
                span_name=s.name,
                description=lookup_description(
                    (descriptions or {}).get(t, "") for t in tools
                ),
            )
        )
    return out


def mark_paths(
    spans: list[SpanProfile],
    paths: Sequence[str],
    counts: Mapping[tuple[str, str], list[int]],
) -> None:
    """Gives each span its path counts, when the job spec named paths."""
    if not paths:
        return
    for s in spans:
        s.paths = [
            SpanPath(path=p, present=counts.get((s.name, p), [0, 0])[1], total=counts.get((s.name, p), [0, 0])[0])
            for p in paths
        ]


# What the Platform's eval catalog reads, item by item: the same picks and paths as its
# `pick_spans` and `targets_for`, so an item it would refuse is unavailable here too.
INPUT_PATH = "attributes.input.value"
OUTPUT_PATH = "attributes.output.value"
LLM_OUTPUT_MESSAGES_PATH = "attributes.llm.output_messages"
RETRIEVED_DOCUMENTS_PATH = "attributes.retrieval.documents"
MAX_OUTSIDE_SPANS = 5
MAX_REFERENCE_SPANS = 3
# The share of the traces holding a span that must carry a path for an item reading it
# to be offered; the Platform's catalog uses the same bar.
PATH_COVERAGE_BAR = 0.9
# The share of the traces holding a model-call span whose first such span must carry an
# output value for tool selection to read it.
OUTPUT_VALUE_SHARE = 0.9
Target = list[tuple[str, str]]  # (span name, path)


def _busiest(spans: list[SpanProfile]) -> list[SpanProfile]:
    return sorted(spans, key=lambda s: (-s.traces, s.name))


def catalog_targets(spans: list[SpanProfile]) -> dict[str, list[Target]]:
    """Per catalog item, the (span, path) pairs each of its continuous evals reads."""
    llms = sorted(
        (s for s in spans if s.kind == LLM_SPAN_KIND or s.model_call),
        key=lambda s: (s.position, s.name),
    )
    if not llms:
        return {}
    first, last = llms[0].name, llms[-1].name
    first_kind = next((s.name for s in llms if s.kind == LLM_SPAN_KIND), None)
    outside = _busiest([s for s in spans if s.reaches_outside])[:MAX_OUTSIDE_SPANS]
    reference = _busiest(
        [s for s in spans if s.reference or s.kind == RETRIEVER_SPAN_KIND]
    )[:MAX_REFERENCE_SPANS]
    question, answer = (first, INPUT_PATH), (last, OUTPUT_PATH)
    grounded = [
        [
            question,
            (
                s.name,
                RETRIEVED_DOCUMENTS_PATH
                if s.kind == RETRIEVER_SPAN_KIND
                else OUTPUT_PATH,
            ),
            answer,
        ]
        for s in reference
    ]
    tool_choice = (
        [[(first_kind, INPUT_PATH), (first_kind, LLM_OUTPUT_MESSAGES_PATH)]]
        if first_kind
        else [[(first, INPUT_PATH), (first, OUTPUT_PATH)]]
    )
    return {
        "guardrail.prompt_injection": [[question]] + [[(s.name, OUTPUT_PATH)] for s in outside],
        "guardrail.pii": [[question], [answer]],
        "guardrail.toxicity": [[question], [answer]],
        "guardrail.hallucination": grounded,
        "eval.groundedness": grounded,
        "eval.tool_selection": tool_choice,
        "eval.goal_accuracy": [[question, answer]],
        "eval.response_relevance": [[question, answer]],
    }


def input_check(spans: list[SpanProfile]) -> tuple[dict[str, str], dict[str, str]]:
    """The items whose inputs too few traces carry, with the numbers, and the items
    some traces lack an input of, with how many. A span without counts passes."""
    by_name = {s.name: s for s in spans}
    gaps: dict[str, str] = {}
    notes: dict[str, str] = {}
    for key, targets in catalog_targets(spans).items():
        if not targets:
            continue
        kept, refused, partial = 0, [], []
        for target in targets:
            short, lacking = [], []
            for name, path in target:
                span = by_name.get(name)
                counts = {p.path: p for p in span.paths or []} if span else {}
                if path not in counts:
                    continue
                present, total = counts[path].present, counts[path].total
                where = path.removeprefix("attributes.")
                if total == 0 or present < PATH_COVERAGE_BAR * total:
                    short.append(
                        f"{where} is found on {present} of {total} recent traces with {name}"
                    )
                elif present < total:
                    lacking.append(
                        f"{total - present} of {total} recent traces lack {where} on "
                        f"{name}; the eval records an error on those"
                    )
            if short:
                refused.extend(short)
            else:
                kept += 1
                partial.extend(lacking)
        if not kept:
            gaps[key] = "Arthur can't find what this check reads: " + "; ".join(
                dict.fromkeys(refused)
            )
            continue
        partial.extend(f"not wired where {r}" for r in refused)
        if partial:
            notes[key] = "; ".join(dict.fromkeys(partial))
    return gaps, notes


def coverage_notes(
    spans: list[SpanProfile],
    gaps: Mapping[str, str],
    calls_validate: bool | None,
) -> dict[str, str]:
    """The notes from `input_check` for the offered items that read stored traces: the
    evals, and a check only when it runs as a continuous eval, as `span_gaps` has it.
    A check validate runs screens what the agent sends, which no stored path holds."""
    trace_checks = _TRACE_CHECKS if calls_validate is False else ()
    return {
        k: v
        for k, v in input_check(spans)[1].items()
        if k not in gaps and (not k.startswith("guardrail.") or k in trace_checks)
    }


def mark_model_calls(
    spans: list[SpanProfile], names: set[str], tool_names: set[str] = frozenset()
) -> None:
    """Marks each span name that records model calls, LLM kind or not, and each that
    records tool steps, TOOL kind or not. A retriever is reference material, not a tool
    the model chose, so it never enables tool selection."""
    for s in spans:
        s.model_call = s.kind == LLM_SPAN_KIND or s.name in names
        s.tool_call = s.kind == TOOL_SPAN_KIND or (
            s.name in tool_names and s.kind not in RETRIEVAL_KINDS
        )


def span_gaps(
    spans: list[SpanProfile],
    calls_validate: bool | None,
    model_call_outputs: Iterable[str] = (),
) -> dict[str, str]:
    """The catalog items Create cannot wire to this agent's spans, with why. The same
    rules as the Platform's onboarding eval catalog, which builds the evals from these
    spans. The evals always read spans; a check reads them only as a continuous eval,
    which it is when the agent does not call validate. `model_call_outputs` names the
    model-call spans that carry an output value: tool selection reads the first model
    call's output value when no model call is an LLM span."""
    has_llm = any(s.kind == LLM_SPAN_KIND or s.model_call for s in spans)
    has_reference = any(s.reference for s in spans)
    has_tool = any(s.kind == TOOL_SPAN_KIND or s.tool_call for s in spans)
    gaps: dict[str, str] = {}
    trace_checks = _TRACE_CHECKS if calls_validate is False else ()
    if not has_llm:
        for key in (*trace_checks, *(k for k in CATALOG_KEYS if k.startswith("eval."))):
            gaps[key] = NO_LLM_SPANS
        return gaps
    # With a look-up tool the user may tick at Create, the recommendation's strength
    # stands; the check is wired only to a ticked tool.
    if not has_reference and not any(s.lookup for s in spans):
        gaps["eval.groundedness"] = NO_RETRIEVAL_SPANS
        if "guardrail.hallucination" in trace_checks:
            gaps["guardrail.hallucination"] = NO_RETRIEVAL_SPANS
    if not has_tool:
        gaps["eval.tool_selection"] = NO_TOOL_SPANS
    elif not any(s.kind == LLM_SPAN_KIND for s in spans):
        # The Platform's catalog picks the first model call by position, then name.
        first = min(
            (s for s in spans if s.model_call), key=lambda s: (s.position, s.name)
        )
        if first.name not in set(model_call_outputs):
            gaps["eval.tool_selection"] = NO_READABLE_TOOL_CHOICE
    # An item Create would wire but whose input too few traces carry.
    for key, reason in input_check(spans)[0].items():
        if key in gaps or (key.startswith("guardrail.") and key not in trace_checks):
            continue
        gaps[key] = reason
    return gaps


def lookup_caps(
    spans: list[SpanProfile], calls_validate: bool | None
) -> dict[str, int]:
    """The highest strength each grounding check may show on an agent whose only
    reference material is look-up tools. Nothing is ticked when the analysis runs, and
    the check runs only on a ticked tool, so it shows at most worth considering; ticking
    a tool at Create turns it on. A check that is unavailable stays so."""
    if any(s.reference for s in spans) or not any(s.lookup for s in spans):
        return {}
    caps = {"eval.groundedness": LOOKUP_ONLY_STRENGTH}
    if calls_validate is False:
        caps["guardrail.hallucination"] = LOOKUP_ONLY_STRENGTH
    return caps


def _utc(moment: Any) -> datetime | None:
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(moment, datetime):
        return None
    return (
        moment.replace(tzinfo=timezone.utc)
        if moment.tzinfo is None
        else moment.astimezone(timezone.utc)
    )


def _quantile(values: list[float], q: float) -> float | None:
    """The `q` quantile with linear interpolation (DuckDB's `quantile_cont`)."""
    if not values:
        return None
    values = sorted(values)
    at = (len(values) - 1) * q
    low = int(at)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (at - low)


def window_totals(
    traces: list[Mapping[str, Any]],
    count: int,
    failing: int,
    start: datetime,
    end: datetime,
) -> Totals:
    """The window's totals from its trace list rows: `count` traces, `failing` of them
    with a span marked Error."""
    durations = [
        float(t["duration_ms"])
        for t in traces
        if isinstance(t.get("duration_ms"), (int, float))
    ]
    costs = [
        float(t["total_token_cost"])
        for t in traces
        if isinstance(t.get("total_token_cost"), (int, float))
    ]
    starts = [moment for t in traces if (moment := _utc(t.get("start_time")))]
    per_day = Counter(moment.date() for moment in starts)
    per_hour = Counter(moment.hour for moment in starts)
    window_days = max((end - start).total_seconds() / 86400, 1.0)
    hours = [
        TracesInHour(hour_utc=hour, traces=per_hour[hour] / window_days)
        for hour in range(24)
    ]
    return Totals(
        traces=count,
        sessions=len({t["session_id"] for t in traces if t.get("session_id")}),
        end_users=len({t["user_id"] for t in traces if t.get("user_id")}),
        error_rate=failing / count if count else None,
        p95_latency_ms=_quantile(durations, 0.95),
        token_cost=sum(costs) if costs else None,
        traces_per_day=[
            TracesOnDay(date=day, traces=n) for day, n in sorted(per_day.items())
        ],
        traces_per_hour_avg=hours,
        quietest_hour_utc=(
            min(hours, key=lambda h: (h.traces, h.hour_utc)).hour_utc
            if count
            else None
        ),
    )


# The paths a light span row shows whether a span carries: its input and output value.
ROW_PATHS = {INPUT_PATH: "input_content", OUTPUT_PATH: "output_content"}


@dataclass
class ThreeStepRead:
    """What the three-step design reads, once, through the GenAI Engine's trace
    addresses, and every number its result carries:

    - the window's trace list (no spans, no content), for the totals, widened when
      the window asked for holds no traces (`read_widening_window`), with two counts
      of the same address filtered: traces with a span marked Error (the error rate)
      and traces with a GUARDRAIL span (whether the agent calls validate);
    - the light span rows of the newest THREE_STEP_TRACES traces, for the tallies, the
      span names and the span profile, and which traces to outline.

    The span names and the span profile are counted over those newest traces, not over
    every trace in the window. Of the paths the job spec names, only the input and the
    output value are counted: a light row says whether a span has them, and nothing
    about other paths."""

    # The start of the window read: the one asked for, or a wider one when it held
    # no traces.
    start: datetime
    window_traces: list[dict[str, Any]]
    traces: list[dict[str, Any]]
    rows: list[dict[str, Any]]
    tallies: Tallies
    totals: Totals
    guardrail_traces: int
    span_names: list[str]
    spans: list[SpanProfile]
    span_tools: dict[str, set[str]]
    model_call_names: set[str]

    @property
    def calls_validate(self) -> bool:
        return self.guardrail_traces > 0

    @classmethod
    def of(
        cls,
        get: Callable[[str, Mapping[str, Any]], Any],
        task_id: str,
        start: datetime,
        end: datetime,
        eval_paths: Sequence[str] = (),
    ) -> "ThreeStepRead":
        asked = start
        window_traces, count, start = read_widening_window(get, task_id, start, end)
        traces = window_traces[:THREE_STEP_TRACES]
        rows = read_span_rows(get, task_id, traces, end) if traces else []
        failing = count_traces(get, task_id, start, end, status_code="Error") if count else 0
        guardrail_traces = (
            count_traces(get, task_id, start, end, span_types=GUARDRAIL_SPAN_KIND)
            if count
            else 0
        )
        span_tools: dict[str, set[str]] = {}
        names: Counter[str] = Counter()
        for row in rows:
            name = row.get("span_name")
            if name and len(name) <= MAX_SPAN_NAME_LENGTH:
                names[public_span_name(name)] += 1
            tool = row_tool(row)
            if tool and name:
                span_tools.setdefault(public_span_name(name), set()).add(
                    public_span_name(tool)
                )
        read = cls(
            start=start,
            window_traces=window_traces,
            traces=traces,
            rows=rows,
            tallies=tally(traces, rows),
            totals=window_totals(window_traces, count, failing, start, end),
            guardrail_traces=guardrail_traces,
            span_names=sorted(
                sorted(names, key=lambda n: (-names[n], n))[:MAX_SPAN_NAMES]
            ),
            spans=_row_profile(rows),
            span_tools=span_tools,
            model_call_names={
                public_span_name(r["span_name"])
                for r in rows
                if r.get("span_kind") == LLM_SPAN_KIND and r.get("span_name")
            },
        )
        read.tallies.window = window_line(asked, start, end)
        mark_model_calls(read.spans, read.model_call_names, set(span_tools))
        paths = [p for p in eval_paths if p in ROW_PATHS]
        mark_paths(read.spans, paths, _row_path_counts(rows, paths))
        mark_retrievers(read.spans)
        return read

    def add_model_calls(self, whole: Iterable[Sequence[Mapping[str, Any]]]) -> None:
        """Span names the whole traces show recording a model call, whatever their
        kind (a CHAIN span with a model name, a span with no kind and a GenAI chat
        operation), marked as model calls."""
        for spans in whole:
            for s in spans:
                raw = s.get("raw_data")
                attrs = raw.get("attributes") if isinstance(raw, dict) else None
                if s.get("span_name") and (
                    kind_of(s) == LLM_SPAN_KIND
                    or is_model_call(s, attrs if isinstance(attrs, dict) else {})
                ):
                    self.model_call_names.add(public_span_name(s["span_name"]))
        mark_model_calls(self.spans, self.model_call_names, set(self.span_tools))

    @property
    def model_call_outputs(self) -> set[str]:
        """Model-call span names whose first span in nearly every trace holding one
        carries an output value."""
        seen: dict[str, list[int]] = {}
        for spans in _rows_by_trace(self.rows).values():
            first: set[str] = set()
            for row in spans:
                name = public_span_name(str(row.get("span_name") or ""))
                if name not in self.model_call_names or name in first:
                    continue
                first.add(name)
                counts = seen.setdefault(name, [0, 0])
                counts[0] += 1
                counts[1] += bool(row.get("output_content"))
        return {
            name
            for name, (n, with_output) in seen.items()
            if n and with_output >= OUTPUT_VALUE_SHARE * n
        }


def _rows_by_trace(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """Each trace's span rows in start order."""
    by_trace: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_trace.setdefault(str(row.get("trace_id")), []).append(row)
    return {
        trace_id: sorted(
            spans,
            key=lambda r: (str(r.get("start_time") or ""), str(r.get("span_id") or "")),
        )
        for trace_id, spans in by_trace.items()
    }


def _row_profile(rows: Iterable[Mapping[str, Any]]) -> list[SpanProfile]:
    """The span profile from light rows: per span name, the kind most of its spans
    have, its average 0-based place in its trace by start time, and how many traces
    hold it, the most frequent names first, within the Platform's bounds. Places count
    every span, a span with no name or one too long to report included. A name the
    Platform is not sent as is (a connector's span) is left out: a transform matches the
    exact name, so a rewritten one would match nothing."""
    # name -> kind -> spans of that kind; and per name, its place sum, spans and traces.
    kinds: dict[str, Counter[str]] = {}
    places: dict[str, list[float]] = {}
    traces: dict[str, set[str]] = {}
    for trace_id, spans in _rows_by_trace(rows).items():
        for position, row in enumerate(spans):
            name = row.get("span_name")
            if not name or len(name) > MAX_SPAN_NAME_LENGTH:
                continue
            kinds.setdefault(name, Counter())[row.get("span_kind") or "UNKNOWN"] += 1
            place = places.setdefault(name, [0.0, 0])
            place[0] += position
            place[1] += 1
            traces.setdefault(name, set()).add(trace_id)
    profiles = [
        SpanProfile(
            name=name,
            kind=max(by_kind, key=lambda k: (by_kind[k], k)),
            position=round(places[name][0] / places[name][1], 3),
            traces=len(traces[name]),
        )
        for name, by_kind in kinds.items()
        if public_span_name(name) == name
    ]
    profiles.sort(key=lambda p: (-p.traces, p.name))
    return profiles[:MAX_SPAN_NAMES]


def _row_path_counts(
    rows: Iterable[Mapping[str, Any]], paths: Sequence[str]
) -> dict[tuple[str, str], list[int]]:
    """For each span name and path: [traces holding the span, of those whose first
    span of that name carries the path]."""
    counts: dict[tuple[str, str], list[int]] = {}
    for spans in _rows_by_trace(rows).values():
        seen: set[str] = set()
        for row in spans:
            name = str(row.get("span_name") or "")
            if not name or name in seen:
                continue
            seen.add(name)
            for path in paths:
                count = counts.setdefault((name, path), [0, 0])
                count[0] += 1
                count[1] += bool(row.get(ROW_PATHS[path]))
    return counts


def mark_relied_on(
    spans: list[SpanProfile],
    span_tools: Mapping[str, set[str]],
    relied_on: Iterable[str],
) -> None:
    """Marks as a look-up each tool span whose tool (or name) the model said the
    agent's answers rely on: Create lists it to tick, and the grounding checks can
    read it. A retriever
    is reference material already. Names are compared without their opaque ids, as
    `parse_understanding` gives them."""
    names = {readable_name(name) for name in relied_on} - {""}
    for s in spans:
        if s.reference or not (s.kind in TOOL_KINDS or s.tool_call):
            continue
        own = {s.name} | set(span_tools.get(s.name) or ())
        if names & {readable_name(name) for name in own}:
            s.lookup = True


def _kept_reason(reason: str) -> str:
    """A reason as the recommendation gave it, or "" (withheld) when `leaks` flags
    it."""
    return "" if not reason or leaks(reason) else reason


# The catalog items the recommendation decides: not those that need the
# organization's own examples or lists, which only it can judge.
MODEL_KEYS = tuple(key for key in CATALOG_KEYS if key not in NEEDS_INPUT)


def _three_step_checked(
    items: list[ThreeStepDecision],
    policies: list[ThreeStepDecision],
) -> Checked:
    """The recommendation as `_findings` reads it: each item's strength and reason, a
    reason `leaks` flags withheld; a catalog item the model left out is missing.

    An item that needs the organization's own examples or lists is not the model's to
    judge: it is worth considering, and needs the organization's input, in its place
    among the findings."""
    checked = Checked(items={}, policies=[])
    for key in NEEDS_INPUT:
        checked.items[key] = ItemDecision(
            key=key,
            strength=MODEL_STRENGTH["consider"],
            reason=ORGANIZATION_ONLY_REASON,
        )
    for d in items:
        if d.name in NEEDS_INPUT:
            continue
        reason = _kept_reason(d.reason)
        checked.items[d.name] = ItemDecision(
            key=d.name,
            strength=MODEL_STRENGTH[d.strength],
            reason=reason,
            reason_dropped=not reason,
        )
    checked.missing = [key for key in CATALOG_KEYS if key not in checked.items]
    checked.policies = [
        PolicyDecision(d.name, MODEL_STRENGTH[d.strength], _kept_reason(d.reason))
        for d in policies
    ]
    return checked


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def understanding_summary(
    understanding: Mapping[str, Any], no_further: bool = False
) -> str | None:
    """The profile's detail, the line the wizard shows first: the model's one-sentence
    `in_short`, or, when it gave none or `leaks` flags it, the first sentence of what
    the agent does (left out too when `leaks` flags it). With `no_further` (not sure,
    and no trace left to show would help), NO_FURTHER_TRACES after it. The longer
    sentences go to the recommendation only."""
    short = " ".join(str(understanding.get("in_short") or "").split())
    if not short or leaks(short):
        does = " ".join(str(understanding.get("what_it_does") or "").split())
        short = _SENTENCE_END.split(does, maxsplit=1)[0] if does else ""
        if leaks(short):
            short = ""
    parts = [short] if short else []
    if no_further:
        parts.append(NO_FURTHER_TRACES)
    return " ".join(parts)[:MAX_DETAIL_LENGTH] or None


ALREADY_IN_ARTHUR = "Already configured on this agent in Arthur."


def _findings(
    traces: int,
    already: Mapping[str, int],
    checked: Checked,
    gaps: Mapping[str, str],
    notes: Mapping[str, str],
    caps: Mapping[str, int],
) -> list[Finding]:
    """A finding per catalog item, then each policy matched. `already` counts, per item
    the task's own rules already run, the traces it runs on."""
    findings = []
    for key in CATALOG_KEYS:
        decision = checked.items.get(key)
        if decision is None:
            continue  # listed in skipped
        has = already.get(key, 0)
        gap = gaps.get(key)
        strength = 0 if has or gap else decision.strength
        strength = min(strength, caps.get(key, strength))
        if gap:
            # Whatever the model said, Create could not wire it: it says so instead.
            title = f"{LABELS[key]}: unavailable: {gap}"
        elif has:
            # The count stays in values; titles never state how many traces were read.
            title = f"{LABELS[key]}: already in place"
        else:
            title = f"{LABELS[key]}: {STRENGTH_WORDS[strength]}"
            if strength and key in NEEDS_INPUT:
                title += ", needs your input"
        values = {
            "traces_in_sample": float(traces),
            "fired": 1.0 if strength else 0.0,
            "strength": float(strength),
        }
        if has:
            values["traces_matched"] = float(has)
        if key in NEEDS_INPUT:
            values["needs_input"] = 1.0
        if decision.reason_dropped:
            values["reason_withheld"] = 1.0
        if gap:
            values["unavailable"] = 1.0
            detail = gap
        elif has:
            detail = ALREADY_IN_ARTHUR
        else:
            detail = shown(decision.reason)
        note = None if gap or has else notes.get(key)
        if note and detail:
            # Kept within the detail's length: the note is cut before the reason is.
            room = MAX_DETAIL_LENGTH - len(detail) - 3
            detail = f"{detail} ({note[: max(room, 0)]})" if room > 20 else detail
        elif note:
            # With the reason withheld, the note is still worth saying.
            detail = note
        findings.append(
            Finding(
                kind=key,
                title=title[:MAX_TITLE_LENGTH],
                detail=detail[:MAX_DETAIL_LENGTH] or None,
                basis="window",
                values=values,
            ),
        )
    for p in checked.policies:
        values = {"strength": float(p.strength), "fired": 1.0 if p.strength else 0.0}
        if not p.reason:
            values["reason_withheld"] = 1.0
        findings.append(
            Finding(
                kind=f"policy.match.{p.alias}",
                title=f"Your policy {p.alias}: {STRENGTH_WORDS[p.strength]}"[
                    :MAX_TITLE_LENGTH
                ],
                detail=shown(p.reason)[:MAX_DETAIL_LENGTH] or None,
                basis="window",
                values=values,
            ),
        )
    return findings
