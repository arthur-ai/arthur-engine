"""The onboarding analysis as one model that investigates the traces with the trace and
catalog tools."""

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

import pytest
from arthur_common.models.llm_model_providers import (
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from pydantic import BaseModel

from catalog.checks import CATALOG_KEYS, NEEDS_INPUT, catalog_text
from schemas.onboarding_schemas import (
    OnboardingAnalysisResult,
    OnboardingOutcome,
    SpanProfile,
)
from services.internal_agent.internal_tools import (
    InternalTool,
    InternalToolFailed,
    InternalToolSet,
)
from services.onboarding import analysis_service
from services.onboarding import report as onboarding_report
from services.onboarding.analysis_explore import (
    EXPLORE_LIMITS,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    MIN_SOURCE_ID_LENGTH,
    RECONSIDER,
    STILL_UNSURE,
    UNREAD_CITED,
    unread_cited,
)
from services.onboarding.analysis_service import STILL_WORKING
from services.onboarding.answer import AgentAnswer
from services.onboarding.outline import ORGANIZATION_ONLY_REASON
from services.onboarding.report import mark_relied_on
from services.onboarding.result import COULD_NOT_RUN_REASON, PARTIAL_REASONS
from tests.unit.services.onboarding.analysis_fixtures import (
    POLICIES,
    SURE,
    FakeEngine,
    _as_trace,
    _by_kind,
    _recommendation,
    _rows,
    _Run,
    _run,
    _skipped,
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


def _roles(messages: list[OpenAIMessage]) -> list[str]:
    return [str(getattr(m.role, "value", m.role)) for m in messages]


def _notes(variables: Mapping[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("note_")]


def _results(variables: Mapping[str, str]) -> list[str]:
    return [v for k, v in variables.items() if k.startswith("result_")]


def _pick_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first message holds no picked traces, so nothing is read before the model
    asks."""
    monkeypatch.setattr(analysis_service, "pick_traces", lambda *_, **__: [])


def _sent_back(messages: list[OpenAIMessage], variables: Mapping[str, str]) -> str:
    """What the last answer was sent back with: a user message after the reply."""
    assert _roles(messages[-2:]) == ["assistant", "user"]
    assert not messages[-2].tool_calls
    return variables[str(messages[-1].content)[3:-3]]


@pytest.mark.unit_tests
def test_the_first_message_holds_no_trace_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pick_none(monkeypatch)
    rows = _rows()
    engine = FakeEngine(rows)

    result = _run(engine, rows)

    # No trace is read in full before the model asks.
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
        "catalog_read",
        "delegate",
    ]
    # The reply is asked to take the answer's shape.
    assert engine.response_formats == [AgentAnswer]
    assert set(variables) == {
        "source",
        "window",
        "overview",
        "already_in_place",
        "catalog",
        "policies",
        "limits",
    }
    # The catalog is the list of checks, one line each.
    assert variables["catalog"] == catalog_text()
    assert "40 rounds of tool calls" in variables["limits"]
    assert "spent" not in variables["limits"]
    sent = "\n".join(variables.values())
    for row in rows:
        assert row["trace_id"] not in sent
    # The profile names the tools, but nothing a trace recorded.
    for recorded in ("Refund order", "support agent"):
        assert recorded not in sent
    assert result.outcome == OnboardingOutcome.COMPLETED
    assert _by_kind(result)["profile"].detail == SURE["in_short"]
    goal = _by_kind(result)["eval.goal_accuracy"]
    assert goal.title == "Goal accuracy eval: recommended"


@pytest.mark.unit_tests
def test_no_traces_stop_before_any_model_call() -> None:
    engine = FakeEngine([])

    result = _run(engine, [])

    assert engine.sent == []
    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES


@pytest.mark.unit_tests
def test_a_few_traces_go_to_the_model() -> None:
    rows = _rows(3)
    engine = FakeEngine(rows)

    result = _run(engine, rows)

    assert len(engine.sent) == 1
    assert result.outcome == OnboardingOutcome.COMPLETED


@pytest.mark.unit_tests
def test_tool_calls_of_one_reply_are_answered_together() -> None:
    rows = _rows()
    engine = FakeEngine(
        rows,
        [
            [
                _call("agent_profile"),
                _call("tool_calls_search", tool_name="lookup_order"),
            ],
        ],
    )

    _run(engine, rows)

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
def test_each_round_of_tool_calls_tells_the_job_the_run_is_still_working(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = _rows()
    engine = FakeEngine(
        rows,
        [
            [_call("agent_profile")],
            [_call("tool_calls_search", tool_name="lookup_order")],
            [_call("agent_profile", start_time="2026-01-01T00:00Z")],
        ],
    )
    caplog.set_level(STILL_WORKING)

    _run(engine, rows)

    said = [r for r in caplog.records if r.name == "test-onboarding-run"]
    touches = [r for r in said if r.levelno == STILL_WORKING]
    assert len(touches) == 3
    # No progress line is said again for it: one line as the first round starts.
    lines = [r.getMessage() for r in said if r.levelno >= logging.INFO]
    assert lines.count("Reading your agent's traces.") == 1


@pytest.mark.unit_tests
def test_the_first_message_holds_the_picked_traces_already_read() -> None:
    rows = _rows()
    engine = FakeEngine(rows)

    _run(engine, rows)

    # Up to 20 traces are read into it, and each counts as read.
    assert engine.sent[0][1]["overview"].count("<<<data trace ") == 20
    assert summary(engine.tracer)["output"]["traces_opened"] == 20


def _unreachable(*_: Any, **__: Any) -> Any:
    raise ConnectionError("the source could not be reached")


@pytest.mark.unit_tests
@pytest.mark.parametrize("failing", ["get_trace", "list_traces", "overview"])
def test_a_first_message_read_that_fails_leaves_the_reading_to_the_model(
    failing: str,
) -> None:
    rows = _rows()

    class Engine(FakeEngine):
        def trace_source(self) -> FakeTraceSource:
            source = super().trace_source()
            setattr(source, failing, _unreachable)
            return source

    engine = Engine(rows)

    result = _run(engine, rows)

    # The run goes on to the model, which reads the traces with its tools.
    assert result.outcome == OnboardingOutcome.COMPLETED
    overview = engine.sent[0][1]["overview"]
    assert "<<<data trace " not in overview
    assert summary(engine.tracer)["output"]["traces_opened"] == 0
    # The profile is kept when it was read; when it was not, the model is told to
    # call agent_profile.
    assert ("call agent_profile" in overview) == (failing == "overview")


@pytest.mark.unit_tests
def test_an_answer_citing_a_trace_it_did_not_read_goes_back_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pick_none(monkeypatch)
    rows = _rows()
    unread = rows[0]["trace_id"]
    engine = FakeEngine(rows, said=f"Trace {unread} shows a refund.")

    result = _run(engine, rows)

    # Sent back once, with what was read (nothing); the same answer again is taken.
    assert len(engine.sent) == 2
    messages, variables, _ = engine.sent[1]
    assert _sent_back(messages, variables) == UNREAD_CITED.format(
        unread=unread,
        read="(none)",
    )
    assert result.outcome == OnboardingOutcome.COMPLETED
    assert summary(engine.tracer)["output"]["sent_back"] == 1
    # It still cites what it did not read: the result says it is not checked.
    assert _skipped(result)[-1] == ("analysis_partial", PARTIAL_REASONS["unsettled"])


@pytest.mark.unit_tests
def test_a_trace_cited_in_a_reason_is_checked_as_well(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pick_none(monkeypatch)
    rows = _rows()
    unread = rows[0]["trace_id"]
    recommendation = json.loads(_recommendation())
    recommendation["items"][0]["reason"] = f"Trace {unread} shows a refund."
    engine = FakeEngine(rows, recommendation=json.dumps(recommendation))

    _run(engine, rows)

    assert len(engine.sent) == 2
    messages, variables, _ = engine.sent[1]
    assert _sent_back(messages, variables).startswith(UNREAD_CITED.split("{")[0])


@pytest.mark.unit_tests
def test_an_answer_citing_a_trace_it_read_is_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pick_none(monkeypatch)
    rows = _rows()
    read = rows[0]["trace_id"]
    engine = FakeEngine(
        rows,
        [[_call("trace_read", trace_ids=[read], detail="full")]],
        said=f"Trace {read} shows a refund.",
    )

    result = _run(engine, rows)

    assert len(engine.sent) == 2
    assert _notes(engine.sent[1][1]) == []
    [opened] = _results(engine.sent[1][1])
    assert f"<<<data trace {read}>>>" in opened
    output = summary(engine.tracer)["output"]
    assert output["traces_opened"] == 1 and output["sent_back"] == 0
    assert result.outcome == OnboardingOutcome.COMPLETED


@pytest.mark.unit_tests
def test_model_calls_of_other_kinds_are_found_in_the_traces_the_model_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pick_none(monkeypatch)
    rows = _rows()
    for row in rows:
        for span in row["spans"]:
            if span["span_kind"] == "LLM":
                span["span_kind"] = "CHAIN"

    def pii(replies: list[list[ToolCall]]) -> str:
        engine = FakeEngine(rows, replies)
        return str(_by_kind(_run(engine, rows))["guardrail.pii"].title)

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
        row["trace_id"],
        [*row["spans"], kb],
        row["user_id"],
        row["session_id"],
    )


@pytest.mark.unit_tests
def test_a_look_up_only_old_traces_hold_is_found_in_the_traces_the_model_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pick_none(monkeypatch)
    monkeypatch.setattr(onboarding_report, "READ_TRACES", 4)
    newest = [
        _support_trace(day, "user-1", "session-1", tools=False) for day in range(4)
    ]
    old = [
        _with_knowledge_base(_support_trace(day, "user-2", "session-2", tools=False))
        for day in (10, 11, 12)
    ]

    def grounding(rows: list[dict[str, Any]], replies: list[list[ToolCall]]) -> Any:
        engine = FakeEngine(rows, replies)
        engine.answer = {
            **SURE,
            "answers_rely_on": ["policy_kb"],
            **json.loads(engine.recommendation),
        }
        result = _run(engine, rows)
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
        [_with_knowledge_base(r) for r in newest] + old,
        [],
    )
    titles, lookups = grounding(newest + old, [read])
    assert all("worth considering" in title for title in titles)
    assert lookups == ["policy_kb"]


@pytest.mark.unit_tests
def test_a_check_left_at_consider_is_rated_again_in_one_short_call() -> None:
    engine = FakeEngine(_rows())
    engine.recommendation = _recommendation("consider")

    result = _run(engine)

    assert len(engine.sent) == 2
    assert engine.answer_only[1]
    assert engine.sent[1][1]["reconsider"].startswith(RECONSIDER.split("{open}")[0])
    # The short reply's strengths take the place of consider.
    reconsidered = summary(engine.tracer)["output"]["reconsidered"]
    assert reconsidered and set(reconsidered.values()) == {"recommended"}
    findings = _by_kind(result)
    assert findings["guardrail.pii"].title == "PII guardrail: recommended"


@pytest.mark.unit_tests
def test_the_rating_call_counts_in_what_the_run_spent() -> None:
    engine = FakeEngine(_rows())
    engine.recommendation = _recommendation("consider")

    _run(engine)

    # Two calls of 0.01 each: the answer, then the short rating call.
    output = summary(engine.tracer)["output"]
    assert output["llm_calls"] == 2
    assert output["calls"] == 2
    assert output["cost_usd"] == pytest.approx(0.02)


@pytest.mark.unit_tests
def test_a_rating_reply_that_does_not_fit_keeps_consider() -> None:
    engine = FakeEngine(_rows())
    engine.recommendation = _recommendation("consider")
    engine.ratings_reply = '{"items": [{"key": "guardrail.pii"'

    result = _run(engine)

    assert len(engine.sent) == 2
    assert summary(engine.tracer)["output"]["reconsidered"] == {}
    assert _by_kind(result)["guardrail.pii"].title.endswith(": worth considering")


@pytest.mark.unit_tests
def test_a_rating_citing_a_trace_not_read_keeps_consider() -> None:
    engine = FakeEngine(_rows())
    engine.recommendation = _recommendation("consider")
    engine.rated_reason = f"Trace {'0' * 31 + '1'} shows it."

    result = _run(engine)

    assert len(engine.sent) == 2
    assert summary(engine.tracer)["output"]["reconsidered"] == {}
    assert _by_kind(result)["guardrail.pii"].title.endswith(": worth considering")


@pytest.mark.unit_tests
def test_a_rating_citing_a_trace_read_is_taken() -> None:
    rows = _rows()
    engine = FakeEngine(rows)
    engine.recommendation = _recommendation("consider")

    def rated_citing_a_read_trace(shape: Any) -> str:
        # The first trace the first message holds, read before the model was asked.
        read = engine.sent[0][1]["overview"].split("<<<data trace ")[1].split(">>>")[0]
        engine.rated_reason = f"Trace {read} shows it."
        return FakeEngine.ratings_given(engine, shape)

    engine.ratings_given = rated_citing_a_read_trace  # type: ignore[method-assign]

    result = _run(engine, rows)

    assert _by_kind(result)["guardrail.pii"].title == "PII guardrail: recommended"


@pytest.mark.unit_tests
def test_an_unsure_answer_goes_back_to_the_traces_once() -> None:
    engine = FakeEngine(
        _rows(),
        answer={
            **SURE,
            "sure": False,
            "not_sure_about": "who starts a refund",
            **json.loads(_recommendation()),
        },
    )

    result = _run(engine)

    # Sent back once; the same answer again is taken.
    assert len(engine.sent) == 2
    note = _sent_back(engine.sent[1][0], engine.sent[1][1])
    assert note == STILL_UNSURE.format(about="who starts a refund")
    assert result.outcome == OnboardingOutcome.COMPLETED
    assert _skipped(result)[-1] == ("analysis_partial", PARTIAL_REASONS["unsettled"])
    output = summary(engine.tracer)["output"]
    assert (output["sent_back"], output["sure"]) == (1, False)


def _broken(change: Any) -> dict[str, Any]:
    """The fixture's answer, for a run given P1, with `change` made to it."""
    answer = {**SURE, **json.loads(_recommendation())}
    change(answer)
    return answer


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    ("change", "said"),
    [
        (
            lambda a: a["items"].append(
                {
                    "key": "guardrail.sensitive_data",
                    "strength": "consider",
                    "reason": "",
                },
            ),
            "items names what is not offered: guardrail.sensitive_data",
        ),
        (
            lambda a: a["items"][0].update(strength="maybe"),
            "items.0.strength: Input should be 'recommended', 'consider' or "
            "'not_needed'",
        ),
        (lambda a: a["items"].pop(), "items leaves out: eval.response_relevance"),
        (
            lambda a: a["policies"][0].update(alias="P7"),
            "policies names what is not offered: P7 (offered: P1)",
        ),
        (lambda a: a.update(what_it_does=" "), "what_it_does is empty"),
        # A reply cut short, and a refusal with no text.
        ('{"in_short": "Read two', "Invalid JSON: EOF while parsing"),
        ("", "Invalid JSON: EOF while parsing"),
    ],
)
def test_an_answer_that_is_not_taken_is_told_why_and_corrected(
    change: Any,
    said: str,
) -> None:
    rows = _rows()
    engine = FakeEngine(
        rows,
        [change if isinstance(change, str) else json.dumps(_broken(change))],
    )

    result = _run(engine, rows, policies=POLICIES)

    # Sent back saying what is wrong, then the whole answer comes again and is taken:
    # nothing of the first one is kept.
    assert len(engine.sent) == 2
    messages, variables, _ = engine.sent[1]
    refused = _sent_back(messages, variables)
    assert said in refused
    assert result.outcome == OnboardingOutcome.COMPLETED
    findings = _by_kind(result)
    assert findings["guardrail.pii"].title == "PII guardrail: recommended"
    assert findings["policy.match.P1"].title == "Your policy P1: worth considering"
    output = summary(engine.tracer)["output"]
    assert (output["sent_back"], output["tool_rounds"]) == (0, 0)


def _profiles(n: int) -> list[list[ToolCall]]:
    """`n` replies that each ask for the profile from another minute: never the same
    call."""
    return [
        [_call("agent_profile", start_time=f"2026-01-01T{m // 60:02d}:{m % 60:02d}Z")]
        for m in range(n)
    ]


@pytest.mark.unit_tests
def test_a_run_that_reaches_its_ceiling_answers_from_what_it_has_marked_partial() -> (
    None
):
    rows = _rows()
    engine = FakeEngine(rows, _profiles(EXPLORE_LIMITS.model_calls + 3))

    result = _run(engine, rows)

    # The ceiling ends the run, and the model is asked once, with no tool it may call,
    # to answer: the same tools are sent, and the reply is asked to take the answer's
    # shape.
    assert EXPLORE_LIMITS.tool_rounds == 40
    assert len(engine.sent) == EXPLORE_LIMITS.tool_rounds + 2
    assert engine.answer_only == [False] * (EXPLORE_LIMITS.tool_rounds + 1) + [True]
    messages, variables, tools = engine.sent[-1]
    assert tools == engine.sent[0][2]
    assert engine.response_formats[-1] is AgentAnswer
    refused = [
        v for v in variables.values() if v.startswith(EXPLORE_LIMITS.rounds_used)
    ]
    assert refused and all(v == EXPLORE_LIMITS.rounds_used for v in refused)
    assert result.outcome == OnboardingOutcome.COMPLETED
    assert _by_kind(result)["profile"].detail == SURE["in_short"]
    assert _skipped(result)[-1] == ("analysis_partial", PARTIAL_REASONS["tool_rounds"])
    output = summary(engine.tracer)["output"]
    assert (output["partial"], output["ended_by"]) == (True, "tool_rounds")
    assert output["tool_rounds"] == EXPLORE_LIMITS.tool_rounds


@pytest.mark.unit_tests
def test_what_a_run_spends_never_stops_it_and_is_recorded() -> None:
    rows = _rows()

    class Dear(FakeEngine):
        def run_tools(self, *args: Any, **kwargs: Any) -> Any:
            completion = super().run_tools(*args, **kwargs)
            return completion.model_copy(update={"cost_usd": 0.3})

    engine = Dear(rows, _profiles(10))

    result = _run(engine, rows)

    # 0.3 a call: every call of the ten replies runs, and the eleventh is the answer.
    assert engine.answer_only == [False] * 11
    assert "analysis_partial" not in [kind for kind, _ in _skipped(result)]
    output = summary(engine.tracer)["output"]
    assert (output["partial"], output["ended_by"], output["tool_rounds"]) == (
        False,
        None,
        10,
    )
    # What the run spent is still recorded: eleven calls at 0.3.
    assert output["cost_usd"] == pytest.approx(3.3)


@pytest.mark.unit_tests
def test_a_run_the_model_ends_itself_is_not_partial() -> None:
    rows = _rows()
    engine = FakeEngine(rows, _profiles(2))

    result = _run(engine, rows)

    assert engine.answer_only == [False] * 3
    assert [s.kind for s in result.report.skipped] == []
    output = summary(engine.tracer)["output"]
    assert (output["partial"], output["ended_by"]) == (False, None)
    assert (output["repeated_calls"], output["cleared_results"]) == (0, 0)


@pytest.mark.unit_tests
def test_a_partial_run_whose_answer_does_not_fit_could_not_run() -> None:
    rows = _rows()
    engine = FakeEngine(
        rows,
        _profiles(EXPLORE_LIMITS.model_calls + 3),
        answer={"not": "a recommendation"},
    )

    result = _run(engine, rows)

    assert [s.kind for s in result.report.skipped] == ["analysis_could_not_run"]
    assert result.report.findings == []
    # Each refused answer is sent back with what is wrong, while corrections remain.
    assert engine.answer_only[-(EXPLORE_LIMITS.corrections + 1) :] == [True] * (
        EXPLORE_LIMITS.corrections + 1
    )


@pytest.mark.unit_tests
def test_cited_trace_ids_are_compared_with_those_read() -> None:
    hex_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    uuid_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
    said = f"Read {hex_id.upper()}; {uuid_id} failed; {hex_id} again; order 4411."

    assert unread_cited(said, []) == [hex_id, uuid_id]
    assert unread_cited(said, [hex_id]) == [uuid_id]
    assert unread_cited(said, [hex_id, uuid_id.upper()]) == []


def test_a_cited_id_of_the_sources_own_is_compared_with_those_read() -> None:
    said = "Trace trace-new failed, as trace-newer did; trace-old is fine; run r-7."
    own = ["trace-new", "trace-old", "r-7"]

    # Matched as whole tokens: trace-newer is not trace-new.
    assert unread_cited(said, [], own) == ["trace-new", "trace-old"]
    assert unread_cited(said, ["TRACE-NEW"], own) == ["trace-old"]
    # An id under the minimum length cites nothing where it is not named as a trace.
    assert len("r-7") < MIN_SOURCE_ID_LENGTH
    assert "r-7" not in unread_cited(said, [], own)


def test_a_short_id_of_the_sources_own_is_a_citation_where_it_is_named_a_trace() -> (
    None
):
    own = ["t1", "t2", "t3", "17"]

    assert unread_cited("The customer swears in Trace t1.", [], own) == ["t1"]
    assert unread_cited("Traces t2, t1 and t3 show refunds.", ["t2"], own) == [
        "t1",
        "t3",
    ]
    assert unread_cited("See trace id: `t3`.", [], own) == ["t3"]
    # Not named as a trace: an order number, a count, part of a word.
    assert unread_cited("Order 17 was retried t1 times; part1 of t2x.", [], own) == []
    # The list ends at the first token that is not an id of the source's.
    assert unread_cited("trace t1 had 17 spans", [], own) == ["t1"]


def test_a_short_id_listed_after_a_longer_one_is_a_citation() -> None:
    engine_id = "4f2a9c0e8b7d4a6f9e1c2b3a4d5e6f70"
    own = ["trace-new", "t1", "t2", engine_id]

    assert unread_cited(
        "Traces trace-new and t1 show refunds.",
        ["trace-new"],
        own,
    ) == [
        "t1",
    ]
    assert unread_cited(f"Traces {engine_id}, t1 and t2.", [engine_id, "t2"], own) == [
        "t1",
    ]
    assert unread_cited("Traces trace-new and t1.", ["trace-new", "t1"], own) == []
    # A word that is no id still ends the list.
    assert unread_cited("Traces trace-new had t1 retries.", ["trace-new"], own) == []


class _OwnIdsSource(FakeTraceSource):
    def own_trace_ids(self) -> frozenset[str]:
        return frozenset(t.trace_id for t in self.traces)


class _OwnIdsEngine(FakeEngine):
    def trace_source(self) -> FakeTraceSource:
        return _OwnIdsSource([_as_trace(r) for r in self.rows])


def _renamed(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows with ids a source names its own way, not shaped like the engine's."""
    for n, row in enumerate(rows):
        row["trace_id"] = f"order-run-{n:04d}"
        for span in row["spans"]:
            span["trace_id"] = row["trace_id"]
    return rows


@pytest.mark.unit_tests
def test_an_answer_citing_an_unread_trace_of_the_sources_own_goes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pick_none(monkeypatch)
    rows = _renamed(_rows())
    unread = rows[0]["trace_id"]
    engine = _OwnIdsEngine(rows, said=f"Trace {unread} shows a refund.")

    _run(engine, rows)

    assert len(engine.sent) == 2
    messages, variables, _ = engine.sent[1]
    assert _sent_back(messages, variables) == UNREAD_CITED.format(
        unread=unread,
        read="(none)",
    )


@pytest.mark.unit_tests
def test_an_answer_citing_a_read_trace_of_the_sources_own_is_taken() -> None:
    rows = _renamed(_rows())
    read = rows[0]["trace_id"]
    engine = _OwnIdsEngine(
        rows,
        [[_call("trace_read", trace_ids=[read], detail="full")]],
        said=f"Trace {read} shows a refund.",
    )

    _run(engine, rows)

    assert len(engine.sent) == 2
    assert _notes(engine.sent[1][1]) == []
    assert summary(engine.tracer)["output"]["sent_back"] == 0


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
        [InternalTool("notes_echo", "Echo.", _Echo, _echo)],
        result_chars=300,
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
def test_one_definition_serves_a_model_request() -> None:
    tools = InternalToolSet([InternalTool("notes_echo", "Echo.", _Echo, _echo)])

    (for_model,) = tools.definitions()
    assert for_model.function.name == "notes_echo"
    assert set(for_model.function.parameters.properties) == {"text", "times"}
    assert for_model.function.parameters.properties["times"].type == "integer"


@pytest.mark.unit_tests
def test_tool_text_is_never_read_as_a_template() -> None:
    assert EXPLORE_USER_MESSAGE.count("{{") == EXPLORE_USER_MESSAGE.count("}}") > 0
    assert "{{" not in EXPLORE_SYSTEM_PROMPT and "{%" not in EXPLORE_SYSTEM_PROMPT


def _answer(understanding: Mapping[str, Any], recommendation: str = "") -> Any:
    """The model's answer: what the agent does and the checked recommendation."""
    return {**understanding, **json.loads(recommendation or _recommendation())}


@pytest.mark.unit_tests
def test_a_sure_answer_gives_the_profile_and_a_finding_per_item_and_policy() -> None:
    rows = _rows()
    engine = FakeEngine(rows)

    result = _run(engine, rows, policies=POLICIES)

    [(_, variables, _)] = engine.sent
    # No trace in these rows calls validate: a check cannot stop a message.
    assert "Can a check stop a message as the agent runs: No." in (
        variables["already_in_place"]
    )
    assert variables["policies"].startswith("P1 Sensitive Data Policy")
    findings = _by_kind(result)
    # The wizard's first line is the one short sentence.
    assert findings["profile"].detail == SURE["in_short"]
    assert findings["guardrail.pii"].title == "PII guardrail: recommended"
    assert (
        findings["guardrail.pii"].detail == "The agent changes records for customers."
    )
    assert findings["policy.match.P1"].title == "Your policy P1: worth considering"
    assert summary(engine.tracer)["output"]["llm_calls"] == 1


def _shape(result: OnboardingAnalysisResult) -> dict[str, Any]:
    """The keys and value types of a result, findings by kind."""
    data = result.model_dump(mode="json")
    report = data["report"]
    return {
        "result": sorted(data),
        "report": {k: type(v).__name__ for k, v in report.items()},
        "findings": {
            f["kind"]: (
                {k: type(v).__name__ for k, v in f.items()},
                sorted(f["values"]),
            )
            for f in report["findings"]
        },
    }


_FINDING_FIELDS = {
    "kind": "str",
    "title": "str",
    "detail": "str",
    "basis": "str",
    "values": "dict",
}
_ITEM_VALUES = ["fired", "strength", "traces_in_sample"]
# The keys and value types of the result the Platform accepts
# (`PutOnboardingAnalysisResult` refuses any field it does not declare), and of each
# finding with its value names, on the fixture rows: an agent with a look-up and an
# action tool and no retriever.
EXPECTED_SHAPE = {
    "result": ["error", "outcome", "report"],
    "report": {
        "window": "dict",
        "totals": "dict",
        "sample": "dict",
        "calls_validate": "bool",
        "span_names": "list",
        "spans": "list",
        "findings": "list",
        "skipped": "list",
        "baselines": "dict",
        "lookup_tools": "list",
    },
    "findings": {
        "profile": (_FINDING_FIELDS, []),
        "guardrail.prompt_injection": (_FINDING_FIELDS, _ITEM_VALUES),
        "guardrail.pii": (_FINDING_FIELDS, _ITEM_VALUES),
        "guardrail.sensitive_data": (
            _FINDING_FIELDS,
            ["fired", "needs_input", "strength", "traces_in_sample"],
        ),
        # No retriever, and no tool the answers rely on: grounding has no span to read.
        "guardrail.hallucination": (_FINDING_FIELDS, [*_ITEM_VALUES, "unavailable"]),
        "guardrail.toxicity": (_FINDING_FIELDS, _ITEM_VALUES),
        "guardrail.keyword_regex": (
            _FINDING_FIELDS,
            ["fired", "needs_input", "strength", "traces_in_sample"],
        ),
        "eval.goal_accuracy": (_FINDING_FIELDS, _ITEM_VALUES),
        "eval.tool_selection": (_FINDING_FIELDS, _ITEM_VALUES),
        "eval.groundedness": (_FINDING_FIELDS, [*_ITEM_VALUES, "unavailable"]),
        "eval.response_relevance": (_FINDING_FIELDS, _ITEM_VALUES),
        "policy.match.P1": (_FINDING_FIELDS, ["fired", "strength"]),
    },
}


@pytest.mark.unit_tests
def test_the_result_has_the_shape_the_platform_accepts() -> None:
    rows = _rows()
    result = _run(FakeEngine(rows), rows, policies=POLICIES)

    assert _shape(result) == EXPECTED_SHAPE


@pytest.mark.unit_tests
def test_an_answer_that_is_not_a_recommendation_means_the_analysis_could_not_run() -> (
    None
):
    rows = _rows()
    engine = FakeEngine(rows, answer={"not": "a recommendation"})

    result = _run(engine, rows)

    assert _skipped(result)[0] == ("analysis_could_not_run", COULD_NOT_RUN_REASON)
    assert _by_kind(result) == {}


@pytest.mark.unit_tests
def test_a_reason_that_leaks_is_withheld() -> None:
    rows = _rows()
    leaking = json.loads(_recommendation())
    leaking["items"][0]["reason"] = "Write to help@example.com about it."
    engine = FakeEngine(rows, recommendation=json.dumps(leaking))

    finding = _by_kind(_run(engine, rows))[CATALOG_KEYS[0]]

    assert finding.values["reason_withheld"] == 1.0
    assert "example.com" not in (finding.detail or "")


def _numbers(result: OnboardingAnalysisResult) -> dict[str, Any]:
    """What the result says that is not the model's: the totals, the span names and
    the span profile."""
    report = result.model_dump(mode="json")["report"]
    return {k: report[k] for k in ("totals", "calls_validate", "span_names", "spans")}


# The totals, span names and span profile of `_rows(n=30)` and one trace with a
# guardrail span, as counted over every trace's spans.
EXPECTED_NUMBERS = json.loads(
    (Path(__file__).parent / "fixtures" / "onboarding_read_numbers.json").read_text(),
)


@pytest.mark.unit_tests
def test_the_job_reads_once_through_the_engines_trace_addresses() -> None:
    rows = _rows(n=30) + [
        _support_trace(3, "user-9", "session-9", guardrail="input_guard"),
    ]
    engine = FakeEngine(rows)

    new = _Run(rows, engine_client=engine)(policies=POLICIES)

    assert set(engine.asked) >= {"/api/v1/traces", "/api/v1/traces/spans"}
    for key, value in EXPECTED_NUMBERS.items():
        if key == "totals":
            # Sums of floats in another order may differ in the last bit.
            for field, total in value.items():
                got = _numbers(new)["totals"][field]
                if isinstance(total, float):
                    assert got == pytest.approx(total), field
                else:
                    assert got == total, field
            continue
        assert _numbers(new)[key] == value, key
    assert new.report is not None
    assert new.report.totals.error_rate and new.report.calls_validate is True
    assert new.report.sample is not None
    assert new.report.sample.traces == len(rows)


@pytest.mark.unit_tests
def test_a_tool_the_answers_rely_on_makes_the_grounding_checks_available() -> None:
    rows = _rows()
    engine = FakeEngine(
        rows,
        answer=_answer({**SURE, "answers_rely_on": ["lookup_order"]}),
    )

    result = _run(engine, rows, policies=POLICIES)

    findings = _by_kind(result)
    assert "unavailable" not in findings["eval.groundedness"].values
    # Nothing is ticked yet: at most worth considering until the tool is ticked.
    assert findings["eval.groundedness"].title == "Groundedness eval: worth considering"
    assert result.report is not None
    assert [t.name for t in result.report.lookup_tools] == ["lookup_order"]


@pytest.mark.unit_tests
def test_answers_that_rely_on_nothing_leave_grounding_unavailable() -> None:
    rows = _rows()
    engine = FakeEngine(rows, answer=_answer({**SURE, "answers_rely_on": []}))

    findings = _by_kind(_run(engine, rows))

    assert findings["eval.groundedness"].values["unavailable"] == 1.0


@pytest.mark.unit_tests
def test_an_agent_that_went_quiet_is_read_from_a_wider_window() -> None:
    rows = [
        _support_trace(days, f"user-{i}", f"session-{i}")
        for i, days in enumerate(range(45, 57))
    ]
    engine = FakeEngine(rows)

    result = _run(engine, rows)

    assert result.outcome == OnboardingOutcome.COMPLETED
    assert result.report is not None and result.report.totals.traces == 12
    window = result.report.window
    assert round((window.end - window.start).total_seconds() / 86400) == 90
    [(_, variables, _)] = engine.sent
    assert "(90 days). The window asked for held no traces" in variables["window"]


@pytest.mark.unit_tests
def test_the_checks_already_in_place_are_told_to_the_model() -> None:
    rows = _rows(n=12) + [
        _support_trace(2, "user-1", "session-1", guardrail="input_guard"),
    ]

    class WithRules(FakeEngine):
        def task_rules(self, task_id: str) -> list[dict[str, Any]]:
            return [
                {"type": "PIIDataRule", "enabled": True},
                {"type": "ToxicityRule", "enabled": False},
            ]

    engine = WithRules(rows)

    result = _run(engine, rows)

    [(_, variables, _)] = engine.sent
    assert variables["already_in_place"].endswith(
        "\nguardrail and evaluator steps it already runs: input_guard (guardrail)\n"
        "rules already set on it in Arthur: PIIDataRule (PIIDataRule, guardrail.pii)",
    )
    # The rule stays in place in the findings, whatever the model said.
    assert _by_kind(result)["guardrail.pii"].title == "PII guardrail: already in place"


@pytest.mark.unit_tests
def test_the_model_does_not_judge_items_that_need_the_organizations_input() -> None:
    rows = _rows()
    # They are not among the keys the model may answer for.
    engine = FakeEngine(rows, recommendation=_recommendation("not_needed"))

    result = _run(engine, rows)

    [(_, variables, _)] = engine.sent
    for key in NEEDS_INPUT:
        assert key not in variables["catalog"]
    findings = _by_kind(result)
    kinds = [f.kind for f in result.report.findings]
    for key in NEEDS_INPUT:
        finding = findings[key]
        assert finding.values["needs_input"] == 1.0
        assert finding.values["strength"] == 1.0
        assert finding.title.endswith(": worth considering, needs your input")
        assert finding.detail == ORGANIZATION_ONLY_REASON
    # In their place among the catalog items, and not missing.
    assert [k for k in kinds if k in CATALOG_KEYS] == list(CATALOG_KEYS)
    assert not [s for s in result.report.skipped if s.kind in NEEDS_INPUT]
    assert findings["guardrail.pii"].values["strength"] == 0.0


@pytest.mark.unit_tests
def test_a_tool_named_with_a_connector_id_is_matched_by_its_readable_name() -> None:
    connector = "mcp__0e10915c-efab-48f7-9149-aad59f505a25__wiki_read_page"
    spans = [
        SpanProfile(name=connector, kind="TOOL", position=1.0, traces=3),
        SpanProfile(name="update_ticket", kind="TOOL", position=2.0, traces=3),
    ]

    # The model's names come without ids (`understanding_of`), the span's with one.
    mark_relied_on(spans, {}, ["mcp__wiki_read_page"])

    assert [s.lookup for s in spans] == [True, False]


@pytest.mark.unit_tests
def test_a_short_line_that_leaks_falls_back_to_the_first_sentence_of_what_it_does() -> (
    None
):
    rows = _rows()
    leaking = {**SURE, "in_short": "Support bot; write to help@example.com."}
    engine = FakeEngine(rows, answer=_answer(leaking))

    detail = _by_kind(_run(engine, rows))["profile"].detail

    assert detail == "Answers questions from an online shop's customers about orders."
