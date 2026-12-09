"""Executor for the ONBOARDING_ANALYSIS job: the trace analysis behind onboarding.

The job runs before the application exists, so it loads no model and computes, uploads
or queues no metrics. The analysis itself runs in the GenAI Engine that holds the
agent's traces (`POST /api/v1/tasks/{task_id}/onboarding/analysis`): it reads the
traces in-process, runs the three saved onboarding prompts on the engine's default
model, and streams its progress lines, heartbeats and one result. This job:

1. Validates the spec and asks the engine for the analysis (`HttpEngineClient`). For an
   agent whose traces are in another tool, the job reads them through the provider's
   connector and sends them with the request
   (`POST /api/v1/onboarding/analysis/external`): the engine holds no task for it.
2. Logs each progress line and heartbeat the engine streams, as it comes: the job's
   logger sends what it logs to the Platform, and the wizard shows the newest line.
3. Validates the result against the model the Platform takes and uploads it.

An `error` event, a stream that ends without a result, or a connection that drops all
end the run as any failure does: a failed result naming only the exception's type is
uploaded and the job fails. The run is not retried here.

FETCH_RAW_DATA_ENABLED does not stop the analysis: the traces are read and analysed in
the engine, and only the result, which carries no trace content, goes to the Platform.

The job spec is modelled here, because the pinned arthur-client predates the kind. The
upload goes through `OnboardingResultUploader`; its Platform implementation looks the
result route up in the installed client when it runs, so this module still loads under a
client without it, and the engine declares the kind on dequeue only when it is there.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal, Protocol, Self

import arthur_client.api_bindings as api_bindings
from arthur_client.api_bindings import (
    ApiClient,
    AvailableDataset,
    DatasetLocator,
    DatasetLocatorField,
)
from arthur_common.models.connectors import ConnectorPaginationOptions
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
from job_executors.onboarding_engine_client import (
    EngineClient,
    OnboardingErrorEvent,
    OnboardingHeartbeatEvent,
    OnboardingProgressEvent,
    prompt_versions,
)
from tools.connector_constructor import ConnectorConstructor

ONBOARDING_WINDOW = timedelta(days=30)
# The max amount of traces an agent is analysed on
PROVIDER_TRACES_MAX = 500
# The first line the analysis says, which the engine streams first. Logged here only
# when the job fails before it asks the engine, so the wizard still shows the plan.
PLAN_LINE = (
    "Finding your agent's recent traces, working out what it does from a few of them, "
    "then matching Arthur's checks and your policies."
)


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


class OnboardingAnalysisRequest(BaseModel):
    """The body of the GenAI Engine's onboarding analysis route: the spec's window,
    minimum, policies and eval paths, and what the engine's trace of the run records.
    """

    # Names the run in the engine's trace: one per run of the job, so a retried run is
    # a trace of its own.
    session_id: str
    connector_id: str
    sample_size: int
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    min_traces: int
    policies: list[OnboardingPolicy] = Field(default_factory=list)
    eval_paths: list[str] = Field(default_factory=list)
    # The version or tag of a saved prompt to run, by name, when not `production`.
    prompt_versions: dict[str, str] = Field(default_factory=dict)


class ExternalOnboardingAnalysisRequest(OnboardingAnalysisRequest):
    """Request the ML engine sends to analyse an external agent"""

    traces: list[dict[str, Any]]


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
    # What the tool declares it does, for the tick list; None when it declares nothing
    # or the analysis withheld it.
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


class OnboardingEngineMissing(Exception):
    """No GenAI Engine to run the analysis: this engine has no
    GENAI_ENGINE_INTERNAL_HOST and GENAI_ENGINE_INTERNAL_API_KEY."""


class OnboardingAnalysisError(Exception):
    """The engine's analysis failed: its `error` event names the exception's type."""

    def __init__(self, type_name: str) -> None:
        super().__init__(type_name)
        self.type_name = type_name


class OnboardingStreamEnded(Exception):
    """The engine's stream ended without a result or an error."""


class OnboardingAnalysisExecutor:
    def __init__(
        self,
        uploader: OnboardingResultUploader,
        logger: logging.Logger,
        engine_client: EngineClient | None = None,
        connector_constructor: ConnectorConstructor | None = None,
    ) -> None:
        self.uploader = uploader
        self.logger = logger
        # The GenAI Engine the analysis runs in (`HttpEngineClient`); None when this
        # engine has none configured, and the analysis then fails.
        self.engine_client = engine_client
        # Builds the job's connector, which reads an agent's traces from another tool
        self.connector_constructor = connector_constructor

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
        try:
            parsed = OnboardingAnalysisJobSpec.model_validate(spec)
            result = self._analyse(job_id, job_run_id, parsed)
        except Exception as e:
            self._report_failure(job_id, job_run_id, e)
            raise
        self.logger.info(f"Onboarding analysis {job_id} ended {result.outcome.value}")
        try:
            self.uploader.upload(job_id, job_run_id, result)
        except OnboardingResultNotSent as e:
            # Nothing was sent for this attempt. After a send that failed the Platform
            # may hold the result already, so only this case reports a different one.
            self._report_failure(job_id, job_run_id, e)
            raise
        return result

    def _report_failure(self, job_id: str, job_run_id: str, error: Exception) -> None:
        """Best effort: tell the wizard the run failed, so it need not wait out its timeout.

        The message names the exception type only: a message can echo what was read.
        For a failure in the engine, that is the type the engine named.
        """
        # TODO: report a source or model provider that refused or failed as
        # `provider_error`, once the analysis says which it was.
        type_name = (
            error.type_name
            if isinstance(error, OnboardingAnalysisError)
            else type(error).__name__
        )
        result = OnboardingAnalysisResult(
            outcome=OnboardingOutcome.FAILED,
            error=OnboardingError(
                code=OnboardingErrorCode.INTERNAL,
                message=f"The analysis failed ({type_name}).",
            ),
        )
        try:
            self.uploader.upload(job_id, job_run_id, result)
        except Exception as upload_error:
            self.logger.error(
                f"Could not upload the failed result of onboarding analysis {job_id}",
                exc_info=upload_error,
            )

    def _analyse(
        self,
        job_id: str,
        job_run_id: str,
        spec: OnboardingAnalysisJobSpec,
    ) -> OnboardingAnalysisResult:
        """The engine's analysis of the spec's task, or of the provider's traces the job
        reads, its lines logged as they come."""
        if self.engine_client is None:
            self.logger.info(PLAN_LINE)
            raise OnboardingEngineMissing()
        request = OnboardingAnalysisRequest(
            session_id=f"onboarding_analysis:{job_id}:{job_run_id}",
            connector_id=spec.connector_id,
            sample_size=spec.sample_size,
            start_timestamp=spec.start_timestamp,
            end_timestamp=spec.end_timestamp,
            min_traces=spec.min_traces,
            policies=spec.policies,
            eval_paths=spec.eval_paths,
            prompt_versions=prompt_versions(),
        )
        if spec.address.task_id is not None:
            events = self.engine_client.analyse(str(spec.address.task_id), request)
        else:
            events = self.engine_client.analyse_external(
                ExternalOnboardingAnalysisRequest(
                    **request.model_dump(),
                    traces=self._read_provider_traces(spec),
                ),
            )
        for event in events:
            match event.event:
                case "progress":
                    progress = OnboardingProgressEvent.model_validate_json(event.data)
                    level = (
                        logging.WARNING if progress.level == "warning" else logging.INFO
                    )
                    self.logger.log(level, progress.line)
                case "heartbeat":
                    # The last line again, marked: logged as any line, for the wizard.
                    beat = OnboardingHeartbeatEvent.model_validate_json(event.data)
                    self.logger.info(beat.line)
                case "result":
                    return OnboardingAnalysisResult.model_validate_json(event.data)
                case "error":
                    error = OnboardingErrorEvent.model_validate_json(event.data)
                    raise OnboardingAnalysisError(error.message)
        raise OnboardingStreamEnded()

    def _read_provider_traces(
        self,
        spec: OnboardingAnalysisJobSpec,
    ) -> list[dict[str, Any]]:
        if self.connector_constructor is None:
            raise ValueError("The job cannot build its connector to read the traces.")
        connector = self.connector_constructor.get_connector_from_spec(
            spec.connector_id,
        )
        if not connector.provider_project_field:
            raise ValueError(
                f"Connector {spec.connector_id} cannot read a trace provider's project.",
            )
        now = datetime.now(timezone.utc)
        start, end = spec.window(now)

        dataset = AvailableDataset(
            id=spec.connector_id,
            created_at=now,
            updated_at=now,
            connector_id=spec.connector_id,
            project_id="",
            data_plane_id="",
            dataset_locator=DatasetLocator(
                fields=[
                    DatasetLocatorField(
                        key=connector.provider_project_field,
                        value=spec.address.provider_project,
                    ),
                ],
            ),
        )
        rows = connector.read(
            dataset,
            start,
            end,
            pagination_options=ConnectorPaginationOptions(
                page=1,
                page_size=min(spec.sample_size, PROVIDER_TRACES_MAX),
            ),
        )
        return rows if isinstance(rows, list) else rows.to_dict(orient="records")
