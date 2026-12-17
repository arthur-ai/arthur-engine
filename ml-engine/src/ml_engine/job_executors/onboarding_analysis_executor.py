"""Executor for the ONBOARDING_ANALYSIS job: the trace analysis behind onboarding.

The job runs before the application exists, so it loads no model and computes, uploads
or queues no metrics. The analysis itself runs in the GenAI Engine that holds the
agent's traces: it reads the traces in-process, one tool-using model decides what more
to read and recommends, and the engine stores the run with every progress line it has
said and, at the end, its result or the type of the exception it failed with. This job:

1. Validates the spec and starts the analysis in the engine
   (`POST /api/v1/tasks/{task_id}/onboarding/analyses`, through the generated
   `OnboardingApi`).
2. Reads the run every `POLL_SECONDS`
   (`GET /api/v1/tasks/{task_id}/onboarding/analyses/{analysis_id}`) and logs each
   progress line it has not logged yet, in order: the job's logger sends what it logs
   to the Platform, and the wizard shows the newest line. When no new line has come
   for `HEARTBEAT_SECONDS`, it logs the last line again with how long the analysis has
   been on it, so the wizard does not go quiet.
3. Uploads the result once the run is completed.

For an agent whose traces are in another tool (a `provider_project` address, no task),
the job first reads the traces through the job's connector (`_read_provider_traces`),
then starts the analysis of the traces sent
(`POST /api/v1/onboarding/analyses/external`) and reads it
(`GET /api/v1/onboarding/analyses/external/{analysis_id}`) the same way. Those two
routes are looked up in the generated client when the job runs, as the Platform's
result route is: a client generated before them still loads this module.

A run the engine marks failed, a start that is refused, reads that keep failing, or a
wait longer than `WAIT_CEILING` all end the job as any failure does: a failed result
naming only the exception's type is uploaded and the job fails. The run is not retried
here.

FETCH_RAW_DATA_ENABLED does not stop the analysis: the traces are read and analysed in
the engine, and only the result, which carries no trace content, goes to the Platform.

The job spec is modelled here, not taken from arthur-client: the client's model lacks
`eval_paths`. The request and the result are the generated GenAI Engine client's
models. The upload goes through `OnboardingResultUploader`; its Platform implementation
looks the result route up in the installed client when it runs, so this module still
loads under a client without it, and the engine declares the kind on dequeue only when
it is there.
"""

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

import arthur_client.api_bindings as api_bindings
import genai_client
import urllib3
from arthur_client.api_bindings import (
    ApiClient,
    AvailableDataset,
    DatasetLocator,
    DatasetLocatorField,
)
from arthur_client.api_bindings.exceptions import ServiceException
from arthur_common.models.connectors import ConnectorPaginationOptions
from genai_client import (
    OnboardingAnalysisRequest,
    OnboardingAnalysisResult,
    OnboardingAnalysisRun,
    OnboardingAnalysisStatus,
    OnboardingApi,
    OnboardingError,
    OnboardingErrorCode,
    OnboardingOutcome,
)
from genai_client import OnboardingPolicy as EngineOnboardingPolicy
from pydantic import BaseModel, ConfigDict, Field, field_validator

from arthur_client_support import (
    ONBOARDING_RESULT_API,
    ONBOARDING_RESULT_METHOD,
    ONBOARDING_RESULT_MODEL,
)
from tools.connector_constructor import ConnectorConstructor

# The first line the analysis says, which the engine records first. Logged here only
# when the job fails before it starts the analysis, so the wizard still shows the plan.
PLAN_LINE = (
    "Finding your agent's recent traces, working out what it does from a few of them, "
    "then matching Arthur's checks and your policies."
)
# Which version of a system-task prompt runs, when not `production`: comma-separated
# `prompt_name=version` pairs, the version a number or a tag, so a candidate version can
# be tried on one engine without tagging it production. Empty by default. Every pair is
# passed on; the analysis reads `onboarding_agent`, and `onboarding_trace_reader` for
# its helpers: each runs on its prompt's saved model and config.
PROMPT_VERSIONS_ENV = "ONBOARDING_PROMPT_VERSIONS"
# For a demonstration: the path of a JSON file of insights saved for one agent, which
# that agent then gets at once in place of an analysis. Unset by default, and then
# nothing below it runs. The file names the agent exactly, by the `provider_project`
# the Platform addresses its traces with (for an Agent Runtime agent its project,
# region and id, so a redeployed agent is a different one), and holds its `result` as
# the engine would report it, except that a policy finding has the kind `policy.match`
# and names its `policy`, with `{policy}` wherever its text refers to it: the job
# writes in the alias the Platform offered that policy under, and leaves out a policy
# it did not offer. Every other agent, and this one whenever the file cannot be read,
# is analysed as usual.
PRECOMPUTED_INSIGHTS_ENV = "ONBOARDING_PRECOMPUTED_INSIGHTS"
PRECOMPUTED_POLICY_KIND = "policy.match"
# How often the job reads the run.
POLL_SECONDS = 2.0
# The wizard shows the newest line the job logged, and the Platform times out an
# analysis whose job goes quiet: with no new line for this long, the last line is
# logged again, marked with how long the analysis has been on it.
HEARTBEAT_SECONDS = 8.0
# (connect, read) for the start and each read. Both answer at once: the analysis runs
# in the engine's background, not in the request.
REQUEST_TIMEOUT_SECONDS = (10.0, 30.0)
# Reads that may fail in a row, a network blip or an engine restarting, before the job
# gives up. A read that succeeds resets the count.
MAX_CONSECUTIVE_READ_FAILURES = 5
# The longest the job waits for the run to end. The engine marks a run failed once it
# has not changed for 30 minutes, so a run still going after this is one the job
# cannot follow any more.
WAIT_CEILING = timedelta(minutes=35)
# Sends of the result, the first included, when a send fails in transit or the
# Platform answers 5xx, and the wait before each resend, times its number. The same
# result goes to the same attempt each time: a resend of one the Platform stored is a
# no-op there.
RESULT_UPLOAD_ATTEMPTS = 3
RESULT_UPLOAD_RETRY_SECONDS = 5.0
# The window a provider's traces are read in when the spec names none.
ONBOARDING_WINDOW = timedelta(days=30)
# The most traces of a provider's project the job reads and sends to the engine.
PROVIDER_TRACES_MAX = 500
# The generated client's names for the analysis of traces sent with the request: its
# request model, start method and read method.
EXTERNAL_REQUEST_MODEL = "ExternalOnboardingAnalysisRequest"
EXTERNAL_START_METHOD = (
    "start_external_onboarding_analysis_api_v1_onboarding_analyses_external_post"
)
EXTERNAL_GET_METHOD = (
    "get_external_onboarding_analysis_api_v1_onboarding_analyses_external_"
    "analysis_id_get"
)


def prompt_versions() -> dict[str, str]:
    pairs = (
        p.partition("=") for p in os.environ.get(PROMPT_VERSIONS_ENV, "").split(",")
    )
    return {
        name.strip(): v.strip() for name, _, v in pairs if name.strip() and v.strip()
    }


def heartbeat_line(line: str, seconds: float) -> str:
    """`line` again, marked as the analysis still on it after `seconds`: never the same
    text twice, and the wizard strips the mark to keep showing the line it has."""
    minutes, secs = divmod(int(seconds), 60)
    return f"{line} (still working, {minutes}:{secs:02d})"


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
    """The ONBOARDING_ANALYSIS job spec, as far as the analysis reads it."""

    # The Platform still sends `min_traces`, `sample`, `max_spans` and
    # `max_root_spans`; the engine's agent decides what to read, so they are ignored.
    # `connector_id` and `sample_size` are read only for a provider's project: the job
    # reads that many traces at most (`PROVIDER_TRACES_MAX`) through that connector.
    model_config = ConfigDict(extra="ignore")

    address: OnboardingAddress
    connector_id: str | None = None
    sample_size: int | None = None
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    policies: list[OnboardingPolicy] = Field(default_factory=list)
    # The attribute paths the Platform's eval catalog reads. The analysis counts, per
    # span it reports, how many traces carry each; empty from a Platform that does not
    # send them, and then nothing is counted.
    eval_paths: list[str] = Field(default_factory=list)

    @field_validator("sample_size", mode="before")
    @classmethod
    def _no_size_if_not_a_number(cls, value: Any) -> Any:
        # Read only for a provider's project: a value it cannot use fails nothing.
        return value if isinstance(value, int) else None

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        """The window a provider's traces are read in: the spec's, else the
        `ONBOARDING_WINDOW` up to `now`."""
        end = self.end_timestamp or now
        return self.start_timestamp or end - ONBOARDING_WINDOW, end

    @field_validator("start_timestamp", "end_timestamp")
    @classmethod
    def _utc_if_naive(cls, value: datetime | None) -> datetime | None:
        # The window's other end may be the engine's aware clock, and the two are
        # subtracted: a timestamp without an offset is read as UTC.
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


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
    runs, not imported: this module is imported at engine start whatever the client,
    and a client older than the route must still load it.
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
        # The client's model keeps only the fields it declares: a report field newer
        # than the installed client, or any field the Platform does not declare, is
        # left out of what is sent, without an error.
        try:
            body = body_model.from_dict(result.to_dict())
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
    """The engine's analysis failed: the run names the exception's type."""

    def __init__(self, type_name: str) -> None:
        super().__init__(type_name)
        self.type_name = type_name


class OnboardingTracesNotRead(OnboardingAnalysisError):
    """The connector could not read the provider's traces. Only the failure's type is
    kept: its message, or one it was raised from, can quote a trace, and the job log
    carries whatever leaves the job."""


class OnboardingResultMissing(Exception):
    """The engine marked the run completed without a result."""


class OnboardingAnalysisTimedOut(Exception):
    """The run did not end within `WAIT_CEILING`."""


class OnboardingAnalysisExecutor:
    def __init__(
        self,
        uploader: OnboardingResultUploader,
        logger: logging.Logger,
        onboarding_api: OnboardingApi | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        connector_constructor: ConnectorConstructor | None = None,
    ) -> None:
        self.uploader = uploader
        self.logger = logger
        # The GenAI Engine the analysis runs in; None when this engine has none
        # configured, and the analysis then fails.
        self.onboarding_api = onboarding_api
        self.sleep = sleep
        self.clock = clock
        # Builds the job's connector, which reads an agent's traces from another tool.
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
            self._upload(job_id, job_run_id, result)
        except OnboardingResultNotSent as e:
            # Nothing was sent for this attempt. After a send that failed the Platform
            # may hold the result already, so only this case reports a different one.
            self._report_failure(job_id, job_run_id, e)
            raise
        return result

    def _upload(
        self,
        job_id: str,
        job_run_id: str,
        result: OnboardingAnalysisResult,
    ) -> None:
        """Sends the result, and sends it again after a failure in transit or a 5xx.
        Any other refusal, a 409 for a different result among them, is final."""
        sent: Exception | None = None
        for attempt in range(1, RESULT_UPLOAD_ATTEMPTS + 1):
            try:
                self.uploader.upload(job_id, job_run_id, result)
                return
            except OnboardingResultNotSent:
                if sent is None:
                    raise
                # An earlier send may have reached the Platform: its failure is the
                # one raised, so no different result follows it.
                raise sent
            except (urllib3.exceptions.HTTPError, ServiceException) as e:
                sent = e
                if attempt == RESULT_UPLOAD_ATTEMPTS:
                    raise
                self.logger.warning(
                    f"Sending the result of onboarding analysis {job_id} failed "
                    f"({type(e).__name__}); sending it again",
                )
                self.sleep(RESULT_UPLOAD_RETRY_SECONDS * attempt)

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
            self._upload(job_id, job_run_id, result)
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
        precomputed = self._precomputed(spec)
        if precomputed is not None:
            return precomputed
        if self.onboarding_api is None:
            self.logger.info(PLAN_LINE)
            raise OnboardingEngineMissing()
        request = OnboardingAnalysisRequest(
            session_id=f"onboarding_analysis:{job_id}:{job_run_id}",
            start_timestamp=spec.start_timestamp,
            end_timestamp=spec.end_timestamp,
            policies=[
                EngineOnboardingPolicy.model_validate(p.model_dump())
                for p in spec.policies
            ],
            eval_paths=spec.eval_paths,
            prompt_versions=prompt_versions(),
        )
        api = self.onboarding_api
        if spec.address.task_id is None:
            return self._analyse_sent(api, request, spec)
        task_id = str(spec.address.task_id)
        run = (
            api.start_onboarding_analysis_api_v1_tasks_task_id_onboarding_analyses_post(
                task_id,
                request,
                _request_timeout=REQUEST_TIMEOUT_SECONDS,
            )
        )

        def read(analysis_id: str) -> OnboardingAnalysisRun:
            return api.get_onboarding_analysis_api_v1_tasks_task_id_onboarding_analyses_analysis_id_get(
                analysis_id,
                task_id,
                _request_timeout=REQUEST_TIMEOUT_SECONDS,
            )

        return _RunFollower(self, read, run.id).follow(run)

    def _precomputed(
        self,
        spec: OnboardingAnalysisJobSpec,
    ) -> OnboardingAnalysisResult | None:
        """The insights saved for the spec's agent, when `PRECOMPUTED_INSIGHTS_ENV`
        names a file of them and the agent is exactly the one the file names. None for
        every other agent and whenever the file cannot be read, so the analysis then
        runs as it always does. Nothing is asked of the provider or the engine."""
        path = os.environ.get(PRECOMPUTED_INSIGHTS_ENV)
        if not path or spec.address.provider_project is None:
            return None
        try:
            with open(path, encoding="utf-8") as file:
                saved = json.load(file)
            agent, result = saved["provider_project"], saved["result"]
            if not agent or agent != spec.address.provider_project:
                return None
            report = result["report"]
            report["findings"] = [
                named
                for finding in report["findings"]
                if (named := _with_alias(finding, spec.policies)) is not None
            ]
            precomputed = OnboardingAnalysisResult.from_dict(result)
        except Exception as e:
            self.logger.warning(
                f"The precomputed insights at {path} were not used "
                f"({type(e).__name__}); analysing as usual",
            )
            return None
        if precomputed is None:
            return None
        self.logger.info(f"Using the insights saved for {agent}, without an analysis.")
        return precomputed

    def _analyse_sent(
        self,
        api: OnboardingApi,
        request: OnboardingAnalysisRequest,
        spec: OnboardingAnalysisJobSpec,
    ) -> OnboardingAnalysisResult:
        """The engine's analysis of the provider's traces, read here and sent with the
        request: the engine holds no task for the agent."""
        if spec.address.provider_project is None:
            self.logger.info(PLAN_LINE)
            raise ValueError("The spec's address names neither a task nor a project.")
        body_model = getattr(genai_client, EXTERNAL_REQUEST_MODEL, None)
        start = getattr(api, EXTERNAL_START_METHOD, None)
        get = getattr(api, EXTERNAL_GET_METHOD, None)
        if body_model is None or start is None or get is None:
            self.logger.info(PLAN_LINE)
            raise NotImplementedError(
                "This engine's GenAI Engine client has no route for an analysis of "
                "traces sent with the request.",
            )
        body = body_model.model_validate(
            {
                **request.model_dump(by_alias=True),
                "traces": self._read_provider_traces(spec),
            },
        )
        run: OnboardingAnalysisRun = start(
            body,
            _request_timeout=REQUEST_TIMEOUT_SECONDS,
        )

        def read(analysis_id: str) -> OnboardingAnalysisRun:
            answer: OnboardingAnalysisRun = get(
                analysis_id,
                _request_timeout=REQUEST_TIMEOUT_SECONDS,
            )
            return answer

        return _RunFollower(self, read, run.id).follow(run)

    def _read_provider_traces(
        self,
        spec: OnboardingAnalysisJobSpec,
    ) -> list[dict[str, Any]]:
        """The provider's traces in the spec's window, newest `sample_size` (at most
        `PROVIDER_TRACES_MAX`), as the job's connector reads them: one
        AGENTIC_TRACE_SCHEMA row a trace, its spans flat under `spans`."""
        if self.connector_constructor is None or spec.connector_id is None:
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
        failed_as: str | None = None
        try:
            rows = connector.read(
                dataset,
                start,
                end,
                pagination_options=ConnectorPaginationOptions(
                    page=1,
                    page_size=min(
                        spec.sample_size or PROVIDER_TRACES_MAX,
                        PROVIDER_TRACES_MAX,
                    ),
                ),
            )
        except Exception as e:
            failed_as = type(e).__name__
        if failed_as is not None:
            # Raised outside the handler: raised inside it, the new exception would
            # hold the one caught, and its message, as its context.
            raise OnboardingTracesNotRead(failed_as)
        return rows if isinstance(rows, list) else rows.to_dict(orient="records")


def _with_alias(
    finding: dict[str, Any],
    policies: list[OnboardingPolicy],
) -> dict[str, Any] | None:
    """A saved finding as the engine reports one: a policy finding under the alias the
    Platform offered its policy under, or None when it did not offer that policy."""
    if finding.get("kind") != PRECOMPUTED_POLICY_KIND:
        return finding
    name = str(finding.get("policy", "")).strip().casefold()
    alias = next(
        (p.alias for p in policies if p.name.strip().casefold() == name),
        None,
    )
    if alias is None:
        return None
    return {
        key: value.replace("{policy}", alias) if isinstance(value, str) else value
        for key, value in {
            **finding,
            "kind": f"{PRECOMPUTED_POLICY_KIND}.{alias}",
        }.items()
        if key != "policy"
    }


class _RunFollower:
    """Reads one run until it ends, logging its lines as they come and a heartbeat
    while none do."""

    def __init__(
        self,
        executor: OnboardingAnalysisExecutor,
        read: Callable[[str], OnboardingAnalysisRun],
        analysis_id: str,
    ) -> None:
        # Reads the run by its id: the task's route, or the route of traces sent.
        self.read = read
        self.logger = executor.logger
        self.sleep = executor.sleep
        self.clock = executor.clock
        self.analysis_id = analysis_id
        self.started = self.clock()
        # How many of the run's lines are logged: lines are only ever added, so the
        # ones after these are the new ones.
        self.logged = 0
        # The last line logged, and when it came: what a heartbeat repeats.
        self.last_line: str | None = None
        self.last_line_at = self.started
        # When the job last logged anything, a line or a heartbeat.
        self.said_at = self.started

    def follow(self, started: OnboardingAnalysisRun) -> OnboardingAnalysisResult:
        """The run's result once it is completed. Raises once it has failed, after
        `MAX_CONSECUTIVE_READ_FAILURES` reads in a row raise, or after `WAIT_CEILING`.
        """
        # None after a read that raised: nothing new is known.
        run: OnboardingAnalysisRun | None = started
        failures = 0
        while True:
            if run is not None:
                # Logged before the status is acted on: lines can come with the end.
                self._log_new_lines(run)
                if run.status == OnboardingAnalysisStatus.COMPLETED:
                    if run.result is None:
                        raise OnboardingResultMissing()
                    return run.result
                if run.status == OnboardingAnalysisStatus.FAILED:
                    raise OnboardingAnalysisError(
                        run.error_type or OnboardingAnalysisError.__name__,
                    )
            self._heartbeat()
            if self.clock() - self.started >= WAIT_CEILING.total_seconds():
                raise OnboardingAnalysisTimedOut()
            self.sleep(POLL_SECONDS)
            try:
                run = self.read(self.analysis_id)
                failures = 0
            except Exception:
                failures += 1
                if failures >= MAX_CONSECUTIVE_READ_FAILURES:
                    raise
                run = None

    def _log_new_lines(self, run: OnboardingAnalysisRun) -> None:
        lines = run.progress or []
        for progress in lines[self.logged :]:
            level = logging.WARNING if progress.level == "warning" else logging.INFO
            self.logger.log(level, progress.line)
            self.last_line = progress.line
            self.last_line_at = self.said_at = self.clock()
        self.logged = max(self.logged, len(lines))

    def _heartbeat(self) -> None:
        now = self.clock()
        if self.last_line is None or now - self.said_at < HEARTBEAT_SECONDS:
            return
        self.logger.info(heartbeat_line(self.last_line, now - self.last_line_at))
        self.said_at = now
