"""Which traces the onboarding readers read: a fixed budget, never more as traces grow.

Readers send trace content to the default model (the customer's own provider), so they
run only when the profile cannot tell, unless ONBOARDING_READERS is `off`, and read at
most ONBOARDING_READER_BUDGET traces (default 10)
however many traces the agent has. ONBOARDING_READER_STRATEGY chooses how:

Tool families and write actions are the labeller's (`onboarding_tool_labels`), not
code's; an unlabelled tool counts as `other`.

- breadth_family (default): group traces by the families of the tools they call
  (`no tools` is a group). First, each risky kind of activity present (web tools,
  connected-app tools, a tool that changes things) gets one pick, from the largest group
  that holds it, however small. Then every other group gets one pick, largest first.
  A group with failing traces is read through a failing trace, which costs it no
  coverage. Only when every group has its pick does budget left over give a group with
  failures a second pick, its representative trace with no error, largest first.
- family_largest_plus_failing: the same groups and reservations, but each group, largest
  first, takes its representative and then one failing trace before the next group.
- exact_sets: group by the exact set of tools; one pick per group and one failing trace,
  largest first; no reservations.
- risky_then_newest: the same reservations as breadth_family, one pick for each risky
  kind present, then the newest traces until the budget is spent. Not the default: it
  covers more tools but always spends the whole budget.
- newest, random, one_per_session: baseline strategies, not used by default.

The selection's summary is counts only, so it can be shown before any reader runs.
"""

from __future__ import annotations

import os
import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from job_executors.onboarding_evidence import Labels

READER_BUDGET_ENV = "ONBOARDING_READER_BUDGET"
READER_STRATEGY_ENV = "ONBOARDING_READER_STRATEGY"
DEFAULT_READER_BUDGET = 10
DEFAULT_STRATEGY = "breadth_family"
STRATEGIES = (
    "risky_then_newest",
    "breadth_family",
    "family_largest_plus_failing",
    "exact_sets",
    "newest",
    "random",
    "one_per_session",
)
NO_TOOLS = "no tools"
# Kinds of activity that always get a reader when present, in this order.
RISKY = ("web", "mcp_app", "write")


@dataclass(frozen=True)
class TraceSummary:
    """What reader selection needs of one trace: no content."""

    trace_id: str
    tools: frozenset[str]  # public names, connector ids stripped
    failing: bool
    retrieval: bool = False
    session_id: Optional[str] = None


@dataclass(frozen=True)
class ReaderPick:
    group: tuple[str, ...]  # the trace's family set
    trace_id: str
    reason: str  # reserved:<risk>, group, failing, second, or the strategy's name


@dataclass(frozen=True)
class GroupSummary:
    """Counts only, safe to show before any reader runs."""

    families: tuple[str, ...]
    traces: int
    picked: int
    failing: bool


@dataclass(frozen=True)
class ReaderSelection:
    strategy: str
    budget: int
    picks: list[ReaderPick]
    groups: list[GroupSummary]  # family groups, largest first
    tools_total: int
    tools_covered: int
    risky: dict[str, str]  # risk -> "covered", "missed"; absent risks left out

    def summary(self) -> dict[str, Any]:
        traces = sum(g.traces for g in self.groups)
        covered = sum(g.traces for g in self.groups if g.picked)
        return {
            "strategy": self.strategy,
            "budget": self.budget,
            "groups": len(self.groups),
            "traces": traces,
            "picked": len(self.picks),
            "traces_covered_percent": round(100 * covered / traces) if traces else 0,
            "tools_covered_percent": (
                round(100 * self.tools_covered / self.tools_total)
                if self.tools_total
                else 100
            ),
            "risky_families": dict(self.risky),
            "by_group": [
                {
                    "families": "+".join(g.families),
                    "traces": g.traces,
                    "failing": "yes" if g.failing else "no",
                    "picked": g.picked,
                }
                for g in self.groups
            ],
        }


def family_key(
    tools: Iterable[str], retrieval: bool = False, labels: Optional[Labels] = None
) -> tuple[str, ...]:
    """A trace's group: the families of the tools it calls, as labelled."""
    labels = labels or Labels()
    families = {labels.tool(t).family for t in tools if t}
    if retrieval:
        families.add("retrieval")
    return tuple(sorted(families)) or (NO_TOOLS,)


def tool_set_key(tools: Iterable[str]) -> tuple[str, ...]:
    """The exact set of tools a trace calls."""
    return tuple(sorted({t for t in tools if t}))


def reader_budget() -> int:
    try:
        return max(0, int(os.environ.get(READER_BUDGET_ENV) or DEFAULT_READER_BUDGET))
    except ValueError:
        return DEFAULT_READER_BUDGET


def reader_strategy() -> str:
    strategy = os.environ.get(READER_STRATEGY_ENV) or DEFAULT_STRATEGY
    return strategy if strategy in STRATEGIES else DEFAULT_STRATEGY


def _has_risk(t: TraceSummary, risk: str, labels: Labels) -> bool:
    if risk == "write":
        return any(labels.tool(name).changes_things == "yes" for name in t.tools)
    return risk in family_key(t.tools, labels=labels)


@dataclass
class _Group:
    key: tuple[str, ...]
    traces: list[TraceSummary] = field(default_factory=list)

    def representative(self) -> TraceSummary:
        """The first trace with no error from the group's most common exact tool set."""
        sets = Counter(tool_set_key(t.tools) for t in self.traces)
        top = min(sets, key=lambda k: (-sets[k], k))
        in_top = [t for t in self.traces if tool_set_key(t.tools) == top]
        return next((t for t in in_top if not t.failing), in_top[0])

    def first_failing(
        self, where: Callable[[TraceSummary], bool] = lambda t: True
    ) -> Optional[TraceSummary]:
        return next((t for t in self.traces if t.failing and where(t)), None)

    @property
    def failing(self) -> bool:
        return any(t.failing for t in self.traces)


def _groups(
    traces: list[TraceSummary], key: Callable[[TraceSummary], tuple[str, ...]]
) -> list[_Group]:
    groups: dict[tuple[str, ...], _Group] = {}
    for t in traces:
        k = key(t)
        groups.setdefault(k, _Group(k)).traces.append(t)
    return sorted(groups.values(), key=lambda g: (-len(g.traces), g.key))


class _Picker:
    def __init__(self, budget: int, labels: Labels) -> None:
        self.budget = budget
        self.labels = labels
        self.picks: list[ReaderPick] = []
        self.taken: set[str] = set()
        self.read: Counter[tuple[str, ...]] = Counter()

    def take(self, g: _Group, t: Optional[TraceSummary], reason: str) -> None:
        if t is None or len(self.picks) >= self.budget or t.trace_id in self.taken:
            return
        self.picks.append(
            ReaderPick(
                family_key(t.tools, t.retrieval, self.labels), t.trace_id, reason
            )
        )
        self.taken.add(t.trace_id)
        self.read[g.key] += 1


def _reserve(picker: _Picker, groups: list[_Group], prefer_failing: bool) -> None:
    labels = picker.labels
    for risk in RISKY:
        holding = [
            g for g in groups if any(_has_risk(t, risk, labels) for t in g.traces)
        ]
        if not holding:
            continue
        g = holding[0]
        if risk != "write" and picker.read[g.key]:
            continue  # every trace in the group shows the risk; it is read already
        showing = [t for t in g.traces if _has_risk(t, risk, labels)]
        if risk == "write" and any(t.trace_id in picker.taken for t in showing):
            continue
        if risk == "write":
            ok = next((t for t in showing if not t.failing), showing[0])
            failing = next((t for t in showing if t.failing), None)
        else:
            ok, failing = g.representative(), g.first_failing()
        picker.take(g, (failing or ok) if prefer_failing else ok, f"reserved:{risk}")


def pick_reader_traces(
    traces: Iterable[TraceSummary],
    budget: int = DEFAULT_READER_BUDGET,
    strategy: str = DEFAULT_STRATEGY,
    labels: Optional[Labels] = None,
) -> ReaderSelection:
    """The traces the readers read, newest first in `traces`; at most `budget` of them,
    however many traces there are. See the module's docstring for the strategies."""
    traces = list(traces)
    labels = labels or Labels()
    families = _groups(traces, lambda t: family_key(t.tools, t.retrieval, labels))
    picker = _Picker(budget, labels)
    if strategy == "breadth_family":
        _reserve(picker, families, prefer_failing=True)
        for g in families:
            if not picker.read[g.key]:
                picker.take(g, g.first_failing() or g.representative(), "group")
        for g in families:
            if g.failing and picker.read[g.key] == 1:
                picked = next(t for t in g.traces if t.trace_id in picker.taken)
                second = g.representative() if picked.failing else g.first_failing()
                picker.take(g, second, "second")
    elif strategy == "family_largest_plus_failing":
        _reserve(picker, families, prefer_failing=False)
        for g in families:
            if not picker.read[g.key]:
                picker.take(g, g.representative(), "group")
            if picker.read[g.key]:
                picker.take(g, g.first_failing(), "failing")
    elif strategy == "exact_sets":
        for g in _groups(traces, lambda t: tool_set_key(t.tools) or (NO_TOOLS,)):
            picker.take(g, g.representative(), "group")
            picker.take(g, g.first_failing(), "failing")
    elif strategy == "risky_then_newest":
        _reserve(picker, families, prefer_failing=True)
        for t in traces:
            if len(picker.picks) >= budget:
                break
            picker.take(_Group(()), t, "newest")
    elif strategy == "newest":
        for t in traces[:budget]:
            picker.take(_Group(()), t, strategy)
    elif strategy == "random":
        for t in random.Random(0).sample(traces, min(budget, len(traces))):
            picker.take(_Group(()), t, strategy)
    elif strategy == "one_per_session":
        seen: set[str] = set()
        for t in traces:
            session = t.session_id or f"trace:{t.trace_id}"
            if session not in seen:
                seen.add(session)
                picker.take(_Group(()), t, strategy)
    else:
        raise ValueError(f"Unknown reader strategy {strategy}")

    taken = picker.taken
    by_id = {t.trace_id: t for t in traces}
    all_tools = {name for t in traces for name in tool_set_key(t.tools)}
    covered_tools = {name for tid in taken for name in tool_set_key(by_id[tid].tools)}
    risky = {}
    for risk in RISKY:
        if any(_has_risk(t, risk, labels) for t in traces):
            risky[risk] = (
                "covered"
                if any(_has_risk(by_id[tid], risk, labels) for tid in taken)
                else "missed"
            )
    groups = [
        GroupSummary(
            g.key,
            len(g.traces),
            sum(t.trace_id in taken for t in g.traces),
            g.failing,
        )
        for g in families
    ]
    return ReaderSelection(
        strategy=strategy,
        budget=budget,
        picks=picker.picks,
        groups=groups,
        tools_total=len(all_tools),
        tools_covered=len(covered_tools),
        risky=risky,
    )
