"""The onboarding analysis's request, its result, and the stored run that holds both.

The result mirrors the Platform's `PutOnboardingAnalysisResult`, which refuses any field
it does not declare: the ML engine uploads it there as it is, and an undeclared field is
the easiest way for trace content to reach the Platform. A field added here must be added
there, and to the ML engine's copy, first.
"""

from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

ONBOARDING_WINDOW = timedelta(days=30)
# The most traces one request may send for analysis: the ML engine sends at most 500.
EXTERNAL_TRACES_MAX = 500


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


class OnboardingAnalysisRequest(BaseModel):
    """What the ONBOARDING_ANALYSIS job asks of the analysis of the task in the path."""

    session_id: str | None = Field(
        default=None,
        max_length=128,
        description="Recorded as the session of the analysis's trace in the Arthur "
        "system task, e.g. onboarding_analysis:<job id>:<run id>.",
    )
    start_timestamp: datetime | None = Field(
        default=None,
        description="The window's start; 30 days before its end when not given. A "
        "timestamp without an offset is read as UTC.",
    )
    end_timestamp: datetime | None = Field(
        default=None,
        description="The window's end; now when not given.",
    )
    policies: list[OnboardingPolicy] = Field(default_factory=list)
    # The attribute paths the Platform's eval catalog reads. The analysis counts, per
    # span it reports, how many traces carry each; empty from a Platform that does not
    # send them, and then nothing is counted.
    eval_paths: list[str] = Field(default_factory=list)
    prompt_versions: dict[str, str] = Field(
        default_factory=dict,
        description="The version or tag of a system-task prompt to run, by prompt "
        "name, instead of `production`.",
    )

    @field_validator("start_timestamp", "end_timestamp")
    @classmethod
    def _utc_if_naive(cls, value: datetime | None) -> datetime | None:
        # The window's other end may be the engine's aware clock, and the two are
        # subtracted: a timestamp without an offset is read as UTC.
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    @model_validator(mode="after")
    def _start_before_end(self) -> Self:
        # A window that ends before it starts holds no traces, and the read would widen
        # it back from its end instead.
        if (
            self.start_timestamp is not None
            and self.end_timestamp is not None
            and self.start_timestamp >= self.end_timestamp
        ):
            raise ValueError("start_timestamp must be before end_timestamp.")
        return self

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        end = self.end_timestamp or now
        start = self.start_timestamp or end - ONBOARDING_WINDOW
        return start, end


class ExternalOnboardingAnalysisRequest(OnboardingAnalysisRequest):
    """Onboarding Analysis for Traces from External Service Providers (e.g GCP, AWS, etc.)"""

    traces: list[dict[str, Any]] = Field(
        max_length=EXTERNAL_TRACES_MAX,
        description="The traces to analyse, as the ML engine's connectors return them: "
        "one AGENTIC_TRACE_SCHEMA row a trace, its spans flat under `spans`.",
    )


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
    """Counts over every trace read in the window. `traces` and `error_rate` always
    cover the whole window; the rest cover the trace list rows read, which are the
    whole window unless `partial`."""

    basis: Literal["window"] = "window"
    traces: int
    # The trace list stopped at its cap: every figure but `traces` and `error_rate`
    # rests on the newest traces read only. A Platform that does not declare the field
    # refuses it, so a whole read leaves it out.
    partial: bool = Field(default=False, exclude_if=lambda v: not v)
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
    # Per path the request named, how many of the traces holding the span carry it.
    # None when it named none: the Platform then wires as before. A Platform that
    # sends no paths refuses any field it does not declare, a null one included:
    # without counts, the key is left out.
    paths: list[SpanPath] | None = Field(default=None, exclude_if=lambda v: v is None)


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
    """The one result a run hands back: how it ended, and what it found unless it
    failed."""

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


class OnboardingAnalysisStatus(str, Enum):
    """Where a stored onboarding analysis is: queued when started, running once its
    background run has begun, then completed with a result or failed."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class OnboardingProgressLine(BaseModel):
    """One line an onboarding analysis said about what it is doing, at the level a
    caller should log it."""

    line: str = Field(description="The line, in plain words")
    level: Literal["info", "warning"] = Field(
        default="info",
        description="The level to log the line at",
    )


class OnboardingAnalysisRun(BaseModel):
    """A stored onboarding analysis of a task, or of traces sent with the request: its
    state, every line it said in order, and the result once it has completed."""

    id: str = Field(description="ID of the analysis")
    task_id: str | None = Field(
        default=None,
        description="ID of the task analysed; None for an analysis of traces sent "
        "with the request",
    )
    status: OnboardingAnalysisStatus = Field(description="Where the analysis is")
    progress: list[OnboardingProgressLine] = Field(
        default_factory=list,
        description="Every progress line the analysis has said so far, oldest first. "
        "Lines are only ever added, so a caller that has shown the first N shows the "
        "rest",
    )
    result: OnboardingAnalysisResult | None = Field(
        default=None,
        description="The analysis's result, once it has completed",
    )
    error_type: str | None = Field(
        default=None,
        description="When the analysis failed, the type of the error that ended it, "
        "and nothing else: a message can quote the traces read",
    )
    created_at: datetime = Field(description="When the analysis was started")
    updated_at: datetime = Field(description="When the analysis last changed")
    finished_at: datetime | None = Field(
        default=None,
        description="When the analysis completed or failed",
    )
