"""Publishing a scan's records: the handoff from a connector to GenAI Engine.

`run_source_scan` hands each batch here as it arrives, and this resolves it onto tasks
through `POST /api/v2/agent-tasks/resolve` (D-08). That endpoint owns identity -- the
resolution ladder, and the guarantee that re-submitting a record lands it on the same
task -- so nothing in this module decides what a record means. What it owns is the trip:
batching to the endpoint's limit, converting between two models of the same shape, and
reporting what came back.

BESIDE THE SEAM RATHER THAN IN `discovery/`, for the reason the output contract is: that
package is the connectors, and importing it registers them.
"""

import logging
from typing import Optional, Sequence

from arthur_client.api_bindings import DiscoverySourceConfigSpec
from arthur_common.models.agent_discovery_schemas import (
    MAX_DISCOVERED_RECORDS_PER_REQUEST,
    DiscoveryOutputRecord,
)
from genai_client import (
    ApiClient,
    Configuration,
)
from genai_client import DiscoveredAgentRecord as WireRecord
from genai_client import ResolveDiscoveredAgentsRequest, TasksApi

from job_executors.discovery_scan import (
    CorroboratingRecord,
    DiscoveryPublishResult,
    FailedDiscoveryRecord,
    NonAgentRecord,
)

# (connect, read). The generated client defaults to `_request_timeout=None`, which is
# urllib3's wait-forever -- and a scan job is a thread in the runner, so a GenAI Engine
# that accepts the connection and then stalls blocks that thread for the life of the
# process. The run never fails either, because `finalize_outcome` sits in a `finally`
# that is never reached.
#
# The read bound is generous because it covers the largest request the endpoint accepts:
# chunking caps one at MAX_DISCOVERED_RECORDS_PER_REQUEST records, each walking the
# resolution ladder. It bounds a known maximum rather than a typical case, and it is a
# bound on hanging rather than a performance target.
RESOLVE_TIMEOUT_SECONDS = (10.0, 120.0)


class GenAIEngineRecordSink:
    """Implements `discovery_scan.DiscoveryRecordSink`."""

    def __init__(
        self,
        genai_engine_url: str,
        genai_engine_api_key: str,
        logger: logging.Logger,
        chunk_size: int = MAX_DISCOVERED_RECORDS_PER_REQUEST,
        timeout: tuple[float, float] = RESOLVE_TIMEOUT_SECONDS,
    ) -> None:
        self._url = genai_engine_url
        self._key = genai_engine_api_key
        self._log = logger
        # Never above the endpoint's own cap, whatever a caller asks for: the limit is
        # declared in arthur_common so both ends read one number, and a request over it
        # is refused whole rather than truncated.
        self._chunk = max(1, min(chunk_size, MAX_DISCOVERED_RECORDS_PER_REQUEST))
        self._timeout = timeout
        self._client: Optional[ApiClient] = None

    def _tasks(self) -> TasksApi:
        """One client for the sink's life.

        A fleet scan publishes once per device, so building a client per batch would
        open and discard ten thousand connection pools in a run. Each job gets its own
        executor and therefore its own sink, so nothing is shared between concurrent
        scans running as threads in one interpreter.

        There is nothing to close afterwards: the generated client's `__exit__` is a
        no-op and it exposes no `close`, so a teardown method here would promise a
        cleanup that does not happen.
        """
        if self._client is None:
            self._client = ApiClient(
                Configuration(host=self._url, access_token=self._key),
            )
        return TasksApi(self._client)

    def publish(
        self,
        workspace_id: str,
        data_plane_id: str,
        config: DiscoverySourceConfigSpec,
        records: Sequence[DiscoveryOutputRecord],
    ) -> DiscoveryPublishResult:
        """Resolve one batch, in chunks the endpoint will accept.

        `workspace_id` and `data_plane_id` are not sent: the resolve endpoint scopes by
        the credential the request carries, so passing them would be inventing a second
        answer to a question already settled at authentication. The config's
        `discovery_source_id` is, because the endpoint records it in each resolved
        task's provenance, and that is how the fetch job finds the source's agents again.

        TWO PASSES WHEN THE BATCH CORROBORATES. A `CorroboratingRecord` cannot name its
        task until its agent record has one, so every other record resolves first and
        each corroboration then goes out with its agent's `task_id`. One whose agent
        record failed is not sent: it would mint a task of its own, and its agent's
        failure is already reported.

        `accepted` counts agent records alone, as `StandaloneRecordSink`'s does, so the
        run's count does not grow with the evidence behind each agent. A corroboration
        that fails on its own is in `failed`, since nothing else would report it.
        """
        if not records:
            # The request declares `min_length=1`, so an empty batch is a 422 rather
            # than a no-op. The caller already skips these; this is the guard for the
            # connector that yields one anyway.
            return DiscoveryPublishResult(accepted=0)

        # A record of any class but an agent -- an MCP server, an agent framework -- is
        # not one, and resolving it would mint a task for it. The Platform has nowhere
        # to put one yet, so it goes no further than here.
        records = [r for r in records if not isinstance(r, NonAgentRecord)]
        if not records:
            return DiscoveryPublishResult(accepted=0)

        agents = [r for r in records if not isinstance(r, CorroboratingRecord)]
        corroborations = [r for r in records if isinstance(r, CorroboratingRecord)]

        resolved, failed = self._resolve(config, agents)
        task_ids = dict(resolved)
        joining = [
            c.model_copy(update={"task_id": task_ids[c.corroborates]})
            for c in corroborations
            if c.corroborates in task_ids
        ]
        if len(joining) < len(corroborations):
            self._log.warning(
                "Source config '%s': %s corroborating record(s) not sent, because the "
                "agent record each corroborates did not resolve",
                config.name,
                len(corroborations) - len(joining),
            )
        _, failed_joining = self._resolve(config, joining)
        failed.extend(failed_joining)

        if failed:
            # Reported once per batch rather than per record: a source misconfigured
            # against a deleted task fails every record it produces, and one line each
            # would bury the run's own outcome. Out of what was sent, which leaves out
            # the corroborations held back above.
            self._log.warning(
                "Source config '%s': %s of %s record(s) could not be resolved (%s)",
                config.name,
                len(failed),
                len(agents) + len(joining),
                ", ".join(sorted({f.reason for f in failed})),
            )

        return DiscoveryPublishResult(accepted=len(resolved), failed=tuple(failed))

    def _resolve(
        self,
        config: DiscoverySourceConfigSpec,
        records: Sequence[DiscoveryOutputRecord],
    ) -> tuple[list[tuple[str, str]], list[FailedDiscoveryRecord]]:
        """Resolve `records` in chunks: (`external_id`, `task_id`) for each record that
        resolved, and the records that did not. Sends nothing for an empty list."""
        resolved: list[tuple[str, str]] = []
        failed: list[FailedDiscoveryRecord] = []
        for start in range(0, len(records), self._chunk):
            chunk = records[start : start + self._chunk]
            response = (
                self._tasks().resolve_discovered_agents_api_v2_agent_tasks_resolve_post(
                    ResolveDiscoveredAgentsRequest(
                        source_id=config.discovery_source_id,
                        records=[_as_wire(r) for r in chunk],
                    ),
                    _request_timeout=self._timeout,
                )
            )
            resolved.extend((r.external_id, r.task_id) for r in response.resolved)
            failed.extend(
                FailedDiscoveryRecord(
                    external_id=f.external_id,
                    reason=str(getattr(f.reason, "value", f.reason)),
                    detail=f.detail,
                )
                for f in (response.failed or [])
            )
        return resolved, failed


def _as_wire(record: DiscoveryOutputRecord) -> WireRecord:
    """One record in the shape the generated client posts.

    Two generated models of the same contract -- arthur_common's and genai_client's --
    so this crosses between them through the JSON they both agree on rather than by
    field assignment, which would need editing whenever either gains a column.

    BUILT THROUGH `from_dict`, NEVER BY HANDING THE DICT TO THE CONSTRUCTOR.
    `creation_source` generates as a oneOf wrapper, and the constructor accepts a plain
    dict for it without resolving which member it is: the wrapper's `actual_instance`
    stays None, `to_dict()` then returns None for the field, and every record publishes
    with no vendor, no address and no observations. It validates, it serializes, and the
    source attribution is gone. `from_dict` resolves the member, so a record whose
    creation source does not match one fails loudly here instead.

    `exclude_none` is the contract, not a size saving. An optional column is absent when
    a source cannot supply it and null never means anything else, so sending null would
    turn "this source does not see tools" into "this source saw no tools".
    """
    wire = WireRecord.from_dict(record.model_dump(mode="json", exclude_none=True))
    if wire is None:  # pragma: no cover -- from_dict only returns None for a None input
        raise ValueError(
            f"record {record.external_id!r} did not convert to the wire model",
        )
    return wire
