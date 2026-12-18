"""Executor for the TEST_DISCOVERY_SOURCE job (D-12): Test Connection.

A test runs the same connector a scan runs, against the same credentials, but it is
built so that it cannot do what a scan is for. There is no sink here: nothing is
published to GenAI Engine, no fetch is chained, and no Discovery Run is written. What
it produces is a bounded preview -- the first rows the connector yields, the output
column check over them, whether the source answered, and the vendor's error if it did
not -- reported back to the Platform against this job's attempt.

A failed test is still a completed job. The job's work is to answer the question, and
"the vendor said 401" is an answer; the job fails only when the answer cannot be
delivered.

Every string that leaves the engine goes through the same redaction a scan's log does:
the config's credentials are removed by exact match from the error message and from the
preview rows, and the pattern backstop catches tokens minted from them at run time.
"""

import json
import logging
import re
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

import requests
from arthur_client.api_bindings import (
    DiscoverySourceConfigSpec,
    DiscoverySourceReachability,
    DiscoverySourcesV1Api,
    DiscoverySourceTestError,
    DiscoverySourceTestErrorCategory,
    DiscoverySourceTestOutcome,
    Job,
    OutputColumnCheckResult,
    PutDiscoverySourceTestResult,
    TestDiscoverySourceJobSpec,
)
from arthur_common.models.agent_discovery_schemas import DiscoveryOutputRecord

from discovery import source_connectors
from job_executors.discovery_output_contract import OutputContractError, check_batch
from job_executors.discovery_scan import (
    AcceptsStopCheck,
    CorroboratingRecord,
    DiscoveryConfigurationError,
    DiscoveryConnectorFactory,
    NonAgentRecord,
)
from log_redaction import redact_secrets, register_secrets, secret_values

# How long a test may keep reading once it has started. Checked after every batch the
# connector yields, empty or not, and -- for a connector that implements
# `AcceptsStopCheck` -- by the connector itself between its vendor calls, which is what
# bounds one that pages for a long time without yielding (Jamf yields only for a device
# that has agents). A single vendor call in flight is still bounded by its own request
# timeout, not by this. A test is something a person is waiting on, and a preview that
# takes longer than this to assemble is better reported as partial than not at all.
PREVIEW_DEADLINE_SECONDS = 120.0

# Kept under the Platform's 256 KiB bound so a preview this engine considers in-bounds
# is never refused for a few bytes of encoding difference.
MAX_PREVIEW_BYTES = 200 * 1024

# The Platform's bound on an error message.
MAX_ERROR_MESSAGE_LENGTH = 2000

# A vendor status that an SDK or connector wrote into its message rather than onto an
# attribute: Jamf's retries-exhausted "(HTTP 503)". Read from the outermost exception
# only -- see `_status_of`.
_HTTP_STATUS_IN_MESSAGE = re.compile(r"\bHTTP[ /]?(?:1\.[01] )?([1-5]\d\d)\b")


@dataclass(frozen=True)
class _Classified:
    category: DiscoverySourceTestErrorCategory
    reachability: DiscoverySourceReachability
    vendor_status_code: Optional[int]


class DiscoverySourceTestExecutor:
    def __init__(
        self,
        discovery_sources_client: DiscoverySourcesV1Api,
        logger: logging.Logger,
        connectors: Optional[dict[str, DiscoveryConnectorFactory]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.discovery_sources_client = discovery_sources_client
        self.logger = logger
        # Built here, as DiscoverAgentsExecutor builds it.
        self.connectors = (
            source_connectors() if connectors is None else dict(connectors)
        )
        self.clock = clock

    def execute(
        self,
        job: Job,
        job_run_id: str,
        job_spec: TestDiscoverySourceJobSpec,
    ) -> PutDiscoverySourceTestResult:
        """Run the test and report it. Raises only if the report cannot be delivered."""
        config = job_spec.discovery_source_config
        self.logger.info(
            f"Testing discovery source config '{config.name}' ({config.vendor}), "
            f"reading at most {job_spec.preview_limit} row(s)",
            extra={
                "discovery_source_config_id": str(job_spec.discovery_source_config_id),
                "vendor": config.vendor,
            },
        )
        result = _PreviewRun(
            self,
            config=config,
            lookback_hours=int(job_spec.lookback_hours),
            preview_limit=int(job_spec.preview_limit),
            credentials=lambda: self._platform_credentials(
                str(job_spec.discovery_source_config_id),
            ),
        ).run()

        # Counts and the error only. The rows are customer data bound for one
        # authorized read route; the job log is listed far more widely.
        if result.error is not None:
            self.logger.warning(
                f"Test of source config '{config.name}' failed "
                f"({result.error.category.value}, reachability "
                f"{result.reachability.value}): {result.error.message}",
            )
        self.logger.info(
            f"Test of source config '{config.name}' read {len(result.rows or [])} "
            f"row(s){' (truncated)' if result.truncated else ''}; column check "
            f"{result.output_column_check.outcome.value if result.output_column_check else 'not run'}",
        )

        self.discovery_sources_client.put_discovery_source_test_result(
            job_id=str(job.id),
            job_run_id=str(job_run_id),
            put_discovery_source_test_result=result,
        )
        self.logger.info("Test result delivered to the Platform")
        return result

    def _platform_credentials(self, config_id: str) -> dict[str, Optional[str]]:
        try:
            credentials: dict[str, Optional[str]] = (
                self.discovery_sources_client.retrieve_discovery_source_credentials(
                    config_id,
                )
            )
        except Exception as e:
            status = getattr(e, "status", None)
            raise CredentialsUnavailable(
                f"The engine could not read this config's credentials from the "
                f"Platform{f' (HTTP {status})' if status else ''}: "
                f"{type(e).__name__}",
            ) from None
        return credentials


class CredentialsUnavailable(Exception):
    """The test cannot get the config's credentials; the message says why."""


def preview_source(
    config: DiscoverySourceConfigSpec,
    lookback_hours: int,
    credentials: dict[str, Optional[str]],
    logger: logging.Logger,
    preview_limit: int = 20,
    connectors: Optional[dict[str, DiscoveryConnectorFactory]] = None,
) -> PutDiscoverySourceTestResult:
    """Test Connection without a Platform: the same bounded, redacted preview, run
    against credentials the caller already has, and returned rather than reported."""
    executor = DiscoverySourceTestExecutor(
        # Never asked: the credentials are given, and the result is returned.
        discovery_sources_client=None,
        logger=logger,
        connectors=connectors,
    )
    return _PreviewRun(
        executor,
        config=config,
        lookback_hours=lookback_hours,
        preview_limit=preview_limit,
        credentials=lambda: credentials,
    ).run()


class _PreviewRun:
    """One test's state: the rows so far, the column check, and the scrub set."""

    def __init__(
        self,
        executor: DiscoverySourceTestExecutor,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        preview_limit: int,
        credentials: Callable[[], dict[str, Optional[str]]],
    ) -> None:
        self.executor = executor
        self.logger = executor.logger
        self.config = config
        self.lookback_hours = lookback_hours
        self.limit = max(1, preview_limit)
        self.credentials = credentials
        self.started_at = datetime.now(timezone.utc)
        self.rows: list[dict[str, Any]] = []
        self.row_bytes = 0
        self.truncated = False
        self.column_check: Optional[OutputColumnCheckResult] = None
        self.batches_read = 0
        self.known_secrets: tuple[str, ...] = ()
        self.deadline = float("inf")
        self.stopped_at_deadline = False

    def run(self) -> PutDiscoverySourceTestResult:
        try:
            return self._run()
        except Exception as e:  # a defect here must still produce an answer
            return self._failed(
                DiscoverySourceTestErrorCategory.INTERNAL,
                DiscoverySourceReachability.UNKNOWN,
                f"The engine could not complete the test: {self._describe(e)}",
            )

    def _run(self) -> PutDiscoverySourceTestResult:
        connector_factory = self.executor.connectors.get(self.config.vendor)
        if connector_factory is None:
            return self._failed(
                DiscoverySourceTestErrorCategory.UNSUPPORTED_VENDOR,
                DiscoverySourceReachability.UNKNOWN,
                f"No discovery connector is registered for vendor "
                f"'{self.config.vendor}' on this engine.",
            )

        try:
            credentials = self.credentials()
        except CredentialsUnavailable as e:
            return self._failed(
                DiscoverySourceTestErrorCategory.CREDENTIALS_UNAVAILABLE,
                DiscoverySourceReachability.UNKNOWN,
                str(e),
            )
        self.known_secrets = secret_values(credentials)
        register_secrets(self.logger, self.known_secrets)

        self.deadline = self.executor.clock() + PREVIEW_DEADLINE_SECONDS
        scan: Optional[Iterator[Sequence[DiscoveryOutputRecord]]] = None
        try:
            # Built inside the classified block: a connector that validates its config
            # eagerly, before its first yield, is reporting a configuration problem,
            # not an engine defect.
            connector = connector_factory()
            if isinstance(connector, AcceptsStopCheck):
                connector.stop_when(self._past_deadline)
            scan = connector.scan(
                self.config,
                self.lookback_hours,
                credentials,
                dict(self.config.source_fields or {}),
                self.logger,
            )
            for batch in scan:
                if not batch:
                    # An empty batch is still a point at which to stop.
                    if self._past_deadline():
                        break
                    continue
                self.batches_read += 1
                try:
                    self.column_check = check_batch(
                        batch,
                        f"Source config '{self.config.name}' ({self.config.vendor})",
                    )
                except OutputContractError as contract_error:
                    # The rows the source returned, as it returned them, so the
                    # unmapped columns can be seen beside the check that names them.
                    self.column_check = contract_error.result
                    self._take(_raw_row(item) for item in batch)
                    return self._failed(
                        DiscoverySourceTestErrorCategory.OUTPUT_CONTRACT,
                        DiscoverySourceReachability.REACHABLE,
                        str(contract_error),
                    )
                # A row per agent, as the sinks count them: a corroboration is one more
                # piece of its agent's evidence, and as a row of its own it would read
                # as the same agent again and spend the preview's limit on it. A record
                # of another class, an MCP server or an agent framework, is not an
                # agent at all.
                self._take(
                    _mapped_row(record)
                    for record in batch
                    if not isinstance(record, (CorroboratingRecord, NonAgentRecord))
                )
                if self.truncated or self._past_deadline():
                    break
        except OutputContractError as contract_error:
            # Raised from inside `scan` by a connector that checks the result's columns
            # before building a record (the SIEM connectors), rather than by
            # `check_batch` on a batch it yielded. The source answered with the wrong
            # columns, which is the same finding as the branch above and is reported
            # the same way, per-column verdict included.
            self.column_check = contract_error.result
            return self._failed(
                DiscoverySourceTestErrorCategory.OUTPUT_CONTRACT,
                DiscoverySourceReachability.REACHABLE,
                str(contract_error),
            )
        except Exception as e:
            classified = _classify(e, contacted=self.batches_read > 0)
            return self._failed(
                classified.category,
                classified.reachability,
                self._describe(e),
                vendor_status_code=classified.vendor_status_code,
            )
        finally:
            # Stop the connector where it is rather than letting it page on: a
            # generator closed here never makes its next vendor call.
            close = getattr(scan, "close", None)
            if callable(close):
                close()

        if self.stopped_at_deadline and self.batches_read == 0:
            # The deadline ended the scan before the source returned a single row: a
            # search still running, a fleet walked without finding an agent. That is
            # no answer, not an empty one -- reported as succeeded it would read as a
            # source that connected and holds nothing, with no column check run.
            return self._failed(
                DiscoverySourceTestErrorCategory.TIMEOUT,
                # Whether the vendor answered anything before the stop is not known
                # here: a connector stopped on request ends as if its source had.
                DiscoverySourceReachability.UNKNOWN,
                f"No rows arrived within the {PREVIEW_DEADLINE_SECONDS:.0f}s test "
                f"deadline; the source may still be searching. Narrow the source "
                f"config's query or lookback window and test again.",
            )

        return PutDiscoverySourceTestResult(
            outcome=DiscoverySourceTestOutcome.SUCCEEDED,
            # The connector ran to its end or to the limit without the vendor
            # refusing it, which it cannot have done without an answer.
            reachability=DiscoverySourceReachability.REACHABLE,
            rows=self.rows,
            truncated=self.truncated,
            output_column_check=self.column_check,
            error=None,
            started_at=self.started_at,
            finished_at=datetime.now(timezone.utc),
        )

    def _past_deadline(self) -> bool:
        """True once the deadline has passed, which also marks the preview partial.

        Asked by this loop between batches and handed to the connector as its stop
        check, so a scan the connector ended on request is reported the same way as
        one this loop broke off: truncated, with the stop in the job log once.
        """
        if self.stopped_at_deadline:
            return True
        if self.executor.clock() < self.deadline:
            return False
        self.logger.info(
            f"Test stopped at its {PREVIEW_DEADLINE_SECONDS:.0f}s deadline",
        )
        self.stopped_at_deadline = True
        self.truncated = True
        return True

    def _take(self, rows: Iterator[dict[str, Any]]) -> None:
        """Keep rows up to the limit and the size bound, redacted, and no further."""
        for row in rows:
            if len(self.rows) >= self.limit:
                self.truncated = True
                return
            row = _redact_row(row, self.known_secrets)
            size = len(json.dumps(row, default=str).encode())
            if self.row_bytes + size > MAX_PREVIEW_BYTES:
                self.truncated = True
                return
            self.rows.append(row)
            self.row_bytes += size
        if len(self.rows) >= self.limit:
            # At the limit: stop here rather than read another batch to learn
            # whether one exists.
            self.truncated = True

    def _describe(self, e: BaseException) -> str:
        return redact_secrets(f"{type(e).__name__}: {e}", self.known_secrets)

    def _failed(
        self,
        category: DiscoverySourceTestErrorCategory,
        reachability: DiscoverySourceReachability,
        message: str,
        vendor_status_code: Optional[int] = None,
    ) -> PutDiscoverySourceTestResult:
        message = redact_secrets(message, self.known_secrets)
        if len(message) > MAX_ERROR_MESSAGE_LENGTH:
            message = message[: MAX_ERROR_MESSAGE_LENGTH - 1] + "…"
        return PutDiscoverySourceTestResult(
            outcome=DiscoverySourceTestOutcome.FAILED,
            reachability=reachability,
            rows=self.rows,
            truncated=self.truncated,
            output_column_check=self.column_check,
            error=DiscoverySourceTestError(
                category=category,
                message=message,
                vendor_status_code=vendor_status_code,
            ),
            started_at=self.started_at,
            finished_at=datetime.now(timezone.utc),
        )


def _mapped_row(record: object) -> dict[str, Any]:
    """A record as the connector mapped it onto the output contract, JSON-safe."""
    if isinstance(record, DiscoveryOutputRecord):
        dumped: dict[str, Any] = record.model_dump(mode="json")
        return dumped
    # check_batch passed it, so this is not reached; kept total for safety.
    return _raw_row(record)


def _raw_row(item: object) -> dict[str, Any]:
    """A row as the source returned it, JSON-safe, for an output-contract failure."""
    if isinstance(item, Mapping):
        safe: dict[str, Any] = json.loads(
            json.dumps({str(k): v for k, v in item.items()}, default=str),
        )
        return safe
    return {"value": repr(item)}


def _redact_row(value: Any, known_secrets: Sequence[str]) -> Any:
    """Every string in a row, credentials removed. Keys are column names and kept."""
    if isinstance(value, str):
        return redact_secrets(value, known_secrets)
    if isinstance(value, dict):
        return {k: _redact_row(v, known_secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_row(v, known_secrets) for v in value]
    return value


def _exception_chain(e: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: Optional[BaseException] = e
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _status_of(e: BaseException, read_message: bool) -> Optional[int]:
    """The HTTP status `e` carries, or None.

    Read from attributes first. The message is read only when `read_message` is set,
    which `_classify` does for the outermost exception alone: that message is the
    connector's own account of the failure, while a deeper link's text can quote a
    vendor body or an earlier attempt, and a status found there would outrank the
    connector's own judgement of what went wrong.
    """
    for candidate in (
        getattr(e, "status_code", None),
        getattr(getattr(e, "response", None), "status_code", None),
        getattr(e, "status", None),
        # Google API errors (google.api_core) carry the HTTP status only here, and
        # their message has no "HTTP" prefix. urllib's HTTPError.code is a status
        # too; gRPC codes are enums, not ints, so the range check below skips them.
        getattr(e, "code", None),
    ):
        if isinstance(candidate, int) and 100 <= candidate <= 599:
            return candidate
    if not read_message:
        return None
    match = _HTTP_STATUS_IN_MESSAGE.search(str(e))
    return int(match.group(1)) if match else None


def _classify(e: BaseException, contacted: bool) -> _Classified:
    """Name a connector failure so a 401 reads differently from a DNS failure.

    The exception chain is read, not just the outermost exception: connectors wrap the
    transport error in their own type (`JamfError(...) from ConnectionError`), and the
    wrapper is what says nothing about the network.

    Any HTTP status means the host answered, so it is reachable whatever the status
    says about the credentials -- authentication rejection is not unreachability.
    """
    chain = list(_exception_chain(e))
    statuses = [_status_of(link, read_message=link is e) for link in chain]
    answered = next((status for status in statuses if status is not None), None)

    # A connector that says the source's settings or query are wrong is believed before
    # any status is looked at, wherever in the chain it said so. Otherwise a config
    # error raised from the vendor's 400 or 404 -- "the query does not parse", "that
    # gateway is not in this account" -- reads as the vendor failing, and Test
    # Connection disagrees with the scan, which reports it NOT_CONFIGURED. A status
    # anywhere in the chain, or a batch already read, means the vendor answered.
    if any(isinstance(link, DiscoveryConfigurationError) for link in chain):
        return _Classified(
            DiscoverySourceTestErrorCategory.CONFIGURATION,
            (
                DiscoverySourceReachability.REACHABLE
                if contacted or answered is not None
                else DiscoverySourceReachability.UNKNOWN
            ),
            answered,
        )

    for status in statuses:
        if status is not None:
            category = {
                401: DiscoverySourceTestErrorCategory.AUTHENTICATION,
                403: DiscoverySourceTestErrorCategory.AUTHORIZATION,
            }.get(status, DiscoverySourceTestErrorCategory.VENDOR_ERROR)
            return _Classified(category, DiscoverySourceReachability.REACHABLE, status)

    # TLS before timeouts and connection errors: requests' SSLError IS a
    # ConnectionError, so without this a certificate the client refused reads as a host
    # it never reached. A refused certificate is a handshake that happened -- the host
    # answered -- and the fix is the source's TLS settings, not the network. A bare
    # ssl.SSLError with no request around it is local, a CA bundle that would not load,
    # and says nothing about the host.
    for link in chain:
        if isinstance(
            link,
            (requests.exceptions.SSLError, ssl.SSLCertVerificationError),
        ):
            return _Classified(
                DiscoverySourceTestErrorCategory.CONFIGURATION,
                DiscoverySourceReachability.REACHABLE,
                None,
            )
    for link in chain:
        if isinstance(link, ssl.SSLError):
            return _Classified(
                DiscoverySourceTestErrorCategory.CONFIGURATION,
                (
                    DiscoverySourceReachability.REACHABLE
                    if contacted
                    else DiscoverySourceReachability.UNKNOWN
                ),
                None,
            )

    # Timeouts are looked for across the whole chain before connection errors: a
    # timeout is also an OSError (and ConnectTimeout a ConnectionError), so a
    # transport wrapper around one must not be read as the plainer NETWORK failure.
    for link in chain:
        if isinstance(link, requests.ConnectTimeout):
            return _Classified(
                DiscoverySourceTestErrorCategory.TIMEOUT,
                DiscoverySourceReachability.UNREACHABLE,
                None,
            )
        if isinstance(link, (requests.ReadTimeout, TimeoutError)):
            # Connected, then waited: the host is there but did not answer in time.
            return _Classified(
                DiscoverySourceTestErrorCategory.TIMEOUT,
                (
                    DiscoverySourceReachability.REACHABLE
                    if isinstance(link, requests.ReadTimeout)
                    else DiscoverySourceReachability.UNREACHABLE
                ),
                None,
            )

    for link in chain:
        if isinstance(link, (requests.ConnectionError, ConnectionError, OSError)):
            return _Classified(
                DiscoverySourceTestErrorCategory.NETWORK,
                DiscoverySourceReachability.UNREACHABLE,
                None,
            )

    reachability = (
        DiscoverySourceReachability.REACHABLE
        if contacted
        else DiscoverySourceReachability.UNKNOWN
    )
    if isinstance(e, (ValueError, KeyError, TypeError)) and not contacted:
        # Raised before the connector reached the vendor: a missing field, an http
        # URL. Nothing is known about the network.
        return _Classified(
            DiscoverySourceTestErrorCategory.CONFIGURATION,
            DiscoverySourceReachability.UNKNOWN,
            None,
        )
    return _Classified(
        DiscoverySourceTestErrorCategory.VENDOR_ERROR,
        reachability,
        None,
    )
