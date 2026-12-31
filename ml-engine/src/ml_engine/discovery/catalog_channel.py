"""Pulling a newer catalog than the one this engine ships with.

ai-detection-spec publishes, for each version of its format, the newest catalog its CI has
proved, and signs an index of them (upstream's `docs/catalog-channel.md` is the contract
this file follows). Pulling it means a new agent, or a new identifier for a known one,
reaches a running engine without a re-vendor, an engine release and an upgrade.

OFF UNLESS `ML_ENGINE_DISCOVERY_CATALOG_URL` IS SET. An engine with no route to the
internet behaves as it always has, and one that has a route makes no request its operator
did not ask for. A pull is three GETs of public files; it sends nothing about the engine,
its sources or what a scan found.

A FAILED PULL IS NEVER A CATALOG WITH NO AGENTS. Every way a pull can end is a `state`,
from a closed list, and every state but `ok` and `frozen` leaves the engine on the catalog
it already had: the last one pulled, or the one it ships with. The state is reported with
each scan's outcome, so "no newer catalog" and "could not look" stay different answers.

THE INDEX IS TRUSTED ONLY BY ITS SIGNATURE, checked against the public key vendored with
the matcher, over the bytes as fetched and before they are parsed. The key never comes from
the site: it is there to check the site. A catalog is trusted only by the SHA-256 the index
gives for it, and then validated like any other (the caller's `validate`).

HELD IN MEMORY, NOT ON DISK. A restarted engine pulls again, and until a pull works it
matches with the catalog it ships with. Deckard's compose file and chart give the engine a
read-only root and a `/tmp` that lasts as long as the container or the pod (2026-12), so
a cache file would rarely outlive the process, and would be a second copy to verify.
"""

import hashlib
import json
import logging
import os
import pathlib
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

URL_ENV_VAR = "ML_ENGINE_DISCOVERY_CATALOG_URL"

# Vendored from the upstream release, beside the matcher. Absent in a tree vendored from a
# release older than the channel, which is a state of its own rather than an error.
PUBLIC_KEY = (
    pathlib.Path(__file__).resolve().parent / "_vendor" / "channel-public-key.pem"
)

# The index's own layout (upstream's INDEX_VERSION). Any other number is refused.
INDEX_VERSION = 1
INDEX_PATH = "catalog/index.json"
SIGNATURE_PATH = INDEX_PATH + ".sig"

# How a pull can end. `ok` and `frozen` are the two that give a catalog this pull checked.
# A new state is a new word here, in STATES, and in docs/standalone-discovery.md's table:
# tests/unit/discovery/test_catalog_channel.py holds the three together.
OFF = "off"  # no URL configured: nothing was asked
OK = "ok"
# Pulled and checked, and the index says upstream's main has moved to another format: this
# is the last catalog this engine's format will get, and a newer engine is how it gets more.
FROZEN = "frozen"
NO_KEY = "no-key"  # the vendored release carries no channel key
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
HTTP = "http"  # followed by the status, as `http:404`
TOO_LARGE = "too-large"
SIGNATURE = "signature"  # the index is not signed by the vendored key
INDEX = "index"  # signed, and not an index this engine reads
OLDER_INDEX = "older-index"  # signed, and older than one already accepted: a replay
NO_FORMAT = "no-format"  # the index lists no catalog in this engine's format
SHA256 = "sha256"  # the catalog served is not the one the index names
# The catalog is the one the index names, and this engine's matcher refuses it.
REFUSED = "refused"
OLDER = "older"  # the catalog is the one named, and no newer than one already pulled
# Something this file has no word for went wrong in the pull. A pull is an extra, so the
# scan still runs on a catalog the engine had, and the log names the exception.
ERROR = "error"
STATES = frozenset(
    {
        ERROR,
        OFF,
        OK,
        FROZEN,
        NO_KEY,
        TIMEOUT,
        UNREACHABLE,
        HTTP,
        TOO_LARGE,
        SIGNATURE,
        INDEX,
        OLDER_INDEX,
        NO_FORMAT,
        SHA256,
        REFUSED,
        OLDER,
    },
)

# One pull's budget for all three files, however slowly a server answers: a scan waits on
# it. Also each read's timeout, so a pull ends within about twice this.
DEADLINE_SECONDS = 15.0
CONNECT_SECONDS = 5.0
# Upstream's catalog is about 0.5 MB and its index a few hundred bytes (2026-12).
MAX_INDEX_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 64
MAX_CATALOG_BYTES = 16 * 1024 * 1024

# Upstream deploys after its scenario runs, a few times a day at most. A failed pull is
# retried sooner, and not on every scan: an unreachable site would add its timeout to each.
REFRESH_SECONDS = 3600.0
RETRY_SECONDS = 300.0

USER_AGENT = "arthur-ml-engine"


@dataclass(frozen=True)
class Pull:
    """How the latest pull ended, and the newest catalog any pull has checked.

    `catalog` outlives a failure: after a pull that worked, a later one that times out
    still returns the catalog the first one checked, with `state` saying the latest failed.
    """

    state: str
    catalog: Optional[bytes] = None
    # The catalog's `source.sequence`, as the caller's `validate` read it.
    sequence: int = 0
    # The format upstream's main is written to, from the last index accepted.
    current: Optional[str] = None
    detail: Optional[str] = None
    # When the latest pull ended, however it ended. None when nothing was asked.
    at: Optional[datetime] = None


class _Failed(Exception):
    """A pull ended in a state other than `ok`."""

    def __init__(self, state: str, detail: Optional[str] = None) -> None:
        super().__init__(state)
        self.state = state
        self.detail = detail


@dataclass
class _Held:
    """What the process keeps between pulls, per (url, format)."""

    pull: Pull
    check_after: float
    index_sequence: int = 0


_lock = threading.Lock()
_held: dict[tuple[str, str], _Held] = {}


def configured_url() -> Optional[str]:
    """The channel's base URL, or None when the operator set none."""
    return os.getenv(URL_ENV_VAR, "").strip().rstrip("/") or None


def forget() -> None:
    """Drop everything held, so the next call pulls. For tests."""
    with _lock:
        _held.clear()


def latest(
    minor: str,
    validate: Callable[[bytes], int],
    logger: logging.Logger,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> Pull:
    """The newest catalog the channel has for format `minor` ("0.6"), pulled at most once
    an hour for the whole process. Never raises: whatever went wrong is the `state`.

    `validate` is the caller's reading of a catalog: it returns the catalog's
    `source.sequence` (0 when it carries none) and raises ValueError on one it refuses.
    It runs once per catalog pulled, so a catalog the matcher cannot use is refused here,
    once, and not on every scan.
    """
    url = configured_url()
    if url is None:
        return Pull(OFF)
    key = (url, minor)
    with _lock:  # held across the pull, so concurrent scans share one
        held = _held.get(key)
        if held is not None and clock() < held.check_after:
            return held.pull
        previous = held.pull if held else Pull(OFF)
        sequence = held.index_sequence if held else 0
        try:
            pull, sequence = _pull(url, minor, validate, previous, sequence, clock)
        except Exception as exc:
            # Every exception, not only the ones `_pull` words: a scan that needed no
            # pull to run must not fail on one. The type only, as for `unreachable`.
            failed = (
                exc if isinstance(exc, _Failed) else _Failed(ERROR, type(exc).__name__)
            )
            pull = replace(
                previous,
                state=failed.state,
                detail=failed.detail,
                at=datetime.now(timezone.utc),
            )
        wait = REFRESH_SECONDS if pull.state in (OK, FROZEN) else RETRY_SECONDS
        _held[key] = _Held(pull, clock() + wait, sequence)
    # The URL is the operator's, and may carry a proxy's credentials: it is not logged.
    if pull.state in (OK, FROZEN):
        logger.info("Catalog channel, format %s: %s", minor, pull.state)
    else:
        logger.warning(
            "Catalog channel, format %s: pull failed (%s%s); keeping %s",
            minor,
            pull.state,
            f": {pull.detail}" if pull.detail else "",
            "the last catalog pulled" if pull.catalog else "the catalog shipped",
        )
    return pull


def _pull(
    url: str,
    minor: str,
    validate: Callable[[bytes], int],
    previous: Pull,
    last_sequence: int,
    clock: Callable[[], float],
) -> tuple[Pull, int]:
    """One pull, in the order upstream's contract gives. Raises `_Failed` with the state.

    Returns the index's sequence with the pull, to hold the next index to. It is kept
    only when the whole pull worked: an index accepted beside a catalog that was not is
    asked for again.
    """
    public_key = _public_key()
    deadline = clock() + DEADLINE_SECONDS
    with httpx.Client(
        timeout=httpx.Timeout(DEADLINE_SECONDS, connect=CONNECT_SECONDS),
        headers={"User-Agent": USER_AGENT},
    ) as client:
        index_bytes = _get(
            client,
            f"{url}/{INDEX_PATH}",
            MAX_INDEX_BYTES,
            deadline,
            clock,
        )
        signature = _get(
            client,
            f"{url}/{SIGNATURE_PATH}",
            MAX_SIGNATURE_BYTES,
            deadline,
            clock,
        )
        try:
            public_key.verify(signature, index_bytes)
        except InvalidSignature:
            raise _Failed(SIGNATURE) from None
        index = _read_index(index_bytes)
        if index.sequence < last_sequence:
            raise _Failed(
                OLDER_INDEX,
                f"sequence {index.sequence}, after {last_sequence}",
            )
        sha256 = index.formats.get(minor)
        if sha256 is None:
            raise _Failed(NO_FORMAT, f"the index's current format is {index.current}")
        state = OK if index.current == minor else FROZEN
        now = datetime.now(timezone.utc)
        if previous.catalog and hashlib.sha256(previous.catalog).hexdigest() == sha256:
            same = replace(
                previous,
                state=state,
                current=index.current,
                detail=None,
                at=now,
            )
            return same, index.sequence
        catalog = _get(
            client,
            f"{url}/{minor}/catalog.json",
            MAX_CATALOG_BYTES,
            deadline,
            clock,
        )
    if hashlib.sha256(catalog).hexdigest() != sha256:
        # Shortly after upstream deploys, a cache can still serve the previous catalog
        # beside the new index. The next pull settles it.
        raise _Failed(SHA256)
    try:
        sequence = validate(catalog)
    except ValueError as exc:
        raise _Failed(REFUSED, str(exc)) from None
    if previous.catalog and sequence <= previous.sequence:
        # Other bytes, so another catalog, and upstream's contract takes one only when
        # its sequence is higher than that of the catalog held.
        raise _Failed(OLDER, f"sequence {sequence}, after {previous.sequence}")
    return Pull(state, catalog, sequence, index.current, at=now), index.sequence


def _public_key() -> Ed25519PublicKey:
    try:
        key = load_pem_public_key(PUBLIC_KEY.read_bytes())
    except FileNotFoundError:
        raise _Failed(
            NO_KEY,
            "the ai-detection-spec release this engine vendors predates the channel",
        ) from None
    except ValueError as exc:
        raise _Failed(NO_KEY, f"the vendored key does not load: {exc}") from None
    if not isinstance(key, Ed25519PublicKey):
        raise _Failed(NO_KEY, "the vendored key is not an Ed25519 key")
    return key


def _get(
    client: httpx.Client,
    url: str,
    limit: int,
    deadline: float,
    clock: Callable[[], float],
) -> bytes:
    """The body at `url`, or `_Failed`. Bounded in size and by the pull's deadline, which
    httpx's own timeouts are not: they bound each read, so a server sending one byte at a
    time would never trip them. The deadline is looked at after each read, so a pull ends
    within the deadline and one read's timeout. No redirect is followed; one is reported
    as its status.
    """
    body = bytearray()
    try:
        with client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200:
                raise _Failed(f"{HTTP}:{response.status_code}")
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > limit:
                    raise _Failed(TOO_LARGE, f"more than {limit} bytes")
                if clock() > deadline:
                    raise _Failed(TIMEOUT)
    except httpx.TimeoutException:
        raise _Failed(TIMEOUT) from None
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        # InvalidURL is not an HTTPError, and is what a URL with a port that is not a
        # number raises. The exception's type only: its text can carry a proxy's address
        # or credentials.
        raise _Failed(UNREACHABLE, type(exc).__name__) from None
    return bytes(body)


@dataclass(frozen=True)
class _Index:
    sequence: int
    current: str
    formats: dict[str, str]  # format -> its catalog's sha256, lowercase hex


def _read_index(data: bytes) -> _Index:
    """The signed index, or `_Failed(INDEX)` when it is not one this engine reads. Signed
    does not mean well-formed for this reader: a later layout is signed too."""
    try:
        doc: Any = json.loads(data)
    except ValueError:
        raise _Failed(INDEX, "not JSON") from None
    if not isinstance(doc, dict) or doc.get("version") != INDEX_VERSION:
        version = doc.get("version") if isinstance(doc, dict) else None
        raise _Failed(
            INDEX,
            f"version {version!r}, and this engine reads {INDEX_VERSION}",
        )
    sequence, current, formats = (
        doc.get("sequence"),
        doc.get("current"),
        doc.get("formats"),
    )
    if not (isinstance(sequence, str) and sequence.isascii() and sequence.isdigit()):
        raise _Failed(INDEX, "no sequence")
    if not isinstance(current, str) or not isinstance(formats, dict):
        raise _Failed(INDEX, "no current format or no formats")
    digests: dict[str, str] = {}
    for name, entry in formats.items():
        digest = entry.get("sha256") if isinstance(entry, dict) else None
        if not isinstance(digest, str):
            raise _Failed(INDEX, f"format {name} names no sha256")
        digests[str(name)] = digest.lower()
    return _Index(int(sequence), current, digests)
