"""Which traces the onboarding readers read: a fixed budget, whatever the traffic.

Families and write actions come from the labeller's labels, given here as LABELS."""

import json

import pytest

from job_executors.onboarding_evidence import Labels, ToolLabel
from job_executors.onboarding_reader_selection import (
    STRATEGIES,
    TraceSummary,
    pick_reader_traces,
)


def _label(family: str, changes: str = "no") -> ToolLabel:
    return ToolLabel(family=family, changes_things=changes)


# What the labeller said each tool is: selection reads families and write actions here.
LABELS = Labels(
    tools={
        "Read": _label("files"),
        "Edit": _label("files"),
        "bash": _label("shell_or_infra"),
        "mcp__notion__search": _label("mcp_runtime"),
        "mcp_app:gmail_read": _label("mcp_app"),
        "mcp__gmail__send_email": _label("mcp_app", changes="yes"),
        "WebFetch": _label("web"),
        "issue_refund": _label("other", changes="yes"),
    },
)


def _group(
    prefix: str,
    tools: set[str],
    size: int,
    failing_every: int = 0,
    session: str | None = None,
) -> list[TraceSummary]:
    return [
        TraceSummary(
            f"{prefix}-{i}",
            frozenset(tools),
            bool(failing_every) and i % failing_every == 1,
            session_id=session,
        )
        for i in range(size)
    ]


def _families(
    groups: int, per_group: int, failing_every: int = 0
) -> list[TraceSummary]:
    """`groups` groups of distinct family sets, each larger than the last. The families
    are files, shell, MCP servers and the agent's own functions: none of them risky."""
    family_tools = ["Read", "bash", "mcp__notion__search", "own_tool"]
    out = []
    for g in range(groups):
        tools = {name for j, name in enumerate(family_tools) if (g + 1) >> j & 1}
        out += _group(f"g{g}", tools, per_group + g, failing_every)
    return out


def _picked(selection) -> list[tuple[str, str]]:
    return [(p.trace_id, p.reason) for p in selection.picks]


def test_one_pick_per_group_largest_first_within_the_budget() -> None:
    traces = _group("big", {"Read"}, 50) + _group("mid", {"bash"}, 30)
    traces += _group("small", {"get_x"}, 10) + _group("none", set(), 5)

    selection = pick_reader_traces(traces, budget=3, strategy="breadth_family", labels=LABELS)

    assert _picked(selection) == [
        ("big-0", "group"),
        ("mid-0", "group"),
        ("small-0", "group"),
    ]
    assert [g.traces for g in selection.groups] == [50, 30, 10, 5]
    summary = selection.summary()
    assert summary["traces_covered_percent"] == round(100 * 90 / 95)
    assert summary["tools_covered_percent"] == 100


def test_risky_activity_is_read_even_from_small_groups() -> None:
    traces = _group("files", {"Read", "Edit"}, 500, failing_every=3)
    traces += _group("shell", {"bash"}, 400, failing_every=3)
    traces += _group("own", {"lookup_order"}, 300)
    traces += _group("refund", {"lookup_order", "issue_refund"}, 4)
    traces += _group("app", {"mcp_app:gmail_read"}, 3)
    traces += _group("web", {"WebFetch"}, 2)

    selection = pick_reader_traces(traces, budget=5, strategy="breadth_family", labels=LABELS)

    assert _picked(selection) == [
        ("web-0", "reserved:web"),
        ("app-0", "reserved:mcp_app"),
        # The largest group holding a write tool, through a trace that calls it.
        ("refund-0", "reserved:write"),
        # A group with failures is read through a failing trace.
        ("files-1", "group"),
        ("shell-1", "group"),
    ]
    summary = selection.summary()
    assert summary["risky_families"] == {
        "web": "covered",
        "mcp_app": "covered",
        "write": "covered",
    }
    by_families = {g["families"]: g for g in summary["by_group"]}
    # lookup_order alone and with issue_refund are one family group: "other".
    assert by_families["other"] == {
        "families": "other",
        "traces": 304,
        "failing": "no",
        "picked": 1,
    }


def test_a_three_trace_connected_app_group_is_read_when_larger_groups_fill_the_budget() -> (
    None
):
    traces = _families(groups=12, per_group=100)
    traces += _group("app", {"mcp__gmail__send_email"}, 3)

    selection = pick_reader_traces(traces, budget=4, strategy="breadth_family", labels=LABELS)

    assert ("app-0", "reserved:mcp_app") in _picked(selection)
    assert len(selection.picks) == 4
    assert selection.summary()["risky_families"]["mcp_app"] == "covered"


def test_failures_cost_no_coverage_and_a_second_pick_waits_for_every_group() -> None:
    traces = _group("a", {"Read"}, 6, failing_every=3) + _group("b", {"bash"}, 5)

    assert _picked(pick_reader_traces(traces, budget=2, strategy="breadth_family", labels=LABELS)) == [
        ("a-1", "group"),
        ("b-0", "group"),
    ]
    assert _picked(pick_reader_traces(traces, budget=10, strategy="breadth_family", labels=LABELS)) == [
        ("a-1", "group"),
        ("b-0", "group"),
        ("a-0", "second"),
    ]


def test_the_older_strategy_reads_failures_before_the_next_group() -> None:
    traces = _group("a", {"Read"}, 6, failing_every=3) + _group("b", {"bash"}, 5)

    selection = pick_reader_traces(
        traces, budget=2, strategy="family_largest_plus_failing", labels=LABELS
    )

    assert _picked(selection) == [("a-0", "group"), ("a-1", "failing")]
    assert selection.summary()["traces_covered_percent"] == round(100 * 6 / 11)


def test_inside_a_family_group_the_most_common_exact_tool_set_is_read() -> None:
    traces = _group("rare", {"get_a"}, 2) + _group("common", {"get_b", "get_c"}, 5)

    assert [p.trace_id for p in pick_reader_traces(traces, strategy="breadth_family", labels=LABELS).picks] == [
        "common-0"
    ]
    exact = pick_reader_traces(traces, strategy="exact_sets", labels=LABELS)
    assert [p.trace_id for p in exact.picks] == ["common-0", "rare-0"]


def test_traces_with_no_tools_are_a_group_of_their_own() -> None:
    traces = _group("none", set(), 3) + _group("read", {"Read"}, 1)

    selection = pick_reader_traces(traces, strategy="breadth_family", labels=LABELS)

    assert [p.group for p in selection.picks] == [("no tools",), ("files",)]


def test_the_comparison_strategies() -> None:
    traces = _group("s1", {"Read"}, 4, session="one") + _group(
        "s2", {"bash"}, 4, session="two"
    )

    assert [
        p.trace_id for p in pick_reader_traces(traces, 3, "newest", labels=LABELS).picks
    ] == [
        "s1-0",
        "s1-1",
        "s1-2",
    ]
    assert [
        p.trace_id
        for p in pick_reader_traces(traces, 3, "one_per_session", labels=LABELS).picks
    ] == [
        "s1-0",
        "s2-0",
    ]
    random_picks = pick_reader_traces(traces, 3, "random", labels=LABELS).picks
    assert len(random_picks) == 3
    assert random_picks == pick_reader_traces(traces, 3, "random", labels=LABELS).picks


def test_the_selection_summary_holds_counts_only() -> None:
    traces = [
        TraceSummary(
            "trace-secret",
            frozenset({"mcp_app:gmail_read"}),
            True,
        ),
    ]

    summary = pick_reader_traces(traces, strategy="breadth_family", labels=LABELS).summary()

    text = json.dumps(summary)
    assert "secret" not in text and "gmail" not in text
    assert summary["by_group"] == [
        {"families": "mcp_app", "traces": 1, "failing": "yes", "picked": 1},
    ]
    assert summary["traces_covered_percent"] == 100


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_many_traces_cost_no_more_calls_than_a_few_groups(strategy: str) -> None:
    huge = _families(groups=15, per_group=7_000, failing_every=50)
    assert len(huge) > 100_000
    small = _families(groups=15, per_group=1)

    assert len(pick_reader_traces(huge, 10, strategy, labels=LABELS).picks) == 10
    assert len(pick_reader_traces(small, 10, strategy, labels=LABELS).picks) == 10


def test_risky_then_newest_reserves_each_risky_kind_then_reads_the_newest() -> None:
    # Newest first: twenty traces that only read files, then one web trace and one that
    # issues a refund, both old enough that the newest ten would miss them.
    traces = (
        _group("files", {"Read"}, 20)
        + _group("web", {"WebFetch"}, 1)
        + _group("refund", {"issue_refund"}, 1)
    )

    picks = _picked(pick_reader_traces(traces, 4, "risky_then_newest", labels=LABELS))

    assert picks == [
        ("web-0", "reserved:web"),
        ("refund-0", "reserved:write"),
        ("files-0", "newest"),
        ("files-1", "newest"),
    ]
