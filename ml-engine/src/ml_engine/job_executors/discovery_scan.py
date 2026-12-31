"""The per-source half of the DISCOVER_AGENTS job: seams, outcome, and the scan loop.

A discovery scan job carries exactly one source config (D-06 dispatches one job per
(config x engine)), so isolation between sources is structural: two configs are two
jobs, and nothing here can reach outside the config it was handed. What this module
adds is the resiliency *within* one source -- a source that throws part-way through
must not discard the records it already produced.

Making the vendor call is a connector's, behind the first seam below. Resolving a
discovery record onto a task is GenAI Engine's (D-08), behind the second, whose
implementation is the connector framework's handoff (D-13) and has not landed yet -- so
a source-scoped job fails with a named reason, reported per job rather than per engine,
as it does for a vendor with no connector registered.

Checking the output columns is neither: it is this module's, run on every batch before
it is published, so a connector cannot decide for itself what the contract means.

Credentials are not a seam: D-05 has landed, so the executor reads this config's
sensitive fields at the point of the scan and hands them to the connector. They serve
twice, because the same values are registered with the job's logger, which removes
them by exact match from everything it ships (see `log_redaction`).
"""

import json
import logging
import traceback
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import (
    Callable,
    ClassVar,
    Iterator,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

from arthur_client.api_bindings import (
    DiscoverySourceConfigSpec,
    OutputColumnCheckResult,
)
from arthur_common.models.agent_discovery_schemas import (
    DiscoveredAgentRecord,
    DiscoveryOutputRecord,
)
from arthur_common.models.agent_governance_schemas import DiscoveryCreationSourceUnion
from pydantic import Field

from job_executors.discovery_output_contract import (
    OutputContractError,
    check_batch,
    result_payload,
)
from log_redaction import redact_secrets, secret_values


class UnsupportedDiscoveryVendorError(Exception):
    """No connector is registered for the vendor a source config names."""


class DiscoveryConfigurationError(ValueError):
    """The source's settings or query cannot be scanned as they are.

    A required field that is missing, a device group that resolves to nothing: a
    person has to change the source before any retry can succeed. A ValueError, so a
    caller that already catches one still does.
    """


class DiscoveryErrorCode(str, Enum):
    """Why a run failed, as the Platform's run store accepts it.

    The Platform writes what an admin reads from the code alone, so no vendor text
    has to travel for a source to say why it is failing.
    """

    INVALID_JOB = "invalid_job"
    UNSUPPORTED_VENDOR = "unsupported_vendor"
    NOT_CONFIGURED = "not_configured"
    CREDENTIALS_UNAVAILABLE = "credentials_unavailable"
    AUTHENTICATION_FAILED = "authentication_failed"
    PERMISSION_DENIED = "permission_denied"
    PROVIDER_ERROR = "provider_error"
    PUBLICATION_FAILED = "publication_failed"
    CANCELLED = "cancelled"
    INTERNAL_ERROR = "internal_error"


def failure_code(exc: BaseException) -> DiscoveryErrorCode:
    """The code for a failure raised while a connector was scanning.

    A connector that talks HTTP says what the vendor answered through a `status_code`
    attribute on what it raises, which is how 401 and 403 are told from the rest.
    Anything else the vendor call raised is the vendor's error.
    """
    if not isinstance(exc, Exception):
        # KeyboardInterrupt, SystemExit, GeneratorExit: the scan was stopped, and
        # nothing about the source follows from that.
        return DiscoveryErrorCode.CANCELLED
    if isinstance(exc, UnsupportedDiscoveryVendorError):
        return DiscoveryErrorCode.UNSUPPORTED_VENDOR
    if isinstance(exc, (DiscoveryConfigurationError, OutputContractError)):
        # A query whose output misses the contract is the config's to fix.
        return DiscoveryErrorCode.NOT_CONFIGURED
    status = getattr(exc, "status_code", None)
    if status == 401:
        return DiscoveryErrorCode.AUTHENTICATION_FAILED
    if status == 403:
        return DiscoveryErrorCode.PERMISSION_DENIED
    return DiscoveryErrorCode.PROVIDER_ERROR


class DiscoverySourceConnector(Protocol):
    """One vendor's side of a scan, as the job handler needs to see it.

    Yields records in batches rather than returning them whole so that a source which
    fails half way through has still handed over everything it read before the failure.
    A connector that can only fetch in one shot yields a single batch and loses nothing.

    Only the native call sits behind this method. What it yields is checked against the
    D-02 output contract by the caller, so a connector owes typed records and nothing
    else. Credentials arrive as an argument rather than being fetched
    here: the route that returns them says never to put the result in job parameters,
    so they are read once per scan at execution, and the caller that reads them is also
    what scrubs them out of anything bound for the job log.

    `source_fields` is the source's NON-SENSITIVE configuration, kept apart from
    `credentials` rather than merged into it. Every vendor here needs at least one --
    Jamf's `base_url`, Splunk's, Elastic's `elasticsearch_url` -- and none of them is a
    secret. Merging them would also register them as scrub targets, so a URL would be
    struck out of the very log lines that exist to say which host failed.

    THE LOGGER IS THE JOB'S, NOT THE MODULE'S. `ScopeJobLogExporter` is attached to the
    per-job logger alone, so a connector logging to `getLogger(__name__)` reaches process
    stdout and never the Platform -- and every connector's "reported, not suppressed"
    behaviour is worth nothing if the report does not leave the engine.
    """

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[DiscoveryOutputRecord]]: ...


# The most unreadable devices one run lists by identity. The counts are complete whatever
# the fleet's size; the list is what someone acts on, and the Platform caps what it keeps
# per run, as it does `denied_scopes`. Past the cap, `unreadable_devices_truncated` says
# how many more there were.
MAX_UNREADABLE_DEVICES = 1000


@dataclass(frozen=True)
class UnreadableDevice:
    """One device the scan could not read: who it is, where it is, and why.

    IDENTIFIERS ONLY. The carrier's device key, the name the carrier shows for it, where
    in the carrier it lives, and when its status line last dated a report. Never an
    attribute value, a payload or a credential: this travels in the job log, to every
    standalone destination, and to the Platform's run store where the client declares it.
    """

    device_key: str
    name: Optional[str]
    # Where the carrier addresses the device, as `ManagedDevice.address_scope` has it:
    # `project/zone`, `account/region`, None for an MDM whose key is unique.
    location: Optional[str]
    # A reason from `unreadable_by_reason`.
    reason: str
    # ISO 8601, from the device's status line or the MDM's report date; None when
    # neither says.
    last_reported: Optional[str]


@dataclass
class DeviceCoverage:
    """Which devices an endpoint scan read, and which of them it was allowed to use.

    The denominator a record count needs: "12 Macs have agents" cannot be told from
    "12 of 4,000, and 900 are excluded by policy" without it. Counts cover the devices
    this run was handed -- the lookback window, or the whole roster for a full
    enumeration -- not the fleet's total size.

    A device in several excluded groups counts toward each of them, so the per-group
    counts can sum to more than `devices_excluded`. Those are two different questions:
    how many devices policy kept out, and what each rule is keeping out.

    THE UNREADABLE DEVICES ARE A FINDING, NOT ONLY A DENOMINATOR. A machine the scan
    cannot see is where unmanaged AI sits, so each one is listed by identity and reason
    as well as counted, for someone to go and look at.
    """

    devices_read: int = 0
    devices_in_scope: int = 0
    # In scope and carrying a payload that decoded, versus one that did not.
    devices_decoded: int = 0
    devices_unreadable: int = 0
    # Why each unreadable device was, e.g. "never-reported" -> 120. Sums to
    # `devices_unreadable`: a Mac that has not reported since the collector shipped
    # asks for a different fix than a payload this side cannot parse.
    unreadable_by_reason: dict[str, int] = field(default_factory=dict)
    # Each unreadable device the connector could name, up to MAX_UNREADABLE_DEVICES.
    # The counts above cover every one of them, listed or not.
    unreadable_devices: list[UnreadableDevice] = field(default_factory=list)
    # Unreadable devices counted but not listed, once the cap was reached.
    unreadable_devices_truncated: int = 0
    devices_excluded: int = 0
    # Group name -> devices it kept out.
    excluded_by_group: dict[str, int] = field(default_factory=dict)
    # Include groups were set and the device was in none of them.
    devices_outside_included_groups: int = 0
    # Group name -> in-scope devices it let in.
    included_by_group: dict[str, int] = field(default_factory=dict)

    def count_unreadable(
        self,
        reason: str,
        device: Optional[UnreadableDevice] = None,
    ) -> None:
        """Count one unreadable device, and list it when the caller can name it.

        `device.reason` is the count's reason: the list and the counts must tell one
        story, so the entry is listed under the reason it was counted by.
        """
        self.devices_unreadable += 1
        self.unreadable_by_reason[reason] = self.unreadable_by_reason.get(reason, 0) + 1
        if device is None:
            return
        if len(self.unreadable_devices) >= MAX_UNREADABLE_DEVICES:
            self.unreadable_devices_truncated += 1
            return
        self.unreadable_devices.append(replace(device, reason=reason))


@runtime_checkable
class ReportsDeviceCoverage(Protocol):
    """A connector that reads managed devices, and can say which it read and used.

    Optional, so a query-language source owes nothing. Asked once the scan ends,
    however it ended: a scan that fails on page 40 still read pages 1-39, and those
    counts are what explain the records that did land.
    """

    def device_coverage(self) -> Optional[DeviceCoverage]: ...


# The Platform's `DiscoveryDeniedScope` reasons, and the only two it takes.
DENIED_PERMISSION = "permission_denied"
DENIED_UNREACHABLE = "unreachable"

# The most denied scopes one run reports: the Platform's cap on the field.
MAX_DENIED_SCOPES = 1000


@dataclass(frozen=True)
class DeniedScope:
    """A part of the source's scope the scan could not read, as the run reports it.

    IDENTIFIERS ONLY: a project, an account, an account and region. Never a credential
    or an answer's body. `reason` is `DENIED_PERMISSION` or `DENIED_UNREACHABLE`.
    """

    scope: str
    reason: str


@runtime_checkable
class ReportsDeniedScopes(Protocol):
    """A connector whose scope has parts it can be refused one at a time -- the projects
    under an organization, an organization's accounts and their regions -- and can say
    which it was.

    Optional, like `ReportsDeviceCoverage`, and asked once the scan ends however it
    ended. A run that read some of its scope and was refused the rest is `done` with
    denied scopes, which the Platform reads as a degraded source: the scan completed,
    and its coverage did not.
    """

    def denied_scopes(self) -> Sequence[DeniedScope]: ...


# Where the catalog a scan matched with came from.
CATALOG_FROM_CONFIG = "config"  # the source config's own
CATALOG_FROM_CHANNEL = "channel"  # pulled from ai-detection-spec's catalog channel
CATALOG_SHIPPED = "shipped"  # the one this engine was built with


@dataclass(frozen=True)
class CatalogInUse:
    """The catalog a scan matched with, and why it was that one and not a newer one.

    A scan that finds no new agent reads the same whether nothing new exists or the
    engine could not fetch the catalog that names it. `channel` is what tells them
    apart: how the latest pull ended, in `discovery.catalog_channel`'s words. None means
    the channel was not asked, because the source config supplied the catalog.

    IDENTIFIERS ONLY, all of them upstream's and public: a hash, a format, a commit, a
    count and a state. Never the channel's URL, which is the operator's.
    """

    sha: str
    origin: str
    format: Optional[str] = None
    # The upstream commit the catalog was exported from and that commit's place in
    # history, when the catalog says: one released before the channel carries no sequence.
    commit: Optional[str] = None
    sequence: Optional[str] = None
    channel: Optional[str] = None
    # When that pull ended, ISO 8601. The engine pulls about hourly, not on every scan.
    channel_checked_at: Optional[str] = None
    # The format upstream now writes, when a pull learned it. Another one than `format`
    # is what `frozen` means: this engine's format gets no more catalogs.
    channel_current: Optional[str] = None


@runtime_checkable
class ReportsCatalog(Protocol):
    """A connector that matches with the agent catalog, and can say which one it used.

    Optional, like `ReportsDeviceCoverage`, and asked once the scan ends however it
    ended. None if the scan failed before it loaded one.
    """

    def catalog_in_use(self) -> Optional[CatalogInUse]: ...


@runtime_checkable
class AcceptsStopCheck(Protocol):
    """A connector that can be told to end its scan early, between vendor calls.

    Optional, like `ReportsDeviceCoverage`, and deliberately not a parameter of `scan`:
    a Protocol method with an extra parameter, even a defaulted one, is a signature a
    connector without it no longer satisfies, and every connector would have to change
    to keep type-checking. A connector that implements this is handed the check before
    `scan` is called; one that does not is simply never stopped early.

    The caller that sets a check is the one with a deadline -- Test Connection, whose
    preview someone is waiting on. A scan's caller sets none: a scheduled scan reads
    the whole source.

    A connector that honours it asks `should_stop()` between devices or pages and, when
    it answers True, returns as if the source had ended: no exception, nothing more
    requested from the vendor. It is a request to stop at the next safe point, not an
    interruption, so a single vendor call in flight is still bounded only by its own
    request timeout.
    """

    def stop_when(self, should_stop: Callable[[], bool]) -> None: ...


@dataclass(frozen=True)
class FailedDiscoveryRecord:
    """A record GenAI Engine could not resolve onto a task, as the run reports it.

    Mirrors GenAI Engine's `FailedDiscoveredRecord` but is declared here rather than
    taken from the generated client, so the job-log payload does not change shape
    whenever that client is regenerated.
    """

    external_id: str
    # GenAI Engine's `DiscoveredRecordFailureReason`, e.g. "task_not_found".
    reason: str
    detail: str


@dataclass(frozen=True)
class DiscoveryPublishResult:
    """What GenAI Engine made of one batch: every agent record is in exactly one of the two.

    A `CorroboratingRecord` is further evidence for one of them rather than an agent, so
    `accepted` never counts it, and `failed` holds it only when it failed on its own,
    after its agent record resolved.
    """

    accepted: int
    failed: Sequence[FailedDiscoveryRecord] = ()
    # `NonAgentRecord`s the sink delivered, by class. Apart from `accepted`, which counts
    # agents; a class the sink delivered none of may be left out.
    delivered: Mapping["RecordClass", int] = field(default_factory=dict)


class CorroboratingRecord(DiscoveredAgentRecord):
    """Further evidence for an agent another record in the same batch reports.

    A task holds one provenance entry per (source, `external_id`), and the Platform
    keeps one evidence row per entry, so an agent found through four routes on one
    device needs four records to show four pieces of evidence. Each has its own
    `external_id` and must join its agent's task, not mint a task of its own: rung 4 of
    GenAI Engine's resolution ladder would turn one agent into four. The sink resolves
    the record named by `corroborates` first and sends this one with that record's
    `task_id`, which is rung 1.

    `corroborates` never reaches the wire. A sink that does not resolve records onto
    tasks has nothing to join this one to, and drops it rather than report the same
    agent twice.
    """

    corroborates: str = Field(
        exclude=True,
        min_length=1,
        description="`external_id` of the agent record this is evidence for, which "
        "must come earlier in the same batch.",
    )


def corroboration_external_id(agent_external_id: str, route: str, value: str) -> str:
    """A corroboration's `external_id`: its agent record's, extended by the catalog
    identifier it reports. Extending rather than inventing is what lets a reader of
    provenance, which has no `corroborates`, tell the agent record from its evidence."""
    return f"{agent_external_id}:{route}:{value}"


def corroborated_candidates(external_id: str) -> list[str]:
    """Each `external_id` that `corroboration_external_id` could have extended into this
    one: every prefix a route and a value follow.

    Only candidates. The shape proves nothing on its own -- a SIEM's `external_id` is
    whatever its query returns, and a Wiz technology's is `<workload>:<technology>` --
    so a reader takes it only from a vendor in `discovery.corroborating_vendors()`, and
    only where a candidate is another record of the same source.
    """
    cuts = [i for i, char in enumerate(external_id) if char == ":"]
    return [external_id[:cut] for cut in cuts[:-1]]


class RecordClass(str, Enum):
    """What a discovery record says was found. Each class is an event type of its own,
    `arthur.discovery.<value>`, so a destination searching or alerting on one never
    counts another.

    The values are ai-detection-spec's classes (SPEC.md 3, 3.1, 3.2), which say what a
    catalog entry is, so a finding from the catalog maps onto a class by its own. A
    source that finds a kind of thing none of these names adds a value here and a
    `NonAgentRecord` subclass for it; the sinks, the outcome and Test Connection follow
    from the class, and a connector that reports it says so in `REPORTS`.
    """

    # Acts on someone's behalf. The only class the Platform stores, as a task.
    AGENT = "agent"
    # A library an agent is built with: an agent may be built where it is found.
    AGENT_FRAMEWORK = "agent_framework"
    # A server an agent reaches for tools.
    MCP_SERVER = "mcp_server"


# The scan outcome's count of each class's delivered records, one field per class but
# the agents, whose count is `records_published` and predates the others. Every field is
# emitted, 0 included; `reports` is what says whether a 0 means none or cannot see.
PUBLISHED_FIELDS: Mapping[RecordClass, str] = {
    RecordClass.MCP_SERVER: "mcp_servers_published",
    RecordClass.AGENT_FRAMEWORK: "agent_frameworks_published",
}


class NonAgentRecord(DiscoveryOutputRecord):
    """Something a scan found that is NOT an agent, and is never resolved onto a task.

    It shares the output contract's columns -- an identity, a name, when it was last
    seen -- so it travels the same seam as an agent record. A standalone engine publishes
    it as an event of its class's type. The Platform has nowhere to put one yet: its sink
    and Test Connection drop every record of this type, whatever its class, so a class
    added later can never mint a task.

    `external_id` is the source's identity for the thing where the source saw it, as an
    agent's is: the same server behind two gateways, or on two machines, is two records.

    `creation_source` is what an agent record's is -- who reported it, where, and what
    was observed there -- so a store that keeps evidence per source keeps this the same
    way. Optional because a gateway knows a server only by the name it routes, and
    supplies none.
    """

    RECORD_CLASS: ClassVar[RecordClass]

    creation_source: Optional[DiscoveryCreationSourceUnion] = Field(
        default=None,
        description="The reporting source, its upstream address and what it observed. "
        "Absent from a source that does not supply one.",
    )


def record_class(record: DiscoveryOutputRecord) -> RecordClass:
    """The class a record reports: a `NonAgentRecord`'s own, an agent otherwise."""
    if isinstance(record, NonAgentRecord):
        return record.RECORD_CLASS
    return RecordClass.AGENT


class McpServerDetection(str, Enum):
    """How a source knows an MCP server is there. One value per way a source has of
    knowing; a source that learns of servers another way adds its own."""

    # Tool calls to it were seen passing through a gateway.
    CALLED = "called"
    # It is in a gateway's or a registry's own list of servers, called or not.
    REGISTERED = "registered"
    # A process of it is running on the machine.
    RUNNING = "running"
    # An MCP client's configuration on the machine names it.
    CONFIGURED = "configured"
    # Its package or image is on the machine, with nothing seen running or configuring it.
    INSTALLED = "installed"


class McpServerRecord(NonAgentRecord):
    """An MCP server a scan found: through a gateway that routes to it, a registry that
    lists it, or a machine it is installed, running or configured on."""

    RECORD_CLASS: ClassVar[RecordClass] = RecordClass.MCP_SERVER

    detection: McpServerDetection = Field(
        description="How this source knows the server is there.",
    )
    used_by: Optional[list[str]] = Field(
        default=None,
        description="`external_id` of each agent record of this scan seen using the "
        "server. Absent when the source cannot tell who uses it, which is not the "
        "same as nobody using it.",
    )


class AgentFrameworkRecord(NonAgentRecord):
    """A library an agent is built with, found where it is installed: LangChain in a
    project's virtualenv, the Vercel AI SDK in a node_modules. It says an agent MAY be
    built on the machine, never that one is, so it is never counted among the agents.
    """

    RECORD_CLASS: ClassVar[RecordClass] = RecordClass.AGENT_FRAMEWORK


class DiscoveryRecordSink(Protocol):
    """Where a batch of records goes once a connector has produced it.

    Publishing a discovery record means resolving it onto a task keyed on
    ``external_id`` (D-08). `discovery_record_sink.GenAIEngineRecordSink` implements it
    against that endpoint.

    A `CorroboratingRecord` resolves only after the record it `corroborates`, onto that
    record's task; one whose agent record failed is not sent, and that failure stands for
    it.

    Accepted means every agent record that resolved, whether it created a task or joined
    one that already existed -- a source that reports the same twenty agents every scan
    contributes twenty each time, however much evidence each one brings, and a sink that
    drops corroborations counts the same as one that sends them. The count says how much
    of what the source produced survived the trip, not how many agents are new, and
    nothing downstream should present it as a count of new agents.

    A RECORD THAT FAILS DOES NOT FAIL ITS BATCH. GenAI Engine resolves the rest and
    reports the failure alongside them, and the sink hands both back. There is nothing
    for the caller to decide: a failure is final for that input -- re-submitting the
    record unchanged fails the same way -- so it is reported on the run for whoever
    configured the source, and never retried.

    A sink that raises is a different case: the request itself did not complete. Each
    record GenAI Engine resolved before then stays resolved, so a batch is not atomic,
    but re-publishing it is safe -- resolved records come back to the tasks they already
    have. The run cannot know how much of a raising batch landed, so it counts none of
    it, and its contribution is a lower bound on what reached the Platform.
    """

    def publish(
        self,
        workspace_id: str,
        data_plane_id: str,
        config: DiscoverySourceConfigSpec,
        records: Sequence[DiscoveryOutputRecord],
    ) -> DiscoveryPublishResult: ...


class OutcomeReporter(Protocol):
    """Where a finished run's outcome goes: the Platform's run store, which also writes the
    source's health from it. `discovery_run_reporter.PlatformRunReporter` implements
    it against the Platform.

    MUST NOT RAISE. A report that cannot be delivered is logged and dropped: the scan
    has already happened, and failing its job over the report would make the retry
    rescan the source to resend it.
    """

    def report(self, outcome: "DiscoveryScanOutcome") -> None: ...


# Builds a fresh connector for one scan. A factory rather than an instance because
# low-memory jobs run as threads in one interpreter: two configs for the same vendor
# are two concurrent jobs, and a shared connector would share whatever per-scan state it
# holds -- session, paging cursor, the credentials it was just handed -- between them.
DiscoveryConnectorFactory = Callable[[], DiscoverySourceConnector]


@dataclass
class DiscoveryScanOutcome:
    """What one source contributed to one run, and how it ended.

    Delivered to the Platform's run store by an `OutcomeReporter`, which is also what writes
    the source's health there. It is emitted as JSON in the job log as well, for
    what the run store does not keep (failed records, the column check, the redacted
    error) -- the log exporter drops `extra`, so a structured record has to be *in*
    the message to survive the trip to the Platform.
    """

    # Everything naming the source is optional: a job whose spec is too malformed to
    # say what it would have scanned still owes the Platform a record that it ran and
    # failed, and a guessed-at vendor would be aggregated as a real source by the run store.
    discovery_source_config_id: Optional[str]
    discovery_source_config_name: Optional[str]
    discovery_source_id: Optional[str]
    vendor: Optional[str]
    job_id: str
    scan_id: Optional[str]
    lookback_hours: Optional[int]
    started_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc),
    )
    finished_at: Optional[datetime] = None
    batches_published: int = 0
    # Agent records the sink accepted, created and updated alike -- see
    # DiscoveryRecordSink.
    records_published: int = 0
    # Records of every other class the sink delivered, by class. Never part of
    # `records_published`; logged as one field per class (PUBLISHED_FIELDS). Always 0 in
    # a Platform job, whose sink delivers agents alone.
    delivered: dict[RecordClass, int] = field(default_factory=dict)
    # The classes the source's connector can report (its `REPORTS`), so a destination
    # can tell a source that found no MCP server from one that cannot see any. None when
    # the scan never reached a connector. Neither this nor `delivered` reaches the
    # Platform's run store, whose outcome has no field for either yet.
    reports: Optional[frozenset[RecordClass]] = None
    # Records GenAI Engine could not resolve. They do not fail the run: the source
    # reported them and the rest of their batch landed, so the scan succeeded and these
    # are something for whoever configured the source to fix.
    failed_records: list[FailedDiscoveryRecord] = field(default_factory=list)
    error_count: int = 0
    error: Optional[str] = None
    # What the run store is told instead of `error`, which stays in the job log.
    error_code: Optional[DiscoveryErrorCode] = None
    # The D-02 column check for this run. Null means the run failed before a batch was
    # ever produced, which is not the same answer as a source that produced one and
    # failed the contract.
    output_column_check: Optional[OutputColumnCheckResult] = None
    # Sources that read machines -- an MDM's endpoints, a cloud's VMs: the devices
    # behind the records, and the ones policy kept out. Null for a source that does not
    # read devices.
    device_coverage: Optional[DeviceCoverage] = None
    # The parts of the source's scope the scan was refused -- a project under the
    # organization, an account, a region -- and continued past. Empty for a source
    # whose scope is one thing, which is refused whole and fails the run instead.
    denied_scopes: list[DeniedScope] = field(default_factory=list)
    # Sources that match with the agent catalog: which catalog, and how the engine's
    # latest attempt to fetch a newer one ended. Null for a source that does not match
    # with it, and for a scan that failed before loading it. Not kept by the Platform's
    # run store, which has no field for it yet.
    catalog: Optional[CatalogInUse] = None

    def record_failure(
        self,
        exc: BaseException,
        known_secrets: Sequence[str] = (),
        error_code: Optional[DiscoveryErrorCode] = None,
    ) -> None:
        """Record a failure, with the credentials taken back out of its message.

        The scrub set is passed in rather than held on this object: an outcome exists
        to be serialized into the job log, and a record that carried the secrets it is
        supposed to be protecting would be one careless field away from emitting them.

        `error_code` is for a caller that knows what failed better than the exception
        says. Without one, the exception is classified as a connector's.
        """
        self.error_count += 1
        self.error = redact_secrets(f"{type(exc).__name__}: {exc}", known_secrets)
        self.error_code = error_code or failure_code(exc)

    def to_log_payload(self) -> dict[str, object]:
        return {
            "event": "discovery_scan_outcome",
            "discovery_source_config_id": self.discovery_source_config_id,
            "discovery_source_config_name": self.discovery_source_config_name,
            "discovery_source_id": self.discovery_source_id,
            "vendor": self.vendor,
            "job_id": self.job_id,
            "scan_id": self.scan_id,
            "lookback_hours": self.lookback_hours,
            "started_at": self.started_at.isoformat(),
            "finished_at": (self.finished_at.isoformat() if self.finished_at else None),
            "batches_published": self.batches_published,
            "records_published": self.records_published,
            **{
                name: self.delivered.get(cls, 0)
                for cls, name in PUBLISHED_FIELDS.items()
            },
            "reports": (
                sorted(cls.value for cls in self.reports)
                if self.reports is not None
                else None
            ),
            "records_failed": len(self.failed_records),
            "failed_records": [asdict(record) for record in self.failed_records],
            "error_count": self.error_count,
            "error": self.error,
            "error_code": self.error_code.value if self.error_code else None,
            "output_column_check": result_payload(self.output_column_check),
            "device_coverage": (
                asdict(self.device_coverage) if self.device_coverage else None
            ),
            "denied_scopes": [asdict(scope) for scope in self.denied_scopes],
            "catalog": asdict(self.catalog) if self.catalog else None,
            "succeeded": self.error is None,
        }


def declared_reports(connector: object) -> Optional[frozenset[RecordClass]]:
    """The classes a connector declares it can report, or None if it never said.

    Declared on the connector class as `SENSITIVE_FIELDS` is, rather than learned from
    what a scan yields: a scan that found no MCP server and a source that cannot see one
    yield the same nothing, and only the declaration tells them apart.
    """
    declared = getattr(connector, "REPORTS", None)
    return frozenset(RecordClass(c) for c in declared) if declared is not None else None


def run_source_scan(
    config: DiscoverySourceConfigSpec,
    lookback_hours: int,
    workspace_id: str,
    data_plane_id: str,
    outcome: DiscoveryScanOutcome,
    connector: DiscoverySourceConnector,
    sink: DiscoveryRecordSink,
    logger: logging.Logger,
    credentials: Mapping[str, Optional[str]],
    source_fields: Mapping[str, str],
    reporter: Optional[OutcomeReporter] = None,
) -> DiscoveryScanOutcome:
    """Scan one source, publishing each batch as it arrives.

    Publishing inside the loop rather than after it is the whole point: when the source
    throws on its third page, the first two pages are already on the Platform and the
    run records both the contribution and the failure. The exception is re-raised so
    the job fails -- the Platform derives this source's leg of the scan from job state,
    and a source that failed must not read as succeeded just because it published
    something first.

    The catch is `BaseException`: a scan killed part-way -- the job agent shutting down,
    or the connector's generator being closed -- still runs the `finally` below, and
    without a recorded failure its outcome would report a partial scan as a success.
    """
    known_secrets = secret_values(credentials)
    outcome.reports = declared_reports(connector)
    # Each undeclared class once per scan: a connector yielding one its REPORTS leaves
    # out tells a destination that a 0 means none where it means the source cannot see.
    undeclared: set[RecordClass] = set()
    publishing = False
    try:
        for batch in connector.scan(
            config,
            lookback_hours,
            credentials,
            source_fields,
            logger,
        ):
            if not batch:
                continue
            # Checked before publishing, so a batch that fails the contract is never
            # half-delivered: the run reports the columns rather than the sink
            # reporting whatever it choked on.
            #
            # The failing result is taken off the exception rather than left to the
            # assignment, which never runs when the check raises -- the outcome would
            # otherwise carry the last batch's pass as its verdict on a failed run.
            try:
                outcome.output_column_check = check_batch(
                    batch,
                    f"Source config '{config.name}' ({config.vendor})",
                )
            except OutputContractError as contract_error:
                outcome.output_column_check = contract_error.result
                raise
            if outcome.reports is not None:
                for cls in (
                    {record_class(r) for r in batch} - outcome.reports - undeclared
                ):
                    undeclared.add(cls)
                    logger.warning(
                        f"Source config '{config.name}' ({config.vendor}) produced "
                        f"{cls.value} records, which its connector's REPORTS leaves "
                        f"out. They are published; the declaration is wrong.",
                    )
            publishing = True
            result = sink.publish(workspace_id, data_plane_id, config, batch)
            publishing = False
            outcome.batches_published += 1
            outcome.records_published += result.accepted
            for cls, count in result.delivered.items():
                outcome.delivered[cls] = outcome.delivered.get(cls, 0) + count
            if result.failed:
                outcome.failed_records.extend(result.failed)
                # Each failure's detail travels on the outcome; this is the line
                # someone reading the job log sees first.
                logger.warning(
                    f"{len(result.failed)} record(s) from source config "
                    f"'{config.name}' could not be resolved to a task; see "
                    f"failed_records on the scan outcome",
                )
    except BaseException as e:
        if isinstance(e, OutputContractError):
            # A connector that checks a result's columns before building records -- the
            # SIEM connectors, so an unmapped column is refused rather than dropped --
            # raises here, outside the per-batch check above. The run still owes the
            # per-column verdict, not just the failure.
            outcome.output_column_check = e.result
        # A publish that raised failed on GenAI Engine's side, not the vendor's.
        outcome.record_failure(
            e,
            known_secrets,
            (
                DiscoveryErrorCode.PUBLICATION_FAILED
                if publishing and isinstance(e, Exception)
                else None
            ),
        )
        # The traceback is redacted and carried IN THE MESSAGE rather than passed as
        # `exc_info`. The exporter formats `exc_info` itself and posts the result
        # unredacted, so a vendor exception quoting the request it failed on -- or a
        # token minted from a configured secret -- would reach the Platform verbatim.
        detail = redact_secrets(str(e), known_secrets)
        trace = redact_secrets("".join(traceback.format_exception(e)), known_secrets)
        logger.error(
            f"Discovery scan of source config '{config.name}' failed after "
            f"{outcome.records_published} record(s): {detail}\n{trace}",
            extra={
                "discovery_source_config_id": outcome.discovery_source_config_id,
                "vendor": config.vendor,
                "records_published": outcome.records_published,
            },
        )
        # REDACTED IN PLACE, THEN RE-RAISED UNCHANGED IN TYPE. JobExecutor.execute logs
        # whatever it catches with `exc_info`, and the exporter posts
        # `traceback.format_exception(...)` and `str(exc_value)` -- both of which read the
        # message out of `args`. Rewriting args scrubs that second export while leaving
        # the exception's type intact, which callers and tests depend on; wrapping it in a
        # new type would fix the leak by breaking the contract.
        if e.args:
            e.args = (detail,) + tuple(e.args[1:])
        raise
    finally:
        if isinstance(connector, ReportsDeviceCoverage):
            outcome.device_coverage = connector.device_coverage()
        if isinstance(connector, ReportsDeniedScopes):
            outcome.denied_scopes = list(connector.denied_scopes())
        if isinstance(connector, ReportsCatalog):
            outcome.catalog = connector.catalog_in_use()
        finalize_outcome(outcome, logger, reporter)

    return outcome


def finalize_outcome(
    outcome: DiscoveryScanOutcome,
    logger: logging.Logger,
    reporter: Optional[OutcomeReporter] = None,
) -> DiscoveryScanOutcome:
    """Close out a run and report it, however it ended.

    Every exit from a source-scoped job goes through here, including the ones that fail
    before a connector is ever reached, so the Platform gets one outcome record per job
    rather than silence for the sources that never got as far as the vendor call.
    """
    outcome.finished_at = datetime.now(timezone.utc)
    # In the message, not in `extra`: ScopeJobLogExporter does not ship `extra`.
    logger.info(json.dumps(outcome.to_log_payload(), sort_keys=True))
    if reporter is not None:
        reporter.report(outcome)
    return outcome
