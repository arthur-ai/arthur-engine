"""The three-step onboarding analysis in the job: read, understand, understand more
only when not sure, recommend.

The executor runs over fixture traces; the GenAI Engine is a fake that serves them on
the three read addresses and answers each saved prompt with canned JSON, recording what
it was sent (`onboarding_fixtures`).
"""

import json
from pathlib import Path
from typing import Any

import arthur_client.api_bindings as api_bindings
import pytest

from arthur_client_support import ONBOARDING_RESULT_MODEL
from job_executors.onboarding_analysis_executor import (
    OnboardingAnalysisResult,
    OnboardingOutcome,
    SpanProfile,
    mark_relied_on,
)
from job_executors.onboarding_outline import (
    CATALOG_TEXT,
    NOT_ENOUGH_ACTIVITY,
    NO_FURTHER_TRACES,
    ORGANIZATION_ONLY,
    ORGANIZATION_ONLY_REASON,
)
from job_executors.onboarding_result import (
    CATALOG_KEYS,
    COULD_NOT_RUN_REASON,
    NEEDS_INPUT,
)
from tests.unit.job_executors.onboarding_fixtures import (
    POLICIES,
    SURE,
    ThreeStepEngine,
    _by_kind,
    _days_ago,
    _recommendation,
    _Run,
    _rows,
    _run,
    _skipped,
    _span,
    _support_trace,
    _trace,
)

NOT_SURE = {
    **{k: v for k, v in SURE.items() if k != "in_short"},
    "what_it_does": "Seems to handle orders. It may also issue refunds.",
    "sure": False,
    "not_sure_about": "Whether it only looks orders up.",
}
SURE_AFTER_MORE = {
    **SURE,
    "in_short": "A refunds helper for an online shop's customers.",
    "what_it_does": "Handles refunds for a shop's customers.",
}


def _steps(engine: Any) -> list[str]:
    [summary] = engine.summaries
    return [s["name"] for s in summary["steps"]]


def test_sure_on_the_first_pass_makes_two_calls() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows, [SURE])

    result = _run(engine, rows, policies=POLICIES)

    assert engine.prompts() == ["onboarding_understand", "onboarding_recommendation"]
    [(_, understand), (_, recommend)] = engine.calls
    assert set(understand) == {"declared", "activity", "tools", "traces"}
    assert set(recommend) == {
        "already_in_place",
        "understanding",
        "counts",
        "can_block",
        "catalog",
        "policies",
    }
    assert "What it does: Answers questions" in recommend["understanding"]
    # No trace in these rows calls validate: a check cannot stop a message.
    assert recommend["can_block"].startswith("No.")
    assert recommend["policies"].startswith("P1 Sensitive Data Policy")
    findings = _by_kind(result)
    # The wizard's first line is the one short sentence; the longer ones go to the
    # recommendation.
    assert findings["profile"].detail == SURE["in_short"]
    for key in ("what_it_does", "who_uses_it", "data_it_touches", "what_it_can_change"):
        assert SURE[key] in recommend["understanding"]
    assert findings["guardrail.pii"].title == "PII guardrail: recommended"
    assert (
        findings["guardrail.pii"].detail == "The agent changes records for customers."
    )
    assert findings["policy.match.P1"].title == "Your policy P1: worth considering"
    steps = _steps(engine)
    assert "understand_more" not in steps
    assert {"read", "understand", "recommend"} <= set(steps)
    [summary] = engine.summaries
    assert summary["output"]["llm_calls"] == 2


def _desks(n: int) -> list[dict[str, Any]]:
    """Traces that each start at a different agent: every one shows something the
    others do not, so the follow-up always has something new to show."""
    rows = _rows(n=n)
    for i, row in enumerate(rows):
        row["spans"][0]["span_name"] = f"desk_{i}"
    return rows


def test_not_sure_reads_more_traces_and_uses_the_second_answer() -> None:
    rows = _desks(60)
    engine = ThreeStepEngine(rows, [NOT_SURE, SURE_AFTER_MORE])

    result = _run(engine, rows)

    assert engine.prompts() == [
        "onboarding_understand",
        "onboarding_understand_more",
        "onboarding_recommendation",
    ]
    more = engine.calls[1][1]
    assert set(more) == {"first_shown", "first_answer", "more_traces"}
    assert json.loads(more["first_answer"]) == NOT_SURE
    # A recap of the first input, counts and tool names only, not the input again.
    assert more["first_shown"].startswith("20 of 60 traces outlined")
    assert "tools seen, with calls: " in more["first_shown"]
    assert "TRACE" not in more["first_shown"]
    # At most twenty more, none of them shown the first time.
    first, rest = engine.whole_read[:20], engine.whole_read[20:]
    assert 0 < len(rest) <= 20 and not set(first) & set(rest)
    assert more["more_traces"].startswith(f"{len(rest)} more traces\nTRACE 21 ")
    assert "What it does: Handles refunds" in engine.calls[2][1]["understanding"]
    detail = _by_kind(result)["profile"].detail
    assert detail == SURE_AFTER_MORE["in_short"]
    assert "understand_more" in _steps(engine)


def test_not_sure_with_nothing_new_to_show_makes_no_follow_up() -> None:
    # The traces left add no tool, error, agent path or entry point.
    rows = _rows()
    engine = ThreeStepEngine(rows, [NOT_SURE])

    result = _run(engine, rows)

    assert engine.prompts() == ["onboarding_understand", "onboarding_recommendation"]
    assert "Still not sure about" in engine.calls[1][1]["understanding"]
    assert result.outcome == OnboardingOutcome.COMPLETED
    # Said plainly, not passed over: in the understand step and in the profile.
    [summary] = engine.summaries
    [understand] = [s for s in summary["steps"] if s["name"] == "understand"]
    assert understand["attributes"]["follow_up"] == NO_FURTHER_TRACES
    profile = _by_kind(result)["profile"]
    assert profile.detail is not None
    # No short sentence given: the first sentence of what it does, then the note.
    assert profile.detail == (
        "Seems to handle orders. Not sure, and no further traces would help."
    )


def test_sure_says_nothing_of_further_traces() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows, [SURE])

    result = _run(engine, rows)

    [summary] = engine.summaries
    [understand] = [s for s in summary["steps"] if s["name"] == "understand"]
    assert "follow_up" not in understand["attributes"]
    assert NO_FURTHER_TRACES not in (_by_kind(result)["profile"].detail or "")


def test_still_not_sure_goes_on_to_the_recommendation() -> None:
    rows = _desks(30)
    engine = ThreeStepEngine(rows, [NOT_SURE, NOT_SURE])

    result = _run(engine, rows)

    assert engine.prompts()[-1] == "onboarding_recommendation"
    assert "Still not sure about" in engine.calls[2][1]["understanding"]
    assert result.outcome == OnboardingOutcome.COMPLETED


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
# The keys and value types of the result the Platform accepts (`PutOnboardingAnalysisResult`
# refuses any field it does not declare), and of each finding with its value names, on
# the fixture rows: an agent with a look-up and an action tool and no retriever.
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


def test_the_result_has_the_shape_the_platform_accepts() -> None:
    rows = _rows()
    result = _run(ThreeStepEngine(rows, [SURE]), rows, policies=POLICIES)

    assert _shape(result) == EXPECTED_SHAPE
    # The Platform's own body model, when this arthur-client has it, takes the result.
    body = getattr(api_bindings, ONBOARDING_RESULT_MODEL, None)
    if body is not None:
        body.from_dict(result.model_dump(mode="json"))


def test_a_reply_that_is_not_a_recommendation_means_the_analysis_could_not_run() -> (
    None
):
    rows = _rows()
    engine = ThreeStepEngine(rows, [SURE], recommendation="not json")

    result = _run(engine, rows)

    assert _skipped(result)[0] == ("analysis_could_not_run", COULD_NOT_RUN_REASON)
    assert _by_kind(result) == {}


def test_a_reason_that_leaks_is_withheld() -> None:
    rows = _rows()
    leaking = json.loads(_recommendation())
    leaking["items"][0]["reason"] = "Write to help@example.com about it."
    engine = ThreeStepEngine(rows, [SURE], recommendation=json.dumps(leaking))

    finding = _by_kind(_run(engine, rows))[CATALOG_KEYS[0]]

    assert finding.values["reason_withheld"] == 1.0
    assert "example.com" not in (finding.detail or "")


def _numbers(result: OnboardingAnalysisResult) -> dict[str, Any]:
    """What the result says that is not the model's: the totals, the span names and
    the span profile."""
    report = result.model_dump(mode="json")["report"]
    return {k: report[k] for k in ("totals", "calls_validate", "span_names", "spans")}


# The totals, span names and span profile of `_rows(n=30)` and one trace with a
# guardrail span, as counted over every trace's spans (what the connector's read counted).
EXPECTED_NUMBERS = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "onboarding_read_numbers.json").read_text()
)


def test_the_job_reads_once_through_the_engines_trace_addresses() -> None:
    rows = _rows(n=30) + [
        _support_trace(3, "user-9", "session-9", guardrail="input_guard")
    ]
    engine = ThreeStepEngine(rows, [SURE])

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


def test_too_few_traces_reads_nothing_whole_and_calls_no_model() -> None:
    rows = _rows(n=2)
    engine = ThreeStepEngine(rows, [SURE])

    result = _Run(rows, engine_client=engine)(min_traces=5)

    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    assert engine.whole_read == [] and engine.calls == []
    assert result.report is not None and result.report.totals.traces == 2


def test_a_tool_the_answers_rely_on_makes_the_grounding_checks_available() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows, [{**SURE, "answers_rely_on": ["lookup_order"]}])

    result = _run(engine, rows, policies=POLICIES)

    findings = _by_kind(result)
    assert "unavailable" not in findings["eval.groundedness"].values
    # Nothing is ticked yet: at most worth considering until the tool is ticked.
    assert findings["eval.groundedness"].title == "Groundedness eval: worth considering"
    assert result.report is not None
    assert [t.name for t in result.report.lookup_tools] == ["lookup_order"]
    assert "Retrieved text its answers rely on: lookup_order" in engine.calls[-1][1]["understanding"]


def test_answers_that_rely_on_nothing_leave_grounding_unavailable() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows, [{**SURE, "answers_rely_on": []}])

    findings = _by_kind(_run(engine, rows))

    assert findings["eval.groundedness"].values["unavailable"] == 1.0


def _probe_rows(n: int) -> list[dict[str, Any]]:
    """Traces of one AGENT span that records nothing: a probe, not an agent at work."""
    rows = []
    for i in range(n):
        trace_id = f"probe{i:028d}"
        rows.append(_trace(trace_id, [_span(trace_id, "agent", "AGENT", _days_ago(i))]))
    return rows


def test_traces_that_record_nothing_are_not_shown_to_a_model() -> None:
    rows = _probe_rows(6)
    engine = ThreeStepEngine(rows, [SURE], asked=False)

    result = _run(engine, rows, min_traces=1)

    assert engine.calls == []
    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    assert _skipped(result) == [
        ("analysis_not_enough_activity", NOT_ENOUGH_ACTIVITY),
    ]
    assert result.report is not None and result.report.totals.traces == 6


def test_no_follow_up_when_every_trace_was_shown_already() -> None:
    rows = _rows(n=3)
    engine = ThreeStepEngine(rows, [NOT_SURE])

    _run(engine, rows, min_traces=1)

    assert engine.prompts() == ["onboarding_understand", "onboarding_recommendation"]
    assert "understand_more" not in _steps(engine)


def test_an_agent_that_went_quiet_is_read_from_a_wider_window() -> None:
    rows = [
        _support_trace(days, f"user-{i}", f"session-{i}")
        for i, days in enumerate(range(45, 57))
    ]
    engine = ThreeStepEngine(rows, [SURE])

    result = _run(engine, rows)

    assert result.outcome == OnboardingOutcome.COMPLETED
    assert result.report is not None and result.report.totals.traces == 12
    window = result.report.window
    assert round((window.end - window.start).total_seconds() / 86400) == 90
    activity = engine.calls[0][1]["activity"]
    assert activity.startswith(
        "window: the last 90 days (the 30 days asked for held no traces)\n"
    )


def test_the_checks_already_in_place_are_told_to_the_recommendation() -> None:
    rows = _rows(n=12) + [_support_trace(2, "user-1", "session-1", guardrail="input_guard")]

    class WithRules(ThreeStepEngine):
        def task_rules(self, task_id: str) -> list[dict[str, Any]]:
            return [
                {"type": "PIIDataRule", "enabled": True},
                {"type": "ToxicityRule", "enabled": False},
            ]

    engine = WithRules(rows, [SURE])

    result = _run(engine, rows)

    already = engine.calls[-1][1]["already_in_place"]
    assert already == (
        "guardrail and evaluator steps it already runs: input_guard (guardrail)\n"
        "rules already set on it in Arthur: PIIDataRule (PIIDataRule, guardrail.pii)"
    )
    # The rule stays in place in the findings, whatever the model said.
    assert _by_kind(result)["guardrail.pii"].title == "PII guardrail: already in place"



def test_the_items_only_the_organization_can_set_up_are_not_the_models() -> None:
    assert set(ORGANIZATION_ONLY) == NEEDS_INPUT
    for key in NEEDS_INPUT:
        assert key not in CATALOG_TEXT


def test_the_model_does_not_judge_items_that_need_the_organizations_input() -> None:
    rows = _rows()
    # Even a model that answers for them is not taken at its word.
    engine = ThreeStepEngine(rows, [SURE], recommendation=_recommendation("not_needed"))

    result = _run(engine, rows)

    recommend = engine.calls[-1][1]
    assert "guardrail.keyword_regex" not in recommend["catalog"]
    assert "guardrail.sensitive_data" not in recommend["catalog"]
    findings = _by_kind(result)
    kinds = [f.kind for f in result.report.findings]
    for key in NEEDS_INPUT:
        finding = findings[key]
        assert finding.values["needs_input"] == 1.0
        assert finding.values["strength"] == 1.0
        assert finding.title.endswith(": worth considering, needs your input")
        assert finding.detail == ORGANIZATION_ONLY_REASON
    # In their place among the catalog items, as on the other path, and not missing.
    assert [k for k in kinds if k in CATALOG_KEYS] == list(CATALOG_KEYS)
    assert not [s for s in result.report.skipped if s.kind in NEEDS_INPUT]
    assert findings["guardrail.pii"].values["strength"] == 0.0


def test_a_tool_named_with_a_connector_id_is_matched_by_its_readable_name() -> None:
    connector = "mcp__0e10915c-efab-48f7-9149-aad59f505a25__wiki_read_page"
    spans = [
        SpanProfile(name=connector, kind="TOOL", position=1.0, traces=3),
        SpanProfile(name="update_ticket", kind="TOOL", position=2.0, traces=3),
    ]

    # The model's names come without ids (`parse_understanding`), the span's with one.
    mark_relied_on(spans, {}, ["mcp__wiki_read_page"])

    assert [s.lookup for s in spans] == [True, False]


def test_a_short_line_that_leaks_falls_back_to_the_first_sentence_of_what_it_does() -> (
    None
):
    rows = _rows()
    leaking = {**SURE, "in_short": "Support bot; write to help@example.com."}
    engine = ThreeStepEngine(rows, [leaking])

    detail = _by_kind(_run(engine, rows))["profile"].detail

    assert detail == "Answers questions from an online shop's customers about orders."
