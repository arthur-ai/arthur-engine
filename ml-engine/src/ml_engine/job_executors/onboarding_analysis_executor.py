"""Executor for the ONBOARDING_ANALYSIS job: the trace analysis behind onboarding.

The job runs before the application exists, so it loads no model and computes, uploads
or queues no metrics. It reads the agent's recent traces through the connector the job
names, into DuckDB through the loader the metrics job uses, and hands one result back:

1. Read the window (the last 30 days unless the spec says otherwise) into DuckDB, a
   page at a time, saying how far through it is after each page.
2. Totals by SQL, over what the pages kept of each trace.
3. Below `min_traces` traces, end `insufficient_traces`, still with the totals and the
   span names seen, so transforms can be built.
4. Sample up to `sample_size` traces and `max_spans` spans, drawn in DuckDB.
5. Recommendations (`onboarding_hybrid`): code counts every trace's labels; the GenAI
   Engine's saved prompts, on its default model, label the tools, profile the agent
   from what it declares (and, for allowlisted tasks, from a few traces), then choose a
   strength and a cited reason for each catalog item and each organization policy.
   With no default model there are no findings, only a skipped `analysis_needs_model`;
   when a required call fails, only a skipped `analysis_could_not_run`. No rule stands
   in for the model.
   The six older LLM insights over a sample still run when ONBOARDING_LLM_INSIGHTS is set.
6. Upload the one result.

FETCH_RAW_DATA_ENABLED does not stop the analysis: the traces are read and analysed on
this engine, and only the result, which carries no trace content, goes to the Platform.
The default model is what turns the insights on or off.

Every trace read counts and is analysed, GUARDRAIL spans included. A validate call made
without a traceparent opens a trace of its own whose only spans are GUARDRAIL ones, and
such a span holds the text checked as its input, the user and session, and the rule
results as its output: a validate-only agent has real traces to analyse, though no tool
or retrieval spans. Each span keeps its `span_kind`, so a later step can tell them apart.

The job spec is modelled here, because the pinned arthur-client predates the kind. The
upload goes through `OnboardingResultUploader`; its Platform implementation looks the
result route up in the installed client when it runs, so this module still loads under a
client without it, and the engine declares the kind on dequeue only when it is there.
"""

import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    Protocol,
    Self,
    Sequence,
)

import arthur_client.api_bindings as api_bindings
import duckdb
from arthur_client.api_bindings import (
    ApiClient,
    AvailableDataset,
    DatasetLocator,
    DatasetLocatorField,
)
from arthur_client.api_bindings import DatasetSchema as ClientDatasetSchema
from arthur_client.api_bindings import ModelProblemType as ClientModelProblemType
from arthur_common.models.connectors import (
    SHIELD_DATASET_TASK_ID_FIELD,
    ConnectorPaginationOptions,
)
from arthur_common.models.schema_definitions import AGENTIC_TRACE_SCHEMA
from arthur_common.tools.duckdb_data_loader import DuckDBOperator
from duckdb import DuckDBPyConnection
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
from dataset_loader import DatasetLoader
from job_executors.onboarding_evidence import (
    RETRIEVAL_KINDS,
    TOOL_KINDS,
    Evidence,
    Labels,
    add_task_rules,
    brings_outside_content,
    count_evidence,
    leaks,
    public_span_name,
)
from job_executors.onboarding_hybrid import (
    CATALOG_KEYS,
    COULD_NOT_RUN_REASON,
    LABELS,
    NEEDS_INPUT,
    NEEDS_MODEL_REASON,
    PLAN_LINE,
    PROFILE_PROMPT,
    RECOMMEND_PROMPT,
    STRENGTH_WORDS,
    CallFailed,
    Calls,
    Card,
    Checked,
    Collector,
    Declared,
    Fact,
    LabelInput,
    Policy,
    PolicyRule,
    build_facts,
    check_recommendation,
    facts_text,
    label_names,
    merge_readers,
    parse_card,
    policies_text,
    profile_line,
    read_unsure_tools,
    readers_on,
    run_readers,
    shown,
    tools_line,
)
from job_executors.onboarding_insights import (
    InsightEngineClient,
    InsightRun,
    InsightSpan,
    MergedVerdict,
    run_llm_insights,
)
from job_executors.onboarding_pii_guard import PiiGuard, guard_for
from job_executors.onboarding_reader_selection import reader_budget, reader_strategy
from job_executors.onboarding_tool_labels import LabelCache
from tools.converters import client_to_common_dataset_schema

ONBOARDING_WINDOW = timedelta(days=30)
# The six LLM questions over a sample, the path before recommendations came from labels.
# Off unless set.
LLM_INSIGHTS_ENV = "ONBOARDING_LLM_INSIGHTS"
# The analysis pages through every trace in the window with its spans, newest first,
# one page held at a time while the next is read, and stops at this many as a safety
# ceiling, since each page takes seconds to read on a busy agent. When the pages cover
# the window the totals are counted from them; only a read cut short by the ceiling
# counts the window again, without spans.
MAX_TRACES_ENV = "ONBOARDING_MAX_TRACES"
DEFAULT_MAX_TRACES = 5_000
PAGE_TRACES = 500  # the most the GenAI Engine returns in one page

# Not the job's logger, which sends what it logs to the Platform: a traceback logged here
# stays in the engine's own log.
engine_logger = logging.getLogger(__name__)

# The OpenInference span kind the GenAI Engine gives the span around a validate call.
GUARDRAIL_SPAN_KIND = "GUARDRAIL"

# Where the sample drawn from the traces read lives in DuckDB.
SAMPLE_TABLE = "onboarding_sample"

# `spread` cuts the window that came back into this many time slices.
SPREAD_SLICES = 6

# The reason an insight is listed in `skipped` while the insight steps are not built.
INSIGHT_NOT_IMPLEMENTED = "not_implemented"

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

    The caps live here, not on the connector, because scheduled metrics runs reuse the
    same connector uncapped.
    """

    connector_id: str
    address: OnboardingAddress
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    min_traces: int = Field(default=10, ge=1)
    sample_size: int = Field(default=500, ge=1)
    sample: Literal["spread", "newest"] = "spread"
    # TODO: bound the read by `max_root_spans` and mark the totals `lower_bound` when it
    # stops there. The loader's single-page read cannot express it: a 100,000-row page is
    # far over the GenAI Engine's page size limit.
    max_root_spans: int = Field(default=100_000, ge=1)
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
    # From the tool labels: a TOOL or RETRIEVER span whose output comes from outside
    # the organization, which prompt injection reads.
    reaches_outside: bool = False
    # A retriever, or a tool labelled retrieval or web: reference material the answer
    # can be checked against, which hallucination and groundedness read.
    reference: bool = False
    # Kind TOOL, every tool it records labelled as changing nothing, and not reference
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


# The Platform's onboarding screen shows the newest line the job logged, and the
# Platform times out an analysis whose job goes quiet, so the job logs something at
# least this often while it works: a line per page read, before and after each step,
# and a heartbeat while one call or page runs long.
HEARTBEAT_SECONDS = 8.0
# Where each page's traces are kept for the totals, without their spans.
TRACE_SUMMARY_TABLE = "onboarding_trace_summaries"


def reading_line(fraction: float) -> str:
    """How far through the traces the read is, in words: never a count of traces."""
    for below, words in (
        (0.15, "Started reading your traces."),
        (0.29, "About a quarter of the way through your traces."),
        (0.42, "About a third of the way through your traces."),
        (0.58, "About halfway through your traces."),
        (0.71, "About two thirds of the way through your traces."),
        (0.9, "About three quarters of the way through your traces."),
        (1.0, "Nearly through your traces."),
    ):
        if fraction < below:
            return words
    return "Finished reading your traces."


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"


def read_line(totals: Totals) -> str:
    """What the read found, said once every trace in the window is counted. The lines
    while reading carry no count, since the read could still stop at the ceiling; this
    one states the window's totals, which are final."""
    parts = [_count(totals.traces, "trace")]
    parts += [
        _count(n, noun)
        for n, noun in ((totals.sessions, "session"), (totals.end_users, "user"))
        if n
    ]
    return f"Read your traces: {', '.join(parts)}."


def labelling_line(tools: int) -> str:
    if tools == 0:
        return "Working out what your agent does."
    if tools == 1:
        return "Working out what your agent's tool does."
    return f"Working out what your agent's {tools} tools do."


def heartbeat_line(line: str, seconds: float) -> str:
    """`line` again, marked as the job still on it after `seconds`: never the same text
    twice, and the Platform strips the mark to keep showing the line it has."""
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
        # (seconds since the analysis started, line): kept for the job's step timings.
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


class _OwnProgressOnly(logging.Filter):
    """The progress the Platform's onboarding screen shows is this job's log at info
    and above. The connector and the
    dataset loader log each page they fetch at info, with counts; during this job their
    lines go to the engine's own debug log instead, so progress is the plain-word lines.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if (
            record.levelno >= logging.WARNING
            or record.module == __name__.rsplit(".", 1)[-1]
        ):
            return True
        engine_logger.debug(record.getMessage())
        return False


class OnboardingAnalysisExecutor:
    def __init__(
        self,
        dataset_loader: DatasetLoader,
        uploader: OnboardingResultUploader,
        logger: logging.Logger,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        insight_client: InsightEngineClient | None = None,
    ) -> None:
        self.dataset_loader = dataset_loader
        self.uploader = uploader
        self.logger = logger
        self.now = now
        # The GenAI Engine that runs the insight prompts; None when this engine has none
        # configured, which skips the LLM insights.
        self.insight_client = insight_client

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
        self._guard: PiiGuard | None = None
        self._last_run: InsightRun | None = None
        self._calls: Calls | None = None
        parsed: OnboardingAnalysisJobSpec | None = None
        progress_only = _OwnProgressOnly()
        self.logger.addFilter(progress_only)
        try:
            return self._execute(job_id, job_run_id, spec, started)
        finally:
            self.logger.removeFilter(progress_only)

    def _execute(
        self,
        job_id: str,
        job_run_id: str,
        spec: OnboardingAnalysisJobSpec | dict[str, Any],
        started: datetime,
    ) -> OnboardingAnalysisResult:
        parsed: OnboardingAnalysisJobSpec | None = None
        try:
            parsed = OnboardingAnalysisJobSpec.model_validate(spec)
            result = self._analyse(job_id, parsed)
        except Exception as e:
            self._report_session(started, parsed, None, e)
            self._report_failure(job_id, job_run_id, e)
            raise
        self.logger.info(f"Onboarding analysis {job_id} ended {result.outcome.value}")
        self._report_session(started, parsed, result, None)
        try:
            self.uploader.upload(job_id, job_run_id, result)
        except OnboardingResultNotSent as e:
            # Nothing was sent for this attempt. After a send that failed the Platform
            # may hold the result already, so only this case reports a different one.
            self._report_failure(job_id, job_run_id, e)
            raise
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
        trace of its insight calls covers the job from start to end, like the chatbot's
        trace of a turn. Counts and verdicts only: nothing read from the traces."""
        report = getattr(self.insight_client, "report_session", None)
        if report is None:
            return
        report_body = result.report if result else None
        run = self._last_run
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
                    f.kind: "yes" if f.values.get("fired") else "no"
                    for f in (report_body.findings if report_body else [])
                },
                "skipped": [
                    f"{s.kind}: {s.reason}"
                    for s in (report_body.skipped if report_body else [])
                ],
                "llm_calls": (run.calls if run else 0)
                + (self._calls.calls if self._calls else 0),
                "cost_usd": round(
                    (run.cost_usd if run else 0.0)
                    + (self._calls.cost_usd if self._calls else 0.0),
                    4,
                ),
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
        # `provider_error`, once the read and the insight calls say which they were.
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

    def _analyse(
        self,
        job_id: str,
        spec: OnboardingAnalysisJobSpec,
    ) -> OnboardingAnalysisResult:
        start, end = spec.window(self.now())
        window = AnalysisWindow(start=start, end=end)

        progress = self._progress = Progress(self.logger)
        progress.say(PLAN_LINE)
        # Screens what the prompts are sent, from the first labels on.
        self._guard = guard_for(self.insight_client)
        conn = duckdb.connect()
        # Labels the first page's tools while the rest is read.
        labeller = ThreadPoolExecutor(max_workers=1)
        early: list[Future[tuple[Labels, Calls] | None]] = []
        sent: set[str] = set()
        self._early_labels = early
        try:
            max_traces = int(os.environ.get(MAX_TRACES_ENV) or DEFAULT_MAX_TRACES)
            # The readers' candidate text is kept as the pages are read: a few hundred
            # kilobytes at most, and no second read of the traces they pick.
            collector = Collector(
                _json_value,
                keep_readers=readers_on(),
                strategy=reader_strategy(),
                budget=reader_budget(),
            )
            collector.eval_paths = tuple(spec.eval_paths)
            seen_names: set[str] = set()
            span_tally = SpanTally()
            calls_validate = False
            traces_table = ""
            dataset = trace_dataset(job_id, spec)
            # Page N+1 is read while page N is loaded and counted: the read is mostly
            # waiting on the GenAI Engine, the counting is local.
            with (
                ThreadPoolExecutor(max_workers=1) as pool,
                self._step("read_and_count") as step,
                progress.waiting(),
            ):
                page, read, cut_short = 1, 0, False
                pending = pool.submit(self._read_page, dataset, start, end, page)
                while True:
                    page_rows = pending.result()
                    in_window = self.dataset_loader.total_counts.get(dataset.id)
                    more = len(page_rows) >= PAGE_TRACES
                    cut_short = more and read + len(page_rows) >= max_traces
                    if more and not cut_short:
                        pending = pool.submit(
                            self._read_page,
                            dataset,
                            start,
                            end,
                            page + 1,
                        )
                    if traces_table:
                        conn.execute(f"DROP TABLE IF EXISTS {traces_table}")
                    traces_table = self._load_rows(conn, dataset, page_rows)
                    del page_rows
                    rows = conn.sql(
                        f"SELECT trace_id, session_id, user_id, spans FROM {traces_table}",
                    ).fetchall()
                    collector.add(rows)
                    calls_validate = calls_validate or _calls_validate(
                        conn, traces_table
                    )
                    seen_names.update(_span_names(conn, traces_table))
                    span_tally.add(_span_positions(conn, traces_table))
                    _keep_trace_summaries(conn, traces_table, TRACE_SUMMARY_TABLE, page)
                    read += len(rows)
                    self.logger.debug(f"Analysed {read} of {in_window} traces.")
                    if not more or cut_short:
                        break
                    # Label the names this page brought while the rest is read; once
                    # it is, only names first seen in the last page are left to send.
                    new = LabelInput.of(collector).without(sent)
                    if new:
                        self._guard.allow_names(new.names_sent())
                        sent.update(new.names())
                        early.append(labeller.submit(self._label_early, new))
                    progress.say(
                        reading_line(read / min(in_window or read, max_traces)),
                    )
                    page += 1
                step["traces"] = read
                step["pages"] = page
            with self._step("read_traces") as step:
                if cut_short:
                    # The pages stopped at the ceiling, so they do not cover the window:
                    # count every trace in it, without spans, into a table of its own.
                    counts_table = self._load_traces(
                        conn,
                        str(uuid.uuid5(uuid.NAMESPACE_URL, f"{job_id}:counts")),
                        spec,
                        start,
                        end,
                        include_spans=False,
                    )
                    totals = _totals(conn, counts_table, start, end)
                    conn.execute(f"DROP TABLE IF EXISTS {counts_table}")
                else:
                    # The pages read every trace in the window: count them from what
                    # each page left in the summary table.
                    totals = _totals(
                        conn,
                        TRACE_SUMMARY_TABLE,
                        start,
                        end,
                        failing="failing",
                    )
                step["traces"] = totals.traces
                step["counted_without_spans"] = cut_short
                conn.execute(f"DROP TABLE IF EXISTS {TRACE_SUMMARY_TABLE}")
            progress.say(read_line(totals))
            span_names = sorted(seen_names)[:MAX_SPAN_NAMES]
            spans = span_tally.profile()
            mark_model_calls(
                spans, collector.model_call_names, set(collector.span_tools)
            )
            mark_paths(spans, collector.eval_paths, collector.path_counts)
            # The span kinds alone, until the tool labels say more.
            label_spans(spans, Labels())

            if totals.traces < spec.min_traces:
                return OnboardingAnalysisResult(
                    outcome=OnboardingOutcome.INSUFFICIENT_TRACES,
                    report=OnboardingReport(
                        window=window,
                        totals=totals,
                        calls_validate=calls_validate,
                        span_names=span_names,
                        spans=spans,
                    ),
                )

            findings, skipped = self._hybrid(spec, collector, spans, calls_validate)
            # Every trace is counted, so the "sample" is the whole read.
            sample = SampleSummary(traces=totals.traces)
            if os.environ.get(LLM_INSIGHTS_ENV):
                with self._step("sample") as step:
                    sample = _draw_sample(
                        conn, traces_table, SAMPLE_TABLE, spec, salt=job_id
                    )
                    step["sampled"] = sample.traces if sample else 0
                with self._step("llm_insights") as step:
                    llm_findings, llm_skipped = self._insights(conn, SAMPLE_TABLE)
                    skipped += llm_skipped
                    findings += llm_findings
                    if self._last_run:
                        step["calls"] = self._last_run.calls
                        step["cost_usd"] = round(self._last_run.cost_usd, 4)
            progress.say("Done.")
            return OnboardingAnalysisResult(
                outcome=OnboardingOutcome.COMPLETED,
                report=OnboardingReport(
                    window=window,
                    totals=totals,
                    sample=sample,
                    calls_validate=calls_validate,
                    span_names=span_names,
                    spans=spans,
                    lookup_tools=lookup_tools(
                        spans,
                        collector.span_tools,
                        collector.declared.tool_descriptions,
                    ),
                    findings=findings,
                    skipped=skipped,
                ),
            )
        finally:
            conn.close()
            labeller.shutdown(wait=False)

    def _hybrid(
        self,
        spec: OnboardingAnalysisJobSpec,
        collector: Collector,
        spans: list[SpanProfile] | None = None,
        calls_validate: bool | None = None,
    ) -> tuple[list[Finding], list[SkippedInsight]]:
        """Counts from the traces, decided and explained by the saved prompts.

        No default model: no findings at all, only `analysis_needs_model`. A required
        call (labels, profile, recommend) that still fails after its retry: no findings,
        only `analysis_could_not_run`. Either way the Platform's onboarding screen shows
        Arthur's standard
        starting set, labelled as defaults; nothing here stands in for the model."""
        client = self.insight_client
        needs_model = [
            SkippedInsight(kind="analysis_needs_model", reason=NEEDS_MODEL_REASON)
        ]
        could_not_run = [
            SkippedInsight(kind="analysis_could_not_run", reason=COULD_NOT_RUN_REASON)
        ]
        if client is None:
            self.logger.info(NEEDS_MODEL_REASON)
            return [], needs_model
        try:
            default_model = client.default_model()
        except Exception as e:
            self.logger.warning(
                f"Could not read the default model ({type(e).__name__}). "
                + COULD_NOT_RUN_REASON,
            )
            return [], could_not_run
        if default_model is None:
            self.logger.info(NEEDS_MODEL_REASON)
            return [], needs_model

        guard = getattr(self, "_guard", None) or guard_for(client)
        # The names the analysis reads from the traces and sends (tools, guardrail spans,
        # models, span names) are not people's data.
        guard.allow_names(LabelInput.of(collector).names_sent())
        guard.allow_names(collector.declared.tool_names)
        guard.allow_names(s.name for s in spans or [])
        calls = self._calls = Calls(client, self.logger, guard=guard)
        declared = collector.declared
        read_traces = False
        progress = getattr(self, "_progress", None) or Progress(self.logger)
        # At most MAX_POLICIES_OFFERED policies are matched: it bounds the reasons the
        # PII check reads at the end.
        policies = list(spec.policies)[:MAX_POLICIES_OFFERED]
        if len(spec.policies) > len(policies):
            engine_logger.info(
                f"Onboarding analysis: {len(spec.policies) - len(policies)} policies "
                f"past the first {MAX_POLICIES_OFFERED} were not matched."
            )
        aliases = [p.alias for p in policies]

        try:
            # The labels and the profile need nothing from each other: they run at the
            # same time, the tools in parallel batches. The PII check's canary is asked
            # meanwhile, so the one check on the reasons at the end does not wait on it.
            progress.say(labelling_line(len(collector.tool_kinds)))
            with (
                ThreadPoolExecutor(max_workers=3) as pool,
                progress.waiting(),
            ):
                if guard.checks("reasons"):
                    pool.submit(guard.available)
                labelled = pool.submit(self._label, calls, collector)
                profiled = (
                    pool.submit(self._profile, calls, declared)
                    if declared.has_material
                    else None
                )
                labels, label_failures = labelled.result()
                card = profiled.result() if profiled is not None else Card()
            for name, problem in label_failures:
                engine_logger.info(f"Onboarding tool label check failed: {problem}")
            if collector.keep_readers:
                with (
                    self._step("tool_readers") as step,
                    progress.waiting(),
                ):
                    before = calls.counts()
                    step["tools"] = read_unsure_tools(calls, collector, labels)
                    step.update(_spent(before, calls.counts()))
            ev = count_evidence(collector.records, labels)
            add_task_rules(
                ev,
                (
                    client.task_rules(spec.address.task_id)
                    if hasattr(client, "task_rules")
                    else []
                ),
                sum(bool(r.guardrails) for r in collector.records),
            )
            # The report's span profile carries what the labels say, so Create wires each
            # check to the spans the recommendation was made from.
            spans = spans if spans is not None else []
            label_spans(spans, labels, collector.span_tools)
            gaps = span_gaps(spans, calls_validate, collector.model_call_outputs)
            caps = lookup_caps(spans, calls_validate)
            # Offered items some recent traces lack an input of: their reason says so.
            notes = {k: v for k, v in input_check(spans)[1].items() if k not in gaps}
            facts = build_facts(ev, declared)
            facts += span_facts(spans, start=len(facts) + 1)
            progress.say(tools_line(ev))
            if collector.keep_readers and (card.unsure or not declared.has_material):
                with self._step("readers") as step:
                    selection = collector.selection(labels)
                    # Counts only, and recorded before any reader runs.
                    step["selection"] = selection.summary()
                    engine_logger.info(f"Reader selection: {selection.summary()}")
                    texts = [
                        collector.texts[p.trace_id]
                        for p in selection.picks
                        if p.trace_id in collector.texts
                    ]
                    progress.say(
                        "Reading a few example traces to work out what it does.",
                    )
                    before = calls.counts()
                    cards = run_readers(calls, texts)
                    step.update(_spent(before, calls.counts()))
                    card = merge_readers(card, cards)
                    read_traces = bool(cards)
                    step["readers"] = len(cards)
            progress.say(profile_line(card))
            progress.say(
                "Matching your policies." if aliases else "Matching Arthur's checks.",
            )
            with (
                self._step("recommend") as step,
                progress.waiting(),
            ):
                before = calls.counts()
                content = calls.run(
                    RECOMMEND_PROMPT,
                    {
                        "facts": facts_text(facts),
                        "profile": card.text(),
                        "policies": policies_text(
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
                    },
                ).content
                checked = check_recommendation(
                    content, facts, aliases, ev.traces, guard
                )
                if checked is None:
                    raise CallFailed(
                        f"{RECOMMEND_PROMPT} reply was not a recommendation"
                    )
                if guard.down:
                    progress.say(PII_CHECK_UNAVAILABLE_LINE)
                step["failed_checks"] = len(checked.failures)
                # The fact ids behind each reason shown, for the grounding check: the
                # shown text has them taken out.
                step["grounding"] = checked.grounding()
                step.update(_spent(before, calls.counts()))
        except CallFailed as e:
            self.logger.warning(f"The analysis could not finish ({e}).")
            self._record_guard(guard)
            return [], could_not_run + _guard_skipped(guard)
        self._record_guard(guard)
        for key, problem in checked.failures:
            engine_logger.info(
                f"Onboarding recommendation check failed: {key} {problem}"
            )
        skipped = [
            SkippedInsight(kind=key, reason="analysis_could_not_run")
            for key in checked.missing
        ] + _guard_skipped(guard)
        return (
            _hybrid_findings(ev, card, checked, read_traces, gaps, notes, caps),
            skipped,
        )

    def _record_guard(self, guard: PiiGuard) -> None:
        """What the PII guard did, as a step of the analysis's trace in the system task:
        per point, the texts screened, the check's calls and seconds, what it masked by
        entity type, the lines and reasons removed, and how often it could not answer.
        Counts only."""
        with self._step("pii_guard") as step:
            step.update(guard.record())

    def _label_early(self, names: LabelInput) -> tuple[Labels, Calls] | None:
        """Labels for names a page brought, from a cached entry that labels
        them all or from the labeller; None when there is no model or it fails, and
        the labels are then worked out once the read is done, as without this."""
        client = self.insight_client
        if client is None:
            return None
        own = Calls(client, self.logger, guard=getattr(self, "_guard", None))
        try:
            with self._step("tool_labels_early") as step:
                labels = LabelCache().covering(
                    names.tool_kinds, names.guardrail_names, names.model_names
                )
                step["cached"] = labels is not None
                if labels is None:
                    if client.default_model() is None:
                        return None
                    labels, _, _ = label_names(own, names, None)
                step["tools"] = len(names.tool_kinds)
                step.update(own.counts())
        except Exception as e:
            engine_logger.info(f"Early tool labels left out ({type(e).__name__})")
            return None
        return labels, own

    def _label(
        self,
        calls: Calls,
        collector: Collector,
    ) -> tuple[Labels, list[tuple[str, str]]]:
        """The tool labels, as a step of their own: its calls counted apart, since
        the profile runs at the same time. Names labelled while the read went on are
        not sent again."""
        own = calls.child()
        known = Labels()
        for job in getattr(self, "_early_labels", None) or []:
            if (done := job.result()) is not None:
                known.tools.update(done[0].tools)
                known.guardrails.update(done[0].guardrails)
                known.models.update(done[0].models)
                calls.absorb(done[1])
        with self._step("tool_labels") as step:
            try:
                labels, failures, cached = label_names(
                    own, collector, LabelCache(), known=known
                )
            finally:
                calls.absorb(own)
            step["tools"] = len(collector.tool_kinds)
            step["cached"] = cached
            step["failed_checks"] = len(failures)
            step.update(own.counts())
        return labels, failures

    def _profile(self, calls: Calls, declared: Declared) -> Card:
        own = calls.child()
        with self._step("profile") as step:
            try:
                parsed = parse_card(
                    own.run(
                        PROFILE_PROMPT,
                        lambda leaks_first: {"declared": declared.text(leaks_first)},
                    ).content,
                )
            finally:
                calls.absorb(own)
            step.update(own.counts())
            step["system_prompts"] = len(declared.system_prompts)
            step["tool_descriptions"] = len(declared.tool_descriptions)
            step["tool_names"] = len(declared.tool_names)
        if parsed is None:
            raise CallFailed(f"{PROFILE_PROMPT} reply was not a card")
        return parsed

    def _read_page(
        self,
        dataset: AvailableDataset,
        start: datetime,
        end: datetime,
        page: int,
    ) -> list[dict[str, Any]]:
        """One page of traces with their spans, newest first, not yet loaded."""
        return self.dataset_loader.read_physical_dataset(
            dataset,
            start,
            end,
            pagination_options=ConnectorPaginationOptions(
                page=page,
                page_size=PAGE_TRACES,
            ),
        )

    def _load_rows(
        self,
        conn: DuckDBPyConnection,
        dataset: AvailableDataset,
        rows: list[dict[str, Any]],
    ) -> str:
        table = self.dataset_loader.load_rows(conn, dataset, rows)
        # The loader leaves every column named by its schema column id; restore the source
        # names, as load_datasets does after loading, so the SQL here reads `spans`.
        assert dataset.dataset_schema is not None
        DuckDBOperator.apply_alias_mask(
            table_name=table,
            conn=conn,
            schema=client_to_common_dataset_schema(dataset.dataset_schema),
        )
        return table

    def _load_traces(
        self,
        conn: DuckDBPyConnection,
        job_id: str,
        spec: OnboardingAnalysisJobSpec,
        start: datetime,
        end: datetime,
        include_spans: bool = True,
        max_traces: int | None = None,
        page: int = 1,
    ) -> str:
        dataset = trace_dataset(job_id, spec, include_spans=include_spans)
        pagination = (
            ConnectorPaginationOptions(page=page, page_size=max_traces)
            if max_traces
            else None
        )
        table = self.dataset_loader.load_physical_dataset(
            conn,
            dataset,
            start,
            end,
            pagination_options=pagination,
        )
        # The loader leaves every column named by its schema column id; restore the source
        # names, as load_datasets does after loading, so the SQL here reads `spans`.
        assert dataset.dataset_schema is not None
        DuckDBOperator.apply_alias_mask(
            table_name=table,
            conn=conn,
            schema=client_to_common_dataset_schema(dataset.dataset_schema),
        )
        return table

    def _insights(
        self,
        conn: DuckDBPyConnection,
        sample_table: str,
    ) -> tuple[list[Finding], list[SkippedInsight]]:
        """The findings, and the insights that could not run."""
        # TODO: rule insights over the sample, no LLM, and the PII detector.
        skipped = [SkippedInsight(kind="rule_insights", reason=INSIGHT_NOT_IMPLEMENTED)]
        if self.insight_client is None:
            skipped.append(
                SkippedInsight(kind="llm_insights", reason="engine_not_configured"),
            )
            return [], skipped
        traces = _sampled_traces(conn, sample_table)
        run = run_llm_insights(self.insight_client, traces, self.logger)
        self._last_run = run
        skipped += [SkippedInsight(kind=k, reason=r) for k, r in run.skipped]
        findings = [_finding(v, sampled=run.sampled) for v in run.verdicts]
        return findings, skipped


# What the title calls each insight.
INSIGHT_TITLES = {
    "internet_access": "Internet access",
    "tool_output_to_llm": "Tool output reaches the model",
    "reference_material": "Reference material",
    "user_facing": "User-facing",
    "heavy_model": "Heavy model for light work",
    "tool_failures": "Tool failures",
}
MAX_TITLE_LENGTH = 300
MAX_DETAIL_LENGTH = 2000


# Said in the progress, once, when the PII check is down and the reasons fall back to `leaks`.
PII_CHECK_UNAVAILABLE_LINE = (
    "Arthur's PII check wasn't available, so the reasons were checked only for "
    "emails, links, ids and secrets."
)
PII_CHECK_UNAVAILABLE_REASON = (
    "Arthur's PII check wasn't available, so the reasons for each suggestion were "
    "checked only for emails, links, ids and secrets, not for names."
)
# The organization's policies the recommendation matches, at most.
MAX_POLICIES_OFFERED = 20


def _guard_skipped(guard: PiiGuard) -> list[SkippedInsight]:
    """`pii_check_unavailable` when the PII check gave no verdict: the reasons were
    checked by `leaks` alone."""
    if guard.down:
        return [
            SkippedInsight(
                kind="pii_check_unavailable", reason=PII_CHECK_UNAVAILABLE_REASON
            )
        ]
    return []


def _finding(verdict: MergedVerdict, sampled: int) -> Finding:
    """An insight's verdict in the Platform's finding shape.

    `values["fired"]` is 1 for yes and 0 for no, and absent when the model could not
    tell, which the title says. The counts are of the traces the verdict covers, those
    in batches the model answered this insight for, which is fewer than the sample when
    a call failed or the cost cap stopped the run. The reason and the suggested check are
    text, so they go in `detail`, which the Platform keeps to 2,000 characters: one
    high-level sentence, not a span or trace to look at. No trace id goes in the title or
    `detail`: the Platform shows them to the customer, so a finding gives only how many
    traces matched.
    """
    matched = len(verdict.matched_trace_ids)
    answered = verdict.traces_answered
    label = INSIGHT_TITLES.get(verdict.kind, verdict.kind)
    of = (
        f"{answered} sampled traces"
        if answered >= sampled
        else f"{answered} traces analysed ({sampled} sampled)"
    )
    if verdict.fired == "yes":
        title = f"{label}: yes, in {matched} of {of}"
    elif verdict.fired == "no":
        title = f"{label}: no, in {of}"
    else:
        title = f"{label}: cannot tell from {of}"
    parts = [verdict.reason or ""]
    if verdict.suggested_check:
        parts.append(f"Suggested: {verdict.suggested_check}.")
    values = {
        "traces_matched": float(matched),
        "traces_in_sample": float(answered),
        "traces_sampled": float(sampled),
    }
    if verdict.fired in ("yes", "no"):
        values["fired"] = 1.0 if verdict.fired == "yes" else 0.0
    # TODO: scrub personal data from the model's reason in the GenAI Engine before
    # it leaves it, as the design requires of free text.
    return Finding(
        kind=verdict.kind,
        title=title[:MAX_TITLE_LENGTH],
        detail=" ".join(p for p in parts if p)[:MAX_DETAIL_LENGTH] or None,
        basis="sample",
        values=values,
    )


def _sampled_traces(
    conn: DuckDBPyConnection,
    sample_table: str,
) -> dict[str, list[InsightSpan]]:
    """The sampled traces' spans, keyed by trace id, in the sample's time order."""
    rows = conn.sql(
        f"SELECT trace_id, spans FROM {sample_table} ORDER BY start_time, trace_id",
    ).fetchall()
    traces: dict[str, list[InsightSpan]] = {}
    for trace_id, spans in rows:
        traces[trace_id] = [
            InsightSpan(
                span_id=s["span_id"],
                parent_span_id=s["parent_span_id"],
                span_kind=s["span_kind"],
                span_name=s["span_name"],
                status_code=s["status_code"],
                start_time=s["start_time"],
                end_time=s["end_time"],
                raw_data=_json_value(s["raw_data"]),
                session_id=s["session_id"],
            )
            for s in spans or []
        ]
    return traces


def _spent(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """What the calls between two `Calls.counts()` cost."""
    return {
        k: round(after[k] - before[k], 4) if k == "cost_usd" else after[k] - before[k]
        for k in after
    }


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def trace_dataset(
    job_id: str,
    spec: OnboardingAnalysisJobSpec,
    include_spans: bool = True,
) -> AvailableDataset:
    """The traces to read, as the loader takes them.

    There is no Platform dataset before the application exists, so this one is built in
    memory from the job spec. The job id names the DuckDB table. The read path uses no
    project or data plane, and the job has neither, so they are left empty.
    """
    if spec.address.task_id is None:
        # TODO: read a provider's project through its connector.
        raise NotImplementedError(
            "Onboarding analysis reads only traces in a GenAI Engine task so far.",
        )
    now = datetime.now(timezone.utc)
    return AvailableDataset(
        id=job_id,
        created_at=now,
        updated_at=now,
        connector_id=spec.connector_id,
        project_id="",
        data_plane_id="",
        name="onboarding traces",
        # TODO: a provider connector's address (its project, not a task id) once one is
        # wired up; the locator key here is the GenAI Engine's.
        dataset_locator=DatasetLocator(
            fields=[
                DatasetLocatorField(
                    key=SHIELD_DATASET_TASK_ID_FIELD,
                    value=spec.address.task_id,
                ),
            ]
            + (
                []
                if include_spans
                else [DatasetLocatorField(key="include_spans", value="false")]
            ),
        ),
        dataset_schema=ClientDatasetSchema.from_dict(
            AGENTIC_TRACE_SCHEMA().model_dump(mode="json"),
        ),
        model_problem_type=ClientModelProblemType.AGENTIC_TRACE,
        is_static=False,
    )


def _one(conn: DuckDBPyConnection, query: str) -> tuple[Any, ...]:
    row = conn.sql(query).fetchone()
    if row is None:
        raise ValueError(f"Expected one row from: {query}")
    return row


def _calls_validate(conn: DuckDBPyConnection, table: str) -> bool:
    """Whether any trace holds a GUARDRAIL span, which only a validate call makes."""
    (calls,) = _one(
        conn,
        f"""
        SELECT coalesce(bool_or(len(list_filter(spans, s -> s.span_kind = '{GUARDRAIL_SPAN_KIND}')) > 0), false)
        FROM {table}
        """,
    )
    return bool(calls)


def _span_names(conn: DuckDBPyConnection, table: str) -> list[str]:
    """The distinct span names seen, within the Platform's bounds, sorted."""
    rows = conn.execute(
        f"""
        SELECT s.span_name
        FROM (SELECT unnest(spans) AS s FROM {table})
        WHERE s.span_name IS NOT NULL AND length(s.span_name) <= $max_length
        GROUP BY s.span_name
        ORDER BY count(*) DESC, s.span_name
        LIMIT $max_names
        """,
        {"max_length": MAX_SPAN_NAME_LENGTH, "max_names": MAX_SPAN_NAMES},
    ).fetchall()
    # A connector's id is not the customer's to show: send the tool name, not the server.
    return sorted({public_span_name(row[0]) for row in rows})


def _span_positions(
    conn: DuckDBPyConnection,
    table: str,
) -> list[tuple[str, str, int, float, int]]:
    """Per span name and kind in this page: how many traces hold it, the sum of its
    0-based places in its trace by start time, and how many spans that sum is over."""
    return [
        (str(name), str(kind), int(traces), float(position_sum), int(spans))
        for name, kind, traces, position_sum, spans in conn.execute(
            f"""
            WITH ordered AS (
                SELECT trace_id, s.span_name AS name, s.span_kind AS kind,
                       row_number() OVER (
                           PARTITION BY trace_id ORDER BY s.start_time, s.span_id
                       ) - 1 AS position
                FROM (SELECT trace_id, unnest(spans) AS s FROM {table})
                WHERE s.span_name IS NOT NULL AND length(s.span_name) <= $max_length
            )
            SELECT name, coalesce(kind, 'UNKNOWN'), count(DISTINCT trace_id),
                   sum(position), count(*)
            FROM ordered
            GROUP BY name, kind
            """,
            {"max_length": MAX_SPAN_NAME_LENGTH},
        ).fetchall()
    ]


# Tool families whose output is reference material an answer can be checked against.
REFERENCE_FAMILIES = {"retrieval", "web"}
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


def label_spans(
    spans: list[SpanProfile],
    labels: Labels,
    span_tools: Mapping[str, set[str]] | None = None,
) -> None:
    """Marks each TOOL or RETRIEVER span by its tools' labels: whether its output comes
    from outside, and whether it is reference material. One span name can record many
    tools (`mcp.call_tool`); it is marked when any of them is. A retriever is reference
    material by its kind alone; an unlabelled tool is neither. A TOOL span is a look-up
    when every tool it records is labelled as changing nothing."""
    for s in spans:
        if s.kind not in TOOL_KINDS:
            continue
        tool_labels = [
            labels.tool(t) for t in (span_tools or {}).get(s.name) or {s.name}
        ]
        # What prompt injection reads: output written outside the organization.
        s.reaches_outside = any(brings_outside_content(t) for t in tool_labels)
        s.reference = s.kind == RETRIEVER_SPAN_KIND or any(
            t.family in REFERENCE_FAMILIES for t in tool_labels
        )
        s.lookup = (
            s.kind == TOOL_SPAN_KIND
            and not s.reference
            and all(t.changes_things == "no" for t in tool_labels)
        )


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
            SpanPath(
                path=p,
                present=counts.get((s.name, p), [0, 0])[1],
                total=counts.get((s.name, p), [0, 0])[0],
            )
            for p in paths
        ]


# What the Platform's eval catalog reads, item by item, so an item it would refuse is
# unavailable here too.
INPUT_PATH = "attributes.input.value"
OUTPUT_PATH = "attributes.output.value"
LLM_OUTPUT_MESSAGES_PATH = "attributes.llm.output_messages"
RETRIEVED_DOCUMENTS_PATH = "attributes.retrieval.documents"
MAX_OUTSIDE_SPANS = 5
MAX_REFERENCE_SPANS = 3
# The share of the traces holding a span that must carry a path for an item reading it
# to be offered; the Platform's catalog uses the same bar.
PATH_COVERAGE_BAR = 0.9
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
                (
                    RETRIEVED_DOCUMENTS_PATH
                    if s.kind == RETRIEVER_SPAN_KIND
                    else OUTPUT_PATH
                ),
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
        "guardrail.prompt_injection": [[question]]
        + [[(s.name, OUTPUT_PATH)] for s in outside],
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


def mark_model_calls(
    spans: list[SpanProfile],
    names: set[str],
    tool_names: Collection[str] = frozenset(),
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


def span_facts(spans: list[SpanProfile], start: int) -> list[Fact]:
    """The spans a check run on stored traces can read, as facts the recommendation may
    cite, numbered on from `start`."""
    llm = [s.name for s in spans if s.kind == LLM_SPAN_KIND or s.model_call]
    reference = [s.name for s in spans if s.reference]
    outside = [s.name for s in spans if s.reaches_outside]
    tools = [s.name for s in spans if s.kind == TOOL_SPAN_KIND or s.tool_call]
    rows = [
        ("LLM span names a check on stored traces can read", llm),
        (
            "Reference span names (retrievers, tools labelled retrieval or web) a "
            "groundedness or hallucination check can read",
            reference,
        ),
        ("Tool span names a tool selection check can read", tools),
        (
            "Tool or retriever span names whose output holds text written outside the "
            "organization",
            outside,
        ),
    ]
    return [
        Fact(f"F{start + i}", label, len(names), tuple(names))
        for i, (label, names) in enumerate(rows)
    ]


class SpanTally:
    """Adds up span positions over the pages read, for the report's `spans`."""

    def __init__(self) -> None:
        # (name, kind) -> [traces, position sum, spans]
        self._by_name_kind: dict[tuple[str, str], list[float]] = {}

    def add(self, rows: list[tuple[str, str, int, float, int]]) -> None:
        for name, kind, traces, position_sum, spans in rows:
            tally = self._by_name_kind.setdefault((name, kind), [0, 0.0, 0])
            tally[0] += traces
            tally[1] += position_sum
            tally[2] += spans

    def profile(self) -> list[SpanProfile]:
        """One entry per name, with the kind most of its spans have, the most
        frequent names first, within the Platform's bounds. A name the Platform is
        not sent as is (a connector's span) is left out: a transform matches the
        exact name, so a rewritten one would match nothing."""
        by_name: dict[str, list[tuple[str, list[float]]]] = {}
        for (name, kind), tally in self._by_name_kind.items():
            by_name.setdefault(name, []).append((kind, tally))
        profiles = []
        for name, kinds in by_name.items():
            if public_span_name(name) != name:
                continue
            kind, _ = max(kinds, key=lambda k: (k[1][2], k[0]))
            traces = sum(t[0] for _, t in kinds)
            position_sum = sum(t[1] for _, t in kinds)
            spans = sum(t[2] for _, t in kinds)
            profiles.append(
                SpanProfile(
                    name=name,
                    kind=kind,
                    position=round(position_sum / spans, 3) if spans else 0.0,
                    traces=int(traces),
                ),
            )
        profiles.sort(key=lambda p: (-p.traces, p.name))
        return profiles[:MAX_SPAN_NAMES]


# Alerts when Arthur's own monitoring jobs fail: a baseline for every application, set
# by product rule rather than decided from an agent's traces.
BASELINE_POLICY = "policy.system_health"
BASELINE_DETAIL = "A baseline for every application: it alerts when Arthur's own monitoring jobs fail."


ALREADY_DETAIL = "Another check already screens this agent's traffic."
ALREADY_IN_ARTHUR = "Already configured on this agent in Arthur."
# The checks each policy template alerts on: with none of them able to run, the template
# has nothing to alert on.
TEMPLATE_CHECKS = {
    "policy.hardened_external": ("guardrail.prompt_injection", "guardrail.toxicity"),
    "policy.sensitive_data": ("guardrail.pii",),
    "policy.performance_monitored": (
        "eval.goal_accuracy",
        "eval.tool_selection",
        "eval.groundedness",
        "eval.response_relevance",
    ),
}
NO_CHECKS_CAN_RUN = "none of the checks it alerts on can run on this agent's traces"


def template_gaps(gaps: dict[str, str]) -> dict[str, str]:
    """The gaps with each policy template added whose checks are all unavailable."""
    out = dict(gaps)
    for template, checks in TEMPLATE_CHECKS.items():
        if all(c in gaps for c in checks):
            out[template] = NO_CHECKS_CAN_RUN
    return out


def _baseline_finding(traces: int) -> Finding:
    return Finding(
        kind=BASELINE_POLICY,
        title=f"{LABELS[BASELINE_POLICY]}: recommended for every application"[
            :MAX_TITLE_LENGTH
        ],
        detail=BASELINE_DETAIL,
        basis="window",
        values={
            "traces_in_sample": float(traces),
            "fired": 1.0,
            "strength": 2.0,
            "baseline": 1.0,
        },
    )


def _hybrid_findings(
    ev: Evidence,
    card: Card,
    checked: Checked,
    read_traces: bool,
    gaps: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
    caps: dict[str, int] | None = None,
) -> list[Finding]:
    """The profile, a finding per catalog item, the cost note, and each policy matched."""
    n = ev.traces
    gaps = template_gaps(gaps or {})
    findings = [
        Finding(
            kind="profile",
            title="Agent profile",
            detail=card.words()[:MAX_DETAIL_LENGTH],
            basis="sample" if read_traces else "window",
        ),
    ]
    for key in CATALOG_KEYS:
        if key == BASELINE_POLICY:
            findings.append(_baseline_finding(n))
            continue
        decision = checked.items.get(key)
        if decision is None:
            continue  # listed in skipped
        has = ev.already_has.get(key, 0)
        gap = (gaps or {}).get(key)
        strength = 0 if has or gap else decision.strength
        strength = min(strength, (caps or {}).get(key, strength))
        if gap:
            # Whatever the model said, Create could not wire it: it says so instead.
            title = f"{LABELS[key]}: unavailable: {gap}"
        elif has:
            # The count stays in values; titles never state how many traces were read.
            title = f"{LABELS[key]}: already in place"
        elif decision.cannot_tell:
            title = f"{LABELS[key]}: could not tell, worth considering"
        else:
            title = f"{LABELS[key]}: {STRENGTH_WORDS[strength]}"
            if strength and key in NEEDS_INPUT:
                title += ", needs your input"
        values = {
            "traces_in_sample": float(n),
            "fired": 1.0 if strength else 0.0,
            "strength": float(strength),
        }
        if has:
            values["traces_matched"] = float(has)
        if key in NEEDS_INPUT:
            values["needs_input"] = 1.0
        if decision.cannot_tell:
            values["cannot_tell"] = 1.0
        if decision.reason_dropped:
            values["reason_withheld"] = 1.0
        if gap:
            values["unavailable"] = 1.0
        if gap:
            detail = gap
        elif has:
            detail = ALREADY_IN_ARTHUR if key in ev.rule_keys else ALREADY_DETAIL
        else:
            detail = shown(decision.reason)
        note = None if gap or has else (notes or {}).get(key)
        if note and detail:
            # Kept within the detail's length: the note is cut before the reason is.
            room = MAX_DETAIL_LENGTH - len(detail) - 3
            detail = f"{detail} ({note[: max(room, 0)]})" if room > 20 else detail
        findings.append(
            Finding(
                kind=key,
                title=title[:MAX_TITLE_LENGTH],
                detail=detail[:MAX_DETAIL_LENGTH] or None,
                basis="window",
                values=values,
            ),
        )
    if ev.top_tier_share is not None:
        # Counts only: how much spend is on models the labeller called top tier. Whether
        # that needs a budget rule is for the policy match to say, not a threshold here.
        names = ", ".join(ev.top_tier_models) or "none"
        findings.append(
            Finding(
                kind="cost.top_tier_share",
                title=f"Cost: {ev.top_tier_share:.0%} of model spend is on top-tier models"[
                    :MAX_TITLE_LENGTH
                ],
                detail=f"Models labelled top tier: {names}."[:MAX_DETAIL_LENGTH],
                basis="window",
                values={"share_percent": float(round(100 * ev.top_tier_share))},
            ),
        )
    for p in checked.policies:
        detail = shown(p.reason)
        if p.could_also_cover:
            detail = (
                detail + f" Could also cover: {LABELS[p.could_also_cover]}."
            ).strip()
        values = {"strength": float(p.strength), "fired": 1.0 if p.strength else 0.0}
        if not p.reason:
            values["reason_withheld"] = 1.0
        findings.append(
            Finding(
                kind=f"policy.match.{p.alias}",
                title=f"Your policy {p.alias}: {STRENGTH_WORDS[p.strength]}"[
                    :MAX_TITLE_LENGTH
                ],
                detail=detail[:MAX_DETAIL_LENGTH] or None,
                basis="window",
                values=values,
            ),
        )
    return findings


# A trace with a span marked Error.
_TRACE_FAILS = "len(list_filter(spans, s -> s.status_code = 'Error')) > 0"


def _keep_trace_summaries(
    conn: DuckDBPyConnection,
    page_table: str,
    summary_table: str,
    page: int,
) -> None:
    """Adds a page's traces to `summary_table`, the columns `_totals` reads with a
    `failing` flag for the spans, so the totals need no second read of the window."""
    select = f"""
        SELECT trace_id, session_id, user_id, start_time, duration_ms,
               total_token_cost, {_TRACE_FAILS} AS failing
        FROM {page_table}
    """
    if page == 1:
        conn.execute(f"CREATE OR REPLACE TABLE {summary_table} AS {select}")
    else:
        conn.execute(f"INSERT INTO {summary_table} {select}")


def _totals(
    conn: DuckDBPyConnection,
    table: str,
    start: datetime,
    end: datetime,
    failing: str = _TRACE_FAILS,
) -> Totals:
    (
        traces,
        sessions,
        end_users,
        error_rate,
        p95_latency_ms,
        token_cost,
    ) = _one(
        conn,
        f"""
        SELECT count(*),
               count(DISTINCT session_id),
               count(DISTINCT user_id),
               avg(CASE WHEN {failing} THEN 1.0 ELSE 0.0 END),
               quantile_cont(duration_ms, 0.95),
               sum(total_token_cost)
        FROM {table}
        """,
    )
    traces_per_day = [
        TracesOnDay(date=row[0], traces=row[1])
        for row in conn.sql(
            f"""
            SELECT CAST(start_time AS DATE) AS day, count(*)
            FROM {table}
            GROUP BY day
            ORDER BY day
            """,
        ).fetchall()
    ]
    window_days = max((end - start).total_seconds() / 86400, 1.0)
    traces_per_hour_avg = [
        TracesInHour(hour_utc=row[0], traces=row[1] / window_days)
        for row in conn.sql(
            f"""
            SELECT CAST(h.hour_utc AS INTEGER), count(t.start_time)
            FROM range(24) AS h(hour_utc)
            LEFT JOIN {table} AS t ON hour(t.start_time) = h.hour_utc
            GROUP BY h.hour_utc
            ORDER BY h.hour_utc
            """,
        ).fetchall()
    ]
    quietest_hour_utc = (
        min(traces_per_hour_avg, key=lambda h: (h.traces, h.hour_utc)).hour_utc
        if traces
        else None
    )
    return Totals(
        traces=traces,
        sessions=sessions,
        end_users=end_users,
        error_rate=error_rate,
        p95_latency_ms=p95_latency_ms,
        token_cost=token_cost,
        traces_per_day=traces_per_day,
        traces_per_hour_avg=traces_per_hour_avg,
        quietest_hour_utc=quietest_hour_utc,
    )


def _draw_sample(
    conn: DuckDBPyConnection,
    source_table: str,
    target_table: str,
    spec: OnboardingAnalysisJobSpec,
    salt: str,
) -> SampleSummary:
    """Copy up to `sample_size` traces and `max_spans` spans of `source_table` to `target_table`.

    `spread` cuts the window that came back into `SPREAD_SLICES` time slices and takes
    traces from each in turn, in a random order within each slice, so an empty slice's
    share goes to the others. `newest` takes the newest traces. The order is a hash of the
    trace id and `salt`, so the same job draws the same sample. Traces are taken in that
    order until the next would pass `max_spans`; a trace larger than `max_spans` on its
    own is never taken.
    """
    if spec.sample == "spread":
        pick_order = "row_number() OVER (ORDER BY rank_in_slice, slice)"
    else:
        pick_order = "row_number() OVER (ORDER BY start_time DESC, trace_id)"
    conn.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE {target_table} AS
        WITH bounds AS (
            SELECT epoch(min(start_time)) AS lo, epoch(max(start_time)) AS hi
            FROM {source_table}
        ),
        sliced AS (
            SELECT t.*,
                   least(
                       CAST(floor((epoch(t.start_time) - b.lo)
                                  / greatest(b.hi - b.lo, 1e-9) * {SPREAD_SLICES}) AS BIGINT),
                       {SPREAD_SLICES - 1}
                   ) AS slice
            FROM {source_table} AS t, bounds AS b
            WHERE t.span_count <= $max_spans
        ),
        ranked AS (
            SELECT *,
                   row_number() OVER (PARTITION BY slice ORDER BY hash(trace_id || $salt))
                       AS rank_in_slice
            FROM sliced
        ),
        picked AS (
            SELECT *, {pick_order} AS pick_order FROM ranked
        ),
        capped AS (
            SELECT *,
                   sum(span_count) OVER (ORDER BY pick_order ROWS UNBOUNDED PRECEDING)
                       AS spans_so_far
            FROM picked
            WHERE pick_order <= $sample_size
        )
        SELECT * EXCLUDE (slice, rank_in_slice, pick_order, spans_so_far)
        FROM capped
        WHERE spans_so_far <= $max_spans
        """,
        {
            "max_spans": spec.max_spans,
            "sample_size": spec.sample_size,
            "salt": salt,
        },
    )
    (traces,) = _one(conn, f"SELECT count(*) FROM {target_table}")
    return SampleSummary(traces=traces)
