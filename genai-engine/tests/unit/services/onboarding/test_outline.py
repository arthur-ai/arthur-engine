"""The onboarding analysis's reading, tallies, declared material and answer parsing, on
small hand-made spans: no network, the engine is a function that answers from a dict."""

import json
from typing import Any, Mapping

import pytest

from services.onboarding.outline import (
    already_in_place_text,
    parse_recommendation,
    parse_understanding,
    read_declared,
    readable_name,
    tally,
    tool_names,
)
from services.onboarding.read import (
    SPAN_CONTENT_CHARS,
    cut_content,
    plain_text,
    read_span_rows,
    read_trace_window,
    read_widening_window,
    window_line,
)

pytestmark = pytest.mark.unit_tests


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


def test_the_trace_list_and_span_rows_are_read_through_the_injected_get() -> None:
    asked: list[tuple[str, Mapping[str, Any]]] = []

    def get(path: str, params: Mapping[str, Any]) -> Any:
        asked.append((path, params))
        if path == "/api/v1/traces":
            return {"traces": [_trace_row("a"), _trace_row("b")]}
        other = _row("not-read", "TOOL", "search")
        return {"spans": [_row("a", "TOOL", "search", given="word " * 300), other]}

    traces, count = read_trace_window(
        get, "task-1", "2026-10-01T00:00:00", "2026-12-01T00:00:00"
    )
    rows = read_span_rows(get, "task-1", traces[:1], "2026-12-01T00:00:00Z")

    assert [t["trace_id"] for t in traces] == ["a", "b"] and count == 2
    assert asked[0][1]["task_ids"] == "task-1" and asked[0][1]["page_size"] == 500
    assert asked[0][1]["start_time"] == "2026-10-01T00:00:00.000000Z"
    # Only the spans of the traces listed, each content field cut as the page arrives.
    assert [r["trace_id"] for r in rows] == ["a"]
    assert len(rows[0]["input_content"]) == SPAN_CONTENT_CHARS
    assert "raw_data" not in rows[0]
    assert asked[1][1]["start_time"] == "2026-11-01T00:00:00.000000Z"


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


# ---------------------------------------------------------------- picking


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


# ---------------------------------------------------------------- blanks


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
    short = parse_understanding(
        json.dumps({**answer, "in_short": " A  stock helper. "})
    )
    assert short is not None and short["in_short"] == "A stock helper."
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
    assert t.checks == {
        ("input_guard", "GUARDRAIL"): 1,
        ("schema_check", "EVALUATOR"): 1,
    }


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

    assert read_declared([spans]).tool_descriptions.keys() >= {"stock", "search"}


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


# ---------------------------------------------------------------- ask and answer


# ---------------------------------------------------------------- turns and agents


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


def test_a_trace_with_open_telemetry_genai_attributes_only_is_read() -> None:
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

    declared = read_declared([spans])

    assert declared.system_prompts == {"You answer rail questions.": 1}
    assert declared.models == {"gpt-small": 1}
    assert declared.tool_descriptions == {
        "get_disruption": "Look up a line's disruptions.",
    }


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

    assert declared.system_prompts == {"You help the guests of Lakeview Lodge.": 1}
    assert declared.tool_descriptions == {"saunaHours": "Opening hours of the sauna."}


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


# ---------------------------------------------------------------- budget


def test_outside_content_and_how_it_answers_are_read() -> None:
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
    assert answer["outside_content"] == "Guests' own messages reach the model."
    assert answer["how_it_answers"] == (
        "It passes on room availability from booking records."
    )
    # An older answer without them still reads, and says nothing of them.
    older = parse_understanding(
        {**answer, "outside_content": None, "how_it_answers": ""}
    )
    assert older is not None and older["outside_content"] is None
    assert older["how_it_answers"] is None


def test_every_check_already_in_place_is_told() -> None:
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
    rules = [
        {"name": "No card numbers", "type": "PIIDataRule", "enabled": True},
        {"name": "Banned words", "type": "KeywordRule", "enabled": False},
        {"name": "House check", "type": "SomeNewRule", "enabled": True},
    ]

    text = already_in_place_text(tally(traces, rows), rules)

    assert text.splitlines() == [
        "guardrail and evaluator steps it already runs: input_screen (guardrail), "
        "answer_scorer (evaluator)",
        "guard or rail steps recorded as other kinds of step: railkit.output_rails "
        "(chain), Guardrail check (agent), safety_guard (no kind)",
        "rules already set on it in Arthur: No card numbers (PIIDataRule, "
        "guardrail.pii), House check (SomeNewRule)",
    ]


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
