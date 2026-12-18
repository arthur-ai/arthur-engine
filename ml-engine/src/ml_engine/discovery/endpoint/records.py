"""Turning one machine's payload into records. Nothing here knows which carrier.

Finds the `arthur1.` payload among a device's attributes, matches the rows against the
catalog, and emits one record per (device, agent), followed by a `CorroboratingRecord` for
each catalog identifier that agent matched, then one record per (device, agent framework)
and per (device, MCP server). The carrier's package -- an MDM, or a cloud that lists its
VMs -- supplies the device, the vendor tag and the record type.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Optional, Sequence, Union

from arthur_common.models.agent_discovery_schemas import (
    DiscoveredAgentRecord,
    DiscoveryOutputRecord,
)
from arthur_common.models.agent_governance_schemas import (
    MAX_OCCURRENCES,
    AgentObservations,
    AgentOccurrence,
    CloudAgentCreationSource,
    EndpointAgentCreationSource,
    SourceAddress,
)

from discovery.catalog import Finding, Matcher
from discovery.endpoint.device import ManagedDevice
from discovery.endpoint.envelope import (
    FRAME_PREFIX,
    NO_CACHE,
    OVERSIZE_PREFIX,
    EnvelopeOutcome,
    read,
)
from job_executors.discovery_scan import (
    AgentFrameworkRecord,
    CorroboratingRecord,
    McpServerDetection,
    McpServerRecord,
    RecordClass,
    corroboration_external_id,
    record_class,
)

# What a connector that reads machines' inventories reports: every list the catalog has.
INVENTORY_REPORTS = frozenset(
    {RecordClass.AGENT, RecordClass.AGENT_FRAMEWORK, RecordClass.MCP_SERVER},
)


class UnreadableReason(str, Enum):
    """Why a device's records could not be read, as the run's device coverage counts it.

    The four payload failures are the envelope's own outcomes, and they ask for
    different fixes: a Mac that has not reported, a collector that has not run, a
    payload too big to carry, and bytes this side cannot parse.
    """

    NEVER_REPORTED = EnvelopeOutcome.NEVER_REPORTED.value
    NO_CACHE = EnvelopeOutcome.NO_CACHE.value
    OVERSIZE = EnvelopeOutcome.OVERSIZE.value
    MALFORMED = EnvelopeOutcome.MALFORMED.value
    # Two attributes carry different payloads, and nothing says which is current.
    CONFLICTING_ATTRIBUTES = "conflicting-attributes"
    NO_DEVICE_ID = "no-device-id"
    NO_SCAN_TIME = "no-scan-time"


@dataclass(frozen=True)
class DeviceRead:
    """One device's records, or why it has none to give.

    No records and no reason is a device that scanned and matched nothing. No records
    and a reason is a device we cannot speak for.
    """

    records: list[DiscoveryOutputRecord] = field(default_factory=list)
    unreadable: Optional[UnreadableReason] = None
    # When the payload dates its scan: set for every payload that decoded, whether or not
    # anything in it matched, so a carrier can judge how current the device is.
    last_seen: Optional[datetime] = None


def _inventory_value(
    device: ManagedDevice,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """The device's payload, found by the payload's own prefix.

    Returns the attribute it came from, its value, and -- when the device offers more
    than one answer -- why no value was chosen.

    WHAT THE ADMIN CALLED THE ATTRIBUTE IS NOT AN INPUT. `arthur1.` is a magic prefix so
    that a reader can recognize the value without being told where to look; requiring the
    display name as well would mean the format identifies itself and we ask anyway. A
    fleet that renames its attributes keeps working, and no vendor schema carries a field
    for it.

    TWO ATTRIBUTES AGREEING IS ONE ANSWER; TWO DISAGREEING IS NONE. Duplicate attributes
    running the same script read the same file and carry the same bytes, so identical
    candidates are one payload seen twice. Different bytes mean two collectors writing
    different files, and nothing on the wire says which is current -- taking either would
    publish one Mac's records from a source chosen by dictionary order. That is a device
    we cannot speak for, which is what `None` already means here.

    `no-cache` cannot identify the payload -- the status attribute carries the same
    sentinel, so a device in that state matches twice -- and an unpopulated attribute
    carries nothing to match at all. Both are read as a reason of last resort rather than
    as the payload, which is what they are.
    """
    candidates: list[tuple[str, str]] = []
    stale_cache = False

    for name, raw in device.attributes.items():
        text = (raw or "").strip()
        if text.startswith((FRAME_PREFIX, OVERSIZE_PREFIX)):
            candidates.append((name, text))
        elif text == NO_CACHE:
            stale_cache = True

    distinct = {text for _, text in candidates}
    if len(distinct) > 1:
        return (
            None,
            None,
            f"{len(distinct)} attributes disagree about this device's payload "
            f"({', '.join(sorted(name for name, _ in candidates))}); "
            f"nothing on the wire says which is current",
        )

    if candidates:
        return candidates[0][0], candidates[0][1], None
    if stale_cache:
        return None, NO_CACHE, None
    return None, None, None


InventorySource = Union[
    type[EndpointAgentCreationSource],
    type[CloudAgentCreationSource],
]
"""The record types a machine's inventory feeds: an MDM's endpoint, or a cloud's VM.

The payload, the matching and the address are the same either way. The type is the
source class, which says what kind of source read the machine, so it must match the
vendor's catalog entry: Endpoint for Jamf, Cloud for Compute Engine.
"""


def records_for(
    device: ManagedDevice,
    matcher: Matcher,
    vendor: str,
    logger: Optional[logging.Logger] = None,
    source_type: InventorySource = EndpointAgentCreationSource,
) -> DeviceRead:
    """One device's records, or why its payload could not be read.

    No records is a device that scanned and matched nothing; a reason is a device we
    cannot speak for. `source_type` is the record type, which must be the vendor's
    catalog class (`InventorySource`).
    """
    log = logger or logging.getLogger(__name__)
    carrier, value, conflict = _inventory_value(device)
    if conflict is not None:
        log.warning("%s: no usable payload (%s)", device.device_key, conflict)
        return DeviceRead(unreadable=UnreadableReason.CONFLICTING_ATTRIBUTES)

    envelope = read(value)

    if envelope.outcome is not EnvelopeOutcome.OK:
        # A named reason, never an absence.
        log.warning(
            "%s: no usable payload from %s (%s%s)",
            device.device_key,
            f"attribute {carrier!r}" if carrier else "any attribute",
            envelope.outcome.value,
            f": {envelope.detail}" if envelope.detail else "",
        )
        return DeviceRead(unreadable=UnreadableReason(envelope.outcome.value))

    return records_from_rows(
        device,
        envelope.rows,
        matcher,
        vendor,
        log,
        source_type=source_type,
        ignored=envelope.ignored,
    )


def records_from_rows(
    device: ManagedDevice,
    rows: Sequence[Mapping[str, Any]],
    matcher: Matcher,
    vendor: str,
    logger: Optional[logging.Logger] = None,
    source_type: InventorySource = EndpointAgentCreationSource,
    ignored: Sequence[str] = (),
) -> DeviceRead:
    """One device's records from a payload already decoded: `records_for` past the
    carrier.

    For a source that reads the runner's rows itself rather than through a carrier's
    attribute, so there is no value to find and no frame to remove -- the rows are
    matched, dated and addressed exactly as a carried payload's are. `ignored` is the
    envelope's: the members its rows carried that the spec does not name.
    """
    log = logger or logging.getLogger(__name__)
    if ignored:
        # Our collector writes only the members the spec names, so one more means it has
        # started writing something else. Named, never its value.
        log.warning(
            "%s: the payload's rows carry member(s) the spec does not name, ignored "
            "unread: %s",
            device.device_key,
            ", ".join(ignored),
        )
    if not device.device_key.strip():
        # external_id is f"{device_key}:{agent_id}", so a blank half reads as
        # ":codex-cli" -- not blank, so every later guard passes it, while collapsing
        # every device with an unreadable id onto one identity.
        log.warning(
            "a device record carried no id; skipped, because a blank device key silently "
            "merges devices rather than failing",
        )
        return DeviceRead(unreadable=UnreadableReason.NO_DEVICE_ID)

    result = matcher.match(rows)

    if result.dropped:
        log.warning(
            "%s: %s row(s) dropped by the matcher; a route is missing from the catalog",
            device.device_key,
            result.dropped,
        )

    if not result.complete:
        # Reported, not suppressed: the matches are real, but more may sit behind the
        # branch that could not look.
        #
        # Absences are deliberately silent here. A branch that read the machine and found
        # no runtime there has nothing hiding behind it, and one line per Mac without
        # Docker is a fleet's worth of noise that says nothing. How many devices are in
        # that state is a run-level count, not a per-device warning.
        log.info(
            "%s: %s branch(es) could not look (%s)",
            device.device_key,
            len(result.gaps),
            ", ".join(f"{g['id']}={g['extra']}" for g in result.gaps),
        )

    last_seen = _last_seen(result.scanned_at, device.last_reported)
    if last_seen is None:
        log.warning(
            "%s: payload carries no scan timestamp and the MDM reported no date; skipped, "
            "because last_seen is required and inventing one would date the record to "
            "the poll",
            device.device_key,
        )
        return DeviceRead(unreadable=UnreadableReason.NO_SCAN_TIME)

    records: list[DiscoveryOutputRecord] = []
    for finding in result.findings:
        record = DiscoveredAgentRecord(
            external_id=f"{device.device_key}:{finding.agent_id}",
            name=finding.name,
            last_seen=last_seen,
            # The carrier always knows where the machine is: a laptop for an MDM, GCP
            # for a Compute Engine VM. Declared here because nothing downstream can
            # infer it: a SIEM row can name a laptop too, so the source class does not
            # imply it.
            runs_on=device.runs_on,
            platform=device.platform,
            creation_source=_source_for(finding, device, vendor, source_type, log),
        )
        records.append(record)
        records.extend(
            _corroborations(record, finding, device, vendor, source_type, log),
        )
    # Each after the agents, under its own record type, so nothing downstream can count
    # it as one. The same identity and evidence an agent's record has, without the
    # corroborations: those join an agent's task, and these never have one.
    for finding in result.agent_frameworks:
        records.append(
            AgentFrameworkRecord(
                **_found(finding, device, last_seen),
                creation_source=_source_for(finding, device, vendor, source_type, log),
            ),
        )
    for finding in result.mcp_servers:
        records.append(
            McpServerRecord(
                **_found(finding, device, last_seen),
                creation_source=_source_for(finding, device, vendor, source_type, log),
                detection=_mcp_detection(finding),
            ),
        )
    return DeviceRead(records=records, last_seen=last_seen)


def _found(
    finding: Finding,
    device: ManagedDevice,
    last_seen: datetime,
) -> dict[str, Any]:
    """The columns every record of a finding shares, whatever its class.

    `external_id` is (device, catalog entry), as an agent's is. An id is unique across a
    catalog's three lists (SPEC.md 3.2), so no two classes share one on a device.
    """
    return {
        "external_id": f"{device.device_key}:{finding.agent_id}",
        "name": finding.name,
        "last_seen": last_seen,
        "runs_on": device.runs_on,
        "platform": device.platform,
    }


def _mcp_detection(finding: Finding) -> McpServerDetection:
    """How the machine shows an MCP server, the strongest first: running is the server in
    use, configured is a client set up to launch it, and anything else is its package or
    image on disk (SPEC.md 6.6). Each row's own kind stays in the record's occurrences.
    """
    if finding.running:
        return McpServerDetection.RUNNING
    if finding.configured:
        return McpServerDetection.CONFIGURED
    return McpServerDetection.INSTALLED


def count_by_class(records: Sequence[DiscoveryOutputRecord]) -> dict[RecordClass, int]:
    """How many records of each class a device read gave, corroborations left out:
    each is one more piece of its agent's evidence, not one more agent."""
    counts: dict[RecordClass, int] = {}
    for record in records:
        if isinstance(record, CorroboratingRecord):
            continue
        cls = record_class(record)
        counts[cls] = counts.get(cls, 0) + 1
    return counts


def _occurrences(
    found: Sequence[AgentOccurrence],
    external_id: str,
    log: logging.Logger,
) -> list[AgentOccurrence]:
    """A record's `occurrences`: every place its rows found the agent, each once.

    EMPTY WHEN THAT IS ONE PLACE, which `install_path` and `version` already carry, so an
    empty list means what the field says. Two rows can be one place: two users' copies of
    `~/.claude/` read the same once their home directories are written as `~`.

    REPEATS GO BEFORE THE CAP. The model counts its list before it collapses repeats, so a
    list over the cap only in repeats would refuse the whole record. Past the cap the first
    are kept, in the order the payload listed them.
    """
    unique = list({(o.kind, o.path, o.version): o for o in found}.values())
    if len(unique) < 2:
        return []
    if len(unique) > MAX_OCCURRENCES:
        log.warning(
            "%s: %s places found the agent; the record carries the first %s",
            external_id,
            len(unique),
            MAX_OCCURRENCES,
        )
    return unique[:MAX_OCCURRENCES]


def _source_for(
    finding: Finding,
    device: ManagedDevice,
    vendor: str,
    source_type: InventorySource,
    log: logging.Logger,
) -> Union[EndpointAgentCreationSource, CloudAgentCreationSource]:
    """What this source saw, in the shape every discovery category reports.

    The address names the EVIDENCE; `external_id` names the AGENT. `external_id` is
    (device, agent), so uninstalling one of an agent's several routes does not churn its
    identity. The address is (device, primary route), because its job is finding the thing
    again on the machine -- a bundle id you can look up, not a catalog key you cannot.

    `install_path` and `version` are the primary row's; `occurrences` is every row's, so a
    Mac running three versions of an agent says so rather than naming the first.

    `service_names` stays empty: a one-shot scan sees installation, not behaviour.
    """
    return source_type(
        vendor=vendor,
        address=SourceAddress(
            instance=device.device_key,
            scope=device.address_scope,
            resource_kind=finding.primary_kind,
            resource_id=_resource_id(finding),
        ),
        observations=AgentObservations(
            # Already only where the row carries one: upstream's matcher takes `ver` as a
            # version wherever it is set, and `loc` as a path only on the kinds whose `loc`
            # is one -- an image's is a digest.
            install_path=finding.install_path,
            version=finding.version,
            occurrences=_occurrences(
                finding.occurrences,
                f"{device.device_key}:{finding.agent_id}",
                log,
            ),
            permissions=list(finding.permissions),
            classification=finding.classification or None,
            host_name=device.name,
            host_group=device.group,
            os_version=device.os_version,
            assigned_user=device.assigned_user,
        ),
    )


def _resource_id(finding: Finding) -> str:
    """The primary row's id, or, where that is blank, the catalog value the row matched.

    A row's id can be anything a user typed: an `mcp` row's is the name a client's config
    gives the server, and `" "` passes upstream's `id != ''`. `SourceAddress` refuses a
    blank resource, and on an MDM one refused record ends the scan for every device. A
    catalog value is never blank, and names what was found.
    """
    if finding.primary_id.strip():
        return finding.primary_id
    for match in finding.identifiers:
        if (match.kind, match.id) == (finding.primary_kind, finding.primary_id):
            return match.value
    return finding.agent_id


def _corroborations(
    record: DiscoveredAgentRecord,
    finding: Finding,
    device: ManagedDevice,
    vendor: str,
    source_type: InventorySource,
    log: logging.Logger,
) -> list[CorroboratingRecord]:
    """The agent's evidence on this device: one record per catalog identifier it matched.

    The primary row's identifier too, though `record`'s address already names it. That
    address is the row's id, and an install kind's id names neither where nor which
    version: once a Mac has the Claude Code extension, the extension is the primary row
    and `record` says only `anthropic.claude-code`. Corroborating every identifier also
    keeps each one's entry current when the primary route changes.

    Keyed on the identifier, never on the row: a row's id moves with every release
    (~/.local/share/claude/versions/2.1.314), and an `external_id` that moves mints a
    mapping and a provenance entry per upgrade. The identifier stays, and its entry
    holds the latest address.

    THE ADDRESS IS THE PATH WHERE THE ROW'S KIND HAS ONE. An extension's path names its
    editor and version (~/.cursor/extensions/anthropic.claude-code-2.1.314), where its
    id names neither. A provenance entry now keeps its record's observations too, the
    install path and version among them, but an entry stored before GenAI Engine kept
    them has only its address, so the address is still where its location reads.

    An identifier whose row has neither is left out. The evidence schema lets a row's id
    be blank, and an address with no resource is one `SourceAddress` refuses, which
    would end the scan at this device over one piece of evidence.

    AN ENTRY'S OCCURRENCES ARE ITS IDENTIFIER'S ROWS. The address moves to the version
    that speaks for the finding, the newest among tied rows, so `occurrences` is where
    the others are: every version under ~/.local/share/claude/versions/, every profile
    an extension is in.
    """
    corroborations: list[CorroboratingRecord] = []
    for match in finding.identifiers:
        if not (match.path or match.id).strip():
            continue
        external_id = corroboration_external_id(
            record.external_id,
            match.route,
            match.value,
        )
        corroborations.append(
            CorroboratingRecord(
                corroborates=record.external_id,
                external_id=external_id,
                name=record.name,
                last_seen=record.last_seen,
                runs_on=record.runs_on,
                platform=record.platform,
                creation_source=source_type(
                    vendor=vendor,
                    address=SourceAddress(
                        instance=device.device_key,
                        scope=device.address_scope,
                        resource_kind=match.kind,
                        resource_id=match.path or match.id,
                    ),
                    observations=AgentObservations(
                        install_path=match.path,
                        version=match.version,
                        occurrences=_occurrences(match.occurrences, external_id, log),
                        classification=finding.classification or None,
                        host_name=device.name,
                        host_group=device.group,
                        os_version=device.os_version,
                        assigned_user=device.assigned_user,
                    ),
                ),
            ),
        )
    return corroborations


def _last_seen(
    scanned_at: Optional[int],
    reported_at: Optional[str],
) -> Optional[datetime]:
    """When the evidence was observed -- the scan's own timestamp, not the poll's.

    The payload dates itself so that redeploying the file does not reset the answer. The
    MDM's report date is a weaker fallback: it says when the device last submitted
    inventory, which is later than when it scanned.
    """
    if scanned_at is not None:
        try:
            return datetime.fromtimestamp(scanned_at, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            # A `ver` outside the representable range is unusable, not fatal. Falling
            # through to the MDM's date -- and then to the skip-with-warning path -- keeps
            # one device's bad payload from ending the scan for every device behind it.
            pass
    if reported_at:
        try:
            return datetime.fromisoformat(reported_at.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None
