"""GCP Vertex AI Agent Engine's side of a DISCOVER_AGENTS scan.

Lists the Agent Engines (Google's API still calls them reasoning engines) in each of the
source's projects and regions, and emits one record per engine. This replaces the
discovery phase of GenAI Engine's `global_agent_polling_service`, which did the same
listing from the engine's GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION startup
variables; here the projects and regions come from a discovery source instead, so one
engine can scan several projects and none needs a restart to change which.

AN ORGANIZATION OR A FOLDER IS A ROSTER. A source names projects, or an organization or
folders whose active projects Resource Manager lists, less the ones it excludes
(`discovery.gcp_projects`). Under a parent:

- a project where the Vertex AI API is not enabled is counted and passed over. No
  engine can be deployed there, and most projects under an organization are like that;
- a project and region the credential is refused, or that does not answer, is a denied
  scope the run reports (`ReportsDeniedScopes`), and the scan goes on;
- a scan refused every listing it made fails, because a scan allowed to read nothing is
  not an organization without agents.

A NAMED project keeps failing the scan on any refusal, as it always has: the source
asked for that project by name. So does a refused credential, and a refused Resource
Manager listing, which is the roster itself.

A PROJECT NAMED BY ITS NUMBER is resolved to its ID when the scope also has a parent or
an exclusion, since a parent lists projects by ID and exclusions are IDs: otherwise one
project could be read twice, or escape an exclusion by its spelling. The parent's
`roles/browser` already allows `resourcemanager.projects.get`; a source naming numbers
and excluding projects with no parent needs it on those projects.

EVERY REGION AN ENGINE CAN BE IN IS LISTED. Agent Engines are regional and Vertex AI has
no all-regions listing, so a source that had to name its regions missed every engine
deployed anywhere else. With `location` blank, every project is listed in every location
Google documents Agent Runtime in (`AGENT_ENGINE_LOCATIONS`), whatever else is known. A
scan that came back empty while the customer has engines is the one outcome a discovery
scan must not have, and no index can promise it away: the cost is one listing per
location per project, most of them empty, and a project without the Vertex AI API still
costs one call.

Cloud Asset Inventory is asked as well -- one paginated search per organization, folder
or named project (`searchAllResources`, asset type
`aiplatform.googleapis.com/ReasoningEngine`) -- and every region it places an engine in
is listed too, so an engine in a location Google has not yet documented is still found.
The search only ever adds. It is eventually consistent and can trail Vertex AI by hours,
and it needs `cloudasset.assets.searchAllResources` on the scope (in
`roles/cloudasset.viewer`) and the Cloud Asset API enabled in the credential's own
project; a search refused, unanswered or empty takes nothing away, and the scan log says
which happened. A hit under a parent names its project by number, which Resource Manager
turns into the ID the roster holds. The records still come from Vertex AI's own listing,
so the resource name every task is mapped by is unchanged.

In a location the scan chose itself, a NAMED project that fails for any reason but a
refusal (an error, or no answer) is a denied scope rather than the end of the scan: one
of two dozen regional endpoints misbehaving is not a reason to read none of the others.
A refusal still ends it, as below.

A `location` the source sets is an override: those regions, in every project, as before,
and no search.

`project_id` AND `location` EACH TAKE SEVERAL. Both fields predate a source reading more
than one project and region and keep their names, so no saved source has to change;
each is now a comma-separated list. `project_ids` is read too, as the other Google
sources spell it.

THE RESOURCE NAME IS COPIED, NEVER REBUILT. The legacy Vertex poller mapped each task
it created to Google's `api_resource.name` verbatim as a SERVICE_NAME key -- a path that
carries the project NUMBER (`projects/123456789012/...`), not the project ID configured
here. GenAI Engine's resolver joins a record to an existing task by matching its
`service_names` against those keys, so every record carries that exact string as both
`external_id` and its one service name. Rebuilding it from `project_id` would produce
`projects/my-project/...`, match nothing, and mint a duplicate task for every agent a
customer already has.

CREDENTIALS. A source's `service_account_key` is a service account JSON key, loaded by
`discovery.gcp_credentials`, which Compute Engine shares. A source without a key uses
Application Default Credentials only when the engine opts in with
`ALLOW_ADC_ENV_VAR`; that is how a developer scans with their own `gcloud auth
application-default login`, and how an engine on GKE would use Workload Identity.

WHAT GOOGLE ANSWERED. `discovery_scan.failure_code` tells a refused credential from a
denied project by a `status_code` attribute on the exception, and leaves it to the
connector to put one there. Google's SDK raises its own `APIError`, which carries the
status on `.code`, so without a translation a key with no access to the project is
reported as `provider_error` -- the code that sends an admin to Google's status page
rather than to the project's IAM bindings. The attribute is set on the SDK's exception
and that same exception is re-raised, never wrapped: `run_source_scan` redacts and
re-raises what it catches unchanged in type, and a wrapper would trade the type the job
log names for one that says less.
"""

import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    ClassVar,
    Iterable,
    Iterator,
    Mapping,
    Optional,
    Sequence,
)

import agentplatform
import google.auth
import httpx
from arthur_client.api_bindings import DiscoverySourceConfigSpec
from arthur_common.models.agent_discovery_schemas import DiscoveredAgentRecord
from arthur_common.models.agent_governance_schemas import (
    AgentObservations,
    CloudAgentCreationSource,
    RunsOn,
    SourceAddress,
)
from google.auth.credentials import Credentials
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.auth.transport.requests import AuthorizedSession
from google.genai import errors as genai_errors
from pydantic import BaseModel

from discovery.cloud.gcp_vertex.audit import EntryReader, audit_records, read_entries
from discovery.cloud.google_cloud_trace.connector import cloud_trace_source
from discovery.endpoint.scope import parse_group_names
from discovery.gcp_credentials import (
    SERVICE_ACCOUNT_KEY_FIELD,
    mark_refused_credential,
    service_account_credentials,
)
from discovery.gcp_projects import (
    API_NOT_ENABLED_REASONS,
    PROJECT_IDS_FIELD,
    Getter,
    ProjectRoster,
    ProjectScope,
    ResourceManagerError,
    WalkStopped,
    named,
    project_id_of,
    project_roster,
    project_scope_from,
    projects_under,
    session_getter,
)
from job_executors.discovery_scan import (
    DENIED_PERMISSION,
    DENIED_UNREACHABLE,
    DeniedScope,
    DiscoveryConfigurationError,
    RecordClass,
)
from tools.gcp_agent_engine import agent_engine_key

VENDOR = "gcp_vertex"

# The projects to read, comma-separated; `project_ids` is read as well. Beside it, the
# fields that name an organization, folders and exclusions (`discovery.gcp_projects`).
PROJECT_ID_FIELD = "project_id"
# The regions to list each project's engines in, comma-separated. Blank: every
# documented Agent Engine location, and any other Cloud Asset Inventory finds one in.
LOCATION_FIELD = "location"
# "true" to also read the project's Vertex AI Data Access audit log for the service
# accounts that call models directly. See `discovery.cloud.gcp_vertex.audit`.
READ_AUDIT_LOGS_FIELD = "read_audit_logs"

# The legacy Vertex poller's default region.
DEFAULT_LOCATION = "us-central1"
# Every location Google documents Agent Runtime (Agent Engine) in, the regions and the
# two multi-regions, as https://docs.cloud.google.com/gemini/platform/resources/agent-locations
# listed them on 2026-12-16, and australia-southeast1 (below). With `location` blank, every project is listed in each, and
# in any other region Cloud Asset Inventory places an engine in. The SDK sends `us` and
# `eu` to their own hosts (`aiplatform.{us,eu}.rep.googleapis.com`).
AGENT_ENGINE_LOCATIONS: tuple[str, ...] = (
    "asia-east1",
    "asia-east2",
    "asia-northeast1",
    "asia-northeast3",
    "asia-south1",
    "asia-southeast1",
    "asia-southeast2",
    # Not on Google's Agent Runtime list, but a Vertex AI region beside its documented
    # Australian one: listed so that an engine there never rests on the search alone.
    "australia-southeast1",
    "australia-southeast2",
    "eu",
    "europe-southwest1",
    "europe-west1",
    "europe-west2",
    "europe-west3",
    "europe-west4",
    "europe-west6",
    "europe-west8",
    "me-west1",
    "northamerica-northeast1",
    "northamerica-northeast2",
    "southamerica-east1",
    "us",
    "us-central1",
    "us-east1",
    "us-east4",
    "us-west1",
)
# A region's name. Each one becomes part of the host the SDK sends the credential's
# token to (`https://{location}-aiplatform.googleapis.com/`), so nothing else is taken.
_LOCATION = re.compile(r"^[a-z][a-z0-9-]{0,62}$")

# Opt-in for Application Default Credentials when a source has no key. Off unless set to
# a true value; see the module docstring.
ALLOW_ADC_ENV_VAR = "ARTHUR_ENGINE_GCP_VERTEX_ALLOW_ADC"

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

CLOUD_ASSET_API = "https://cloudasset.googleapis.com/v1"
REASONING_ENGINE_ASSET_TYPE = "aiplatform.googleapis.com/ReasoningEngine"
# Cloud Asset Inventory's own maximum.
CLOUD_ASSET_PAGE_SIZE = 500
# What a search hit's `name` starts with: the resource name the Vertex AI API uses.
_AIPLATFORM_PREFIX = "//aiplatform.googleapis.com/"

# How long one Vertex AI request may take, in milliseconds. Google's SDK sets no timeout
# of its own, so an endpoint that accepts the connection and never answers would hold the
# scan there for good, short of every region after it; timed out, it is a denied scope.
LIST_TIMEOUT_MS = 60_000

# Records per published batch. The list API pages internally, so this bounds how much a
# failure part-way through the listing can cost rather than mirroring Google's pages.
BATCH_SIZE = 100


class VertexSettings(BaseModel):
    """One listing: a project and a region of the source's scope."""

    project_id: str
    location: str
    read_audit_logs: bool = False


@dataclass(frozen=True)
class VertexSourceSettings:
    """What a source's fields ask for: every project of `projects`, in every region of
    `locations`, or, with none, in every documented Agent Engine location and any other
    region Cloud Asset Inventory finds engines in.
    """

    projects: ProjectScope
    locations: tuple[str, ...] = ()
    read_audit_logs: bool = False


class VertexScanError(RuntimeError):
    """A scan under a parent that was refused everything it tried to list."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# (settings, credentials or None for ADC) -> the SDK's AgentEngine objects. A seam so tests
# can hand in fakes without patching the SDK.
AgentEngineLister = Callable[[VertexSettings, Optional[Credentials]], Iterable[Any]]

# (parent, excluded folder numbers, credentials or None for ADC, stop check) -> the IDs
# of the active projects under an organization or folder. A seam, as the lister is.
ProjectLister = Callable[
    [str, Sequence[str], Optional[Credentials], Callable[[], bool]],
    Iterable[str],
]

# (project ID or number, credentials or None for ADC, stop check) -> its project ID.
ProjectResolver = Callable[[str, Optional[Credentials], Callable[[], bool]], str]

# (scope, credentials or None for ADC, stop check) -> (project, region) of every Agent
# Engine Cloud Asset Inventory holds under `organizations/N`, `folders/N` or
# `projects/P`, the project as the hit names it (a number). A seam, as the lister is.
RegionFinder = Callable[
    [str, Optional[Credentials], Callable[[], bool]],
    Iterable[tuple[str, str]],
]


def resource_manager(
    credentials: Optional[Credentials],
    should_stop: Callable[[], bool],
    api: str = "Resource Manager",
) -> Getter:
    """A GET with the source's credentials and `gcp_projects`' retries, for Resource
    Manager or, with `api` naming it, Cloud Asset Inventory."""
    if credentials is None:
        try:
            credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
        except DefaultCredentialsError as e:
            raise DiscoveryConfigurationError(
                f"Vertex AI source has no '{SERVICE_ACCOUNT_KEY_FIELD}', and this "
                f"engine has no Application Default Credentials to use instead: {e}",
            ) from None
    session = AuthorizedSession(credentials)  # type: ignore[no-untyped-call]
    return session_getter(session, should_stop=should_stop, api=api)


def list_projects_under(
    parent: str,
    exclude_folders: Sequence[str],
    credentials: Optional[Credentials],
    should_stop: Callable[[], bool],
) -> Iterable[str]:
    """Resource Manager's walk of one parent; see `discovery.gcp_projects`."""
    return projects_under(
        resource_manager(credentials, should_stop),
        parent,
        exclude_folders,
    )


def resolve_project_id(
    project: str,
    credentials: Optional[Credentials],
    should_stop: Callable[[], bool],
) -> str:
    """A project's ID from its ID or number; see `discovery.gcp_projects`."""
    if not project.isdigit():
        return project
    return project_id_of(resource_manager(credentials, should_stop), project)


def find_engine_regions(
    scope: str,
    credentials: Optional[Credentials],
    should_stop: Callable[[], bool],
) -> Iterator[tuple[str, str]]:
    """Where Cloud Asset Inventory has Agent Engines under `scope`, every page."""
    get = resource_manager(credentials, should_stop, api="Cloud Asset Inventory")
    url = f"{CLOUD_ASSET_API}/{scope}:searchAllResources"
    params: dict[str, Any] = {
        "assetTypes": REASONING_ENGINE_ASSET_TYPE,
        "pageSize": CLOUD_ASSET_PAGE_SIZE,
    }
    while True:
        page = get(url, params) or {}
        for hit in page.get("results") or []:
            located = engine_location(hit)
            if located is not None:
                yield located
        token = page.get("nextPageToken")
        if not token:
            return
        params["pageToken"] = token


def engine_location(hit: Mapping[str, Any]) -> Optional[tuple[str, str]]:
    """(project, region) of one search hit, from its resource name, or from its
    `project` and `location` when the name is not an Agent Engine's. None for a hit
    that names no region a host can be built from."""
    name = str(hit.get("name") or "").removeprefix(_AIPLATFORM_PREFIX)
    parsed = parse_resource_name(name)
    if parsed is not None:
        project, location, _ = parsed
    else:
        project = str(hit.get("project") or "").removeprefix("projects/")
        location = str(hit.get("location") or "")
    if not project or not _LOCATION.match(location):
        return None
    return project, location


def list_agent_engines(
    settings: VertexSettings,
    credentials: Optional[Credentials],
) -> Iterable[Any]:
    """The Agent Engines in one project and region, as Google's SDK returns them.

    `agentplatform.Client().runtimes`, which google-cloud-aiplatform 2.x ships in place
    of the deprecated `vertexai.Client().agent_engines`. It lists the same
    `reasoningEngines` resources and each item carries the same `api_resource`
    (name, display_name, create_time, update_time), so nothing downstream changes;
    checked live against a project with two deployed engines, where both calls return
    the same two. Credentials are passed explicitly rather than taken from the
    process environment, and every request is given `LIST_TIMEOUT_MS`.
    """
    client = agentplatform.Client(
        project=settings.project_id,
        location=settings.location,
        credentials=credentials,
        http_options={"timeout": LIST_TIMEOUT_MS},
    )
    engines: Iterable[Any] = client.runtimes.list()
    return engines


class VertexAgentEngineConnector:
    """Implements `job_executors.discovery_scan.DiscoverySourceConnector`,
    `ReportsDeniedScopes` and `AcceptsStopCheck`.

    Holds one scan's denied scopes and stop check, which is safe only because a
    connector is built fresh for every scan -- see `DiscoveryConnectorFactory`.
    """

    SENSITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset({SERVICE_ACCOUNT_KEY_FIELD})
    REPORTS: ClassVar[frozenset[RecordClass]] = frozenset({RecordClass.AGENT})

    def __init__(
        self,
        lister: AgentEngineLister = list_agent_engines,
        audit_reader: EntryReader = read_entries,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        project_lister: ProjectLister = list_projects_under,
        project_resolver: ProjectResolver = resolve_project_id,
        region_finder: Optional[RegionFinder] = None,
        locations: Optional[Sequence[str]] = None,
    ) -> None:
        self._lister = lister
        self._audit_reader = audit_reader
        self._clock = clock
        self._project_lister = project_lister
        self._project_resolver = project_resolver
        # Looked up when the connector is built, not when the module is, so a test can
        # stand in for the search without passing it to every connector.
        self._region_finder = region_finder or find_engine_regions
        # Where every project is listed when the source names no region. Read here for
        # the same reason.
        self._locations = tuple(
            AGENT_ENGINE_LOCATIONS if locations is None else locations
        )
        self._denied: list[DeniedScope] = []
        self._should_stop: Callable[[], bool] = lambda: False

    def denied_scopes(self) -> Sequence[DeniedScope]:
        """The listed projects and regions the scan was refused, and continued past."""
        return tuple(self._denied)

    def stop_when(self, should_stop: Callable[[], bool]) -> None:
        """Asked before the roster, before every Resource Manager call and listing, and
        after every engine."""
        self._should_stop = should_stop

    def _resolved(
        self,
        scope: ProjectScope,
        credentials: Optional[Credentials],
    ) -> ProjectScope:
        """The scope with each project named by number as its ID, when a parent or an
        exclusion could otherwise meet it under another spelling."""
        if not (scope.parents or scope.exclude_project_ids):
            return scope
        resolved = (
            self._project_resolver(project, credentials, self._should_stop)
            for project in scope.project_ids
        )
        return replace(scope, project_ids=tuple(dict.fromkeys(resolved)))

    def _search(
        self,
        scope: str,
        credentials: Optional[Credentials],
        logger: logging.Logger,
    ) -> Optional[list[tuple[str, str]]]:
        """One Cloud Asset Inventory search, or None when Google refused it or did not
        answer. A refused credential and a stop are raised: neither is this search's."""
        try:
            return list(self._region_finder(scope, credentials, self._should_stop))
        except RefreshError as e:
            mark_refused_credential(e)
            raise
        except ResourceManagerError as e:
            if e.status_code == 401:
                raise
            logger.warning(
                "Vertex AI Agent Engine regions under %s not searched: %s. Its projects "
                "are still listed in every documented Agent Engine location, but an "
                "engine in any other region will be missed. Grant the credential "
                "cloudasset.assets.searchAllResources there and enable the Cloud Asset "
                "API in its own project.",
                scope,
                e,
            )
            return None

    def _regions(
        self,
        settings: VertexSourceSettings,
        roster: ProjectRoster,
        credentials: Optional[Credentials],
        logger: logging.Logger,
    ) -> dict[str, tuple[str, ...]]:
        """The regions to list each project of the roster in: the source's, or every
        documented Agent Engine location and wherever Cloud Asset Inventory has its
        engines. See the module docstring."""
        if settings.locations:
            return {project: settings.locations for project in roster.projects}

        found: dict[str, set[str]] = {}
        # Scopes whose search was refused, did not answer, or could not be placed.
        unsearched: list[str] = []

        for parent in settings.projects.parents:
            hits = self._search(parent, credentials, logger)
            if hits is None:
                unsearched.append(parent)
                continue
            # A hit names its project by number; the roster holds IDs.
            ids: dict[str, str] = {}
            for number, location in hits:
                if number not in ids:
                    try:
                        ids[number] = self._project_resolver(
                            number, credentials, self._should_stop
                        )
                    except ResourceManagerError as e:
                        if e.status_code == 401:
                            raise
                        logger.warning(
                            "Vertex AI Agent Engine regions under %s not placed: "
                            "project %s, which holds one, could not be named: %s. Its "
                            "projects are still listed in every documented Agent "
                            "Engine location.",
                            parent,
                            number,
                            e,
                        )
                        unsearched.append(parent)
                        break
                found.setdefault(ids[number], set()).add(location)

        for project, listed in roster.projects.items():
            if listed:
                continue
            hits = self._search(f"projects/{project}", credentials, logger)
            if hits is None:
                unsearched.append(f"projects/{project}")
                continue
            # The search was of this project alone, whichever spelling its hits use.
            found.setdefault(project, set()).update(location for _, location in hits)

        documented = set(self._locations)
        regions = {
            project: tuple(sorted(documented | found.get(project, set())))
            for project in roster.projects
        }
        # What the searches found, so the log never credits Cloud Asset Inventory with a
        # region it did not report, and what they added to the documented locations.
        holding = {
            project: tuple(sorted(found[project]))
            for project in roster.projects
            if found.get(project)
        }
        extra = sorted(
            {location for held in holding.values() for location in held} - documented
        )
        logger.info(
            "Vertex AI Agent Engine regions: listing %s project(s) in every documented "
            "Agent Engine location (%s)%s. Cloud Asset Inventory %s%s",
            len(regions),
            len(documented),
            (
                f" and {len(extra)} more it found an engine in ({', '.join(extra)})"
                if extra
                else ""
            ),
            (
                f"found engines in {len(holding)} of them"
                if holding
                else "found no engine in any of them"
            ),
            named([f"{p}/{','.join(r)}" for p, r in holding.items()]),
        )
        if unsearched:
            logger.info(
                "Vertex AI Agent Engine regions not searched under %s scope(s)%s; "
                "listed in the documented locations only",
                len(unsearched),
                named(unsearched),
            )
        return regions

    def scan(
        self,
        config: DiscoverySourceConfigSpec,
        lookback_hours: int,
        credentials: Mapping[str, Optional[str]],
        source_fields: Mapping[str, str],
        logger: logging.Logger,
    ) -> Iterator[Sequence[DiscoveredAgentRecord]]:
        """Every Agent Engine in the source's projects and regions, in batches.

        `lookback_hours` is not applied to the listing. The list API is an inventory, not a log: an
        engine deployed a year ago and never updated is still deployed, and filtering
        on `update_time` would make it vanish from every scan after the first.
        """
        settings = settings_from(source_fields)
        google_credentials = credentials_from(credentials, logger)

        stopped = self._should_stop()
        roster = ProjectRoster()
        try:
            if not stopped:
                roster = project_roster(
                    self._resolved(settings.projects, google_credentials),
                    lambda parent: self._project_lister(
                        parent,
                        settings.projects.exclude_folder_ids,
                        google_credentials,
                        self._should_stop,
                    ),
                )
        except WalkStopped:
            stopped = True
            roster = ProjectRoster()
        except RefreshError as e:
            mark_refused_credential(e)
            raise
        projects = roster.projects
        parents = settings.projects.parents

        logger.info(
            "Vertex AI Agent Engine scan starting against %s project(s)%s%s%s, "
            "location(s) %s, using %s",
            len(projects),
            named(list(projects)),
            f", {len(roster.enumerated)} under {', '.join(parents)}" if parents else "",
            (
                f", {settings.projects.describe()} ({len(roster.excluded)} "
                f"project(s) left out{named(roster.excluded)})"
                if settings.projects.describe()
                else ""
            ),
            ", ".join(settings.locations)
            or (
                "every documented Agent Engine location, and any Cloud Asset "
                "Inventory finds"
            ),
            (
                "the source's service account key"
                if google_credentials is not None
                else "Application Default Credentials"
            ),
        )
        if not projects and not stopped:
            logger.warning(
                "Vertex AI Agent Engine scan found no active project under %s%s. "
                "Nothing can be read, so this is the parent, or the credential's view "
                "of it, and not an organization without agents.",
                ", ".join(parents) or "its scope",
                (
                    f" once {len(roster.excluded)} excluded project(s) are left out"
                    if roster.excluded
                    else ""
                ),
            )

        regions: dict[str, tuple[str, ...]] = {}
        if not stopped:
            try:
                regions = self._regions(settings, roster, google_credentials, logger)
            except WalkStopped:
                stopped = True

        # Whether the regions are the scan's own choice rather than the source's.
        swept = not settings.locations
        batch: list[DiscoveredAgentRecord] = []
        without_api: list[str] = []
        listings = 0

        for project, listed in projects.items():
            # Asked at every project, not only before a listing: a project with no
            # region to list asks nothing else.
            if stopped or self._should_stop():
                stopped = True
                break
            api_off = False
            read = 0
            key_project = project
            if project.isdigit() and regions.get(project):
                try:
                    key_project = self._project_resolver(
                        project, google_credentials, self._should_stop
                    )
                except WalkStopped:
                    stopped = True
                    break
                except ResourceManagerError as e:
                    if e.status_code == 401:
                        raise
                    logger.warning(
                        "projects/%s: project ID not found (%s); its agents' traces "
                        "may not be matched to them",
                        project,
                        e,
                    )
            for location in regions.get(project, ()):
                if self._should_stop():
                    stopped = True
                    break
                target = VertexSettings(
                    project_id=project,
                    location=location,
                    read_audit_logs=settings.read_audit_logs,
                )
                count = skipped = 0
                try:
                    for engine in with_vendor_status(
                        self._lister,
                        target,
                        google_credentials,
                    ):
                        count += 1
                        record = record_for(engine, target, logger, key_project)
                        if record is None:
                            skipped += 1
                        else:
                            batch.append(record)
                        if len(batch) >= BATCH_SIZE:
                            yield batch
                            batch = []
                        if self._should_stop():
                            stopped = True
                            break
                except genai_errors.APIError as e:
                    if e.code == 401 or (not listed and (e.code == 403 or not swept)):
                        # A named project is the source's own choice, and a refused
                        # credential is not one project's problem: either ends the
                        # scan. So does any failure of a named project in a region the
                        # source named; in one the scan chose itself, only a refusal.
                        raise
                    if api_not_enabled(e):
                        # No Vertex AI API, so no engine can be deployed there, in this
                        # region or any other.
                        without_api.append(project)
                        api_off = True
                        break
                    reason = DENIED_PERMISSION if e.code == 403 else DENIED_UNREACHABLE
                    scope = f"projects/{project}/locations/{location}"
                    self._denied.append(DeniedScope(scope, reason))
                    logger.warning(
                        "%s: not read (%s): %s %s",
                        scope,
                        reason,
                        e.code,
                        e.message,
                    )
                    continue
                except httpx.TransportError as e:
                    # A regional endpoint that timed out or could not be reached. The
                    # SDK raises httpx's own error for it, not an `APIError`.
                    if not listed and not swept:
                        raise
                    scope = f"projects/{project}/locations/{location}"
                    self._denied.append(DeniedScope(scope, DENIED_UNREACHABLE))
                    logger.warning(
                        "%s: not read (%s): %s",
                        scope,
                        DENIED_UNREACHABLE,
                        type(e).__name__,
                    )
                    continue
                read += 1
                listings += 1
                logger.info(
                    "Vertex AI Agent Engine scan listed %s engine(s) in %s/%s, %s "
                    "skipped",
                    count,
                    project,
                    location,
                    skipped,
                )
                if stopped:
                    break
            if stopped:
                break

            # Unlike the listing, the audit log is a log: the lookback applies. Not
            # read for a project with no Vertex AI API, where no model can have been
            # called, nor for one refused in every region, which would be refused this.
            if settings.read_audit_logs and read and not api_off:
                batch.extend(
                    audit_records(
                        self._audit_reader,
                        project,
                        google_credentials,
                        lookback_hours,
                        self._clock(),
                        VENDOR,
                        logger,
                    )
                )
                while len(batch) >= BATCH_SIZE:
                    yield batch[:BATCH_SIZE]
                    batch = batch[BATCH_SIZE:]

        if batch:
            yield batch

        if stopped:
            logger.info("Vertex AI Agent Engine scan stopped early on request")
        if parents:
            logger.info(
                "Vertex AI Agent Engine scope: %s project(s) under %s; %s without the "
                "Vertex AI API%s; %s project region(s) refused%s",
                len(roster.enumerated),
                ", ".join(parents),
                len(without_api),
                named(without_api),
                len(self._denied),
                named([denied.scope for denied in self._denied]),
            )
        # Asked once more: a stop that came during the last listing, refused, is seen by
        # no other check, and a stopped scan was not refused everywhere.
        stopped = stopped or self._should_stop()
        if self._denied and not listings and not stopped:
            # Refused everywhere it could have read. Not an organization without
            # agents: the credential has no view of the scope it was given.
            raise VertexScanError(
                f"Vertex AI Agent Engine scan was refused every listing it made "
                f"({len(self._denied)}{named([d.scope for d in self._denied])}). "
                f"Check the credential's roles/aiplatform.viewer on the organization "
                f"or folder.",
                status_code=(
                    403
                    if all(d.reason == DENIED_PERMISSION for d in self._denied)
                    else None
                ),
            )


def api_not_enabled(e: genai_errors.APIError) -> bool:
    """Whether Google refused the call because the project has no Vertex AI API.

    The SDK keeps the answer's JSON on `details`; Google names the reason in the
    error's own `details` list, as `SERVICE_DISABLED`.
    """
    if e.code != 403 or not isinstance(e.details, dict):
        return False
    error = e.details.get("error")
    entries = (error if isinstance(error, dict) else e.details).get("details")
    return isinstance(entries, list) and any(
        isinstance(entry, dict) and entry.get("reason") in API_NOT_ENABLED_REASONS
        for entry in entries
    )


def with_vendor_status(
    lister: AgentEngineLister,
    settings: VertexSettings,
    credentials: Optional[Credentials],
) -> Iterator[Any]:
    """The lister's engines, with a failure's status where `failure_code` reads it.

    Wraps the call as well as the iteration. Today's `runtimes.list()` is a generator
    and asks Google nothing until it is read, but a lister that fetched its first page
    eagerly would otherwise fail outside the translation. See the module docstring for
    why the exception is annotated rather than replaced.

    A refused credential is 401 whatever the wire said; `discovery.gcp_credentials`
    says which `RefreshError`s count.
    """
    try:
        yield from lister(settings, credentials)
    except genai_errors.APIError as e:
        setattr(e, "status_code", e.code)
        raise
    except RefreshError as e:
        mark_refused_credential(e)
        raise


def settings_from(source_fields: Mapping[str, str]) -> VertexSourceSettings:
    """The projects and regions from the source's non-sensitive fields.

    A project may be named by its number here, as it always could: Vertex AI takes
    either, and a source saved with one keeps scanning. An exclusion is always an ID.
    A location that is not a region's name is refused before anything is asked.
    """
    projects = project_scope_from(
        source_fields,
        source="Vertex AI source",
        project_ids_fields=(PROJECT_ID_FIELD, PROJECT_IDS_FIELD),
        allow_project_numbers=True,
    )
    locations = parse_group_names(source_fields.get(LOCATION_FIELD))
    not_regions = [name for name in locations if not _LOCATION.match(name)]
    if not_regions:
        raise DiscoveryConfigurationError(
            f"Vertex AI source '{LOCATION_FIELD}' takes region names such as "
            f"{DEFAULT_LOCATION}, comma-separated; not {', '.join(map(repr, not_regions))}",
        )
    read_audit_logs = (source_fields.get(READ_AUDIT_LOGS_FIELD) or "").strip().lower()
    return VertexSourceSettings(
        projects=projects,
        locations=locations,
        read_audit_logs=read_audit_logs in {"true", "1", "yes"},
    )


def credentials_from(
    credentials: Mapping[str, Optional[str]],
    logger: logging.Logger,
) -> Optional[Credentials]:
    """The source's service account, or None to use Application Default Credentials.

    None is returned only when the engine has opted in to ADC; a keyless source on an
    engine that has not raises instead.
    """
    return service_account_credentials(
        credentials,
        source="Vertex AI source",
        allow_adc_env_var=ALLOW_ADC_ENV_VAR,
        scopes=[CLOUD_PLATFORM_SCOPE],
    )


def parse_resource_name(name: str) -> Optional[tuple[str, str, str]]:
    """(project, location, engine id) from `projects/P/locations/L/reasoningEngines/E`."""
    parts = name.split("/")
    if (
        len(parts) != 6
        or parts[0] != "projects"
        or parts[2] != "locations"
        or parts[4] != "reasoningEngines"
        or not all(p.strip() for p in (parts[1], parts[3], parts[5]))
    ):
        return None
    return parts[1], parts[3], parts[5]


def record_for(
    engine: Any,
    settings: VertexSettings,
    logger: logging.Logger,
    project_id: Optional[str] = None,
) -> Optional[DiscoveredAgentRecord]:
    """One engine's record, or None when the API returned one that cannot be addressed."""
    resource = getattr(engine, "api_resource", None)
    name = getattr(resource, "name", None) or ""
    parsed = parse_resource_name(name)
    if parsed is None:
        logger.warning(
            "Vertex AI returned an Agent Engine with an unrecognised resource name %r; "
            "skipped, because the name is the identity every existing task is mapped by",
            name,
        )
        return None
    _, region, engine_id = parsed

    last_seen: Optional[datetime] = getattr(resource, "update_time", None) or getattr(
        resource,
        "create_time",
        None,
    )
    if last_seen is None:
        logger.warning(
            "%s: Vertex AI reported neither an update nor a create time; skipped, "
            "because last_seen is required and inventing one would date the record to "
            "the scan",
            name,
        )
        return None

    key_project = project_id or settings.project_id
    return DiscoveredAgentRecord(
        # Verbatim, both times: see the module docstring.
        external_id=name,
        name=getattr(resource, "display_name", None) or engine_id,
        last_seen=last_seen,
        runs_on=RunsOn.GCP,
        creation_source=CloudAgentCreationSource(
            vendor=VENDOR,
            # The configured project ID rather than the number in `name`: it is what the
            # customer typed and recognises, and what the deprecated GCP creation source
            # has always put in the same place.
            address=SourceAddress(
                instance=settings.project_id,
                scope=region,
                resource_id=engine_id,
            ),
            observations=AgentObservations(
                service_names=[
                    name,
                    agent_engine_key(key_project, region, engine_id),
                ],
            ),
            # Agent Runtime sends the agent's traces to Cloud Trace
            trace_source=cloud_trace_source(
                key_project,
                agent_engine_key(key_project, region, engine_id),
            ),
        ),
    )
