"""The onboarding analysis as one model that investigates the traces with the trace and
catalog tools (`explore=True`)."""

import json
from datetime import datetime, timedelta
from typing import Any, Mapping

import pytest
from arthur_common.models.llm_model_providers import (
    LLMTool,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from arthur_common.models.response_schemas import (
    NestedSpanWithMetricsResponse,
    TraceResponse,
)
from pydantic import BaseModel

from catalog.checks import catalog_text
from schemas.onboarding_schemas import OnboardingOutcome
from services.internal_agent.internal_tools import (
    InternalTool,
    InternalToolFailed,
    InternalToolSet,
)
from services.onboarding import report as onboarding_report
from services.onboarding.analysis_explore import (
    EXPLORE_LIMITS,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    STILL_OPEN,
    UNREAD_CITED,
    answer_of,
    unread_cited,
)
from services.onboarding.analysis_service import PromptCompletion
from tests.unit.services.onboarding.analysis_fixtures import (
    SURE,
    ThreeStepEngine,
    _by_kind,
    _recommendation,
    _rows,
    _run,
    _span,
    _support_trace,
    _trace,
    summary,
)
from tests.unit.services.trace_tools.fake_source import FakeTraceSource


def _call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(
        id=f"call_{name}_{len(arguments)}",
        type="function",
        function=ToolCallFunction(name=name, arguments=json.dumps(arguments)),
    )


def _nested(span: Mapping[str, Any], children: list[Any]) -> Any:
    start = datetime.fromisoformat(span["start_time"])
    return NestedSpanWithMetricsResponse.model_validate(
        {
            **span,
            "start_time": start,
            "end_time": datetime.fromisoformat(span["end_time"]),
            "created_at": start,
            "updated_at": start,
            "children": children,
        },
    )


def _as_trace(row: Mapping[str, Any]) -> TraceResponse:
    """A fixture row as a trace source returns it: its spans nested by parent."""

    def build(parent: str | None) -> list[Any]:
        return [
            _nested(s, build(s["span_id"]))
            for s in row["spans"]
            if s["parent_span_id"] == parent
        ]

    return TraceResponse(
        trace_id=row["trace_id"],
        start_time=datetime.fromisoformat(row["start_time"]),
        end_time=datetime.fromisoformat(row["end_time"]),
        root_spans=build(None),
    )


class ExploreEngine(ThreeStepEngine):
    """A `ThreeStepEngine` that answers the tool loop: each entry of `replies` is the
    tool calls of one model reply; when they run out, it answers, after `said`. Its
    trace source holds the same rows."""

    def __init__(
        self,
        rows: Any,
        replies: list[list[ToolCall]] | None = None,
        said: str = "",
        answer: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(rows)
        self.replies = list(replies or [])
        self.said = said
        self.answer = answer
        self.sent: list[tuple[list[OpenAIMessage], dict[str, str], list[LLMTool]]] = []

    def trace_source(self) -> FakeTraceSource:
        return FakeTraceSource([_as_trace(r) for r in self.rows])

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
    ) -> PromptCompletion:
        self.sent.append((list(messages), dict(variables), tools))
        if self.replies:
            return PromptCompletion(
                content="",
                cost_usd=0.01,
                tool_calls=self.replies.pop(0),
            )
        answer = self.answer or {**SURE, **json.loads(self.recommendation)}
        return PromptCompletion(
            content=f"{self.said}\n<answer>{json.dumps(answer)}</answer>",
            cost_usd=0.01,
        )


def _roles(messages: list[OpenAIMessage]) -> list[str]:
    return [str(getattr(m.role, "value", m.role)) for m in messages]


def _notes(variables: Mapping[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("note_")]


def _results(variables: Mapping[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("result_")]


@pytest.mark.unit_tests
def test_the_first_message_holds_no_trace_content() -> None:
    rows = _rows()
    engine = ExploreEngine(rows)

    result = _run(engine, rows, explore=True)

    # No saved prompt runs, and no trace is read in full before the model asks.
    assert engine.calls == []
    assert engine.whole_read == []
    assert len(engine.sent) == 1
    messages, variables, tools = engine.sent[0]
    assert _roles(messages) == ["system", "user"]
    assert messages[0].content == EXPLORE_SYSTEM_PROMPT
    assert messages[1].content == EXPLORE_USER_MESSAGE
    assert [t.function.name for t in tools] == [
        "agent_profile",
        "traces_search",
        "trace_read",
        "tool_calls_search",
        "catalog_list",
        "catalog_read",
    ]
    assert set(variables) == {
        "source",
        "window",
        "already_in_place",
        "catalog",
        "policies",
        "limits",
    }
    # The catalog is the text catalog_list returns.
    assert variables["catalog"] == catalog_text()
    assert "12 rounds of tool calls" in variables["limits"]
    sent = "\n".join(variables.values())
    for row in rows:
        assert row["trace_id"] not in sent
    for recorded in ("Refund order", "support agent", "lookup_order"):
        assert recorded not in sent
    assert result.outcome == OnboardingOutcome.COMPLETED
    assert _by_kind(result)["profile"].detail == SURE["in_short"]
    goal = _by_kind(result)["eval.goal_accuracy"]
    assert goal.title == "Goal accuracy eval: recommended"


@pytest.mark.unit_tests
def test_no_traces_stop_before_any_model_call() -> None:
    engine = ExploreEngine([])

    result = _run(engine, [], explore=True)

    assert engine.sent == []
    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES


@pytest.mark.unit_tests
def test_any_traces_go_to_the_model_whatever_the_minimum() -> None:
    rows = _rows(3)
    engine = ExploreEngine(rows)

    result = _run(engine, rows, explore=True, min_traces=10)

    assert len(engine.sent) == 1
    assert result.outcome == OnboardingOutcome.COMPLETED


@pytest.mark.unit_tests
def test_tool_calls_of_one_reply_are_answered_together() -> None:
    rows = _rows()
    engine = ExploreEngine(
        rows,
        [
            [
                _call("agent_profile"),
                _call("tool_calls_search", tool_name="lookup_order"),
            ],
        ],
    )

    _run(engine, rows, explore=True)

    assert len(engine.sent) == 2
    messages, variables, _ = engine.sent[1]
    # One assistant turn with both calls, then one result for each, in order.
    assert _roles(messages) == ["system", "user", "assistant", "tool", "tool"]
    assert len(messages[2].tool_calls or []) == 2
    profile, calls = (variables[str(m.content)[3:-3]] for m in messages[3:])
    assert profile.startswith(f"traces: {len(rows)};")
    assert "<<<data call" in calls and "of 24" in calls
    # What a tool returned is never part of a template.
    assert all(str(m.content).startswith("{{ result_") for m in messages[3:])


@pytest.mark.unit_tests
def test_an_answer_citing_a_trace_it_did_not_read_goes_back_once() -> None:
    rows = _rows()
    unread = rows[0]["trace_id"]
    engine = ExploreEngine(rows, said=f"Trace {unread} shows a refund.")

    result = _run(engine, rows, explore=True)

    # Sent back once with what was read (nothing); the same answer again is taken.
    assert len(engine.sent) == 2
    [note] = _notes(engine.sent[1][1])
    assert note == UNREAD_CITED.format(unread=unread, read="(none)")
    assert result.outcome == OnboardingOutcome.COMPLETED


@pytest.mark.unit_tests
def test_an_answer_citing_a_trace_it_read_is_taken() -> None:
    rows = _rows()
    read = rows[0]["trace_id"]
    engine = ExploreEngine(
        rows,
        [[_call("trace_read", trace_ids=[read], detail="full")]],
        said=f"Trace {read} shows a refund.",
    )

    result = _run(engine, rows, explore=True)

    assert len(engine.sent) == 2
    assert _notes(engine.sent[1][1]) == []
    [opened] = _results(engine.sent[1][1])
    assert f"<<<data trace {read}>>>" in opened
    output = summary(engine.tracer)["output"]
    assert output["traces_opened"] == 1 and output["sent_back"] == 0
    assert result.outcome == OnboardingOutcome.COMPLETED


@pytest.mark.unit_tests
def test_model_calls_of_other_kinds_are_found_in_the_traces_the_model_read() -> None:
    rows = _rows()
    for row in rows:
        for span in row["spans"]:
            if span["span_kind"] == "LLM":
                span["span_kind"] = "CHAIN"

    def pii(replies: list[list[ToolCall]]) -> str:
        engine = ExploreEngine(rows, replies)
        return str(_by_kind(_run(engine, rows, explore=True))["guardrail.pii"].title)

    # The light read sees no model call; a trace the model read shows one.
    assert pii([]).startswith("PII guardrail: unavailable")
    read = [_call("trace_read", trace_ids=[rows[0]["trace_id"]])]
    assert pii([read]) == "PII guardrail: recommended"


def _with_knowledge_base(row: Mapping[str, Any]) -> dict[str, Any]:
    """`row` with a `policy_kb` look-up after its other steps."""
    root = row["spans"][0]
    last = max(datetime.fromisoformat(s["start_time"]) for s in row["spans"])
    kb = _span(
        row["trace_id"],
        "policy_kb",
        "TOOL",
        last + timedelta(seconds=1),
        parent=root["span_id"],
    )
    return _trace(
        row["trace_id"], [*row["spans"], kb], row["user_id"], row["session_id"]
    )


@pytest.mark.unit_tests
def test_a_look_up_only_old_traces_hold_is_found_in_the_traces_the_model_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(onboarding_report, "THREE_STEP_TRACES", 4)
    newest = [
        _support_trace(day, "user-1", "session-1", tools=False) for day in range(4)
    ]
    old = [
        _with_knowledge_base(_support_trace(day, "user-2", "session-2", tools=False))
        for day in (10, 11, 12)
    ]

    def grounding(rows: list[dict[str, Any]], replies: list[list[ToolCall]]) -> Any:
        engine = ExploreEngine(rows, replies)
        engine.answer = {
            **SURE,
            "answers_rely_on": ["policy_kb"],
            **json.loads(engine.recommendation),
        }
        result = _run(engine, rows, explore=True)
        by_kind = _by_kind(result)
        keys = ("eval.groundedness", "guardrail.hallucination")
        return (
            [by_kind[k].title for k in keys],
            [t.span_name for t in result.report.lookup_tools],
        )

    # The newest traces' light rows hold no look-up: both checks are unavailable.
    titles, lookups = grounding(newest + old, [])
    assert all(": unavailable" in title for title in titles) and lookups == []
    # The model read an old trace that holds one: as for an agent whose newest traces
    # hold it, the checks are worth considering and the look-up is listed to tick.
    read = [_call("trace_read", trace_ids=[old[0]["trace_id"]])]
    assert grounding(newest + old, [read]) == grounding(
        [_with_knowledge_base(r) for r in newest] + old, []
    )
    titles, lookups = grounding(newest + old, [read])
    assert all("worth considering" in title for title in titles)
    assert lookups == ["policy_kb"]


@pytest.mark.unit_tests
def test_a_check_left_at_consider_goes_back_to_the_traces_once() -> None:
    engine = ExploreEngine(_rows())
    engine.recommendation = _recommendation("consider")

    result = _run(engine, explore=True)

    assert len(engine.sent) == 2
    [note] = _notes(engine.sent[1][1])
    assert note.startswith(STILL_OPEN.split("{open}")[0])
    assert "catalog_read" in note
    assert len(_by_kind(result)) > 1


@pytest.mark.unit_tests
def test_the_rounds_are_capped() -> None:
    rows = _rows()
    engine = ExploreEngine(
        rows,
        [[_call("agent_profile")]] * (EXPLORE_LIMITS.model_calls + 3),
    )

    result = _run(engine, rows, explore=True)

    assert EXPLORE_LIMITS.tool_rounds == 12
    assert len(engine.sent) == EXPLORE_LIMITS.model_calls
    _, variables, _ = engine.sent[-1]
    # Past the cap a call is not run: the model is told to answer.
    assert EXPLORE_LIMITS.rounds_used in variables.values()
    ran = [r for r in _results(variables) if r.startswith("traces:")]
    assert len(ran) == EXPLORE_LIMITS.tool_rounds
    assert [s.kind for s in result.report.skipped] == ["analysis_could_not_run"]
    assert result.report.findings == []


@pytest.mark.unit_tests
def test_confidence_and_more_data_are_read_and_recorded_but_not_reported() -> None:
    answer = {**SURE, **json.loads(_recommendation())}
    answer["items"][0]["confidence"] = "low"
    answer["items"][1]["confidence"] = "certain"
    answer["more_data"] = "Traces where a refund fails."
    engine = ExploreEngine(_rows(), answer=answer)

    result = _run(engine, explore=True)

    output = summary(engine.tracer)["output"]
    # Only known values are kept; the text itself stays out of the run's root span.
    assert output["confidence"] == {answer["items"][0]["key"]: "low"}
    assert output["more_data_given"] is True
    assert "Traces where a refund fails" not in json.dumps(output)
    finding = _by_kind(result)[answer["items"][0]["key"]]
    assert finding.title.endswith(": recommended")


@pytest.mark.unit_tests
def test_the_answer_is_what_is_between_the_tags() -> None:
    reasoned = 'The calls show {"ok": true} only.\n<answer>{"sure": true}</answer>'
    assert answer_of(reasoned) == '{"sure": true}'
    assert answer_of('{"sure": true}') == '{"sure": true}'
    # Two objects in a row, the first closed before the checks, are one answer.
    split = '<answer>{"sure": true}\n,"items": []}</answer>'
    assert json.loads(answer_of(split)) == {"sure": True, "items": []}


@pytest.mark.unit_tests
def test_cited_trace_ids_are_compared_with_those_read() -> None:
    hex_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    uuid_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
    said = f"Read {hex_id.upper()}; {uuid_id} failed; {hex_id} again; order 4411."

    assert unread_cited(said, []) == [hex_id, uuid_id]
    assert unread_cited(said, [hex_id]) == [uuid_id]
    assert unread_cited(said, [hex_id, uuid_id.upper()]) == []


class _Echo(BaseModel):
    text: str = ""
    times: int = 1


def _echo(given: _Echo) -> str:
    if given.text == "fail":
        raise InternalToolFailed("Nothing to echo. Give a text.")
    if given.text == "boom":
        raise RuntimeError("secret detail")
    return given.text * given.times


@pytest.mark.unit_tests
def test_a_tool_call_never_raises() -> None:
    tools = InternalToolSet(
        [InternalTool("notes_echo", "Echo.", _Echo, _echo)], result_chars=300
    )

    assert tools.call("notes_echo", '{"text": "ab", "times": 2}').content == "abab"
    unknown = tools.call("other", "{}")
    assert unknown.is_error and "notes_echo" in unknown.content
    bad = tools.call("notes_echo", '{"times": "many"}')
    assert bad.is_error and "times" in bad.content
    assert tools.call("notes_echo", "not json").is_error
    told = tools.call("notes_echo", '{"text": "fail"}')
    assert told.is_error and told.content == "Nothing to echo. Give a text."
    # A failure's detail stays out of what the model reads.
    broke = tools.call("notes_echo", '{"text": "boom"}')
    assert broke.is_error and "secret detail" not in broke.content
    long = tools.call("notes_echo", '{"text": "x", "times": 5000}')
    assert len(long.content) <= 300 and "cut short" in long.content


@pytest.mark.unit_tests
def test_one_definition_serves_a_model_request_and_mcp() -> None:
    tools = InternalToolSet([InternalTool("notes_echo", "Echo.", _Echo, _echo)])

    (for_model,) = tools.definitions()
    assert for_model.function.name == "notes_echo"
    assert set(for_model.function.parameters.properties) == {"text", "times"}
    (for_mcp,) = tools.mcp_definitions()
    assert for_mcp["inputSchema"]["type"] == "object"
    assert for_mcp["inputSchema"]["properties"]["times"]["type"] == "integer"
    assert for_mcp["annotations"]["readOnlyHint"] is True
    results = tools.call_all(
        [_call("notes_echo", text="a"), _call("notes_echo", text="b")],
        parallel=True,
    )
    assert [r.content for r in results] == ["a", "b"]


@pytest.mark.unit_tests
def test_tool_text_is_never_read_as_a_template() -> None:
    assert EXPLORE_USER_MESSAGE.count("{{") == EXPLORE_USER_MESSAGE.count("}}") > 0
    assert "{{" not in EXPLORE_SYSTEM_PROMPT and "{%" not in EXPLORE_SYSTEM_PROMPT
