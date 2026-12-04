"""Which projects a Google source reads: the fields, the walk and the exclusions.

Every connector that reads Google project by project shares this, so what is checked
here is checked once: a parent is walked to its active projects, an excluded folder is
never even listed, and an excluded project is left out however it came to be in scope.
"""

from typing import Any, Mapping, Optional

import pytest
import requests
from google.auth.exceptions import RefreshError

from discovery import gcp_projects
from discovery.gcp_projects import (
    RESOURCE_MANAGER_API,
    RESOURCE_MANAGER_V1_API,
    ProjectScope,
    ResourceManagerError,
    WalkStopped,
    project_id_of,
    project_roster,
    project_scope_from,
    projects_under,
    session_getter,
)
from job_executors.discovery_scan import (
    DiscoveryConfigurationError,
    DiscoveryErrorCode,
    failure_code,
)

SOURCE = "Test source"

# An organization with two projects at the top, one being deleted, and a folder holding
# a project and a folder of its own.
TREE: dict[str, dict[str, list[tuple[str, str]]]] = {
    "organizations/1": {
        "projects": [
            ("acme-prod-123", "ACTIVE"),
            ("acme-dev-456", "ACTIVE"),
            ("acme-gone-111", "DELETE_REQUESTED"),
        ],
        "folders": [("folders/555", "ACTIVE"), ("folders/999", "DELETE_REQUESTED")],
    },
    "folders/555": {
        "projects": [("acme-ml-789", "ACTIVE")],
        "folders": [("folders/777", "ACTIVE")],
    },
    "folders/777": {"projects": [("acme-old-000", "ACTIVE")], "folders": []},
}
# Each folder's parent, for the ancestry `projects.getAncestry` answers.
PARENTS = {"folders/555": "organizations/1", "folders/777": "folders/555"}


def ancestry(project: str) -> list[dict[str, Any]]:
    """`getAncestry`'s answer: the project, then every parent up to the organization."""
    parent = next(
        p for p, kids in TREE.items() if any(n == project for n, _ in kids["projects"])
    )
    chain = [{"resourceId": {"type": "project", "id": project}}]
    while parent:
        kind, number = parent.split("/")
        chain.append({"resourceId": {"type": kind.removesuffix("s"), "id": number}})
        parent = PARENTS.get(parent, "")
    return chain


class Tree:
    """Resource Manager's two listings over TREE, one child a page, and what was asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    def get(
        self,
        url: str,
        params: Mapping[str, Any],
        *,
        method: str = "GET",
    ) -> Optional[dict[str, Any]]:
        if method == "POST":
            project = url.removeprefix(f"{RESOURCE_MANAGER_V1_API}/projects/")
            project = project.removesuffix(":getAncestry")
            self.asked.append(("ancestry", project))
            return {"ancestor": ancestry(project)}
        key = url.removeprefix(RESOURCE_MANAGER_API + "/")
        parent = str(params["parent"])
        index = int(params.get("pageToken") or 0)
        if not index:
            self.asked.append((key, parent))
        children = TREE[parent][key]
        body: dict[str, Any] = {key: []}
        if children:
            name, state = children[index]
            body[key] = [
                (
                    {"projectId": name, "state": state}
                    if key == "projects"
                    else {"name": name, "state": state}
                ),
            ]
        if index + 1 < len(children):
            body["nextPageToken"] = str(index + 1)
        return body


def test_a_parent_is_walked_to_every_active_project_across_pages_and_folders() -> None:
    tree = Tree()
    assert list(projects_under(tree.get, "organizations/1")) == [
        "acme-prod-123",
        "acme-dev-456",
        "acme-ml-789",
        "acme-old-000",
    ]
    assert ("projects", "folders/999") not in tree.asked, "a folder being deleted"


def test_an_excluded_folder_is_never_listed_nor_anything_under_it() -> None:
    tree = Tree()
    assert list(projects_under(tree.get, "organizations/1", ("555",))) == [
        "acme-prod-123",
        "acme-dev-456",
    ]
    assert {parent for _, parent in tree.asked} == {"organizations/1"}

    assert list(projects_under(Tree().get, "organizations/1", ("777",))) == [
        "acme-prod-123",
        "acme-dev-456",
        "acme-ml-789",
    ]


def test_the_roster_keeps_named_and_listed_apart_and_exclude_wins_over_both() -> None:
    scope = project_scope_from(
        {
            "project_ids": "acme-dev-456, acme-solo-222, acme-skip-333",
            "organization_id": "1",
            "exclude_project_ids": "acme-old-000, acme-skip-333, acme-nowhere-444",
        },
        source=SOURCE,
    )
    roster = project_roster(
        scope,
        lambda parent: projects_under(Tree().get, parent, scope.exclude_folder_ids),
    )

    # Named first and still named when a parent lists it too; each project once.
    assert roster.projects == {
        "acme-dev-456": False,
        "acme-solo-222": False,
        "acme-prod-123": True,
        "acme-ml-789": True,
    }
    assert roster.enumerated == ["acme-prod-123", "acme-ml-789"]
    # Only what was in scope and left out: an exclusion that matched nothing is not one.
    assert roster.excluded == ["acme-skip-333", "acme-old-000"]


def test_a_folder_both_named_and_excluded_is_not_a_parent() -> None:
    scope = project_scope_from(
        {"folder_ids": "555, 777", "exclude_folder_ids": "777"},
        source=SOURCE,
    )
    assert scope.parents == ("folders/555",)
    roster = project_roster(
        scope,
        lambda parent: projects_under(Tree().get, parent, scope.exclude_folder_ids),
    )
    assert list(roster.projects) == ["acme-ml-789"]


def test_a_named_folder_below_an_excluded_one_is_not_walked() -> None:
    """Its ancestry comes from the first project under it, which needs no grant above
    the folder, and is read only when there are folder exclusions."""
    scope = project_scope_from(
        {
            "folder_ids": "777",
            "project_ids": "acme-solo-222",
            "exclude_folder_ids": "555",
        },
        source=SOURCE,
    )
    tree = Tree()
    roster = project_roster(
        scope,
        lambda parent: projects_under(tree.get, parent, scope.exclude_folder_ids),
    )
    # A project the source names is still read: the folder exclusion is the walk's.
    assert roster.projects == {"acme-solo-222": False}
    assert tree.asked == [("projects", "folders/777"), ("ancestry", "acme-old-000")]

    # An unrelated exclusion: one ancestry read, and no folder above 777 is asked for.
    tree = Tree()
    assert list(projects_under(tree.get, "folders/555", ("999",))) == [
        "acme-ml-789",
        "acme-old-000",
    ]
    assert [a for a in tree.asked if a[0] == "ancestry"] == [
        ("ancestry", "acme-ml-789")
    ]

    tree = Tree()
    assert list(projects_under(tree.get, "folders/777")) == ["acme-old-000"]
    assert all(kind != "ancestry" for kind, _ in tree.asked), "no exclusions, no reads"

    # A folder with no project has nothing to read, so nothing to check.
    asked: list[str] = []

    def empty(
        url: str, params: Mapping[str, Any], *, method: str = "GET"
    ) -> Optional[dict[str, Any]]:
        asked.append(method)
        return {}

    assert list(projects_under(empty, "folders/888", ("999",))) == []
    assert asked == ["GET", "GET"]


def test_scope_fields_are_trimmed_and_several_fields_may_name_projects() -> None:
    scope = project_scope_from(
        {
            "project_id": " acme-prod-123 ",
            "project_ids": "acme-dev-456, acme-prod-123",
            "organization_id": " 1 ",
            "folder_ids": "555, 777",
        },
        source=SOURCE,
        project_ids_fields=("project_id", "project_ids"),
    )
    assert scope == ProjectScope(
        project_ids=("acme-prod-123", "acme-dev-456"),
        organization_id="1",
        folder_ids=("555", "777"),
    )
    assert scope.parents == ("organizations/1", "folders/555", "folders/777")
    assert scope.describe() == ""
    assert (
        project_scope_from(
            {"organization_id": "1", "exclude_folder_ids": "555"},
            source=SOURCE,
        ).describe()
        == "excluding folder(s) 555"
    )


@pytest.mark.parametrize(
    "fields, match",
    [
        ({}, "names nothing to scan: set 'project_ids'"),
        ({"exclude_project_ids": "acme-prod-123"}, "names nothing to scan"),
        ({"project_ids": "My Project"}, "'project_ids' has value.*'My Project'"),
        ({"project_ids": "123456789012"}, "not GCP project IDs"),
        ({"organization_id": "organizations/1"}, "organization or folder numbers"),
        ({"folder_ids": "555, prod"}, "'prod'"),
        (
            {"organization_id": "1", "exclude_project_ids": "Bad One"},
            "'exclude_project_ids' has value.*'Bad One'",
        ),
        (
            {"organization_id": "1", "exclude_folder_ids": "folders/555"},
            "'exclude_folder_ids' has value.*not folder numbers",
        ),
    ],
)
def test_a_scope_that_cannot_be_read_fails_as_not_configured(
    fields: dict[str, str],
    match: str,
) -> None:
    with pytest.raises(DiscoveryConfigurationError, match=match) as exc:
        project_scope_from(fields, source=SOURCE)
    assert str(exc.value).startswith(SOURCE)
    assert failure_code(exc.value) is DiscoveryErrorCode.NOT_CONFIGURED


def test_a_project_number_names_a_project_only_where_the_source_allows_it() -> None:
    scope = project_scope_from(
        {"project_id": "123456789012"},
        source=SOURCE,
        project_ids_fields=("project_id",),
        allow_project_numbers=True,
    )
    assert scope.project_ids == ("123456789012",)
    # A walk lists projects by ID, so an exclusion by number could match nothing.
    with pytest.raises(DiscoveryConfigurationError, match="'exclude_project_ids'"):
        project_scope_from(
            {"organization_id": "1", "exclude_project_ids": "123456789012"},
            source=SOURCE,
            project_ids_fields=("project_id",),
            allow_project_numbers=True,
        )
    with pytest.raises(DiscoveryConfigurationError, match="'project_id' has value"):
        project_scope_from(
            {"project_id": "Not Valid"},
            source=SOURCE,
            project_ids_fields=("project_id",),
            allow_project_numbers=True,
        )


def test_a_project_number_is_resolved_to_its_id_and_an_id_is_left_alone() -> None:
    asked: list[str] = []

    def get(url: str, params: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        asked.append(url)
        return {"projectId": "acme-prod-123", "projectNumber": "123456789012"}

    assert project_id_of(get, "123456789012") == "acme-prod-123"
    assert project_id_of(get, "acme-dev-456") == "acme-dev-456"
    assert asked == [f"{RESOURCE_MANAGER_API}/projects/123456789012"]

    with pytest.raises(ResourceManagerError, match="no project ID"):
        project_id_of(lambda url, params: {}, "123456789012")


# --- session_getter: the GET for a connector with no REST client ------------------------


class Response:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code = status
        self._body = body
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        if self._body is None:
            raise ValueError("no body")
        return self._body


class Session:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls = 0

    def post(self, url: str, params: Any, json: Any, timeout: float) -> Any:
        self.posted = (url, json)
        return self.get(url, params, timeout)

    def get(self, url: str, params: Any, timeout: float) -> Any:
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def getter(session: Session) -> gcp_projects.Getter:
    return session_getter(session, sleep=lambda _: None)  # type: ignore[arg-type]


URL = f"{RESOURCE_MANAGER_API}/projects"


def test_the_getter_retries_what_passes_and_returns_the_body() -> None:
    session = Session(
        Response(503),
        requests.ConnectionError("reset"),
        Response(200, {"projects": []}),
    )
    assert getter(session)(URL, {"parent": "organizations/1"}) == {"projects": []}
    assert session.calls == 3


def test_a_refused_listing_carries_the_status_and_googles_reason() -> None:
    session = Session(
        Response(
            403,
            {"error": {"message": "Permission 'resourcemanager.projects.list' denied"}},
        ),
    )
    with pytest.raises(
        ResourceManagerError, match="resourcemanager.projects.list"
    ) as e:
        getter(session)(URL, {})
    assert "Resource Manager GET /projects failed with HTTP 403" in str(e.value)
    assert failure_code(e.value) is DiscoveryErrorCode.PERMISSION_DENIED
    assert session.calls == 1, "a refusal is not retried"


THROTTLED = {
    "error": {
        "code": 403,
        "message": "Quota exceeded",
        "errors": [{"reason": "rateLimitExceeded"}],
    },
}


def test_a_throttle_sent_as_403_is_retried_and_ends_as_a_rate_limit() -> None:
    session = Session(Response(403, THROTTLED), Response(200, {"projects": []}))
    assert getter(session)(URL, {}) == {"projects": []}
    assert session.calls == 2

    session = Session(*[Response(403, THROTTLED)] * gcp_projects.MAX_ATTEMPTS)
    with pytest.raises(ResourceManagerError) as e:
        getter(session)(URL, {})
    assert e.value.status_code == 429
    assert failure_code(e.value) is DiscoveryErrorCode.PROVIDER_ERROR
    assert session.calls == gcp_projects.MAX_ATTEMPTS


def test_a_listing_that_never_answers_is_the_providers_error() -> None:
    session = Session(*[Response(503)] * gcp_projects.MAX_ATTEMPTS)
    with pytest.raises(ResourceManagerError) as e:
        getter(session)(URL, {})
    assert failure_code(e.value) is DiscoveryErrorCode.PROVIDER_ERROR
    assert session.calls == gcp_projects.MAX_ATTEMPTS


def test_a_key_google_refuses_is_an_authentication_failure() -> None:
    error = RefreshError("invalid_grant", {"error": "invalid_grant"}, retryable=False)
    with pytest.raises(RefreshError) as e:
        getter(Session(error))(URL, {})
    assert e.value is error
    assert failure_code(e.value) is DiscoveryErrorCode.AUTHENTICATION_FAILED


def test_a_stop_check_ends_the_walk_before_the_next_call() -> None:
    session = Session(Response(200, {"projects": []}))
    stop = [False]
    get = session_getter(
        session,  # type: ignore[arg-type]
        sleep=lambda _: None,
        should_stop=lambda: stop[0],
    )
    assert get(URL, {}) == {"projects": []}
    stop[0] = True
    with pytest.raises(WalkStopped):
        get(URL, {})
    assert session.calls == 1


def test_the_ancestry_read_is_a_post_with_an_empty_body() -> None:
    session = Session(Response(403, {"error": {"message": "denied"}}))
    url = f"{RESOURCE_MANAGER_V1_API}/projects/acme-prod-123:getAncestry"
    with pytest.raises(ResourceManagerError) as e:
        getter(session)(url, {}, method="POST")
    assert session.posted == (url, {})
    assert "Resource Manager POST /v1/projects/acme-prod-123:getAncestry failed" in str(
        e.value
    )
