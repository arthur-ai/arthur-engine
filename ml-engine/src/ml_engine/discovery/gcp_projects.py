"""Which GCP projects a source reads: the ones it names, or the ones under a parent.

Shared by every connector that reads Google project by project -- Compute Engine, Cloud
Run and GKE, Vertex AI Agent Engine -- so the fields that name a scope, the walk that
turns a parent into projects and the rules for leaving some out are written once.

AN ORGANIZATION OR A FOLDER IS A ROSTER, NOT A LIST SOMEONE KEEPS. A source may name
projects, or a parent whose active projects Resource Manager lists, folders walked -- or
both. A project nobody told the governance team about is in scope the day it is created.
The walk needs `resourcemanager.projects.list` and `resourcemanager.folders.list` on the
parent, both in `roles/browser`, and a token carrying `CLOUD_PLATFORM_READONLY_SCOPE` or
wider.

EXCLUDE WINS. `exclude_project_ids` leaves a project out however it came to be in scope,
named or listed; `exclude_folder_ids` leaves out a folder and everything under it, and
the folder is never walked, so nothing in it is even listed -- nor is a folder the source
names that sits below it. That needs the named folder's ancestry, and a grant on a
folder reaches down, not up, so it is read from the first project found under the
folder (`projects.getAncestry`, which needs only `resourcemanager.projects.get` on that
project, in `roles/browser`). A folder with no project has nothing to read anyway. A
source that names a project and excludes it too reads nothing from it, as a label that
is both included and excluded scans no VM. A project the source names stays named even
when it sits in an excluded folder: the folder exclusion is about what a walk finds.

AN EXCLUSION IS A PROJECT ID. Resource Manager lists projects by ID, so an exclusion
given as a number would match nothing and is refused. A source that may name a project
by its number resolves it to its ID (`project_id_of`) before the roster is built,
whenever the scope has a parent or an exclusion it could collide with.

NAMED AND LISTED ARE KEPT APART. A named project is the source's own choice, and a
connector fails the scan when it is refused one. A listed project is whatever the parent
held that day, and one refusal among a hundred is reported and passed over.
`ProjectRoster.projects` says which each is, so the connector can tell.

THE HTTP IS THE CALLER'S. `projects_under` takes the connector's own GET, so its retries,
its stop check and the exception type its scan already handles apply to the walk too.
`session_getter` is that GET for a connector with no REST client of its own; it raises
`WalkStopped` when the scan's stop check fires before a call.
"""

import re
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Optional,
    Protocol,
)

import requests
from google.auth.exceptions import RefreshError

from discovery.endpoint.scope import parse_group_names
from discovery.gcp_credentials import GCP_PROJECT_ID, mark_refused_credential
from discovery.retry import MAX_ATTEMPTS, RETRY_STATUSES, backoff_seconds
from job_executors.discovery_scan import DiscoveryConfigurationError

RESOURCE_MANAGER_HOST = "https://cloudresourcemanager.googleapis.com"
RESOURCE_MANAGER_API = f"{RESOURCE_MANAGER_HOST}/v3"
# v3 has no ancestry read; v1's returns every ancestor whatever the caller may see.
RESOURCE_MANAGER_V1_API = f"{RESOURCE_MANAGER_HOST}/v1"
# Resource Manager's own maximum.
RESOURCE_MANAGER_PAGE_SIZE = 100
# Resource Manager is outside a product's own scope. Still read-only: a scope narrows
# what a token may do, and IAM says what the account may do at all.
CLOUD_PLATFORM_READONLY_SCOPE = (
    "https://www.googleapis.com/auth/cloud-platform.read-only"
)

# Non-sensitive source fields. At least one of the first three names a scope.
PROJECT_IDS_FIELD = "project_ids"
ORGANIZATION_ID_FIELD = "organization_id"
FOLDER_IDS_FIELD = "folder_ids"
EXCLUDE_PROJECT_IDS_FIELD = "exclude_project_ids"
EXCLUDE_FOLDER_IDS_FIELD = "exclude_folder_ids"

# Google's reasons on the 403 for a project where the API being called is not enabled:
# the first from its older APIs (Compute Engine), the second from the rest. Nothing the
# API serves can exist in such a project, so under a parent it is not a refusal.
API_NOT_ENABLED_REASONS = frozenset({"accessNotConfigured", "SERVICE_DISABLED"})

# Google's reasons on a 403 that is a throttle, not a refusal: retried, as a 429 is.
RATE_LIMIT_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"},
)

# A Resource Manager organization or folder number, as it appears after the prefix.
_RESOURCE_NUMBER = re.compile(r"^[0-9]{1,30}$")


class Getter(Protocol):
    """(url, params) -> the JSON body. A connector's own GET, raising its own error.

    `method="POST"` sends the same call with an empty JSON body, for the one Resource
    Manager read that is not a GET (`projects.getAncestry`).
    """

    def __call__(
        self,
        url: str,
        params: Mapping[str, Any],
        *,
        method: str = "GET",
    ) -> Optional[dict[str, Any]]: ...


@dataclass(frozen=True)
class ProjectScope:
    """The projects a source reads, as its fields name them."""

    project_ids: tuple[str, ...] = ()
    organization_id: Optional[str] = None
    folder_ids: tuple[str, ...] = ()
    exclude_project_ids: tuple[str, ...] = ()
    exclude_folder_ids: tuple[str, ...] = ()

    @property
    def parents(self) -> tuple[str, ...]:
        """The Resource Manager parents whose active projects the scan enumerates. An
        excluded folder is not one, even when the source also names it; a named folder
        below an excluded one is left to `projects_under`, which reads its ancestry."""
        organization = (
            (f"organizations/{self.organization_id}",) if self.organization_id else ()
        )
        return (
            *organization,
            *(
                f"folders/{folder}"
                for folder in self.folder_ids
                if folder not in self.exclude_folder_ids
            ),
        )

    def describe(self) -> str:
        """The exclusions, for a scan's opening log line; empty when there are none."""
        parts = []
        if self.exclude_project_ids:
            parts.append(f"excluding project(s) {', '.join(self.exclude_project_ids)}")
        if self.exclude_folder_ids:
            parts.append(f"excluding folder(s) {', '.join(self.exclude_folder_ids)}")
        return "; ".join(parts)


@dataclass
class ProjectRoster:
    """The projects one scan reads, each once, in the order it reads them."""

    # Project ID -> True when a parent listed it, False when the source named it.
    projects: dict[str, bool] = field(default_factory=dict)
    # Projects in scope that `exclude_project_ids` left out.
    excluded: list[str] = field(default_factory=list)

    @property
    def enumerated(self) -> list[str]:
        return [project for project, listed in self.projects.items() if listed]


def project_scope_from(
    source_fields: Mapping[str, str],
    *,
    source: str,
    project_ids_fields: tuple[str, ...] = (PROJECT_IDS_FIELD,),
    allow_project_numbers: bool = False,
) -> ProjectScope:
    """The scope from a source's non-sensitive fields, or why it cannot be scanned.

    `source` names the source in what is raised, e.g. "Compute Engine source".
    `project_ids_fields` is where named projects are read from, every field given: a
    source that once took a single `project_id` passes both names and keeps working.
    `allow_project_numbers` lets a named project be its number, for a source whose API
    takes either and that has never refused one. Exclusions are always project IDs.
    """
    named: list[str] = []
    for name in project_ids_fields:
        named.extend(parse_group_names(source_fields.get(name)))
    projects = tuple(dict.fromkeys(named))
    organization = (source_fields.get(ORGANIZATION_ID_FIELD) or "").strip() or None
    folders = parse_group_names(source_fields.get(FOLDER_IDS_FIELD))
    exclude_projects = parse_group_names(source_fields.get(EXCLUDE_PROJECT_IDS_FIELD))
    exclude_folders = parse_group_names(source_fields.get(EXCLUDE_FOLDER_IDS_FIELD))

    first = project_ids_fields[0]
    if not projects and not organization and not folders:
        raise DiscoveryConfigurationError(
            f"{source} names nothing to scan: set '{first}', "
            f"'{ORGANIZATION_ID_FIELD}' or '{FOLDER_IDS_FIELD}'. They are source "
            f"fields, not secrets.",
        )
    for field_name, values in (
        (first, projects),
        (EXCLUDE_PROJECT_IDS_FIELD, exclude_projects),
    ):
        bad = [
            p
            for p in values
            if not GCP_PROJECT_ID.match(p)
            and not (
                allow_project_numbers
                and field_name == first
                and _RESOURCE_NUMBER.match(p)
            )
        ]
        if bad:
            raise DiscoveryConfigurationError(
                f"{source}'s '{field_name}' has value(s) that are not GCP project "
                f"IDs: {', '.join(repr(p) for p in bad)}. A project ID is 6 to 30 "
                f"lowercase letters, digits and hyphens, not the project's name or "
                f"number.",
            )
    bad = [
        n
        for n in (*((organization,) if organization else ()), *folders)
        if not _RESOURCE_NUMBER.match(n)
    ]
    if bad:
        raise DiscoveryConfigurationError(
            f"{source}'s '{ORGANIZATION_ID_FIELD}' or '{FOLDER_IDS_FIELD}' has "
            f"value(s) that are not organization or folder numbers: "
            f"{', '.join(repr(n) for n in bad)}. Use the number alone, without an "
            f"organizations/ or folders/ prefix.",
        )
    bad = [n for n in exclude_folders if not _RESOURCE_NUMBER.match(n)]
    if bad:
        raise DiscoveryConfigurationError(
            f"{source}'s '{EXCLUDE_FOLDER_IDS_FIELD}' has value(s) that are not "
            f"folder numbers: {', '.join(repr(n) for n in bad)}. Use the number "
            f"alone, without a folders/ prefix.",
        )
    return ProjectScope(
        project_ids=projects,
        organization_id=organization,
        folder_ids=folders,
        exclude_project_ids=exclude_projects,
        exclude_folder_ids=exclude_folders,
    )


def projects_under(
    get: Getter,
    parent: str,
    exclude_folders: Collection[str] = (),
) -> Iterator[str]:
    """The ID of every active project under `parent`, folders walked depth first.

    `parent` is `organizations/N` or `folders/N`. Resource Manager lists a parent's
    direct children only, so each folder found is walked in turn -- unless its number
    is in `exclude_folders`, which leaves it and everything under it unlisted. A
    project being deleted is left out: nothing in it can be read.

    A folder `parent` below an excluded folder yields nothing. When there are folder
    exclusions, the first project found under it is asked for its ancestry before it is
    yielded, one call; see the module docstring.
    """
    walk = _walk(get, parent, exclude_folders)
    if not (exclude_folders and parent.startswith("folders/")):
        yield from walk
        return
    first = next(walk, None)
    if first is None or _excluded_above(get, first, exclude_folders):
        return
    yield first
    yield from walk


def _excluded_above(
    get: Getter, project: str, exclude_folders: Collection[str]
) -> bool:
    """Whether any folder above a project is excluded."""
    body = get(
        f"{RESOURCE_MANAGER_V1_API}/projects/{project}:getAncestry",
        {},
        method="POST",
    )
    return any(
        str((ancestor.get("resourceId") or {}).get("type")) == "folder"
        and str((ancestor.get("resourceId") or {}).get("id")) in exclude_folders
        for ancestor in (body or {}).get("ancestor") or []
    )


def _walk(get: Getter, parent: str, exclude_folders: Collection[str]) -> Iterator[str]:
    for project in _listed(get, f"{RESOURCE_MANAGER_API}/projects", parent, "projects"):
        if project.get("state") == "ACTIVE" and project.get("projectId"):
            yield str(project["projectId"])
    for folder in _listed(get, f"{RESOURCE_MANAGER_API}/folders", parent, "folders"):
        name = str(folder.get("name") or "")
        if folder.get("state", "ACTIVE") != "ACTIVE" or not name:
            continue
        if name.removeprefix("folders/") in exclude_folders:
            continue
        yield from _walk(get, name, exclude_folders)


def project_id_of(get: Getter, project: str) -> str:
    """A project's ID, given its ID or its number. An ID is returned as given."""
    if not _RESOURCE_NUMBER.match(project):
        return project
    body = get(f"{RESOURCE_MANAGER_API}/projects/{project}", {}) or {}
    project_id = body.get("projectId")
    if not project_id:
        raise ResourceManagerError(
            f"Resource Manager returned no project ID for project number {project}",
        )
    return str(project_id)


def _listed(
    get: Getter, url: str, parent: str, key: str
) -> Iterator[Mapping[str, Any]]:
    """One Resource Manager listing under `parent`, every page."""
    params: dict[str, Any] = {
        "parent": parent,
        "pageSize": RESOURCE_MANAGER_PAGE_SIZE,
    }
    while True:
        page = get(url, params) or {}
        yield from page.get(key) or []
        token = page.get("nextPageToken")
        if not token:
            return
        params["pageToken"] = token


def project_roster(
    scope: ProjectScope,
    under: Callable[[str], Iterable[str]],
) -> ProjectRoster:
    """The projects named, then every active project under each parent, each once.

    `under` lists one parent's projects, folders walked and excluded folders left out:
    a client's `projects_under`. A project named as well as listed stays named.
    """
    excluded = set(scope.exclude_project_ids)
    roster = ProjectRoster()

    def add(project: str, listed: bool) -> None:
        if project in excluded:
            if project not in roster.excluded:
                roster.excluded.append(project)
            return
        roster.projects.setdefault(project, listed)

    for project in scope.project_ids:
        add(project, False)
    for parent in scope.parents:
        for project in under(parent):
            add(project, True)
    return roster


class WalkStopped(Exception):
    """The scan's stop check fired before a Resource Manager call. Not a failure."""


class ResourceManagerError(RuntimeError):
    """A Resource Manager call failed in a way retrying will not fix."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def session_getter(
    session: requests.Session,
    sleep: Callable[[float], None] = time.sleep,
    timeout_seconds: float = 30.0,
    should_stop: Callable[[], bool] = lambda: False,
    api: str = "Resource Manager",
) -> Getter:
    """A GET for `projects_under`, for a connector that has no REST client of its own.

    `api` names the Google API in what is raised, for a connector that reads another
    one (Cloud Asset Inventory) with the same retries.

    Retries what passes, and raises `ResourceManagerError` with the status
    `discovery_scan.failure_code` reads. A token that could not be minted is marked as
    a refused credential and re-raised as google-auth raised it; see `gcp_credentials`.
    Raises `WalkStopped` when `should_stop` is true before a call.
    """

    def get(
        url: str,
        params: Mapping[str, Any],
        *,
        method: str = "GET",
    ) -> Optional[dict[str, Any]]:
        path = resource_manager_path(url)
        last: Optional[str] = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if should_stop():
                raise WalkStopped()
            try:
                if method == "POST":
                    resp = session.post(
                        url, params=params, json={}, timeout=timeout_seconds
                    )
                else:
                    resp = session.get(url, params=params, timeout=timeout_seconds)
            except RefreshError as e:
                mark_refused_credential(e)
                raise
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt == MAX_ATTEMPTS:
                    raise ResourceManagerError(
                        f"{api} {method} {path} unreachable: {exc}",
                    ) from exc
                last = type(exc).__name__
                sleep(backoff_seconds(attempt, None))
                continue

            if resp.status_code == 200:
                try:
                    body: dict[str, Any] = resp.json()
                except ValueError as exc:
                    raise ResourceManagerError(
                        f"{api} {method} {path} answered HTTP 200 with a body "
                        f"that is not JSON",
                    ) from exc
                return body

            rate_limited = resp.status_code == 403 and bool(
                _google_reasons(resp) & RATE_LIMIT_REASONS
            )
            retryable = resp.status_code in RETRY_STATUSES or rate_limited
            if retryable and attempt < MAX_ATTEMPTS:
                sleep(backoff_seconds(attempt, resp.headers.get("Retry-After")))
                last = f"HTTP {resp.status_code}"
                continue

            raise ResourceManagerError(
                f"{api} {method} {path} failed with HTTP {resp.status_code}"
                f"{_google_message(resp)}",
                # A throttle Google sent as 403 still says 429 once retries run out:
                # read as a 403, it would end the scan as permission denied.
                status_code=429 if rate_limited else resp.status_code,
            )

        raise ResourceManagerError(
            f"{api} {method} {path} still failing after {MAX_ATTEMPTS} "
            f"attempts ({last})",
        )

    return get


def resource_manager_path(url: str) -> str:
    """A Resource Manager URL's path, for what an error says: v3's without its
    version, as every listing is; v1's ancestry read with it."""
    if url.startswith(RESOURCE_MANAGER_API):
        return url.removeprefix(RESOURCE_MANAGER_API)
    return url.removeprefix(RESOURCE_MANAGER_HOST)


def _google_reasons(resp: requests.Response) -> set[str]:
    """Google's reasons on an error, from its `errors` and its `details`."""
    try:
        body = resp.json()
    except ValueError:
        return set()
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return set()
    entries = [*(error.get("errors") or []), *(error.get("details") or [])]
    return {
        str(entry["reason"])
        for entry in entries
        if isinstance(entry, dict) and entry.get("reason")
    }


def _google_message(resp: requests.Response) -> str:
    """Google's own reason, e.g. which permission was missing on which parent. Safe to
    carry: the credential travels in a header Google does not echo."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    message = str((error or {}).get("message") or "").strip() if error else ""
    return f": {message[:300]}" if message else ""


def named(items: Collection[str]) -> str:
    """` (a, b, c, ...)` naming the first few, or nothing for none."""
    if not items:
        return ""
    shown = ", ".join(list(items)[:10])
    return f" ({shown}{', ...' if len(items) > 10 else ''})"
