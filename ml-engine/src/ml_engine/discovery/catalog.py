"""Matching enumerated endpoint rows against the agent catalog.

The endpoint enumerates and the collector classifies: a managed Mac ships ~875 rows naming
every application, formula and extension on it, and holds no catalog. That split is what
lets a new signature re-match evidence already collected instead of triggering a fleet
re-scan.

Upstream's `bin/classify` is called, not reimplemented: it is ai-detection-spec's reference
matcher, held to the spec's conformance vectors, and a second implementation here would answer
differently without anything failing. Measured at 0.61 ms for an 875-row payload, so 10,000
Macs cost about six seconds. Calling it as a library also sends no telemetry: upstream raises
its Amplitude event in `main()`, not in the matcher.
"""

import hashlib
import importlib.machinery
import importlib.util
import json
import logging
import pathlib
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Mapping, Optional, Sequence

from arthur_common.models.agent_governance_schemas import AgentOccurrence

from job_executors.discovery_scan import DiscoveryConfigurationError

_VENDOR = pathlib.Path(__file__).resolve().parent / "_vendor"

# The floor: the catalog document the vendored release attaches. A Discovery Source Config
# carries the catalog that actually runs, so this is only what an unconfigured source falls
# back to.
_FLOOR = _VENDOR / "catalog.json"
# What a catalog document is validated against before it is read (SPEC.md 4).
_CATALOG_SCHEMA = _VENDOR / "catalog.schema.json"


def _no_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse a duplicate key. `json.loads` keeps the last occurrence silently, so an agent
    carrying `identifiers` twice loses its first list -- and the fleet then reports a missed
    agent as absent, which is the failure this module exists to prevent. A source config is
    typed by a person, so this is a live risk rather than a theoretical one.
    """
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise DiscoveryConfigurationError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _load_matcher() -> ModuleType:
    """Import the vendored `bin/classify` as a module.

    By path, because upstream ships it extensionless and it is vendored verbatim --
    renaming it to `.py` is the only change the vendoring makes.
    """
    loader = importlib.machinery.SourceFileLoader(
        "_ai_detection_spec_classify",
        str(_VENDOR / "classify.py"),
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if (
        spec is None
    ):  # pragma: no cover -- defensive; a missing vendor tree is a build fault
        raise RuntimeError(f"vendored matcher is not loadable at {_VENDOR}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


_matcher = _load_matcher()

# What a catalog entry can be, one class per list (SPEC.md 3): an agent, an agent
# framework or an MCP server. `MatchResult` holds one list of findings for each.
CATALOG_CLASSES: tuple[str, ...] = tuple(_matcher.CLASSES)


def _occurrence(row: Mapping[str, Any]) -> AgentOccurrence:
    """Where one row found the agent: its kind, and its path and version where it shows them.

    THE PATH IS describe()'s, PLUS A PROCESS'S EXECUTABLE. describe() gives the record its
    one `install_path`, and leaves `proc` out of it because an npm agent's process runs from
    its interpreter, which is not where the agent is installed. An occurrence's path is the
    install location or the executable a process runs from, and a process's `loc` is that
    executable (osquery/queries/running*.sql): it is what tells five running versions of
    Claude Code apart. A `loc` with no separator is not a place, though: a process whose
    executable could not be read has argv[0] there instead, such as `node`.

    THE VERSION IS `ver`, AND ONLY THAT. The inventory fills it where it can read one,
    a process's from the `versions/<release>` its executable runs under
    (osquery/queries/running.sql). Reading one out of a path here would be a second
    guess about one vendor's layout.
    """
    kind = str(row.get("kind") or "")
    loc = str(row.get("loc") or "")
    ver = str(row.get("ver") or "")
    if kind in _matcher.PATH_KINDS:
        path = loc or None
    elif kind == "proc" and ("/" in loc or "\\" in loc):
        path = loc
    else:
        path = None
    return AgentOccurrence(kind=kind or None, path=path, version=ver or None)


@dataclass(frozen=True)
class IdentifierMatch:
    """One catalog identifier that matched on a device, and the row that speaks for it.

    Every row matches exactly one identifier, a (route, value) pair from the catalog, and
    several rows can share one: five versions of Claude Code running from
    ~/.local/share/claude/versions/, or one Chrome extension in four profiles. The
    speaking row is picked among them by the same rule that picks a finding's primary.
    `occurrences` is every one of them, the speaking row included, in evidence order.
    """

    route: str
    value: str
    kind: str
    id: str
    version: Optional[str]
    path: Optional[str]
    occurrences: tuple[AgentOccurrence, ...]


@dataclass(frozen=True)
class Finding:
    """One catalog entry on one device -- an agent, an agent framework or an MCP server --
    with every row that proved it. Which of the three it is follows from the MatchResult list
    it sits in, never from a field on it.

    Per (device, agent), not per row: one agent commonly arrives through several routes at
    once -- Codex CLI as an npm package and a CLI shim, Claude Desktop as a bundle id and
    a native-messaging host -- and a per-route finding reports one install several times.
    Measured on a developer Mac: 10 agents across 20 evidence rows.

    `running`, `configured`, `superseded` and `only_superseded` are what SPEC.md 6.6 has a
    matcher report: whether a live route proved the entry, whether a client's configuration
    names it (an MCP server only, SPEC.md 5.3), the ids of the rows an identifier the vendor
    has replaced matched, and whether every row was one. AgentObservations carries none of
    them yet.

    `classification` is an agent's alone (SPEC.md 4.5, 4.6), and "" on the other two.

    `identifiers` groups the same rows by the catalog identifier each matched, in the order
    they first appear. `occurrences` is each row as a place, in evidence order.
    """

    agent_id: str
    name: str
    classification: str
    evidence: tuple[dict[str, Any], ...]
    identifiers: tuple[IdentifierMatch, ...]
    occurrences: tuple[AgentOccurrence, ...]
    primary_kind: str
    primary_id: str
    version: Optional[str]
    install_path: Optional[str]
    permissions: tuple[str, ...]
    running: bool
    configured: bool
    superseded: tuple[str, ...]
    only_superseded: bool

    @property
    def kinds(self) -> tuple[str, ...]:
        """Every route kind that proved this agent, in the order they appeared."""
        seen: dict[str, None] = {}
        for row in self.evidence:
            seen.setdefault(str(row.get("kind", "")), None)
        return tuple(seen)


@dataclass(frozen=True)
class MatchResult:
    """What one device's payload turned out to hold.

    A `gap` is a branch that could not look -- a wedged Docker daemon, a missing table --
    not one that found nothing, so reading `findings` without `gaps` draws the wrong
    conclusion.

    `absences` are the third answer and NOT gaps: the branch read the machine and there
    was nothing there, no container runtime or no systemd bus. Folding them in would make
    every Mac without Docker permanently unable to say absence is assertable, which is
    false about the thing anyone would ask. A runtime that IS present and unread reports
    `unreadable:<runtime>`, which is a gap and stays one.

    `findings` ARE AGENTS ONLY. An agent framework says an agent may be built on the machine
    and an MCP server says what an agent can reach (SPEC.md 3.1, 3.2); each is its own list,
    and a reader counting agents must not be able to count either. `mcp_server_rows` is every
    row of kind `mcp`, matched or not: a configured server the catalog does not know is
    neither unmatched nor dropped (SPEC.md 6.1).
    """

    findings: tuple[Finding, ...]
    agent_frameworks: tuple[Finding, ...]
    mcp_servers: tuple[Finding, ...]
    mcp_server_rows: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]
    scans: tuple[dict[str, Any], ...]
    absences: tuple[dict[str, Any], ...]
    unmatched: int
    dropped: int
    rows_total: int

    @property
    def complete(self) -> bool:
        """True when no branch was left unread, so absence means absence."""
        return not self.gaps

    @property
    def scanned_at(self) -> Optional[int]:
        """The newest `ver` across scan rows: when this device last looked.

        The payload's own timestamp, not a file mtime -- redeploying the file resets the
        mtime without changing the truth. Every dated marker counts, whichever bucket it
        landed in: a branch that reported `absent` still says when it looked.
        """
        stamps = [
            e
            for e in (
                _epoch(r.get("ver")) for r in (*self.scans, *self.gaps, *self.absences)
            )
            if e is not None
        ]
        return max(stamps) if stamps else None


class Matcher:
    """The catalog, loaded once and reused across every device in a scan.

    Upstream rebuilds its index inside `classify()` -- 13% of the 0.6 ms per device, not
    worth defeating. Re-parsing the YAML per device would be.
    """

    def __init__(
        self,
        catalog: Mapping[str, Any],
        routes: Mapping[str, Any],
        logger: Optional[logging.Logger] = None,
        catalog_source: Optional[bytes] = None,
    ) -> None:
        self._catalog = dict(catalog)
        self._routes = dict(routes)
        self._catalog_source = catalog_source
        self._log = logger or logging.getLogger(__name__)
        self._kind_rank = _matcher.kind_rank(self._routes)
        # Which kinds say an agent is running rather than installed: declared per route, and
        # passed to upstream's describe(), which otherwise reads a routes.yaml beside itself
        # that this package does not ship.
        self._live_kinds = _matcher.Registry(self._routes).live_kinds

    @classmethod
    def from_source(
        cls,
        catalog_json: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
    ) -> "Matcher":
        """Build from a config-supplied catalog document, falling back to the vendored floor.

        Signatures ride in the source config, so adding one is a config change rather than
        an image rebuild and works on an engine with no route to the internet. The catalog is
        an ai-detection-spec catalog document (SPEC.md 4), such as the catalog.json a release
        attaches, and it carries its own routes.

        A catalog it refuses is a DiscoveryConfigurationError: the source's catalog is the
        config's to fix, and a plain ValueError reaches the Platform as the vendor's error.
        """
        source = catalog_json.encode() if catalog_json else _FLOOR.read_bytes()
        try:
            doc = json.loads(source, object_pairs_hook=_no_duplicate_pairs)
        except json.JSONDecodeError as exc:
            raise DiscoveryConfigurationError(f"catalog is not JSON: {exc}") from exc
        if not isinstance(doc, dict) or "format" not in doc:
            raise DiscoveryConfigurationError(
                "catalog is not a catalog document: it names no `format`. This engine reads "
                "ai-detection-spec catalog documents, such as the catalog.json a release "
                "attaches",
            )
        catalog, routes = _from_document(doc)
        return cls(catalog, routes, logger, catalog_source=source)

    @property
    def catalog_sha(self) -> str:
        """First 12 hex of sha256 over the catalog, matching upstream's `catalog_sha`.

        A content hash rather than a revision field, for upstream's stated reason: a
        hand-bumped number is one more thing that can be wrong, and a hash is true by
        construction. Recorded per record so a finding stays diagnosable later.

        Over the SOURCE BYTES, because that is what upstream's `_sha()` hashes. A
        re-serialized parse, or text decoded through `read_text()`'s universal-newline
        translation, gives a number that is stable, plausible and agrees with nothing.
        """
        if self._catalog_source is None:
            # Built from a mapping with no source text. Still stable and still useful
            # for spotting drift between runs, but it is not upstream's number, so it
            # is marked rather than passed off as one.
            blob = json.dumps(self._catalog, sort_keys=True).encode()
            return "norm:" + hashlib.sha256(blob).hexdigest()[:12]
        return hashlib.sha256(self._catalog_source).hexdigest()[:12]

    @property
    def agent_count(self) -> int:
        return len(self._catalog.get("agents") or ())

    def match(self, rows: Sequence[Mapping[str, Any]]) -> MatchResult:
        """Classify one device's payload.

        Counts what upstream drops: a row whose `kind` is in no route can never match, and is
        neither matched nor unmatched. That shipped once, browser-extension rows invisible for
        months while row counts stayed right.
        """
        raw = [dict(r) for r in rows]
        matched, unmatched, gaps, scans, absences, dropped_rows, mcp_server_rows = (
            _matcher.classify(raw, self._catalog, self._routes)
        )
        # Apart from here on, by the class each identifier was indexed under.
        agents, agent_frameworks, mcp_servers = _matcher.split(matched)

        dropped = len(dropped_rows)
        if dropped:
            self._log.warning(
                "%s row(s) carried a kind absent from the route registry and were dropped by the "
                "matcher; a route is missing from the catalog",
                dropped,
            )

        return MatchResult(
            findings=self._findings(agents),
            agent_frameworks=self._findings(agent_frameworks),
            mcp_servers=self._findings(mcp_servers),
            mcp_server_rows=tuple(mcp_server_rows),
            gaps=tuple(gaps),
            scans=tuple(scans),
            absences=tuple(absences),
            unmatched=len(unmatched),
            dropped=dropped,
            rows_total=len(raw),
        )

    def _findings(
        self,
        found: Mapping[str, Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]]],
    ) -> tuple[Finding, ...]:
        return tuple(
            sorted(
                (
                    self._build(entry_id, evidence)
                    for entry_id, evidence in found.items()
                ),
                key=lambda f: f.agent_id,
            ),
        )

    def _build(
        self,
        agent_id: str,
        evidence: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
    ) -> Finding:
        rows = [dict(row) for _hit, row in evidence]
        meta = dict(evidence[0][0])

        # Upstream names the row that speaks for a finding, and gives its version, and its
        # path where that row's kind carries one -- the rule every consumer of the matcher
        # shares, rather than one this collector keeps beside it. The flags say which rows
        # matched an identifier the vendor has replaced.
        flags = [bool(hit.get("superseded")) for hit, _row in evidence]
        described = _matcher.describe(rows, self._kind_rank, flags, self._live_kinds)
        primary = rows[described["primary"]]
        # As text whatever the row held: the record's fields are strict strings, and match()
        # takes rows that never passed the envelope's checks.
        version, path = described.get("version"), described.get("path")

        # Permissions only: an extension's provenance token rides in `extra`, and goes nowhere
        # yet -- AgentObservations has no field for it. osquery joins with ", ", so each part
        # is stripped, or " storage" would be a different permission from "storage".
        permissions = tuple(
            p.strip() for p in str(primary.get("perms") or "").split(",") if p.strip()
        )
        return Finding(
            agent_id=agent_id,
            name=str(meta.get("name") or agent_id),
            classification=str(meta.get("classification") or ""),
            evidence=tuple(rows),
            identifiers=self._identifiers(evidence, flags),
            occurrences=tuple(_occurrence(row) for row in rows),
            primary_kind=str(primary.get("kind") or ""),
            primary_id=str(primary.get("id") or ""),
            version=None if version is None else str(version),
            install_path=None if path is None else str(path),
            permissions=permissions,
            running=any(row.get("kind") in self._live_kinds for row in rows),
            configured=any(row.get("kind") == _matcher.MCP_SERVER_KIND for row in rows),
            superseded=tuple(
                str(row.get("id") or "") for row, flag in zip(rows, flags) if flag
            ),
            only_superseded=all(flags),
        )

    def _identifiers(
        self,
        evidence: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
        flags: Sequence[bool],
    ) -> tuple[IdentifierMatch, ...]:
        """Each identifier the rows matched, with its speaking row's version and path."""
        groups: dict[tuple[str, str], list[int]] = {}
        for i, (hit, _row) in enumerate(evidence):
            key = (str(hit.get("route") or ""), str(hit.get("value") or ""))
            groups.setdefault(key, []).append(i)

        matches = []
        for (route, value), members in groups.items():
            rows = [dict(evidence[i][1]) for i in members]
            described = _matcher.describe(
                rows,
                self._kind_rank,
                [flags[i] for i in members],
                self._live_kinds,
            )
            speaker = rows[described["primary"]]
            version, path = described.get("version"), described.get("path")
            matches.append(
                IdentifierMatch(
                    route=route,
                    value=value,
                    kind=str(speaker.get("kind") or ""),
                    id=str(speaker.get("id") or ""),
                    version=None if version is None else str(version),
                    path=None if path is None else str(path),
                    occurrences=tuple(_occurrence(row) for row in rows),
                ),
            )
        return tuple(matches)


def _from_document(doc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """A catalog document as the catalog and route registry the matcher works in.

    Read by upstream's own reader, so no second reading of a document exists. It validates
    the document against the vendored schema, and refuses whole a format it does not read or
    an identifier no route indexes (SPEC.md 4, 6 and 10). It refuses by exiting, as a command
    line does.

    THE ROUTES AND THE INDEX ARE BUILT HERE TOO, because upstream refuses the rest there: a
    route a matcher cannot compare with, and an agent listing values on a route only MCP
    servers may hold (SPEC.md 4.3, 4.6). Built once at load, a catalog that would fail on
    every device instead fails the source, naming the entry that is wrong. Either way a
    refusal here is a DiscoveryConfigurationError: the catalog is the config's to fix.
    """
    try:
        catalog, routes = _matcher.from_document(
            doc,
            "the catalog document",
            schema=_CATALOG_SCHEMA,
        )
        registry = _matcher.Registry(routes)
        _matcher.build_index(catalog, registry)
    except SystemExit as exc:
        raise DiscoveryConfigurationError(str(exc.code)) from None
    except ValueError as exc:
        raise DiscoveryConfigurationError(str(exc)) from None
    _refuse_shared_identity(catalog, registry)
    return catalog, routes


# How the index keys a value, per match mode: `images` by the repository without its tag, a
# PyPI name as PEP 503 compares it. A prefix or home-path value claims rows by containment
# instead, which upstream's validator checks.
_INDEX_KEYS = {
    "exact": str,
    "tool-dir": str,
    "exact-normalised": _matcher.image_repo,
    "pypi-normalised": _matcher.pypi_name,
}


def _refuse_shared_identity(catalog: dict[str, Any], registry: Any) -> None:
    """Refuse two entries that share an id, or a row, across all three lists.

    Upstream's matcher keys its findings by id and its index by (route, key), so a shared
    id merges two entries and a shared key lets the later win. An agent and an MCP server
    both called `foo` would put the server's rows on the agent's finding, and a Platform
    scan would make a task of it. Upstream's validator refuses both (SPEC.md 4.4 rule 6,
    4.6); its matcher does not, so a catalog from a source config is checked here.

    Rule 6 is about rows, not route names. Several routes compare one row: `running_npm`
    and `running_apps` both read a `proc` row, through `npm`'s and `bundle_ids`' values,
    and an MCP server row meets each package route whose managers include its own. So a
    claim is keyed on what a route compares and on the key the index files the value
    under. A value that only contains another is left to that validator.
    """
    classes: dict[str, str] = {}
    claimed: dict[tuple[Any, ...], tuple[str, str, str]] = {}
    for entry, cls in _matcher.labelled(catalog):
        entry_id = str(entry.get("id", ""))
        if entry_id in classes:
            raise DiscoveryConfigurationError(
                f"The catalog lists the id {entry_id!r} twice, as {classes[entry_id]} and "
                f"as {cls}. An id is unique across agents, agent frameworks and MCP "
                f"servers (SPEC.md 4.6).",
            )
        classes[entry_id] = cls
        for route, spec in registry.routes.items():
            key_of = _INDEX_KEYS.get(registry.match[route])
            if key_of is None or route in registry.retired:
                continue
            # As the index does: an MCP server route compares MCP servers only.
            if spec["kind"] == _matcher.MCP_SERVER_KIND and cls != "mcp_server":
                continue
            compares = (
                spec["kind"],
                spec.get("reads", ""),
                tuple(sorted(spec.get("managers") or ())),
            )
            for value in entry.get(registry.values_from.get(route, route)) or []:
                owner = claimed.setdefault(
                    (*compares, key_of(value)),
                    (entry_id, route, str(value)),
                )
                if owner[0] != entry_id:
                    raise DiscoveryConfigurationError(
                        f"One {spec['kind']} row would match both {owner[0]!r}, through "
                        f"{owner[1]} {owner[2]!r}, and {entry_id!r}, through {route} "
                        f"{str(value)!r}. A row identifies one entry (SPEC.md 4.4 rule 6).",
                    )


def _epoch(value: Any) -> Optional[int]:
    """A scan row's `ver` as unix seconds, or None if it is not one.

    `str.isdigit()` is true for characters `int()` refuses -- "²" among them -- so the
    check has to be the conversion itself.
    """
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
