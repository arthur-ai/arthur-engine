"""The three-step analysis's reading and outlining, on small hand-made spans: no
network, the engine is a function that answers from a dict."""

import json
from typing import Any, Mapping

import pytest

from services.onboarding.outline import (
    CUT_SHORT,
    MAX_STEPS,
    MAX_TOOL_LINES,
    TOOLS_CHARS,
    TRACE_CHARS,
    TRACES_CHARS,
    activity_text,
    already_in_place_text,
    choose,
    fit_outlines,
    hard_cut,
    model_call_filters,
    more_to_show,
    nothing_to_show,
    outline,
    parse_recommendation,
    parse_understanding,
    read_declared,
    readable_name,
    recommend_blanks,
    tally,
    tool_names,
    tools_text,
    understand_blanks,
    understand_more_blanks,
)
from services.onboarding.read import (
    SPAN_CONTENT_CHARS,
    cut_content,
    plain_text,
    read_span_rows,
    read_trace_list,
    read_whole_trace,
    read_widening_window,
    window_line,
)

pytestmark = pytest.mark.unit_tests


def pick(t: Any, n: int = 20) -> list[str]:
    """The trace ids `choose` picks, without why."""
    return [trace_id for trace_id, _ in choose(t, n)]


def pick_more(t: Any, already: list[str], n: int = 20) -> list[str]:
    """The trace ids `choose` picks after `already`, without why."""
    return [trace_id for trace_id, _ in choose(t, n, already)]


PNG = "iVBORw0KGgo" + "A" * 400


def _row(
    trace_id: str,
    kind: str | None,
    name: str,
    status: str = "Ok",
    ms: float = 10.0,
    given: str = "",
    returned: str = "",
) -> dict[str, Any]:
    return {
        "trace_id": trace_id,
        "span_kind": kind,
        "span_name": name,
        "status_code": status,
        "start_time": "2026-11-01T00:00:00",
        "duration_ms": ms,
        "input_content": given,
        "output_content": returned,
    }


def _trace_row(trace_id: str, session: str | None = None, user: str | None = None):
    return {
        "trace_id": trace_id,
        "session_id": session,
        "user_id": user,
        "start_time": "2026-11-01T00:00:00",
        "total_token_count": 10,
        "total_token_cost": 0.5,
    }


def _llm(
    span_id: str,
    start: int,
    messages: list[dict[str, Any]],
    output: dict[str, Any],
    tools: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "span_id": span_id,
        "parent_span_id": "root",
        "span_kind": "LLM",
        "span_name": "model",
        "status_code": "Ok",
        "start_time": f"2026-11-01T00:00:{start:02d}",
        "raw_data": {
            "attributes": {
                "llm": {
                    "model_name": "small-model",
                    "input_messages": [{"message": m} for m in messages],
                    "output_messages": [{"message": output}],
                    "tools": tools or [],
                },
            },
        },
    }


def _tool(span_id: str, start: int, name: str, status: str = "Ok", **attributes: Any):
    return {
        "span_id": span_id,
        "parent_span_id": "root",
        "span_kind": "TOOL",
        "span_name": name,
        "status_code": status,
        "start_time": f"2026-11-01T00:00:{start:02d}",
        "input_content": '{"q": "socks"}',
        "output_content": '{"found": 3}',
        "raw_data": {"attributes": {"tool": attributes} if attributes else {}},
    }


def _root(ask: str = "any socks?", answer: str = "Three pairs.") -> dict[str, Any]:
    return {
        "span_id": "root",
        "parent_span_id": None,
        "span_kind": "CHAIN",
        "span_name": "turn",
        "status_code": "Ok",
        "start_time": "2026-11-01T00:00:00",
        "input_content": ask,
        "output_content": answer,
        "raw_data": {"attributes": {}},
    }


def _call(name: str, call_id: str = "") -> dict[str, Any]:
    return {
        "tool_call": {"id": call_id, "function": {"name": name, "arguments": "{}"}},
    }


# ---------------------------------------------------------------- reading


def test_the_three_addresses_are_read_through_the_injected_get() -> None:
    asked: list[tuple[str, Mapping[str, Any]]] = []
    nested = {**_root(), "children": [_tool("t1", 2, "search")]}

    def get(path: str, params: Mapping[str, Any]) -> Any:
        asked.append((path, params))
        if path == "/api/v1/traces":
            return {"traces": [_trace_row("a"), _trace_row("b")]}
        if path == "/api/v1/traces/spans":
            other = _row("not-read", "TOOL", "search")
            return {"spans": [_row("a", "TOOL", "search", given="word " * 300), other]}
        return {"trace_id": "a", "root_spans": [nested]}

    traces = read_trace_list(
        get, "task-1", "2026-10-01T00:00:00", "2026-12-01T00:00:00"
    )
    rows = read_span_rows(get, "task-1", traces, "2026-12-01T00:00:00Z")
    whole = read_whole_trace(get, "a")

    assert [t["trace_id"] for t in traces] == ["a", "b"]
    assert asked[0][1]["task_ids"] == "task-1" and asked[0][1]["page_size"] == 500
    assert asked[0][1]["start_time"] == "2026-10-01T00:00:00.000000Z"
    # Only the spans of the traces listed, each content field cut as the page arrives.
    assert [r["trace_id"] for r in rows] == ["a"]
    assert len(rows[0]["input_content"]) == SPAN_CONTENT_CHARS
    assert "raw_data" not in rows[0]
    assert asked[1][1]["start_time"] == "2026-11-01T00:00:00.000000Z"
    assert [s["span_id"] for s in whole] == ["root", "t1"]
    assert asked[2][0] == "/api/v1/traces/a"


def test_span_pages_are_read_until_a_short_one() -> None:
    pages: list[int] = []

    def get(path: str, params: Mapping[str, Any]) -> Any:
        pages.append(params["page"])
        full = params["page"] < 2
        return {"spans": [_row("a", "LLM", "model")] * (2 if full else 1)}

    rows = read_span_rows(get, "task-1", [_trace_row("a")], "2026-12-01", page_size=2)

    assert pages == [0, 1, 2]
    assert len(rows) == 5


def test_non_text_content_is_replaced() -> None:
    assert plain_text(f"see data:image/png;base64,{PNG} here") == "see [image] here"
    assert plain_text(f'{{"file": "{PNG}"}}') == '{"file": "[image]"}'
    assert plain_text("blob " + "Zm9v" * 100) == "blob [binary]"
    assert plain_text("data:application/pdf;base64,JVBERi0x") == "[binary]"
    assert plain_text("a short id 9f8a7c6b5d4e3f2a stays") == (
        "a short id 9f8a7c6b5d4e3f2a stays"
    )
    # Replaced before the cut, so no half of an image is left behind.
    assert cut_content(PNG * 20) == "[image]"


# ---------------------------------------------------------------- tallies


def test_tools_are_tallied_with_failures_median_and_one_example() -> None:
    traces = [
        _trace_row("a", session="s1", user="u1"),
        _trace_row("b", session="s1", user="u1"),
        _trace_row("c", session="s2", user="u2"),
    ]
    spans = [
        _row("a", "AGENT", "helper"),
        _row("a", "LLM", "model"),
        _row("a", "TOOL", "search", ms=10, given='{"q": "socks"}', returned="3"),
        _row("a", "TOOL", "search", status="Error", ms=30, given='{"q": "hats"}'),
        _row("b", "TOOL", "search", ms=20),
        _row("b", "TOOL", "refund", status="STATUS_CODE_ERROR", ms=5),
        _row("b", "RETRIEVER", "handbook"),
        _row("c", None, "step"),
    ]

    t = tally(traces, spans)

    assert t.kinds == {"TOOL": 4, "LLM": 1, "AGENT": 1, "RETRIEVER": 1, "(none)": 1}
    assert (t.tools["search"].calls, t.tools["search"].failed) == (3, 1)
    assert t.tools["search"].median_ms == 20
    assert t.tools["search"].example == ('{"q": "socks"}', "3")
    assert t.tools["refund"].failed == 1
    assert t.failing_traces == {"a", "b"}
    assert t.no_tool_traces == 1
    assert (t.sessions, t.users, t.returning_sessions) == (2, 2, 1)
    assert t.agent_names == {"helper": 1}
    blanks = understand_blanks(t, read_declared([]), [])
    assert "traces with a failed step: 2 of 3" in blanks["activity"]
    assert "traces that use no tool: 1 of 3" in blanks["activity"]
    assert "2 sessions (1 with more than one trace), 2 users" in blanks["activity"]
    assert "also seen: retriever steps" in blanks["activity"]
    assert "agent names: helper" in blanks["activity"]
    assert "search  3 calls, 1 failed, median 20 ms  in: " in blanks["tools"]


def test_the_tool_table_gives_full_lines_to_the_most_called_tools_only() -> None:
    spans = [
        _row("a", "TOOL", f"tool_{i:02d}", given="in")
        for i in range(MAX_TOOL_LINES + 5)
        for _ in range(MAX_TOOL_LINES + 5 - i)
    ]

    lines = tools_text(tally([_trace_row("a")], spans)).splitlines()

    assert lines[0].startswith("30 tools, ")
    assert len(lines) == 1 + MAX_TOOL_LINES + 1
    assert lines[1].startswith("  tool_00  30 calls, 0 failed")
    assert all("  in: " in line for line in lines[1 : MAX_TOOL_LINES + 1])
    assert lines[-1] == (
        "  and 5 more: tool_25 5, tool_26 4, tool_27 3, tool_28 2, tool_29 1"
    )


# ---------------------------------------------------------------- picking


def test_the_tools_are_covered_first_then_other_differences_fill_the_rest() -> None:
    traces = [_trace_row(i) for i in ("a1", "a2", "a3", "b1", "b2", "c1", "none")]
    spans = [
        *[_row(i, "TOOL", "search") for i in ("a1", "a2", "a3")],
        _row("a3", "TOOL", "search", status="Error"),
        *[_row(i, "TOOL", name) for i in ("b1", "b2") for name in ("search", "pay")],
        _row("c1", "TOOL", "pay"),
        _row("none", "LLM", "model", given="hello"),
    ]
    t = tally(traces, spans)

    picked = choose(t)

    # b1 alone shows both tools; then a failure, then new entry points, then length.
    assert picked == [
        ("b1", "tools+2"),
        ("a3", "error"),
        ("c1", "entry"),
        ("none", "entry"),
        ("b2", "longest"),
        ("a1", "shortest"),
        ("a2", "newest"),
    ]
    assert pick(t, n=2) == ["b1", "a3"]
    # The follow-up goes on with traces not sent yet.
    assert pick_more(t, ["b1", "a3"], n=3) == ["c1", "none", "b2"]


def test_greedy_cover_takes_the_trace_adding_most_new_tools() -> None:
    sets = {
        "t1": ["a", "b", "c"],
        "t2": ["a", "b"],
        "t3": ["d"],
        "t4": ["c", "d", "e"],
        "t5": ["a"],
    }
    spans = [_row(i, "TOOL", name) for i, names in sets.items() for name in names]

    picked = choose(tally([_trace_row(i) for i in sets], spans), n=3)

    # Then a trace that starts somewhere new.
    assert picked == [("t1", "tools+3"), ("t4", "tools+2"), ("t3", "entry")]


def test_the_fill_takes_one_trace_per_error_agent_path_and_session() -> None:
    def failing(trace_id: str, message: str) -> dict[str, Any]:
        return {
            **_row(trace_id, "LLM", "model", status="Error", given="hi"),
            "status_message": message,
        }

    traces = [
        _trace_row("e1", session="s1"),
        _trace_row("e2", session="s1"),
        _trace_row("e3", session="s2"),
        _trace_row("g1", session="s3"),
        _trace_row("g2", session="s3"),
        _trace_row("g3", session="s3"),
    ]
    spans = [
        failing("e1", "timed out"),
        failing("e2", "timed out"),
        failing("e3", "not found"),
        *[_row(i, "AGENT", "Triage", given="x") for i in ("g1", "g2", "g3")],
        _row("g2", "AGENT", "Billing"),
    ]

    picked = choose(tally(traces, spans), n=6)

    assert picked[:4] == [
        ("e1", "error"),
        ("e3", "error"),
        ("g1", "agents"),
        ("g2", "agents"),
    ]
    # Then the longest and the shortest left; every session is shown already.
    assert [why for _, why in picked[4:]] == ["longest", "shortest"]


def test_sessions_with_several_traces_come_first() -> None:
    sessions = {"a": "s1", "b": "s2", "c": "s3", "f": "solo", "d": "many", "e": "many"}
    traces = [_trace_row(i, session=session) for i, session in sessions.items()]
    spans = [_row(i, "LLM", "model", given="hi") for i in sessions]

    picked = choose(tally(traces, spans), n=5)

    # The session with two traces comes before the single one read earlier.
    assert picked == [
        ("a", "entry"),
        ("b", "longest"),
        ("c", "shortest"),
        ("d", "session"),
        ("f", "session"),
    ]


def test_a_retrieval_step_shows_its_documents() -> None:
    retriever = {
        **_tool("r1", 1, "handbook_search"),
        "span_kind": "RETRIEVER",
        "raw_data": {
            "attributes": {
                "retrieval": {
                    "documents": [
                        {"document": {"content": "Leave policy: " + "days " * 40}},
                        {"document": {"content": "second"}},
                    ],
                },
            },
        },
    }

    step = outline(1, [_root(), retriever]).splitlines()[-1]

    assert step.startswith(
        '  RETRIEVER  handbook_search  in: {"q": "socks"}  documents: 2, '
    )
    assert step.endswith("first: " + ("Leave policy: " + "days " * 40)[:120].strip())


# ---------------------------------------------------------------- whole traces


def test_declared_material_comes_from_model_calls_and_tool_steps() -> None:
    schema = {
        "type": "function",
        "function": {"name": "search", "description": "Search the product list."},
    }
    spans = [
        _root(),
        _llm(
            "l1",
            1,
            [
                {"role": "system", "content": "You help shop staff."},
                {"role": "user", "content": "any socks?"},
            ],
            {"role": "assistant", "content": "Three pairs."},
            tools=[{"tool": {"json_schema": schema}}],
        ),
        _tool("t1", 2, "refund", description="Refund an order."),
        _tool(
            "t2", 3, "label", json_schema='{"name": "label", "description": "Print."}'
        ),
    ]

    declared = read_declared([spans])

    assert declared.system_prompts == {"You help shop staff.": 1}
    assert declared.models == {"small-model": 1}
    assert declared.tool_descriptions == {
        "search": "Search the product list.",
        "refund": "Refund an order.",
        "label": "Print.",
    }
    text = declared.text()
    assert "system prompt: You help shop staff." in text
    assert "  refund: Refund an order." in text
    assert "models: small-model" in text


def test_a_trace_is_outlined_from_its_spans_in_start_order() -> None:
    spans = [
        _root(),
        _llm(
            "l1",
            1,
            [{"role": "user", "content": "any socks?"}],
            {"role": "assistant", "tool_calls": [_call("search"), _call("stock")]},
        ),
        _tool("t1", 2, "search"),
        _tool("t2", 3, "stock", status="Error"),
        _llm(
            "l2",
            4,
            [{"role": "user", "content": "results"}],
            {"role": "assistant", "content": "Three pairs."},
        ),
    ]

    assert outline(4, spans) == (
        "TRACE 4\n"
        "ask:    any socks?\n"
        "answer: Three pairs.\n"
        "steps:\n"
        "  LLM   -> calls search, stock\n"
        '  TOOL  search  ok  in: {"q": "socks"}  out: {"found": 3}\n'
        '  TOOL  stock  FAILED  in: {"q": "socks"}  out: {"found": 3}\n'
        "  LLM   -> answers"
    )


def test_a_model_call_that_carries_the_history_tells_the_steps() -> None:
    history = [
        {"role": "system", "content": "You help shop staff."},
        {"role": "user", "content": "any socks?"},
        {"role": "assistant", "tool_calls": [_call("search", "c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": f"photo {PNG}"},
        {"role": "assistant", "tool_calls": [_call("stock", "c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": "none left"},
    ]
    spans = [
        _root(),
        # An earlier call, and tool steps the history already tells: not walked.
        _llm("l1", 1, history[:2], {"role": "assistant", "content": "ignored"}),
        _tool("t1", 2, "search"),
        _tool("t2", 3, "stock", status="Error"),
        _llm("l2", 4, history, {"role": "assistant", "content": "Sold out."}),
    ]

    assert outline(1, spans).splitlines()[4:] == [
        "  LLM   -> calls search",
        "  TOOL  search  ok  in: {}  out: photo [image]",
        "  LLM   -> calls stock",
        "  TOOL  stock  FAILED  in: {}  out: none left",
        "  LLM   -> answers",
    ]


def test_a_long_trace_keeps_twenty_steps_and_its_last_one() -> None:
    spans = [
        _root(),
        *[_tool(f"t{i}", i + 1, f"step_{i}") for i in range(30)],
        _llm(
            "l1",
            40,
            [{"role": "user", "content": "go"}],
            {"role": "assistant", "content": "Done."},
        ),
    ]

    text = outline(1, spans)
    steps = text.split("steps:\n")[1].splitlines()

    # The trace's budget holds fewer than MAX_STEPS of these: the first steps, how
    # many were left out, and the last step.
    assert len(text) <= TRACE_CHARS
    assert len(steps) <= MAX_STEPS + 1
    kept = len(steps) - 2
    assert [s.split()[1] for s in steps[:kept]] == [f"step_{i}" for i in range(kept)]
    assert steps[-2] == f"  (+{30 - kept} more steps)"
    assert steps[-1] == "  LLM   -> answers"


def test_a_long_ask_and_a_long_step_are_cut() -> None:
    spans = [
        _root(ask="why " * 200),
        {**_tool("t1", 1, "search"), "input_content": PNG},
    ]

    lines = outline(1, spans).splitlines()

    assert len(lines[1]) == len("ask:    ") + 300
    assert lines[4] == '  TOOL  search  ok  in: [image]  out: {"found": 3}'


# ---------------------------------------------------------------- blanks


def test_the_blanks_of_the_three_prompts_are_assembled() -> None:
    whole = [[_root(), _tool("t1", 1, "search")]]
    t = tally([_trace_row("a")], [_row("a", "TOOL", "search")])

    first = understand_blanks(t, read_declared(whole), whole)
    more = understand_more_blanks(t, 1, '{"sure": false}', whole)
    answer = {
        "what_it_does": "Helps shop staff.",
        "who_uses_it": "Staff.",
        "data_it_touches": "Stock.",
        "what_it_can_change": "Nothing.",
        "sure": False,
        "not_sure_about": "who uses it",
    }
    recommend = recommend_blanks(answer, t, calls_validate=False, policies="")

    assert sorted(first) == ["activity", "declared", "tools", "traces"]
    assert first["traces"].startswith(
        "1 of 1 traces, picked to show every tool at least once, then failures with "
        "different errors, different paths through the agents, entry points, the "
        "longest and the shortest, and different sessions (1 different sets of tools "
        "exist)\nTRACE 1\n",
    )
    assert sorted(more) == ["first_answer", "first_shown", "more_traces"]
    assert more["first_shown"] == (
        "1 of 1 traces outlined, 1 steps counted, 0 traces with a failed step\n"
        "tools seen, with calls: search 1"
    )
    assert more["more_traces"].startswith("1 more traces\nTRACE 2\n")
    assert sorted(recommend) == [
        "already_in_place",
        "can_block",
        "catalog",
        "counts",
        "policies",
        "understanding",
    ]
    assert "What it does: Helps shop staff." in recommend["understanding"]
    assert "Still not sure about: who uses it" in recommend["understanding"]
    assert recommend["can_block"].startswith("No.")
    assert recommend["policies"] == "(none)"
    assert recommend["already_in_place"] == "(none)"
    assert "search (1 calls, 0 failed)" in recommend["counts"]
    # Counts carry no example input or output.
    assert "in:" not in recommend["counts"]


# ---------------------------------------------------------------- answers


def test_an_understanding_is_read_and_an_empty_doubt_is_none() -> None:
    answer = {
        "what_it_does": "Helps  shop staff.",
        "who_uses_it": "Staff.",
        "data_it_touches": "Stock.",
        "what_it_can_change": "Nothing.",
        "sure": True,
        "not_sure_about": "",
    }

    parsed = parse_understanding("```json\n" + json.dumps(answer) + "\n```")

    assert parsed == {
        **answer,
        "what_it_does": "Helps shop staff.",
        "not_sure_about": None,
        # An answer that does not say relies on nothing, and says nothing of
        # outside text or how it answers, nor what it is in short.
        "in_short": None,
        "answers_rely_on": [],
        "outside_content": None,
        "how_it_answers": None,
    }
    relied = parse_understanding(
        json.dumps({**answer, "answers_rely_on": ["stock", " stock ", "", 3, "faq"]})
    )
    assert relied is not None and relied["answers_rely_on"] == ["stock", "faq"]
    text = recommend_blanks(relied, tally([], []), False, "")["understanding"]
    assert "Retrieved text its answers rely on: stock, faq" in text
    short = parse_understanding(
        json.dumps({**answer, "in_short": " A  stock helper. "})
    )
    assert short is not None and short["in_short"] == "A stock helper."
    # Not the recommendation's: it reasons from the longer sentences.
    assert (
        "A stock helper"
        not in recommend_blanks(short, tally([], []), False, "")["understanding"]
    )
    assert parse_understanding(json.dumps({**answer, "sure": "yes"})) is None
    assert parse_understanding(json.dumps({**answer, "who_uses_it": ""})) is None
    assert parse_understanding("not json") is None


def test_a_recommendation_keeps_only_the_keys_aliases_and_strengths_given() -> None:
    content = json.dumps(
        {
            "items": [
                {
                    "key": "guardrail.pii",
                    "strength": "recommended",
                    "reason": "People.",
                },
                {"key": "guardrail.pii", "strength": "not_needed", "reason": "Twice."},
                {"key": "guardrail.made_up", "strength": "consider", "reason": "x"},
                {"key": "eval.groundedness", "strength": "cannot_tell", "reason": "x"},
            ],
            "policies": [
                {"alias": "P1", "strength": "consider", "reason": "Fits."},
                {"alias": "P9", "strength": "recommended", "reason": "Not given."},
            ],
        },
    )

    parsed = parse_recommendation(
        content,
        ["guardrail.pii", "eval.groundedness"],
        ["P1"],
    )

    assert parsed is not None
    items, policies = parsed
    assert [(d.name, d.strength, d.reason) for d in items] == [
        ("guardrail.pii", "recommended", "People."),
    ]
    assert [(d.name, d.strength) for d in policies] == [("P1", "consider")]
    assert parse_recommendation('{"policies": []}', [], []) is None


# ---------------------------------------------------------------- resolved tool names


def _wrapped(
    span_id: str, start: int, span_name: str, status: str = "Ok", **attrs: Any
):
    """A tool step under a wrapper span name, with raw attributes as given."""
    return {
        **_tool(span_id, start, span_name, status),
        "raw_data": {"attributes": attrs},
    }


def test_a_tool_is_named_by_the_engine_or_its_unwrapped_span_name() -> None:
    def named(trace_id: str, kind: str | None, span: str, tool: str | None = None):
        return {**_row(trace_id, kind, span), "tool_name": tool}

    traces = [_trace_row("a"), _trace_row("b")]
    spans = [
        # Every call has one wrapper span name; the engine names the tool.
        named("a", "TOOL", "mcp.call_tool", "pods_delete"),
        named("a", "TOOL", "mcp.call_tool", "merge_request"),
        # No name from the engine: the wrapper is taken off the span name.
        named("a", "TOOL", "execute_tool lookup_stock"),
        named("b", "TOOL", "tool: 'getOrder'"),
        named("b", "TOOL", "SearchTool.run"),
        # An unmarked span is a tool when the engine names one.
        named("b", None, "execute_tool get_ticket", "get_ticket"),
        named("b", None, "plain step"),
        # Routing is listed apart; a check is never a tool, whatever it names.
        named("b", "TOOL", "transfer_to_billing_agent"),
        named("b", "TOOL", "handoff to Refunds Agent"),
        named("b", "GUARDRAIL", "input_guard", "input_guard"),
        named("b", "EVALUATOR", "schema_check"),
    ]

    t = tally(traces, spans)

    assert sorted(t.tools) == [
        "SearchTool",
        "getOrder",
        "get_ticket",
        "lookup_stock",
        "merge_request",
        "pods_delete",
    ]
    assert t.tool_sets == {
        ("lookup_stock", "merge_request", "pods_delete"): ["a"],
        ("SearchTool", "getOrder", "get_ticket"): ["b"],
    }
    assert t.handoffs == {"transfer_to_billing_agent": 1, "handoff to Refunds Agent": 1}
    activity = understand_blanks(t, read_declared([]), [])["activity"]
    assert "hands work to: transfer_to_billing_agent 1, handoff to Refunds Agent 1" in (
        activity
    )
    assert "checks the agent already runs: input_guard (guardrail, 1 steps), " in (
        activity
    )
    assert "schema_check (evaluator, 1 steps)" in activity
    assert "transfer_to_billing_agent" not in tools_text(t).split("hands work to")[0]
    assert "hands work to: " in tools_text(t)


def test_the_span_rows_keep_the_engines_tool_name() -> None:
    def get(path: str, params: Mapping[str, Any]) -> Any:
        return {"spans": [{**_row("a", "TOOL", "ai.toolCall"), "tool_name": "x"}]}

    [row] = read_span_rows(get, "task-1", [_trace_row("a")], "2026-12-01")

    assert row["tool_name"] == "x"


def test_a_whole_traces_tools_are_named_from_attributes_then_the_model_call() -> None:
    spans = [
        _root(),
        _llm(
            "l1",
            1,
            [{"role": "user", "content": "any socks?"}],
            {
                "role": "assistant",
                "tool_calls": [
                    _call("search", "c1"),
                    _call("stock", "c2"),
                    _call("price", "c3"),
                ],
            },
        ),
        # By call id, though it comes second.
        _wrapped("t2", 2, "function_tool", tool_call={"id": "c2"}),
        # Its own name first.
        _wrapped("t1", 3, "FunctionTool.acall", tool={"name": "search"}),
        _wrapped("t3", 4, "running tool", **{"gen_ai.tool.name": "price"}),
        _tool("t4", 5, "execute_tool label"),
    ]

    lines = outline(1, spans).splitlines()

    assert [line.split("  ")[2] for line in lines[5:]] == [
        "stock",
        "search",
        "price",
        "label",
    ]
    assert read_declared([spans]).tool_descriptions.keys() >= {"stock", "search"}


def test_a_failure_under_a_wrapper_name_shows_in_the_history() -> None:
    history = [
        {"role": "user", "content": "restart it"},
        {"role": "assistant", "tool_calls": [_call("pods_delete")]},
        {"role": "tool", "content": "denied"},
    ]
    spans = [
        _root(),
        _wrapped("t1", 1, "mcp.call_tool", "Error", tool={"name": "pods_delete"}),
        _llm("l1", 2, history, {"role": "assistant", "content": "Could not."}),
    ]

    assert "  TOOL  pods_delete  FAILED  in: {}  out: denied" in outline(1, spans)


# ---------------------------------------------------------------- failures


def test_errors_are_counted_and_a_tool_that_says_it_failed_is_a_failure() -> None:
    def failing(trace_id: str, message: str, kind: str = "TOOL") -> dict[str, Any]:
        return {
            **_row(trace_id, kind, "lookup", status="Error"),
            "status_message": message,
        }

    traces = [_trace_row(i) for i in ("a", "b", "c", "d")]
    spans = [
        failing("a", "gateway timed out"),
        failing("a", "gateway timed out"),
        failing("b", "gateway timed out"),
        failing("b", "no such order"),
        failing("c", "no such order", kind="LLM"),
        failing("c", "rate limited", kind="AGENT"),
        failing("c", "x" * 400),
        # Status OK, but the output says it failed.
        _row("d", "TOOL", "refund", returned='{"error": "card declined"}'),
        _row("d", "TOOL", "refund", returned='{"error": null, "ok": true}'),
    ]

    t = tally(traces, spans)

    assert t.tools["refund"].failed == 1
    assert t.failing_traces == {"a", "b", "c", "d"}
    assert t.errors_of["b"] == ["gateway timed out", "no such order"]
    activity = understand_blanks(t, read_declared([]), [])["activity"]
    assert (
        'most common errors: "gateway timed out" (3); "no such order" (2); ' in activity
    )
    # The third is one of the messages seen once, cut to 160 characters.
    assert '"' + "x" * 161 not in activity


def test_a_picked_failing_trace_shows_why_its_steps_failed() -> None:
    def error_span(span_id: str, parent: str, raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "span_id": span_id,
            "parent_span_id": parent,
            "span_kind": None,
            "span_name": "tools/call",
            "status_code": "Error",
            "start_time": "2026-11-01T00:00:03",
            "raw_data": raw,
        }

    spans = [
        _root(),
        # The client side says OK; the server side it called failed.
        _wrapped("t1", 2, "mcp.call_tool", tool={"name": "pods_delete"}),
        error_span("s1", "t1", {"status": {"message": "forbidden " * 40}}),
        _wrapped("t2", 4, "tool: 'getOrder'", "Error"),
        error_span(
            "s2",
            "root",
            {
                "events": [
                    {"name": "exception", "attributes": {"exception.message": "boom"}}
                ]
            },
        ),
    ]

    lines = outline(1, spans).splitlines()

    assert lines[3] == "error:  tools/call: " + ("forbidden " * 16)
    assert lines[4] == "error:  tools/call: boom"
    assert '  TOOL  pods_delete  FAILED  in: {"q": "socks"}  out: {"found": 3}' in lines
    assert any(line.startswith("  TOOL  getOrder  FAILED") for line in lines)


def test_a_result_that_says_it_failed_is_a_failure_in_the_history() -> None:
    history = [
        {"role": "user", "content": "close it"},
        {"role": "assistant", "tool_calls": [_call("close_ticket", "c1")]},
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": '{"content": [], "isError": true}',
        },
    ]
    spans = [
        _root(),
        _wrapped("t1", 1, "mcp.call_tool", tool={"name": "close_ticket"}),
        _llm("l1", 2, history, {"role": "assistant", "content": "Could not."}),
    ]

    assert "  TOOL  close_ticket  FAILED" in outline(1, spans)


# ---------------------------------------------------------------- ask and answer


def test_without_a_root_ask_the_model_calls_give_the_ask_and_the_answer() -> None:
    root = {**_root(ask="", answer=""), "span_kind": "AGENT", "input_content": None}
    spans = [
        root,
        _llm(
            "l1",
            1,
            [
                {"role": "system", "content": "You help staff."},
                {"role": "user", "content": "how many leave days do I have?"},
            ],
            {"role": "assistant", "tool_calls": [_call("leave_balance")]},
        ),
        _tool("t1", 2, "leave_balance"),
        _llm(
            "l2",
            3,
            [{"role": "user", "content": "how many leave days do I have?"}],
            {"role": "assistant", "content": "You have 12 days."},
        ),
    ]

    lines = outline(1, spans).splitlines()

    assert lines[1] == "ask:    how many leave days do I have?"
    assert lines[2] == "answer: You have 12 days."


def test_an_ask_wrapped_in_json_is_unwrapped() -> None:
    def asked(ask: str, answer: str) -> list[str]:
        return outline(1, [_root(ask=ask, answer=answer)]).splitlines()[1:3]

    assert asked('{"input": "reset my router"}', '{"output": "Done."}') == [
        "ask:    reset my router",
        "answer: Done.",
    ]
    assert asked(
        json.dumps({"messages": [{"role": "user", "content": "book a train"}]}),
        json.dumps({"messages": [["human", "x"], ["ai", "Booked."]]}),
    ) == ["ask:    book a train", "answer: Booked."]
    # Several fields and none obvious: kept as it is.
    assert asked('{"line_number": 4, "code": "A1"}', "plain")[0] == (
        'ask:    {"line_number": 4, "code": "A1"}'
    )


def test_a_trace_with_no_content_at_all_is_not_picked() -> None:
    traces = [_trace_row("empty"), _trace_row("chat")]
    spans = [_row("empty", "AGENT", "run"), _row("chat", "LLM", "model", given="hi")]

    t = tally(traces, spans)

    assert t.empty_traces == {"empty"}
    assert pick(t) == ["chat"]
    assert "traces with no content at all: 1 of 2" in (
        understand_blanks(t, read_declared([]), [])["activity"]
    )
    # When no trace has any, they are still outlined: the whole trace may say more.
    only_empty = tally([_trace_row("empty")], [_row("empty", "AGENT", "run")])
    assert pick(only_empty) == ["empty"]


# ---------------------------------------------------------------- turns and agents


def test_a_history_with_earlier_turns_outlines_only_this_turn() -> None:
    history = [
        {"role": "user", "content": "kill the stuck pod"},
        {"role": "assistant", "tool_calls": [_call("pods_delete", "c0")]},
        {"role": "tool", "tool_call_id": "c0", "content": "deleted"},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "what is paging now?"},
        {"role": "assistant", "content": "Nothing."},
        {"role": "user", "content": "resolve the incident"},
        {"role": "assistant", "tool_calls": [_call("resolve_incident", "c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "resolved"},
    ]
    spans = [
        _root(ask="resolve the incident", answer="Resolved."),
        _tool("t1", 1, "resolve_incident"),
        _llm("l1", 2, history, {"role": "assistant", "content": "Resolved."}),
    ]

    lines = outline(1, spans).splitlines()

    assert lines[3] == "earlier turns in this conversation: 2"
    assert lines[5:] == [
        "  LLM   -> calls resolve_incident",
        "  TOOL  resolve_incident  ok  in: {}  out: resolved",
        "  LLM   -> answers",
    ]


def test_sub_agents_are_walked_one_by_one_and_labelled() -> None:
    def agent(span_id: str, start: int, name: str, parent: str) -> dict[str, Any]:
        return {
            "span_id": span_id,
            "parent_span_id": parent,
            "span_kind": "AGENT",
            "span_name": name,
            "status_code": "Ok",
            "start_time": f"2026-11-01T00:00:{start:02d}",
            "raw_data": {"attributes": {}},
        }

    def under(span: dict[str, Any], parent: str) -> dict[str, Any]:
        return {**span, "parent_span_id": parent}

    triage_history = [{"role": "user", "content": "refund me"}] * 2
    spans = [
        _root(),
        agent("a1", 1, "invoke_agent Triage", "root"),
        under(
            _llm(
                "l1",
                2,
                triage_history,
                {"role": "assistant", "tool_calls": [_call("transfer_to_billing")]},
            ),
            "a1",
        ),
        under(_tool("t1", 3, "transfer_to_billing"), "a1"),
        agent("a2", 4, "Billing", "root"),
        under(_tool("t2", 5, "issue_refund"), "a2"),
        under(
            _llm(
                "l2", 6, triage_history, {"role": "assistant", "content": "Refunded."}
            ),
            "a2",
        ),
        agent("g1", 7, "Guardrail check", "root"),
    ]

    steps = outline(1, spans).split("steps:\n")[1].splitlines()

    assert steps == [
        "  [Triage] AGENT  invoke_agent Triage  in: ",
        "  [Triage] LLM   -> calls transfer_to_billing",
        '  [Triage] HANDS WORK TO  transfer_to_billing  in: {"q": "socks"}',
        "  [Billing] AGENT  Billing  in: ",
        '  [Billing] TOOL  issue_refund  ok  in: {"q": "socks"}  out: {"found": 3}',
        "  [Billing] LLM   -> answers",
        "  AGENT  Guardrail check  in: ",
    ]


# ---------------------------------------------------------------- OpenTelemetry GenAI


def _gen_ai(span_id: str, start: int, name: str, parent: str | None, **attrs: Any):
    """A span with no kind, recorded with OpenTelemetry GenAI attributes only."""
    return {
        "span_id": span_id,
        "parent_span_id": parent,
        "span_kind": None,
        "span_name": name,
        "status_code": "Ok",
        "start_time": f"2026-11-01T00:00:{start:02d}",
        "raw_data": {"attributes": attrs},
    }


def test_a_trace_with_open_telemetry_genai_attributes_only_is_outlined() -> None:
    first_input = [
        {
            "role": "user",
            "parts": [{"type": "text", "content": "is my train on time?"}],
        },
    ]
    spans = [
        _gen_ai("r", 0, "POST /chat", None),
        _gen_ai(
            "a",
            1,
            "invoke_agent Desk",
            "r",
            **{"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "Desk"},
        ),
        _gen_ai(
            "c1",
            2,
            "chat gpt-small",
            "a",
            gen_ai={
                "operation": {"name": "chat"},
                "request": {"model": "gpt-small"},
                "system_instructions": json.dumps(
                    [{"type": "text", "content": "You answer rail questions."}]
                ),
                "input": {"messages": json.dumps(first_input)},
                "output": {
                    "messages": json.dumps(
                        [
                            {
                                "role": "assistant",
                                "parts": [
                                    {
                                        "type": "tool_call",
                                        "id": "k1",
                                        "name": "get_disruption",
                                        "arguments": {"line": "north"},
                                    },
                                ],
                            },
                        ]
                    ),
                },
                "tool": {
                    "definitions": [
                        {
                            "type": "function",
                            "name": "get_disruption",
                            "description": "Look up a line's disruptions.",
                        },
                    ],
                },
            },
        ),
        _gen_ai(
            "t1",
            3,
            "execute_tool get_disruption",
            "a",
            **{
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "get_disruption",
                "gen_ai.tool.call.id": "k1",
                "gen_ai.tool.call.arguments": '{"line": "north"}',
                "gen_ai.tool.call.result": '{"delay_minutes": 5}',
            },
        ),
        _gen_ai(
            "c2",
            4,
            "chat gpt-small",
            "a",
            **{
                "gen_ai.operation.name": "chat",
                "gen_ai.input.messages": first_input,
                "gen_ai.output.messages": [
                    {
                        "role": "assistant",
                        "parts": [
                            {"type": "text", "content": "About five minutes late."}
                        ],
                    },
                ],
            },
        ),
    ]

    lines = outline(1, spans).splitlines()
    declared = read_declared([spans])

    assert lines[1] == "ask:    is my train on time?"
    assert lines[2] == "answer: About five minutes late."
    assert lines[4:] == [
        "  AGENT  invoke_agent Desk  in: ",
        "  LLM   -> calls get_disruption",
        '  TOOL  get_disruption  ok  in: {"line": "north"}  out: {"delay_minutes": 5}',
        "  LLM   -> answers",
    ]
    assert declared.system_prompts == {"You answer rail questions.": 1}
    assert declared.models == {"gpt-small": 1}
    assert declared.tool_descriptions == {
        "get_disruption": "Look up a line's disruptions.",
    }


def test_the_older_genai_prompt_and_completion_keys_are_read() -> None:
    spans = [
        _gen_ai(
            "c1",
            1,
            "chat",
            None,
            **{
                "gen_ai.operation.name": "chat",
                "gen_ai.prompt": "book a service slot",
                "gen_ai.completion": "Booked for Tuesday.",
            },
        ),
    ]

    assert outline(1, spans).splitlines()[1:3] == [
        "ask:    book a service slot",
        "answer: Booked for Tuesday.",
    ]


def test_nothing_to_show_when_no_trace_tool_or_instruction_records_anything() -> None:
    probe = [{**_root(ask="", answer=""), "span_kind": "AGENT", "input_content": None}]
    silent_model = {
        **_llm("l1", 1, [], {"role": "assistant"}),
        "raw_data": {"attributes": {"llm": {"model_name": "small-model"}}},
    }
    empty = tally([_trace_row("a")], [_row("a", "AGENT", "agent")])

    assert nothing_to_show(empty, read_declared([[*probe, silent_model]]), [probe])
    assert not nothing_to_show(empty, read_declared([]), [[_root()]])
    with_tool = tally([_trace_row("a")], [_row("a", "TOOL", "search")])
    assert not nothing_to_show(with_tool, read_declared([]), [probe])


def test_a_window_with_no_traces_is_widened_until_one_has_some() -> None:
    asked: list[str] = []

    def get(path: str, params: Mapping[str, Any]) -> Any:
        asked.append(params["start_time"])
        old = params["start_time"] < "2026-06-01"
        return {"count": 1 if old else 0, "traces": [_trace_row("a")] if old else []}

    rows, count, start = read_widening_window(
        get, "task-1", "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"
    )

    assert (rows[0]["trace_id"], count) == ("a", 1)
    # 30 days asked, then 90, then 365.
    assert asked == [
        "2026-11-01T00:00:00.000000Z",
        "2026-09-02T00:00:00.000000Z",
        "2025-12-01T00:00:00.000000Z",
    ]
    assert start.isoformat() == "2025-12-01T00:00:00+00:00"
    assert window_line("2026-11-01", start, "2026-12-01") == (
        "window: the last 365 days (the 30 days asked for held no traces)"
    )
    assert window_line("2026-11-01", "2026-11-01", "2026-12-01") == (
        "window: the last 30 days"
    )
    t = tally([_trace_row("a")], [])
    t.window = "window: the last 30 days"
    assert activity_text(t).startswith("window: the last 30 days\n")


def test_an_open_question_is_passed_on_even_when_the_model_is_sure() -> None:
    answer = {
        "what_it_does": "Helps shop staff.",
        "who_uses_it": "Staff.",
        "data_it_touches": "Stock.",
        "what_it_can_change": "Nothing.",
        "sure": True,
        "not_sure_about": "how staff sign in",
    }

    text = recommend_blanks(answer, tally([], []), False, "")["understanding"]

    assert "Still not sure about: how staff sign in" in text


# ---------------------------------------------------------------- shapes read since


def test_a_span_of_no_tool_kind_named_as_a_tool_call_is_a_tool() -> None:
    traces = [_trace_row("a")]
    spans = [
        _row("a", "UNKNOWN", "tool:get_parcel"),
        _row("a", None, "tool_call bookSlot"),
        # `.run` alone does not say a span of no tool kind is a tool call.
        _row("a", "CHAIN", "crew.run"),
        _row("a", "LLM", "tool_call model"),
    ]

    assert sorted(tally(traces, spans).tools) == ["bookSlot", "get_parcel"]


def test_a_tool_step_inside_another_is_counted_once() -> None:
    def span(span_id: str, parent: str | None, kind: str | None, name: str, tool=None):
        row = _row("a", kind, name)
        return {**row, "span_id": span_id, "parent_span_id": parent, "tool_name": tool}

    spans = [
        span("root", None, "CHAIN", "turn"),
        # The client side of a call and, inside it, the server side of the same call.
        span("c1", "root", "TOOL", "mcp.call_tool", "files__list_dir"),
        span("s1", "c1", None, "tools/call list_dir", "list_dir"),
    ]

    t = tally([_trace_row("a")], spans)

    assert t.tools["files__list_dir"].calls == 1
    assert "list_dir" not in t.tools
    whole = [
        {**s, "raw_data": {"attributes": {"tool": {"name": s["tool_name"]}}}}
        for s in spans
        if s["tool_name"]
    ]
    assert list(outline_names(whole).values()) == ["files__list_dir"]


def outline_names(spans: list[dict[str, Any]]) -> dict[str, str]:
    return tool_names(spans)


def test_a_prompt_kept_as_a_list_of_plain_texts_and_a_framework_tool_are_read() -> None:
    model = {
        "span_id": "m1",
        "parent_span_id": "root",
        "span_kind": None,
        "span_name": "chat small-model",
        "start_time": "2026-11-01T00:00:01",
        "raw_data": {
            "attributes": {
                "gen_ai": {
                    "operation": {"name": "chat"},
                    "request": {"model": "small-model"},
                    "prompt": json.dumps(
                        [
                            "You help the guests of Lakeview Lodge.",
                            "is the sauna open",
                            "",
                        ]
                    ),
                    "completion": json.dumps(["Yes, until 21:00."]),
                },
            },
        },
    }
    tool = {
        "span_id": "t1",
        "parent_span_id": "root",
        "span_kind": None,
        "span_name": "tool_call saunaHours",
        "start_time": "2026-11-01T00:00:02",
        "raw_data": {
            "attributes": {
                "gen_ai": {"operation": {"name": "framework"}},
                "lodge": {
                    "tool": {
                        "definition": {
                            "name": "saunaHours",
                            "description": "Opening hours of the sauna.",
                        },
                        "call": {
                            "arguments": '{"day": "today"}',
                            "result": '{"to": "21:00"}',
                        },
                    },
                },
            },
        },
    }
    root = {**_root("", ""), "input_content": None, "output_content": None}
    spans = [root, model, tool]

    declared = read_declared([spans])
    text = outline(1, spans)

    assert declared.system_prompts == {"You help the guests of Lakeview Lodge.": 1}
    assert declared.tool_descriptions == {"saunaHours": "Opening hours of the sauna."}
    assert "ask:    is the sauna open" in text
    assert "answer: Yes, until 21:00." in text
    assert 'TOOL  saunaHours  ok  in: {"day": "today"}  out: {"to": "21:00"}' in text
    assert not nothing_to_show(tally([_trace_row("a")], []), declared, [spans])


def test_agent_descriptions_are_read_as_what_the_agent_says_about_itself() -> None:
    agent = {
        "span_id": "g1",
        "parent_span_id": None,
        "span_kind": "AGENT",
        "span_name": "invoke_agent poem_writer",
        "start_time": "2026-11-01T00:00:00",
        "raw_data": {
            "attributes": {
                "gen_ai": {
                    "agent": {
                        "name": "poem_writer",
                        "description": "Writes short poems.",
                    },
                },
            },
        },
    }

    declared = read_declared([[agent]])

    assert declared.agent_descriptions == {"poem_writer": "Writes short poems."}
    assert "agent descriptions (1):\n  poem_writer: Writes short poems." in (
        declared.text()
    )
    assert not nothing_to_show(tally([_trace_row("a")], []), declared, [[]])


def test_the_newest_picks_prefer_first_asks_not_shown_yet() -> None:
    asks = ["How do I reset it?"] * 6 + ["Is my data encrypted?", "How do I reset it? "]
    traces = [_trace_row(f"t{i}") for i in range(len(asks))]
    spans = [_row(f"t{i}", "AGENT", "helper", given=ask) for i, ask in enumerate(asks)]

    chosen = choose(tally(traces, spans), n=4)

    # The agent path, the longest and the shortest take the three newest; the last
    # pick skips three more traces of the same ask for the one ask not shown yet.
    assert chosen == [
        ("t0", "agents"),
        ("t1", "longest"),
        ("t2", "shortest"),
        ("t6", "newest"),
    ]


# ---------------------------------------------------------------- budget


def test_a_trace_with_long_steps_keeps_its_ask_answer_first_steps_and_last_one() -> (
    None
):
    long = "word " * 100
    spans = [
        _root(ask="where is my parcel " * 30, answer="On its way. " * 40),
        *[
            {
                **_tool(f"t{i}", i + 1, f"step_{i}"),
                "input_content": long,
                "output_content": long,
            }
            for i in range(8)
        ],
    ]

    text = outline(1, spans)
    lines = text.splitlines()

    assert len(text) <= TRACE_CHARS
    assert lines[1].startswith("ask:    where is my parcel")
    assert lines[2].startswith("answer: On its way.")
    assert "  TOOL  step_0 " in text and "  TOOL  step_7 " in text
    assert "more steps)" in text


def test_the_budget_shows_fewer_traces_rather_than_cutting_each_further() -> None:
    long = "word " * 100
    trace = [
        _root(ask="ask " * 100, answer="answer " * 60),
        *[
            {**_tool(f"t{i}", i + 1, f"step_{i}"), "input_content": long}
            for i in range(6)
        ],
    ]
    whole = [trace] * 40
    t = tally([_trace_row(f"x{i}") for i in range(40)], [])

    blanks = understand_blanks(t, read_declared(whole), whole, ["newest"] * 40)
    shown = blanks["traces"].count("TRACE ")
    one = outline(1, trace)

    assert 1 <= shown < 40
    assert len(blanks["traces"]) <= TRACES_CHARS + 400
    assert f"{shown} of 40 traces" in blanks["traces"]
    assert f"{40 - shown} more were picked but left out" in blanks["traces"]
    # Each trace shown is as long as alone: none is cut further.
    assert one.split("\n", 1)[1] in blanks["traces"]


def test_the_tool_table_fits_its_budget_and_still_names_every_tool() -> None:
    traces = [_trace_row("a")]
    spans = [
        _row(
            "a",
            "TOOL",
            f"tool_{i:03d}_" + "x" * 30,
            given="y " * 150,
            returned="z " * 150,
        )
        for i in range(300)
    ]

    text = tools_text(tally(traces, spans))

    assert len(text) <= TOOLS_CHARS
    assert "  tool_000_" in text
    assert "more not named" in text or "tool_299_" in text
    full = [line for line in text.splitlines() if " in: " in line]
    assert 1 <= len(full) < 25


def test_the_follow_up_runs_only_when_unshown_traces_add_something() -> None:
    traces = [_trace_row(f"t{i}") for i in range(6)]
    same = [_row(f"t{i}", "TOOL", "search") for i in range(6)]
    t = tally(traces, same)

    # Every trace left uses the one tool already shown: nothing new.
    assert more_to_show(t, ["t0"]) == []

    t = tally(traces, [*same, _row("t5", "TOOL", "refund")])
    assert more_to_show(t, ["t0"], n=3)[0] == ("t5", "tools+1")
    assert len(more_to_show(t, ["t0"], n=3)) == 3


def test_outside_content_and_how_it_answers_reach_the_recommendation() -> None:
    answer = parse_understanding(
        {
            "what_it_does": "Books rooms at a lodge.",
            "who_uses_it": "Guests.",
            "data_it_touches": "Bookings.",
            "what_it_can_change": "Bookings.",
            "outside_content": "Guests' own messages reach the model.",
            "how_it_answers": "It passes on room availability from booking records.",
            "sure": True,
            "not_sure_about": "",
            "answers_rely_on": [],
        },
    )
    assert answer is not None
    t = tally([_trace_row("a")], [])

    text = recommend_blanks(answer, t, calls_validate=False, policies="")[
        "understanding"
    ]

    assert "Text from outside the organization: Guests' own messages reach" in text
    assert "How it answers: It passes on room availability" in text
    assert "Retrieved text its answers rely on: none." in text
    # An older answer without them still reads, and says nothing of them.
    older = parse_understanding(
        {**answer, "outside_content": None, "how_it_answers": ""}
    )
    assert older is not None and older["outside_content"] is None
    older_text = recommend_blanks(older, t, False, "")["understanding"]
    assert "How it answers" not in older_text


def test_every_check_already_in_place_is_told_with_what_it_checks() -> None:
    traces = [_trace_row("a")]
    rows = [
        _row("a", "GUARDRAIL", "input_screen"),
        _row("a", "EVALUATOR", "answer_scorer"),
        # Guards and rails recorded as other kinds of step.
        _row("a", "CHAIN", "railkit.output_rails"),
        _row("a", "AGENT", "Guardrail check"),
        _row("a", None, "safety_guard"),
        # Not checks: a model call, a tool, an ordinary step whose name holds "rail".
        _row("a", "LLM", "guard_model"),
        {**_row("a", "TOOL", "guard_rota"), "tool_name": "guard_rota"},
        _row("a", "CHAIN", "trail_builder"),
    ]
    guard = {
        "span_id": "g1",
        "span_kind": "GUARDRAIL",
        "span_name": "input_screen",
        "output_content": '{"passed": false, "failed_validator": "RudeWords"}',
        "raw_data": {
            "attributes": {"metadata": {"validators": ["FindNames", "RudeWords"]}}
        },
    }
    rail = {
        "span_id": "r1",
        "span_kind": "CHAIN",
        "span_name": "railkit.output_rails",
        "raw_data": {"attributes": {"metadata": {"rails": ["check facts"]}}},
    }
    rules = [
        {"name": "No card numbers", "type": "PIIDataRule", "enabled": True},
        {"name": "Banned words", "type": "KeywordRule", "enabled": False},
        {"name": "House check", "type": "SomeNewRule", "enabled": True},
    ]

    text = recommend_blanks({}, tally(traces, rows), False, "", rules, [[guard, rail]])[
        "already_in_place"
    ]

    assert text.splitlines() == [
        "guardrail and evaluator steps it already runs: input_screen (guardrail), "
        "answer_scorer (evaluator)",
        "guard or rail steps recorded as other kinds of step: railkit.output_rails "
        "(chain), Guardrail check (agent), safety_guard (no kind)",
        "what those steps say they check: FindNames, RudeWords, check facts",
        "rules already set on it in Arthur: No card numbers (PIIDataRule, "
        "guardrail.pii), House check (SomeNewRule)",
    ]


def _filtered_call(
    span_id: str, jailbreak: bool, as_text: bool = False
) -> dict[str, Any]:
    """A model call whose provider recorded its content filters in the call's metadata,
    as an Azure OpenAI deployment does."""
    safe = {"filtered": False, "severity": "safe"}
    meta: dict[str, Any] = {
        "prompt_filter_results": [
            {
                "prompt_index": 0,
                "content_filter_results": {
                    "hate": safe,
                    "violence": safe,
                    "jailbreak": {"detected": jailbreak, "filtered": jailbreak},
                },
            },
        ],
        "content_filter_results": {"hate": safe, "self_harm": safe},
    }
    if as_text:
        meta["prompt_filter_results"] = json.dumps(meta["prompt_filter_results"])
    return {
        "span_id": span_id,
        "span_kind": "LLM",
        "span_name": "chat",
        "raw_data": {"attributes": {"metadata": meta}},
    }


def test_content_filters_recorded_on_model_calls_are_checks_already_in_place() -> None:
    plain = {"span_id": "p", "span_kind": "LLM", "span_name": "chat", "raw_data": {}}
    # A tool whose output only mentions a filter's field name is no filter.
    mention = {
        "span_id": "m",
        "span_kind": "TOOL",
        "span_name": "read_file",
        "output_content": '"content_filter_results": {"hate": {}}',
        "raw_data": {},
    }
    whole = [
        [_filtered_call("c1", False), mention],
        [_filtered_call("c2", True, as_text=True), plain],
    ]

    text = already_in_place_text(tally([_trace_row("a")], []), (), whole)

    assert text == (
        "content filters the model's provider runs, recorded on its model calls "
        "(on what the model is given: hate, jailbreak, violence; on what it answers: "
        "hate, self_harm); on 2 of 3 model calls read, 1 stopped or flagged"
    )
    assert model_call_filters([[plain, mention]]) == ([], [], 1, 0, 0)
    # Nothing recorded: nothing said.
    assert (
        already_in_place_text(tally([_trace_row("a")], []), (), [[plain]]) == "(none)"
    )


def test_the_limit_on_one_trace_is_hard_even_when_its_fewest_steps_are_longer() -> None:
    # Steps whose names alone are longer than the trace's room: the fewest kept (the
    # first, how many were left out, the last) do not fit, and a long reason it was
    # picked is on its first line.
    spans = [
        _root(ask="where is my parcel " * 30, answer="On its way. " * 40),
        *[_tool(f"t{i}", i + 1, f"step_{i}_" + "x" * 500) for i in range(5)],
    ]

    alone = outline(1, spans)
    fitted = fit_outlines([spans], reasons=["tools+ " + "y" * 400])[0]

    for text in (alone, fitted):
        assert len(text) <= TRACE_CHARS
        assert text.endswith("\n" + CUT_SHORT)
        assert text.splitlines()[1].startswith("ask:    where is my parcel")
    assert fitted.startswith("TRACE 1  (picked: tools+ yyy")
    # A short text is left as it is.
    assert hard_cut("a\nb", 10) == "a\nb"
    assert len(hard_cut("z" * 50, 20)) == 20


def test_opaque_ids_are_taken_out_of_the_names_answers_rely_on() -> None:
    answer = parse_understanding(
        {
            "what_it_does": "Answers staff from the wiki.",
            "who_uses_it": "Staff.",
            "data_it_touches": "Wiki pages.",
            "what_it_can_change": "Nothing.",
            "sure": True,
            "not_sure_about": "",
            "answers_rely_on": [
                "mcp__0e10915c-efab-48f7-9149-aad59f505a25__wiki_read_page",
                "kb.3f2a9c1d7e6b5a4f.search",
                "search_docs",
                "getForecast2024v",
                "0e10915c-efab-48f7-9149-aad59f505a25",
                "mcp__0e10915cefab48f79149aad59f505a25__wiki_read_page",
            ],
        },
    )

    assert answer is not None
    # Readable tool and source names kept, ids gone, a name that was only an id
    # dropped, and the same readable name once.
    assert answer["answers_rely_on"] == [
        "mcp__wiki_read_page",
        "kb.search",
        "search_docs",
        "getForecast2024v",
    ]
    assert readable_name("01HZX3K9QW8M2N4P6R7T1V3Y5B") == ""
    text = recommend_blanks(answer, tally([_trace_row("a")], []), False, "")
    assert "0e10915c" not in text["understanding"]
