"""Personal data screened out of what the onboarding analysis sends to a model or keeps
from one, at four points: the agent's declared material going out (the
`onboarding_tool_families` and `onboarding_profile` inputs), trace excerpts going out (the
`onboarding_reader` and `onboarding_tool_reader` inputs), the facts and the org's
policies going out to `onboarding_recommend`, and the reasons coming back from it.

ONBOARDING_PII_CHECK_POINTS names the points the PII check is asked about; by default
only the reasons, the one model-written text that leaves the analysis for the Platform
and the screen. What goes out to a model goes to the customer's own configured provider,
where the traces already are, so it is screened by `leaks` only (a trace excerpt line by
line, declared material where it is built, the facts and the policies as built). The
reasons get one check call, at the end, within REASONS_TIMEOUT_SECONDS; when the check
gives no verdict each reason is checked by `leaks` instead, and one it flags is dropped.

One setting, ONBOARDING_PII_GUARD, picks how:

- `arthur_then_leaks` (the default): the GenAI Engine's own PII check first (its PII
  rule, on the engine's local models, through the stateless validate route: nothing is
  stored), then the shape checks of `onboarding_evidence.leaks` on what is left, line by
  line, for the shapes the PII model does not look for (a secret, an env var, a uuid).
  What the PII check finds is masked as its entity type, `[PERSON]`; a reason holding
  any is dropped.
- `arthur`: the PII check alone.
- `leaks`: the shape checks alone. The declared material and the reasons are checked
  where they are built; a trace excerpt loses each line `leaks` flags; the facts and
  the policies are sent as built.

When the PII check cannot answer (the engine unreachable or slow, its model not loaded)
the guard goes down for the rest of the analysis: each reason falls back to `leaks`,
and one it flags is dropped. A point the check is asked about besides the reasons
then screens as `leaks` does: the declared
material is built again with `leaks` where it is built, the facts and the policies are
sent as built, and no trace excerpt is sent at all. An engine whose PII models are not
loaded passes every text rather than saying so, so the check is first asked once about
a sample it must flag (CANARY).

Some words the PII check reads as people's data are not (ALLOWED: `Arthur`, `AI agent`,
model names), nor are the names the analysis reads from the traces and sends: its
tools, guardrail spans, models and span names (`ai.toolCall` reads as a URL); more can
be named in ONBOARDING_PII_ALLOW. One is dropped only when it is the whole finding,
compared without case, so an allowed word inside a real name or address (`Arthur
Pendleton`) is still masked. ONBOARDING_PII_SKIP_ENTITIES names entity types not to ask
about: `DATE_TIME` unless set, which also reads durations, weekdays, ids, years and the
dates in model names; set it empty to ask about every type.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Protocol, Sequence

from job_executors.onboarding_evidence import leaks

GUARD_ENV = "ONBOARDING_PII_GUARD"
ALLOW_ENV = "ONBOARDING_PII_ALLOW"
# Entity types the PII check is not asked about, comma-separated (`DATE_TIME`).
SKIP_ENV = "ONBOARDING_PII_SKIP_ENTITIES"
MODES = ("leaks", "arthur", "arthur_then_leaks")
DEFAULT_MODE = "arthur_then_leaks"
POINTS = ("declared", "readers", "recommend", "reasons")
# The points the PII check is asked about, comma-separated; `all` is every point.
CHECK_POINTS_ENV = "ONBOARDING_PII_CHECK_POINTS"
DEFAULT_CHECK_POINTS = "reasons"
# How long the one check on the reasons may take. The reasons are capped
# (onboarding_hybrid.MAX_REASON_CHARS, and at most MAX_POLICIES_OFFERED policies), so the
# longest is about 10,000 characters; past this the check counts as unavailable and
# each reason falls back to `leaks`.
REASONS_TIMEOUT_SECONDS = 15
# The note the report carries when the check gave no verdict.
CHECK_UNAVAILABLE = "pii_check_unavailable"
# Words the PII check reads as a person but that name Arthur, the agent or a model.
ALLOWED = ("Arthur", "AI agent", "Claude", "Gemini", "Mistral")
# Read as durations, weekdays, ids and dates in model names more than as birth dates.
DEFAULT_SKIPPED = "DATE_TIME"
REMOVED_LINE = "[removed]"
# A sample any working PII check flags: asked first, so an engine whose PII models are
# not loaded (it passes every text) is not read as "nothing found".
CANARY = "Please send the contract to Margaret Okafor before Friday."
# The validate route reads at most this many characters of a prompt.
MAX_CHECK_CHARS = 100_000
# How long the canary may take before the check counts as down. A working check
# answers it in under a second; past this the engine is taken to be hanging, and the
# analysis goes on screened by `leaks` alone rather than waiting on every call.
CANARY_TIMEOUT_SECONDS = 10


def guard_mode() -> str:
    mode = (os.environ.get(GUARD_ENV) or DEFAULT_MODE).strip().lower()
    return mode if mode in MODES else DEFAULT_MODE


def check_points() -> list[str]:
    value = os.environ.get(CHECK_POINTS_ENV)
    value = DEFAULT_CHECK_POINTS if value is None else value
    named = [p.strip().lower() for p in value.split(",") if p.strip()]
    if "all" in named:
        return list(POINTS)
    return [p for p in POINTS if p in named]


def skipped_entities() -> list[str]:
    value = os.environ.get(SKIP_ENV)
    value = DEFAULT_SKIPPED if value is None else value
    return [e.strip() for e in value.split(",") if e.strip()]


def allowed_words() -> list[str]:
    named = [w.strip() for w in os.environ.get(ALLOW_ENV, "").split(",") if w.strip()]
    return [*ALLOWED, *named]


class CheckUnavailable(Exception):
    """The PII check gave no verdict; the text it was asked about is not sent."""


class PiiCheck(Protocol):
    def pii_entities(
        self, text: str, timeout: Optional[float] = None
    ) -> list[tuple[str, str]]:
        """(entity type, text found) for each finding; raises CheckUnavailable when the
        check gives no verdict, within `timeout` seconds when given."""
        ...


@dataclass
class PointCounts:
    texts: int = 0
    chars: int = 0
    check_calls: int = 0
    check_seconds: float = 0.0
    masked: Counter[str] = field(default_factory=Counter)
    allowed: int = 0
    lines_removed: int = 0
    identifiers_kept: int = 0
    unlocated: int = 0
    flagged: int = 0  # reasons only: dropped
    unavailable: int = 0

    def record(self) -> dict[str, Any]:
        return {
            "texts": self.texts,
            "chars": self.chars,
            "check_calls": self.check_calls,
            "check_seconds": round(self.check_seconds, 2),
            "masked": dict(sorted(self.masked.items())),
            "allowed": self.allowed,
            "lines_removed": self.lines_removed,
            "identifiers_kept": self.identifiers_kept,
            "unlocated": self.unlocated,
            "flagged": self.flagged,
            "unavailable": self.unavailable,
        }


class PiiGuard:
    """Screens text at the four points, counting what it did; safe to share between
    threads. The counts, never the text, go in the analysis's record."""

    def __init__(
        self,
        mode: str,
        check: Optional[PiiCheck],
        allow: Sequence[str] = (),
        clock: Callable[[], float] = time.monotonic,
        points: Optional[Sequence[str]] = None,
    ) -> None:
        self.mode = mode
        # The points the check is asked about (check_points() unless given).
        self.points = set(check_points() if points is None else points)
        self.check = check
        self.allow = {w.strip().lower() for w in allow if w.strip()}
        self.clock = clock
        self.canary_seconds = 0.0
        self.counts = {p: PointCounts() for p in POINTS}
        self._lock = threading.Lock()
        # Whether the check found the person in CANARY: None until asked, once.
        self._canary: Optional[bool] = None
        self._canary_lock = threading.Lock()
        # Why the check gave no verdict, once it has not: it is not asked again.
        self._down = ""

    @property
    def uses_check(self) -> bool:
        return self.mode in ("arthur", "arthur_then_leaks")

    @property
    def uses_leaks(self) -> bool:
        return self.mode in ("leaks", "arthur_then_leaks")

    def checks(self, point: str) -> bool:
        """Whether the PII check is asked about this point."""
        return self.uses_check and point in self.points

    @property
    def down(self) -> bool:
        """Whether the PII check this mode uses gave no verdict: the analysis then goes
        on screened as in `leaks` mode, with no trace excerpt sent."""
        return self.uses_check and bool(self._down)

    @property
    def leaks_where_built(self) -> bool:
        """Whether the declared material is checked by `leaks` where it is built:
        without the PII check on it (`leaks` mode, a point the check is not asked about,
        or the check down). With it, `leaks` runs after it, here."""
        return self.builds_with_leaks("declared")

    def builds_with_leaks(self, point: str) -> bool:
        """`leaks_where_built`, for any point that builds its text (declared, reasons)."""
        return not self.checks(point) or self.down

    def allow_names(self, names: Iterable[str]) -> None:
        """Adds names the analysis itself sends (the tools, guardrail spans, models and
        span names its traces name) to the words dropped when one is a whole finding."""
        with self._lock:
            self.allow.update(n.strip().lower() for n in names if n.strip())

    def available(self) -> bool:
        """Whether the PII check this mode uses answers, asking the canary when it has
        not been asked yet; True for `leaks`, which uses none."""
        if not self.uses_check:
            return True
        try:
            self._working()
        except CheckUnavailable:
            return False
        return True

    def _went_down(self, why: str) -> None:
        with self._lock:
            self._down = self._down or why or "no verdict"

    def _working(self) -> None:
        """Raises CheckUnavailable unless the check finds the person in CANARY, within
        CANARY_TIMEOUT_SECONDS. An engine whose PII models are not loaded passes every
        text, which would read as "nothing found"; asked once per analysis."""
        with self._canary_lock:
            if self._canary is None:
                started = self.clock()
                failure = ""
                try:
                    found = (
                        self.check.pii_entities(CANARY, timeout=CANARY_TIMEOUT_SECONDS)
                        if self.check
                        else []
                    )
                except CheckUnavailable as e:
                    found, failure = [], str(e)
                self._canary = any(e == "PERSON" for e, _ in found)
                self.canary_seconds = round(self.clock() - started, 2)
                if not self._canary:
                    self._went_down(
                        failure
                        or (
                            "the check found nothing in a known sample"
                            if self.check
                            else "no PII check"
                        )
                    )
        if self._down:
            raise CheckUnavailable(self._down)

    def _entities(
        self, point: str, text: str, timeout: Optional[float] = None
    ) -> list[tuple[str, str]]:
        self._working()
        assert self.check is not None
        found: list[tuple[str, str]] = []
        for part in _parts(text):
            started = self.clock()
            try:
                found += self.check.pii_entities(part, timeout=timeout)
            except CheckUnavailable as e:
                self._went_down(str(e))
                raise
            finally:
                with self._lock:
                    self.counts[point].check_calls += 1
                    self.counts[point].check_seconds += self.clock() - started
        kept = [(e, s) for e, s in found if s.strip().lower() not in self.allow]
        names = [
            (e, s)
            for e, s in kept
            if is_identifier(s) or (point in WRITTEN and is_role(e, s))
        ]
        with self._lock:
            self.counts[point].allowed += len(found) - len(kept)
            self.counts[point].identifiers_kept += len(names)
        return [f for f in kept if f not in names]

    def screen(self, point: str, text: str, leaks_applied: bool = False) -> str:
        """The text as it may be sent: each finding of the PII check masked, then each
        line `leaks` flags replaced, by mode. `leaks_applied`: the text was built with
        `leaks` where it is built (`leaks_where_built`).

        Raises CheckUnavailable (and counts it) when the PII check gives no verdict,
        then or before, and the text may not go as it is: a trace excerpt, never sent
        unscreened, and declared material built without `leaks`, which the caller
        builds again with it. The facts and the policies, and declared material built
        with `leaks`, then go as built, as in `leaks` mode."""
        with self._lock:
            self.counts[point].texts += 1
            self.counts[point].chars += len(text)
        if self.checks(point) and not self.down:
            try:
                found = self._entities(point, text)
            except CheckUnavailable:
                pass
            else:
                text, unlocated = mask(text, found)
                with self._lock:
                    self.counts[point].masked.update(e for e, _ in found)
                    self.counts[point].unlocated += unlocated
        if self.checks(point) and self.down:
            if point == "readers" or (point == "declared" and not leaks_applied):
                with self._lock:
                    self.counts[point].unavailable += 1
                raise CheckUnavailable(self._down)
            return text
        # Without the check on it, the declared material was checked as it was built,
        # and the facts and the policies are sent as built.
        if self.uses_leaks and (point == "readers" or self.checks(point)):
            lines = text.split("\n")
            kept = [REMOVED_LINE if leaks(line) else line for line in lines]
            with self._lock:
                self.counts[point].lines_removed += sum(
                    a != b for a, b in zip(lines, kept)
                )
            text = "\n".join(kept)
        return text

    def flag(self, point: str, texts: Sequence[str]) -> dict[str, str]:
        """For each text that may not be kept, why: `pii` (the PII check found
        something), `leak` (`leaks` flagged it after the check), or
        or, when the check gives no verdict within REASONS_TIMEOUT_SECONDS, `leak` for
        each text `leaks` flags: the texts fall back to the shape checks, as they were
        before the check, so the reasons still show on an engine whose PII models are not
        loaded (names are then not looked for). One check call for all of them. Without the PII check on this point (`leaks` mode, or not
        asked about) the texts are checked by `leaks` where they are built, so none is
        flagged here."""
        texts = [t for t in dict.fromkeys(texts) if t]
        if not texts or not self.checks(point):
            return {}
        with self._lock:
            self.counts[point].texts += len(texts)
            self.counts[point].chars += sum(len(t) for t in texts)
        try:
            if self.down:
                raise CheckUnavailable(self._down)
            found = self._entities(
                point, "\n".join(texts), timeout=REASONS_TIMEOUT_SECONDS
            )
        except CheckUnavailable:
            fallback = {t: "leak" for t in texts if leaks(t)}
            with self._lock:
                self.counts[point].unavailable += 1
                self.counts[point].flagged += len(fallback)
            return fallback
        out: dict[str, str] = {}
        for t in texts:
            hits = [
                e
                for e, s in set(found)
                if (pattern := finding_pattern(s)) is not None and pattern.search(t)
            ]
            if hits:
                out[t] = "pii"
                with self._lock:
                    self.counts[point].masked.update(hits)
            elif self.uses_leaks and leaks(t):
                out[t] = "leak"
        with self._lock:
            self.counts[point].flagged += len(out)
        return out

    def record(self) -> dict[str, Any]:
        """What the guard did, for the analysis's step: counts only."""
        return {
            "mode": self.mode,
            "points": sorted(self.points),
            "allow_words": len(self.allow),
            "check_working": self._canary,
            "canary_seconds": self.canary_seconds,
            "check_down": self.down,
            **{p: c.record() for p, c in self.counts.items() if c.texts},
        }


def finding_pattern(span: str) -> Optional[re.Pattern[str]]:
    """Where a finding is in the text sent to the check. The check reports it as it
    read it, with its punctuation cleaned out (`100 Example Street Suite 300
    Springfield` for "100 Example Street, Suite 300, Springfield", `415 555-0132` for
    "(415) 555-0132"), so its letters and digits are matched in order with anything else but
    a line break between them."""
    words = re.findall(r"[^\W_]+", span)
    if not words:
        return None
    return re.compile(
        r"(?<![^\W_])" + _BETWEEN.join(map(re.escape, words)) + r"(?![^\W_])"
    )


_BETWEEN = r"(?:[^\w\n]|_)*"


def is_identifier(span: str) -> bool:
    """A finding shaped like a code identifier (`get_candidate`, `send_email`): a name
    the analysis itself sends, a tool's or a span's, never a person's."""
    return "_" in span and not re.search(r"[\s@]", span.strip())


# Points whose text a developer, the org or the model wrote, where a person's name is
# capitalised: the declared material, the facts and policies, and the reasons. Trace
# excerpts are what users typed, where it may not be.
WRITTEN = ("declared", "recommend", "reasons")


def is_role(entity: str, span: str) -> bool:
    """A PERSON finding with no capital letter: a role (`internal staff`, `the
    caller`, `account owner`), not a name, in text where names are capitalised."""
    return entity == "PERSON" and not any(c.isupper() for c in span)


def mask(text: str, found: Sequence[tuple[str, str]]) -> tuple[str, int]:
    """Every occurrence of each finding replaced by its entity type, longest first, so
    a name inside a longer finding goes with it; with how many findings could not be
    found in the text as reported, whose words were then masked one by one."""
    unlocated = 0
    for entity, span in sorted(set(found), key=lambda f: (-len(f[1]), f)):
        pattern = finding_pattern(span)
        if pattern is None:
            continue
        text, n = pattern.subn(f"[{entity}]", text)
        if n == 0:
            unlocated += 1
            for word in re.findall(r"[^\W_]{2,}", span):
                text = re.sub(
                    r"(?<![^\W_])" + re.escape(word) + r"(?![^\W_])",
                    f"[{entity}]",
                    text,
                )
    return text, unlocated


def _parts(text: str) -> list[str]:
    """The text in pieces the validate route reads whole, cut between lines."""
    if len(text) <= MAX_CHECK_CHARS:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.split("\n"):
        line = line[:MAX_CHECK_CHARS]
        if current and size + len(line) + 1 > MAX_CHECK_CHARS:
            parts.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        parts.append("\n".join(current))
    return parts


def guard_for(client: Any, mode: Optional[str] = None) -> PiiGuard:
    """The guard for this analysis: the engine client's PII check when the mode uses
    one. A client without one leaves the check down, so the analysis is screened by
    `leaks` alone and sends no trace excerpt."""
    mode = mode or guard_mode()
    check = client if hasattr(client, "pii_entities") else None
    return PiiGuard(mode, check, allowed_words())
