"""Pulling a catalog from ai-detection-spec's channel, and every way a pull can end.

A pull that fails must leave the engine matching with a catalog it already trusted, and say
which step failed. Each refusal below is one test: it serves a site that is right in every
way but one, and asserts the one word the scan's outcome will carry.

The site is `pytest-httpx`'s, the key is a throwaway made here, and the floor is the one
this engine ships with unless a test needs a floor with a sequence of its own.
"""

import hashlib
import json
import logging
import pathlib
import re
import time
from typing import Any, Callable, Iterator, Optional

import httpx
import pytest
from arthur_client.api_bindings import DiscoverySourceConfigSpec
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pytest_httpx import HTTPXMock, IteratorStream

from discovery import catalog as catalog_module
from discovery import catalog_channel as channel
from discovery import standalone_connectors
from discovery.catalog import CHANNEL_NOT_NEWER, Matcher
from discovery.endpoint.local.connector import INVENTORY_FILE, LocalConnector
from discovery.endpoint.local.machine import MACHINE_FILE
from job_executors.discovery_scan import (
    CATALOG_FROM_CHANNEL,
    CATALOG_FROM_CONFIG,
    CATALOG_SHIPPED,
    DiscoveryConfigurationError,
    ReportsCatalog,
)
from tests.fakes.catalog import agent, document

URL = "https://channel.test"
LOG = logging.getLogger("catalog-channel-test")
FLOOR = catalog_module._FLOOR.read_bytes()
# The format this engine's matcher reads, as the channel names it.
MINOR = json.loads(FLOOR)["format"].rpartition("/")[2]
COMMIT = "c" * 40
# An agent no shipped catalog has, so a finding of it can only come from the channel.
NEW_AGENT = agent("zzz-new", "Zzz New", "Coding agent", npm=["@zzz/new-agent"])
KNOWN_AGENT = agent("codex-cli", "Codex CLI", "Coding agent", npm=["@openai/codex"])


def catalog(sequence: Optional[str] = "5000", *agents: Any, **over: Any) -> bytes:
    """A catalog document as the channel serves one: `source` names where it came from."""
    doc = json.loads(document(*(agents or (NEW_AGENT,))))
    doc["source"] = {"commit": COMMIT}
    if sequence is not None:
        doc["source"]["sequence"] = sequence
    doc.update(over)
    return json.dumps(doc).encode()


def index(
    served: bytes,
    sequence: str = "5000",
    current: str = MINOR,
) -> dict[str, Any]:
    return {
        "version": 1,
        "current": current,
        "sequence": sequence,
        "formats": {MINOR: {"sha256": hashlib.sha256(served).hexdigest()}},
    }


class Site:
    """The channel as a consumer sees it: three files, the index signed by `key`."""

    def __init__(self, httpx_mock: HTTPXMock, key: Ed25519PrivateKey) -> None:
        self._mock = httpx_mock
        self._key = key

    def serve(
        self,
        served: Optional[bytes] = None,
        *,
        index_doc: Any = None,
        index_bytes: Optional[bytes] = None,
        signature: Optional[bytes] = None,
        signed_by: Optional[Ed25519PrivateKey] = None,
        catalog_status: int = 200,
        with_catalog: bool = True,
        **index_fields: str,
    ) -> bytes:
        """Answer one pull. Returns the catalog bytes served."""
        served = catalog() if served is None else served
        if index_bytes is None:
            doc = index(served, **index_fields) if index_doc is None else index_doc
            index_bytes = json.dumps(doc).encode()
        if signature is None:
            signature = (signed_by or self._key).sign(index_bytes)
        self._mock.add_response(url=f"{URL}/catalog/index.json", content=index_bytes)
        self._mock.add_response(url=f"{URL}/catalog/index.json.sig", content=signature)
        if with_catalog:
            self._mock.add_response(
                url=f"{URL}/{MINOR}/catalog.json",
                content=served,
                status_code=catalog_status,
            )
        return served

    def requests(self) -> list[str]:
        return [str(r.url) for r in self._mock.get_requests()]


class Clock:
    """`time.monotonic`, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def key(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Ed25519PrivateKey:
    """A throwaway key, its public half where the vendored one would be."""
    private = Ed25519PrivateKey.generate()
    path = tmp_path / "channel-public-key.pem"
    path.write_bytes(
        private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ),
    )
    monkeypatch.setattr(channel, "PUBLIC_KEY", path)
    return private


@pytest.fixture
def site(
    httpx_mock: HTTPXMock,
    key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Site]:
    monkeypatch.setenv(channel.URL_ENV_VAR, URL)
    channel.forget()
    yield Site(httpx_mock, key)
    channel.forget()


def pull(clock: Callable[[], float] = time.monotonic) -> channel.Pull:
    """The real clock unless a test moves time: it is the one `Matcher.from_source` pulls
    with, so a pull a scan made is still held when a test asks for it here."""
    return channel.latest(MINOR, catalog_module._checked_sequence, LOG, clock=clock)


def finds_new_agent(matcher: Matcher) -> bool:
    rows = [
        {
            "kind": "npm",
            "id": "@zzz/new-agent",
            "ver": "1.0.0",
            "loc": "",
            "extra": "",
            "perms": "",
        },
    ]
    return [f.agent_id for f in matcher.match(rows).findings] == ["zzz-new"]


# --- Every scan that matches says which catalog it matched with ---------------------------

SRC = pathlib.Path(catalog_module.__file__).resolve().parents[1]


def test_every_connector_that_matches_with_the_catalog_reports_it() -> None:
    """A connector that built its matcher itself would match the same and report nothing,
    so the outcome would say `catalog: null` for a scan that used one. `load_matcher` is
    the one place a connector gets a matcher; this fails a second."""
    callers = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "Matcher.from_source(" in path.read_text() and "_vendor" not in path.parts
    )
    assert callers == ["discovery/catalog.py"]

    reporting = {
        vendor
        for vendor, factory in standalone_connectors().items()
        if isinstance(factory(), ReportsCatalog)
    }
    assert reporting == {
        "jamf_pro",
        "local",
        "gcp_compute_engine",
        "aws_ec2",
        "aws_containers",
        "gcp_containers",
    }


def local_scan(
    tmp_path: pathlib.Path,
    query: str = "",
    connector: Optional[LocalConnector] = None,
) -> tuple[list[str], LocalConnector]:
    """One machine with the new agent's npm package on it, scanned by the `local` source."""
    out = tmp_path / "local-scan"
    out.mkdir()
    rows = [
        {
            "kind": "npm",
            "id": "@zzz/new-agent",
            "ver": "1.0.0",
            "loc": "",
            "extra": "",
            "perms": "",
        },
        {
            "kind": "scan",
            "id": "npm",
            "ver": "1790100381",
            "loc": "",
            "extra": "ok",
            "perms": "",
        },
    ]
    (out / INVENTORY_FILE).write_text(json.dumps(rows))
    (out / MACHINE_FILE).write_text(
        json.dumps({"device_id": "D-1", "hostname": "host", "platform": "darwin"}),
    )
    config = DiscoverySourceConfigSpec(
        discovery_source_id="src",
        name="this-machine",
        vendor="local",
        query=query,
        query_language="none",
        lookback_window_seconds=0,
    )
    connector = connector or LocalConnector()
    batches = connector.scan(config, 0, {}, {"inventory_dir": str(out)}, LOG)
    found = [record.external_id for batch in batches for record in batch]
    return found, connector


def test_a_scan_finds_an_agent_only_the_channels_catalog_names(
    site: Site,
    tmp_path: pathlib.Path,
) -> None:
    """The whole feature, through a real connector: the machine has not changed and the
    engine has not been upgraded, and the agent is found."""
    site.serve()

    found, connector = local_scan(tmp_path)

    assert "D-1:zzz-new" in found
    used = connector.catalog_in_use()
    assert used is not None
    assert (used.origin, used.channel, used.sequence) == (
        CATALOG_FROM_CHANNEL,
        "ok",
        "5000",
    )


def test_the_same_scan_without_the_channel_finds_nothing_and_says_why(
    site: Site,
    httpx_mock: HTTPXMock,
    tmp_path: pathlib.Path,
) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("no route"))

    found, connector = local_scan(tmp_path)

    assert found == []
    used = connector.catalog_in_use()
    assert used is not None
    assert (used.origin, used.channel) == (CATALOG_SHIPPED, channel.TIMEOUT)


def test_a_scan_that_fails_on_its_configs_catalog_reports_no_catalog(
    site: Site,
    tmp_path: pathlib.Path,
) -> None:
    connector = LocalConnector()
    with pytest.raises(DiscoveryConfigurationError):
        local_scan(tmp_path, query="{}", connector=connector)
    assert connector.catalog_in_use() is None


# --- The states are a closed list, and the operator's page explains each ---------------


def test_every_state_a_pull_can_end_in_is_listed_and_documented() -> None:
    """An outcome carrying a word the operator's page does not explain is a failure
    nobody can act on."""
    source = pathlib.Path(channel.__file__).read_text()
    raised = set(re.findall(r"_Failed\(\s*(?:f\"\{)?([A-Z][A-Z0-9_]*)\b", source))
    returned = set(re.findall(r"Pull\(([A-Z][A-Z0-9_]*)", source))
    by_name = {
        name: getattr(channel, name) for name in raised | returned | {"OK", "FROZEN"}
    }
    assert set(by_name.values()) == channel.STATES

    page = (SRC.parents[1] / "docs" / "standalone-discovery.md").read_text()
    table = page[
        page.index("| `channel` |") : page.index("Every value from `no-key` down")
    ]
    documented = set(re.findall(r"`([a-z0-9-]+)(?::<status>)?`", table))
    assert documented - {"channel", "channel_current"} == channel.STATES | {
        CHANNEL_NOT_NEWER,
    }


# --- Off --------------------------------------------------------------------------------


def test_no_url_asks_nothing_and_matches_with_the_shipped_catalog(
    httpx_mock: HTTPXMock,
    key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(channel.URL_ENV_VAR, raising=False)
    channel.forget()

    matcher = Matcher.from_source()

    assert httpx_mock.get_requests() == []
    used = matcher.catalog_in_use
    assert (used.origin, used.channel) == (CATALOG_SHIPPED, channel.OFF)
    assert used.channel_checked_at is None
    assert matcher.catalog_sha == hashlib.sha256(FLOOR).hexdigest()[:12]


@pytest.mark.parametrize("value", ["", "   "])
def test_a_blank_url_is_no_url(
    value: str,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(channel.URL_ENV_VAR, value)
    channel.forget()
    assert pull().state == channel.OFF
    assert httpx_mock.get_requests() == []


# --- A pull that works ------------------------------------------------------------------


def test_a_pull_returns_the_catalog_the_signed_index_names(site: Site) -> None:
    served = site.serve()

    got = pull()

    assert (got.state, got.catalog, got.sequence) == (channel.OK, served, 5000)
    assert got.current == MINOR
    assert got.at is not None
    assert site.requests() == [
        f"{URL}/catalog/index.json",
        f"{URL}/catalog/index.json.sig",
        f"{URL}/{MINOR}/catalog.json",
    ]


def test_a_trailing_slash_on_the_url_is_not_part_of_it(
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(channel.URL_ENV_VAR, URL + "/")
    site.serve()
    assert pull().state == channel.OK


def test_a_scan_matches_with_the_channels_catalog_when_it_is_newer(site: Site) -> None:
    """What the channel is for: an agent added upstream is found by an engine that was
    built before it existed. The shipped floor predates the channel and carries no
    sequence, so any catalog that has one is newer."""
    served = site.serve()

    matcher = Matcher.from_source()

    assert finds_new_agent(matcher)
    used = matcher.catalog_in_use
    assert used.origin == CATALOG_FROM_CHANNEL
    assert used.channel == channel.OK
    assert (used.commit, used.sequence) == (COMMIT, "5000")
    assert used.format == f"ai-detection-spec/{MINOR}"
    assert used.channel_current == MINOR
    assert used.channel_checked_at is not None
    assert used.sha == matcher.catalog_sha == hashlib.sha256(served).hexdigest()[:12]


def test_the_source_configs_catalog_wins_and_the_channel_is_not_asked(
    site: Site,
) -> None:
    """An operator who typed a catalog into the source config gets that catalog."""
    matcher = Matcher.from_source(catalog_json=document(KNOWN_AGENT))

    assert site.requests() == []
    assert not finds_new_agent(matcher)
    used = matcher.catalog_in_use
    assert (used.origin, used.channel) == (CATALOG_FROM_CONFIG, None)


def test_a_config_catalog_this_engine_refuses_still_fails_the_scan(site: Site) -> None:
    with pytest.raises(DiscoveryConfigurationError):
        Matcher.from_source(catalog_json="{}")


def test_a_pull_sends_nothing_about_the_engine_or_its_scan(
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    site.serve()
    pull()

    for request in httpx_mock.get_requests():
        assert request.method == "GET"
        assert request.content == b""
        assert request.url.query == b""
        assert set(request.headers) == {
            "host",
            "accept",
            "accept-encoding",
            "connection",
            "user-agent",
        }
        assert request.headers["user-agent"] == channel.USER_AGENT


def test_the_url_is_never_logged(
    httpx_mock: HTTPXMock,
    key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It is the operator's, and a URL can carry a credential."""
    monkeypatch.setenv(channel.URL_ENV_VAR, "https://user:hunter2@channel.test")
    channel.forget()
    httpx_mock.add_response(status_code=503)
    with caplog.at_level(logging.DEBUG):
        assert pull().state == "http:503"
    channel.forget()
    assert caplog.text
    assert "hunter2" not in caplog.text
    assert "channel.test" not in caplog.text


# --- The floor is never undercut -------------------------------------------------------


@pytest.fixture
def floor_at(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Ship a floor with a sequence of its own, as every release after the channel does."""

    def ship(sequence: str) -> bytes:
        shipped = catalog(sequence, KNOWN_AGENT)
        path = tmp_path / "floor.json"
        path.write_bytes(shipped)
        monkeypatch.setattr(catalog_module, "_FLOOR", path)
        return shipped

    return ship


@pytest.mark.parametrize("channel_sequence", ["4999", "5000"])
def test_a_channel_catalog_no_newer_than_the_shipped_one_does_not_run(
    channel_sequence: str,
    site: Site,
    floor_at: Any,
) -> None:
    """After an upgrade the shipped catalog can be the newer of the two, and on the day of
    a release they are the same commit. Neither is a failed pull, and neither is `ok`
    with nothing to explain why the shipped one ran."""
    shipped = floor_at("5000")
    site.serve(catalog(channel_sequence))

    matcher = Matcher.from_source()

    assert not finds_new_agent(matcher)
    used = matcher.catalog_in_use
    assert (used.origin, used.channel) == (CATALOG_SHIPPED, CHANNEL_NOT_NEWER)
    assert used.sequence == "5000"
    assert used.sha == hashlib.sha256(shipped).hexdigest()[:12]


def test_a_channel_catalog_one_commit_newer_than_the_shipped_one_runs(
    site: Site,
    floor_at: Any,
) -> None:
    floor_at("5000")
    site.serve(catalog("5001"))

    matcher = Matcher.from_source()

    assert finds_new_agent(matcher)
    assert matcher.catalog_in_use.origin == CATALOG_FROM_CHANNEL


def test_a_channel_catalog_with_no_sequence_never_replaces_the_floor(
    site: Site,
) -> None:
    """One without a sequence cannot be put in order, so it is not newer than anything."""
    site.serve(catalog(None))

    matcher = Matcher.from_source()

    assert not finds_new_agent(matcher)
    assert matcher.catalog_in_use.origin == CATALOG_SHIPPED


# --- A format that stopped moving -------------------------------------------------------


def test_a_format_upstream_has_left_still_gets_its_last_catalog_and_says_frozen(
    site: Site,
) -> None:
    """`frozen` is not `ok` and not a failure: the catalog is good, and no newer one is
    coming until the engine reads the format upstream moved to."""
    site.serve(current="9.9")

    matcher = Matcher.from_source()

    assert finds_new_agent(matcher)
    used = matcher.catalog_in_use
    assert (used.origin, used.channel) == (CATALOG_FROM_CHANNEL, channel.FROZEN)
    assert used.channel_current == "9.9"


def test_frozen_is_said_when_the_shipped_catalog_is_the_one_that_ran(
    site: Site,
    floor_at: Any,
) -> None:
    """An engine upgraded to its format's last release ships a catalog as new as the
    channel's last. `not-newer` there would read as nothing to do, on an engine that will
    never be sent another agent."""
    floor_at("5000")
    site.serve(catalog("5000"), current="9.9")

    matcher = Matcher.from_source()

    assert not finds_new_agent(matcher)
    used = matcher.catalog_in_use
    assert (used.origin, used.channel) == (CATALOG_SHIPPED, channel.FROZEN)
    assert used.channel_current == "9.9"


# --- Refusals: the site is right in every way but one ------------------------------------


def refused(state: str, detail_has: str = "") -> None:
    """A scan's pull ended in `state`: the scan matches with the shipped catalog, and its
    outcome carries the state."""
    matcher = Matcher.from_source()

    used = matcher.catalog_in_use
    assert (used.origin, used.channel) == (CATALOG_SHIPPED, state)
    assert used.channel_checked_at is not None
    assert not finds_new_agent(matcher)
    assert matcher.catalog_sha == hashlib.sha256(FLOOR).hexdigest()[:12]
    held = pull()
    assert (held.state, held.catalog) == (state, None)
    assert detail_has in (held.detail or "")


def test_no_vendored_key_is_a_state_and_asks_nothing(
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """An engine vendored from a release older than the channel: it cannot check the
    site, so it does not read it."""
    monkeypatch.setattr(channel, "PUBLIC_KEY", tmp_path / "absent.pem")

    got = pull()

    assert got.state == channel.NO_KEY
    assert site.requests() == []
    assert Matcher.from_source().catalog_in_use.channel == channel.NO_KEY


@pytest.mark.parametrize("kind", ["text", "another-algorithm"])
def test_a_vendored_key_that_is_not_an_ed25519_key_is_no_key(
    kind: str,
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    path = tmp_path / "bad.pem"
    if kind == "text":
        path.write_text("not a key\n")
    else:
        path.write_bytes(
            ec.generate_private_key(ec.SECP256R1())
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            ),
        )
    monkeypatch.setattr(channel, "PUBLIC_KEY", path)

    assert pull().state == channel.NO_KEY
    assert site.requests() == []


def test_an_index_signed_by_another_key_is_refused(site: Site) -> None:
    site.serve(signed_by=Ed25519PrivateKey.generate(), with_catalog=False)
    refused(channel.SIGNATURE)


def test_an_index_changed_after_it_was_signed_is_refused(
    site: Site,
    key: Ed25519PrivateKey,
) -> None:
    """One byte of whitespace: the signature is over the bytes, not over what they mean."""
    signed = json.dumps(index(catalog())).encode()
    site.serve(
        index_bytes=signed + b"\n",
        signature=key.sign(signed),
        with_catalog=False,
    )
    refused(channel.SIGNATURE)


@pytest.mark.parametrize("signature", [b"", b"\x00" * 63, b"\x00" * 64])
def test_a_signature_that_is_not_one_is_refused(
    signature: bytes,
    site: Site,
) -> None:
    site.serve(signature=signature, with_catalog=False)
    refused(channel.SIGNATURE)


def test_a_signature_longer_than_a_signature_is_not_read(site: Site) -> None:
    site.serve(signature=b"\x00" * 65, with_catalog=False)
    refused(channel.TOO_LARGE)


def test_an_index_larger_than_an_index_is_not_read(
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    padded = index(catalog()) | {"padding": "x" * channel.MAX_INDEX_BYTES}
    httpx_mock.add_response(
        url=f"{URL}/catalog/index.json",
        content=json.dumps(padded).encode(),
    )
    refused(channel.TOO_LARGE)
    assert site.requests() == [f"{URL}/catalog/index.json"]


def test_a_catalog_larger_than_the_limit_is_not_read(
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(channel, "MAX_CATALOG_BYTES", 1024)
    site.serve()
    refused(channel.TOO_LARGE)


@pytest.mark.parametrize(
    "broken",
    [
        b"not json",
        b"[]",
        json.dumps(
            {"version": 2, "current": MINOR, "sequence": "1", "formats": {}},
        ).encode(),
        json.dumps({"version": 1, "current": MINOR, "formats": {}}).encode(),
        json.dumps(
            {"version": 1, "current": MINOR, "sequence": 7, "formats": {}},
        ).encode(),
        json.dumps(
            {"version": 1, "current": MINOR, "sequence": "-1", "formats": {}},
        ).encode(),
        json.dumps({"version": 1, "sequence": "1", "formats": {}}).encode(),
        json.dumps({"version": 1, "current": MINOR, "sequence": "1"}).encode(),
        json.dumps(
            {"version": 1, "current": MINOR, "sequence": "1", "formats": {MINOR: {}}},
        ).encode(),
    ],
    ids=[
        "not-json",
        "not-an-object",
        "a-later-layout",
        "no-sequence",
        "sequence-not-text",
        "sequence-not-a-count",
        "no-current",
        "no-formats",
        "format-without-sha256",
    ],
)
def test_a_signed_index_this_engine_does_not_read_is_refused(
    broken: bytes,
    site: Site,
) -> None:
    """Signed says who wrote it, not that this reader understands it."""
    site.serve(index_bytes=broken, with_catalog=False)
    refused(channel.INDEX)


def test_an_index_without_this_engines_format_says_so(site: Site) -> None:
    listed = index(catalog(), current="9.9")
    listed["formats"] = {"9.9": listed["formats"][MINOR]}
    site.serve(index_doc=listed, with_catalog=False)
    refused(channel.NO_FORMAT, detail_has="9.9")


def test_a_catalog_that_is_not_the_one_the_index_names_is_refused(
    site: Site,
) -> None:
    """The index is signed and the catalog is not: its hash in the index is all that says
    the catalog is upstream's."""
    site.serve(catalog("6000"), index_doc=index(catalog("5000")))
    refused(channel.SHA256)


@pytest.mark.parametrize(
    "unreadable",
    [
        catalog(format="ai-detection-spec/9.9"),
        catalog(agents=[{"id": "no-name"}]),
        b"not json",
    ],
    ids=["another-format", "not-to-the-schema", "not-json"],
)
def test_a_catalog_this_engines_matcher_refuses_is_the_pulls_failure(
    unreadable: bytes,
    site: Site,
) -> None:
    """Named by the signed index, so it is upstream's, and still not one this engine can
    match with. The scan goes on with the floor: unlike a catalog typed into a source
    config, nobody configured this one."""
    site.serve(unreadable)
    refused(channel.REFUSED)


@pytest.mark.parametrize("status", [404, 500, 302])
def test_an_index_the_site_does_not_serve_carries_the_status(
    status: int,
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    """A redirect is a status too: the pull goes where the operator pointed it and
    nowhere else."""
    httpx_mock.add_response(
        url=f"{URL}/catalog/index.json",
        status_code=status,
        headers={"location": "https://elsewhere.test/index.json"},
    )
    refused(f"http:{status}")
    assert all("elsewhere" not in url for url in site.requests())


def test_a_catalog_the_site_does_not_serve_carries_the_status(
    site: Site,
) -> None:
    site.serve(catalog_status=404)
    refused("http:404")


def test_a_site_that_does_not_answer_in_time_is_a_timeout(
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("no answer"))
    refused(channel.TIMEOUT)


def test_a_site_that_cannot_be_reached_says_how_and_not_where(
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_exception(httpx.ConnectError("proxy.internal:3128 refused"))
    refused(channel.UNREACHABLE, detail_has="ConnectError")
    assert "proxy.internal" not in (pull().detail or "")


def test_a_url_that_is_not_one_is_a_state_and_not_a_failed_scan(
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """httpx raises InvalidURL outside its own HTTPError family, so catching the family
    is not enough: an operator's typo would fail every scan. A port that is not a number
    is one such URL."""
    monkeypatch.setenv(channel.URL_ENV_VAR, "http://channel.test:port")
    refused(channel.UNREACHABLE, detail_has="InvalidURL")


def test_a_failure_with_no_word_of_its_own_is_still_a_state(site: Site) -> None:
    """A bug in the pull, or in what validates its catalog, costs the engine the newer
    catalog and nothing else."""
    site.serve()

    def broken(source: bytes) -> int:
        raise RuntimeError("https://user:hunter2@channel.test")

    got = channel.latest(MINOR, broken, LOG)

    assert (got.state, got.catalog, got.detail) == (channel.ERROR, None, "RuntimeError")


def test_a_body_that_arrives_too_slowly_is_a_timeout(
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    """httpx bounds each read, so a server sending a byte at a time never trips it. The
    pull's own deadline does."""
    clock = Clock()
    sent = []

    def drip() -> Iterator[bytes]:
        for _ in range(1000):
            clock.now += channel.DEADLINE_SECONDS / 5
            sent.append(1)
            yield b" "

    httpx_mock.add_response(
        url=f"{URL}/catalog/index.json",
        stream=IteratorStream(drip()),
    )

    assert pull(clock).state == channel.TIMEOUT
    # Stopped at the deadline, not at the end of a body that may have none.
    assert len(sent) == 6


# --- Between pulls ----------------------------------------------------------------------


def test_scans_inside_the_hour_share_one_pull(site: Site) -> None:
    site.serve()
    clock = Clock()

    first = pull(clock)
    clock.now += channel.REFRESH_SECONDS - 1
    second = pull(clock)

    assert second is first
    assert len(site.requests()) == 3


def test_after_the_hour_an_unchanged_catalog_is_not_downloaded_again(
    site: Site,
) -> None:
    """The usual hour: upstream has deployed nothing, and serves the index it served
    before, sequence and all. That is not a replay."""
    served = site.serve()
    clock = Clock()
    pull(clock)

    site.serve(served, with_catalog=False)
    clock.now += channel.REFRESH_SECONDS + 1
    again = pull(clock)

    assert (again.state, again.catalog) == (channel.OK, served)
    assert site.requests()[3:] == [
        f"{URL}/catalog/index.json",
        f"{URL}/catalog/index.json.sig",
    ]


def test_a_newer_catalog_replaces_the_one_pulled_before(site: Site) -> None:
    site.serve(catalog("5000", KNOWN_AGENT))
    clock = Clock()
    assert pull(clock).sequence == 5000

    newer = site.serve(catalog("5007"), sequence="5007")
    clock.now += channel.REFRESH_SECONDS + 1
    replaced = pull(clock)

    assert (replaced.state, replaced.catalog, replaced.sequence) == (
        channel.OK,
        newer,
        5007,
    )


def test_a_failed_pull_keeps_the_last_catalog_pulled_and_reports_the_failure(
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    """The catalog a scan matches with is still the channel's. What changed is that the
    engine no longer knows whether a newer one exists, and the outcome says that."""
    served = site.serve()
    clock = Clock()
    pull(clock)

    httpx_mock.add_response(url=f"{URL}/catalog/index.json", status_code=503)
    clock.now += channel.REFRESH_SECONDS + 1
    failed = pull(clock)

    assert (failed.state, failed.catalog, failed.sequence) == ("http:503", served, 5000)


@pytest.fixture
def pull_every_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Matcher.from_source` pulls on the real clock, which a test cannot move."""
    monkeypatch.setattr(channel, "REFRESH_SECONDS", -1.0)


def test_a_scan_after_a_failed_pull_still_matches_with_the_channels_catalog(
    site: Site,
    httpx_mock: HTTPXMock,
    pull_every_scan: None,
) -> None:
    site.serve()
    assert Matcher.from_source().catalog_in_use.channel == channel.OK

    httpx_mock.add_response(url=f"{URL}/catalog/index.json", status_code=503)
    matcher = Matcher.from_source()

    assert finds_new_agent(matcher)
    used = matcher.catalog_in_use
    assert (used.origin, used.channel, used.sequence) == (
        CATALOG_FROM_CHANNEL,
        "http:503",
        "5000",
    )


def test_a_failed_pull_is_reported_over_a_catalog_that_was_no_newer(
    site: Site,
    httpx_mock: HTTPXMock,
    floor_at: Any,
    pull_every_scan: None,
) -> None:
    """`not-newer` says the engine looked and the shipped catalog is as new as any. Once
    a pull fails, it no longer knows that."""
    floor_at("5000")
    site.serve(catalog("4999"))
    assert Matcher.from_source().catalog_in_use.channel == CHANNEL_NOT_NEWER

    httpx_mock.add_response(url=f"{URL}/catalog/index.json", status_code=503)
    used = Matcher.from_source().catalog_in_use

    assert (used.origin, used.channel) == (CATALOG_SHIPPED, "http:503")


def test_a_failed_pull_is_retried_sooner_than_the_hour_and_not_on_every_scan(
    site: Site,
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(url=f"{URL}/catalog/index.json", status_code=503)
    clock = Clock()
    assert pull(clock).state == "http:503"

    clock.now += channel.RETRY_SECONDS - 1
    assert pull(clock).state == "http:503"
    assert len(site.requests()) == 1

    site.serve()
    clock.now += 2
    assert pull(clock).state == channel.OK


def test_an_index_older_than_one_already_accepted_is_a_replay(site: Site) -> None:
    """Signed, and once true. Serving it again would walk an engine back to a catalog
    upstream has since corrected."""
    served = site.serve(catalog("5007"), sequence="5007")
    clock = Clock()
    pull(clock)

    site.serve(catalog("5000"), sequence="5000", with_catalog=False)
    clock.now += channel.REFRESH_SECONDS + 1
    replayed = pull(clock)

    assert (replayed.state, replayed.catalog) == (channel.OLDER_INDEX, served)


@pytest.mark.parametrize("sequence", ["5000", "5007"])
def test_another_catalog_no_newer_than_the_one_already_pulled_is_refused(
    sequence: str,
    site: Site,
) -> None:
    """Upstream's contract: a catalog replaces the one held only when its sequence is
    higher. The same sequence over other bytes is not the same catalog."""
    served = site.serve(catalog("5007"), sequence="5007")
    clock = Clock()
    pull(clock)

    site.serve(catalog(sequence, KNOWN_AGENT), sequence="5008")
    clock.now += channel.REFRESH_SECONDS + 1
    older = pull(clock)

    assert (older.state, older.catalog) == (channel.OLDER, served)


def test_an_index_accepted_beside_a_catalog_that_was_not_does_not_count(
    site: Site,
) -> None:
    """Right after upstream deploys, a cache can serve the new index beside the old
    catalog. The next pull must be free to accept that same index again."""
    clock = Clock()
    site.serve(catalog("5000"), index_doc=index(catalog("5007"), sequence="5007"))
    assert pull(clock).state == channel.SHA256

    site.serve(catalog("5007"), sequence="5007")
    clock.now += channel.RETRY_SECONDS + 1
    assert pull(clock).state == channel.OK


def test_each_url_and_format_is_held_apart(
    site: Site,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site.serve()
    clock = Clock()
    assert pull(clock).state == channel.OK

    monkeypatch.setenv(channel.URL_ENV_VAR, "https://other.test")
    httpx_mock.add_response(
        url="https://other.test/catalog/index.json",
        status_code=404,
    )
    assert pull(clock).state == "http:404"
