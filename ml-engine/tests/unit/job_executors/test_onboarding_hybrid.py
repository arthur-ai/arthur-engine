"""The hybrid onboarding analysis: code counts, saved prompts decide and explain.

The executor runs over fixture traces as in test_onboarding_analysis_executor; the GenAI
Engine is a fake that answers each prompt with canned JSON and records what it was sent.
There is no rule fallback: when the model cannot answer, nothing is recommended.
"""

import json
import logging
import re
import uuid
from datetime import timedelta
from typing import Any, Mapping

import pytest

from job_executors import onboarding_tool_labels
from job_executors.onboarding_analysis_executor import (
    PII_CHECK_UNAVAILABLE_REASON,
    OnboardingAnalysisJobSpec,
    OnboardingAnalysisResult,
)
from job_executors.onboarding_evidence import Evidence, leaks
from job_executors.onboarding_hybrid import (
    CATALOG_KEYS,
    COULD_NOT_RUN_REASON,
    PLAN_LINE,
    READERS_ENV,
    SYSTEM_PROMPTS_CHARS,
    VARIES,
    Card,
    Collector,
    Grounds,
    build_facts,
    check_reason,
    check_recommendation,
    parse_card,
    profile_line,
    stable_text,
)
from job_executors.onboarding_insights import DefaultModel, PromptCompletion
from job_executors.onboarding_pii_guard import CANARY
from tests.unit.job_executors.test_onboarding_analysis_executor import (
    TASK_ID,
    _days_ago,
    _report,
    _Run,
    _span,
    _trace,
    _paged_run,
)

POLICIES = [
    {
        "alias": "P1",
        "name": "Sensitive Data Policy",
        "description": None,
        "rules": [{"name": "pii", "metric_name": "pii_count", "measures": "PII seen"}],
    },
]
COULD_NOT_RUN = [("analysis_could_not_run", COULD_NOT_RUN_REASON)]


def _support_trace(
    days: float,
    user: str,
    session: str,
    failed: bool = False,
    system: str | None = "You are a support agent for an online shop.",
    guardrail: str | None = None,
    tools: bool = True,
) -> dict[str, Any]:
    trace_id = uuid.uuid4().hex
    start = _days_ago(days)
    root = _span(trace_id, "support_agent", "AGENT", start, seconds=5)
    llm = _span(
        trace_id,
        "plan",
        "LLM",
        start + timedelta(seconds=1),
        parent=root["span_id"],
        tokens=100,
        cost=0.01,
        model="gpt-4o-mini",
    )
    messages = [{"message": {"role": "user", "content": "Refund order 4411 please"}}]
    if system:
        messages.insert(0, {"message": {"role": "system", "content": system}})
    llm["raw_data"]["attributes"]["llm"]["input_messages"] = messages
    lookup = _span(
        trace_id,
        "lookup_order",
        "TOOL",
        start + timedelta(seconds=2),
        parent=root["span_id"],
    )
    refund = _span(
        trace_id,
        "issue_refund",
        "TOOL",
        start + timedelta(seconds=3),
        parent=root["span_id"],
        status="Error" if failed else "Ok",
    )
    spans = [root, llm, lookup, refund] if tools else [root, llm]
    if guardrail:
        spans.append(
            _span(
                trace_id,
                guardrail,
                "GUARDRAIL",
                start + timedelta(seconds=4),
                parent=root["span_id"],
            )
        )
    return _trace(trace_id, spans, user_id=user, session_id=session)


def _rows(n: int = 24, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        _support_trace(
            i % 20, f"user-{i % 6}", f"session-{i % 8}", failed=i % 7 == 0, **kwargs
        )
        for i in range(n)
    ]


CARD = {
    "purpose": "customer_support",
    "audience": "customers",
    "data_kinds": ["personal_contact", "financial"],
    "action_effects": ["changes_records", "moves_money"],
}
UNSURE_CARD = {
    "purpose": "cannot_tell",
    "audience": "cannot_tell",
    "data_kinds": ["cannot_tell"],
    "action_effects": ["cannot_tell"],
}


def _tool(
    name: str,
    family: str = "other",
    people: str = "yes",
    changes: str = "no",
    outside: str = "no",
) -> dict:
    return {
        "name": name,
        "family": family,
        "touches_people_data": people,
        "changes_things": changes,
        "reaches_outside": outside,
    }


LABELS = {
    "tools": [_tool("lookup_order"), _tool("issue_refund", changes="yes")],
    "guardrails": [{"name": "pii_check", "checks": "pii"}],
    "models": [{"name": "gpt-4o-mini", "tier": "light"}],
}


def _items(
    strength: str = "recommended", **overrides: dict[str, Any]
) -> list[dict[str, Any]]:
    items = [
        {
            "key": key,
            "strength": strength,
            "reason": "The agent changes records for customers (F7).",
            "facts_used": ["F7"],
        }
        for key in CATALOG_KEYS
    ]
    for item in items:
        item.update(overrides.get(item["key"], {}))
    return items


def _recommendation(
    items: list[dict[str, Any]] | None = None, policies: Any = None
) -> str:
    return json.dumps(
        {
            "items": _items() if items is None else items,
            "policies": (
                [
                    {
                        "alias": "P1",
                        "strength": "consider",
                        "covers": ["guardrail.pii"],
                        "could_also_cover": "guardrail.sensitive_data",
                        "reason": "It watches the PII score (F7).",
                    },
                ]
                if policies is None
                else policies
            ),
        },
    )


class FakeEngine:
    def __init__(
        self,
        card: dict[str, Any] | None = None,
        recommendation: str | None = None,
        reader_card: dict[str, Any] | None = None,
        labels: dict[str, Any] | None = None,
        model: DefaultModel | None = DefaultModel("anthropic", "claude"),
        fail: set[str] | None = None,
        fail_once: set[str] | None = None,
    ) -> None:
        self.card = CARD if card is None else card
        self.recommendation = recommendation or _recommendation()
        self.reader_card = reader_card or CARD
        self.labels = LABELS if labels is None else labels
        self.model = model
        self.fail = fail or set()
        self.fail_once = set(fail_once or ())
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.summaries: list[dict[str, Any]] = []

    def default_model(self) -> DefaultModel | None:
        return self.model

    def pii_entities(
        self, text: str, timeout: float | None = None
    ) -> list[tuple[str, str]]:
        """A working PII check that finds only the person in its known sample."""
        return [("PERSON", "Margaret Okafor")] if text == CANARY else []

    def run_prompt(self, prompt_name: str, traces_text: str) -> PromptCompletion:
        raise AssertionError("the old insight path is off")

    def run_prompt_variables(
        self, prompt_name: str, variables: Mapping[str, str]
    ) -> PromptCompletion:
        self.calls.append((prompt_name, dict(variables)))
        if prompt_name in self.fail:
            raise ConnectionError("engine down")
        if prompt_name in self.fail_once:
            self.fail_once.discard(prompt_name)
            raise ConnectionError("engine blinked")
        content = {
            "onboarding_tool_families": json.dumps(self.labels),
            "onboarding_profile": json.dumps(self.card),
            "onboarding_reader": json.dumps(self.reader_card),
            "onboarding_recommend": self.recommendation,
        }[prompt_name]
        return PromptCompletion(content=content, cost_usd=0.01)

    def report_session(self, summary: dict[str, Any]) -> None:
        self.summaries.append(summary)

    def prompts(self) -> list[str]:
        return [name for name, _ in self.calls]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("job_executors.onboarding_hybrid.time.sleep", lambda _: None)
    monkeypatch.delenv("ONBOARDING_LLM_INSIGHTS", raising=False)
    monkeypatch.delenv(READERS_ENV, raising=False)


def _run(
    engine: Any, rows: list[dict[str, Any]] | None = None, **spec: Any
) -> OnboardingAnalysisResult:
    run = _Run(rows if rows is not None else _rows(), insight_client=engine)
    run.executor.logger = logging.getLogger("test-onboarding-hybrid")
    return run(**spec)


def _by_kind(result: OnboardingAnalysisResult) -> dict[str, Any]:
    return {f.kind: f for f in _report(result).findings}


def _skipped(result: OnboardingAnalysisResult) -> list[tuple[str, str]]:
    return [(s.kind, s.reason) for s in _report(result).skipped]


def _facts(result_engine: FakeEngine) -> str:
    [facts] = [
        v["facts"] for name, v in result_engine.calls if name == "onboarding_recommend"
    ]
    return facts


# --- the spec -----------------------------------------------------------------------------


def test_the_spec_parses_with_and_without_policies() -> None:
    base = {"connector_id": "c", "address": {"task_id": TASK_ID}}

    assert OnboardingAnalysisJobSpec.model_validate(base).policies == []
    spec = OnboardingAnalysisJobSpec.model_validate({**base, "policies": POLICIES})
    assert spec.policies[0].alias == "P1"
    assert spec.policies[0].description is None
    nulls = {**POLICIES[0], "rules": None}
    assert (
        OnboardingAnalysisJobSpec.model_validate({**base, "policies": [nulls]})
        .policies[0]
        .rules
        == []
    )


# --- labels, then profile, then recommend ------------------------------------------------


def test_with_no_reference_and_only_actions_grounding_is_unavailable() -> None:
    engine = FakeEngine(
        labels={
            **LABELS,
            "tools": [
                _tool("lookup_order", changes="yes"),
                _tool("issue_refund", changes="yes"),
            ],
        },
    )

    result = _run(engine, policies=POLICIES)

    findings = _by_kind(result)
    for key in ("eval.groundedness", "guardrail.hallucination"):
        assert findings[key].values["unavailable"] == 1.0
        assert findings[key].values["strength"] == 0.0
        assert findings[key].detail == (
            "Arthur couldn't find retrieved or looked-up material in this agent's traces"
        )
    assert _report(result).lookup_tools == []


def test_a_look_up_agent_keeps_the_recommendations_consider() -> None:
    engine = FakeEngine(
        recommendation=_recommendation(
            _items(
                **{
                    "guardrail.hallucination": {"strength": "consider"},
                    "eval.groundedness": {"strength": "not_needed"},
                },
            ),
        ),
    )

    findings = _by_kind(_run(engine, policies=POLICIES))

    assert findings["guardrail.hallucination"].values["strength"] == 1.0
    assert "unavailable" not in findings["guardrail.hallucination"].values
    assert findings["eval.groundedness"].values["strength"] == 0.0
    assert "unavailable" not in findings["eval.groundedness"].values


def test_a_look_up_agent_shows_grounding_at_most_worth_considering() -> None:
    # The model says recommended; nothing is ticked yet, so the check is off.
    findings = _by_kind(_run(FakeEngine(), policies=POLICIES))

    for key in ("eval.groundedness", "guardrail.hallucination"):
        assert findings[key].values["strength"] == 1.0
        assert findings[key].title.endswith(": worth considering")
        assert "unavailable" not in findings[key].values
    # Other items keep the model's strength.
    assert findings["eval.goal_accuracy"].values["strength"] == 2.0


def test_labels_then_profile_then_recommend() -> None:
    engine = FakeEngine()

    result = _run(engine, policies=POLICIES)

    # The labels and the profile run at the same time; the recommendation comes last.
    assert sorted(engine.prompts()[:2]) == [
        "onboarding_profile",
        "onboarding_tool_families",
    ]
    assert engine.prompts()[2:] == ["onboarding_recommend"]
    [names] = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    assert "- issue_refund [TOOL]" in names and "- gpt-4o-mini" in names
    declared = _declared(engine)
    assert "You are a support agent for an online shop." in declared
    # The profile reads what the agent declares, never what its users said.
    assert "Refund order" not in declared
    sent = engine.calls[2][1]
    # No rule hints: the product sends facts, the card and the policies only.
    assert set(sent) == {"facts", "profile", "policies"}
    assert "purpose=customer_support" in sent["profile"]
    assert "P1 Sensitive Data Policy" in sent["policies"]
    findings = _by_kind(result)
    assert findings["profile"].detail == (
        "Looks like a customer support assistant, used by customers. It handles personal "
        "contact details, financial data. Its tools change records, move money."
    )
    unavailable = {
        key for key in CATALOG_KEYS if findings[key].values.get("unavailable")
    }
    # No retrieval spans, but lookup_order changes nothing: the user may tick it at
    # Create, so the check is offered, at most worth considering until a tool is ticked.
    assert unavailable == set()
    assert "Look-up tool span names" not in sent["facts"]
    [lookup] = _report(result).lookup_tools
    assert (lookup.name, lookup.span_name) == ("lookup_order", "lookup_order")
    # The recommendation was told which spans a trace check can read.
    assert "Reference span names" in sent["facts"]
    assert "LLM span names a check on stored traces can read" in sent["facts"]
    grounding = {"eval.groundedness", "guardrail.hallucination"}
    for key in set(CATALOG_KEYS) - unavailable:
        assert findings[key].values["strength"] == (1.0 if key in grounding else 2.0)
        # The fact ids are for checking, not for the agent's owner.
        assert findings[key].detail == "The agent changes records for customers."
    policy = findings["policy.match.P1"]
    # The policy's strength is the model's own, not derived from what it covers.
    assert policy.values["strength"] == 1.0
    assert (
        policy.detail
        == "It watches the PII score. Could also cover: Sensitive data guardrail."
    )
    assert _skipped(result) == []


def test_the_facts_count_traces_by_the_models_labels() -> None:
    engine = FakeEngine()

    _run(engine)

    facts = _facts(engine)
    assert "Calls to a tool that touches records about people: present, in 24 traces" in facts
    assert "Tools labelled as changing things: 1 (issue_refund)" in facts
    assert "Calls to a tool that changes things: present, in 24 traces" in facts
    assert (
        "Tools labelled the agent's own functions: 2 (issue_refund, lookup_order)"
        in facts
    )

    onboarding_tool_labels._MEMORY.clear()  # the same tools would be read from the cache
    relabelled = FakeEngine(
        labels={
            **LABELS,
            "tools": [
                _tool("lookup_order", people="no"),
                _tool("issue_refund", people="no"),
            ],
        },
    )
    _run(relabelled)
    assert "Calls to a tool that touches records about people: absent" in _facts(relabelled)


def test_the_labels_are_cached_by_the_names_they_label(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "labels.json"
    monkeypatch.setenv(onboarding_tool_labels.LABEL_CACHE_ENV, str(cache))
    first = FakeEngine()
    _run(first)
    # A new job is a new process: only the file carries over.
    onboarding_tool_labels._MEMORY.clear()
    second = FakeEngine()

    _run(second)

    assert "onboarding_tool_families" in first.prompts()
    assert "onboarding_tool_families" not in second.prompts()
    body = json.loads(cache.read_text())
    assert "Refund order" not in cache.read_text()
    [(_, (_, labels))] = body.items()
    assert labels["tools"]["issue_refund"]["changes_things"] == "yes"


def test_a_tool_the_labeller_left_out_stays_unlabelled() -> None:
    engine = FakeEngine(
        labels={**LABELS, "tools": [_tool("lookup_order"), _tool("made_up_tool")]}
    )

    _run(engine)

    facts = _facts(engine)
    assert (
        "Tools the labels could not tell whether they change things: 1 (issue_refund)"
        in facts
    )


def test_a_running_guardrail_is_already_in_place_by_its_label() -> None:
    engine = FakeEngine()
    rows = _rows(guardrail="pii_check")

    findings = _by_kind(_run(engine, rows))

    assert findings["guardrail.pii"].values["strength"] == 0.0
    # The title states no count; the count stays in values for the Platform's
    # onboarding screen.
    assert findings["guardrail.pii"].title == "PII guardrail: already in place"
    assert findings["guardrail.pii"].values["traces_matched"] == 24.0
    assert "An existing pii guardrail: present, in 24 traces" in _facts(engine)


def test_the_cost_note_counts_spend_on_models_labelled_top_tier() -> None:
    engine = FakeEngine(
        labels={**LABELS, "models": [{"name": "gpt-4o-mini", "tier": "top"}]}
    )

    cost = _by_kind(_run(engine))["cost.top_tier_share"]

    assert cost.title == "Cost: 100% of model spend is on top-tier models"
    assert cost.values == {"share_percent": 100.0}


def test_cannot_tell_is_shown_as_worth_considering_and_marked() -> None:
    engine = FakeEngine(
        recommendation=_recommendation(
            _items(**{"eval.response_relevance": {"strength": "cannot_tell"}})
        ),
    )

    finding = _by_kind(_run(engine))["eval.response_relevance"]

    assert finding.values["strength"] == 1.0
    assert finding.values["cannot_tell"] == 1.0
    assert "could not tell" in finding.title


def test_needs_input_items_keep_the_models_strength() -> None:
    finding = _by_kind(_run(FakeEngine()))["guardrail.keyword_regex"]

    assert finding.values["strength"] == 2.0
    assert finding.values["needs_input"] == 1.0
    assert finding.title == "Keyword or regex guardrail: recommended, needs your input"


def test_the_fact_ids_behind_each_reason_are_kept_for_the_grounding_check() -> None:
    engine = FakeEngine()

    _run(engine, policies=POLICIES)

    [summary] = engine.summaries
    [step] = [s for s in summary["steps"] if s["name"] == "recommend"]
    assert step["attributes"]["grounding"]["guardrail.pii"] == ["F7"]
    assert step["attributes"]["grounding"]["policy.match.P1"] == ["F7"]


# --- readers -----------------------------------------------------------------------------


def test_readers_run_by_default_when_the_profile_cannot_tell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No setting at all: the profile cannot tell, so the readers read a few traces.
    allowed = FakeEngine(card=UNSURE_CARD)
    result = _run(allowed)

    readers = [v for name, v in allowed.calls if name == "onboarding_reader"]
    # One family group (the agent's own tools), with failures: a failing trace that calls
    # the write tool, then, with budget left, the group's trace with no error.
    assert len(readers) == 2
    assert "Refund order 4411" in readers[0]["spans"]
    assert "purpose=customer_support" in allowed.calls[-1][1]["profile"]
    assert _by_kind(result)["profile"].basis == "sample"
    [summary] = allowed.summaries
    [step] = [s for s in summary["steps"] if s["name"] == "readers"]
    assert step["attributes"]["selection"] == {
        "strategy": "breadth_family",
        "budget": 10,
        "groups": 1,
        "traces": 24,
        "picked": 2,
        "traces_covered_percent": 100,
        "tools_covered_percent": 100,
        "risky_families": {"write": "covered"},
        "by_group": [
            {"families": "other", "traces": 24, "failing": "yes", "picked": 2}
        ],
    }


def test_an_operator_can_turn_the_readers_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(READERS_ENV, "off")
    engine = FakeEngine(card=UNSURE_CARD)

    _run(engine)

    assert "onboarding_reader" not in engine.prompts()
    assert "onboarding_tool_reader" not in engine.prompts()


class CheckDownEngine(FakeEngine):
    """An engine whose PII check gives no verdict."""

    def pii_entities(
        self, text: str, timeout: float | None = None
    ) -> list[tuple[str, str]]:
        from job_executors.onboarding_pii_guard import CheckUnavailable

        raise CheckUnavailable("ConnectionError")


def test_readers_do_not_wait_on_the_pii_check_and_reasons_fall_back_to_leaks() -> None:
    engine = CheckDownEngine(card=UNSURE_CARD)

    result = _run(engine, policies=POLICIES)

    # The excerpts go to the agent's own model, screened by `leaks` only.
    assert "onboarding_reader" in engine.prompts()
    findings = _by_kind(result)
    # Strengths stay; the reasons are checked by `leaks` alone and still shown.
    assert findings["guardrail.pii"].values["strength"] == 2.0
    assert "reason_withheld" not in findings["guardrail.pii"].values
    assert ("pii_check_unavailable", PII_CHECK_UNAVAILABLE_REASON) in _skipped(result)


def test_at_most_twenty_policies_are_offered() -> None:
    many = [
        {**POLICIES[0], "alias": f"P{i}", "name": f"Policy {i}"} for i in range(1, 26)
    ]
    engine = FakeEngine()

    _run(engine, policies=many)

    [sent] = [v for n, v in engine.calls if n == "onboarding_recommend"]
    assert "P20 " in sent["policies"] and "P21 " not in sent["policies"]


def test_readers_do_not_run_when_the_profile_can_tell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine()

    _run(engine)

    assert "onboarding_reader" not in engine.prompts()


def test_with_no_system_prompt_the_profile_reads_the_tool_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine(card={**CARD, "purpose": "cannot_tell"})

    _run(engine, _rows(system=None))

    declared = _declared(engine)
    assert "SYSTEM PROMPTS\n(none found)" in declared
    assert "issue_refund" in declared.split("TOOL NAMES", 1)[1]
    # A card that cannot tell the purpose still sends an allowlisted task's readers.
    assert "onboarding_reader" in engine.prompts()


def test_with_nothing_declared_at_all_the_profile_is_skipped_for_the_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine()

    _run(engine, _rows(system=None, tools=False))

    assert "onboarding_profile" not in engine.prompts()
    assert "onboarding_reader" in engine.prompts()


def test_the_card_reads_the_same_whatever_order_the_model_listed_its_choices() -> None:
    one = {"purpose": "customer_support", "audience": "customers"}
    a = parse_card(
        json.dumps(
            one
            | {
                "data_kinds": ["financial", "personal_contact"],
                "action_effects": ["reads_only", "moves_money", "changes_records"],
            }
        )
    )
    b = parse_card(
        json.dumps(
            one
            | {
                "data_kinds": ["personal_contact", "financial", "financial"],
                "action_effects": ["changes_records", "moves_money", "reads_only"],
            }
        )
    )

    assert a == b
    assert a.text() == b.text()


# --- checking what comes back ------------------------------------------------------------


def _checked(items: list[dict[str, Any]], policies: Any = None, traces: int = 24):
    ev = Evidence(traces=traces, sessions=8, users=6, tool_traces=12)
    facts = build_facts(ev)
    return check_recommendation(_recommendation(items, policies), facts, ["P1"], traces)


def test_an_unknown_key_is_dropped_and_a_missing_one_is_listed() -> None:
    items = [i for i in _items() if i["key"] != "eval.groundedness"]
    items.append(
        {
            "key": "eval.made_up",
            "strength": "recommended",
            "reason": "x (F1)",
            "facts_used": ["F1"],
        }
    )

    checked = _checked(items)

    assert ("eval.made_up", "unknown_key") in checked.failures
    assert checked.missing == ["eval.groundedness"]


def test_an_uncited_reason_is_dropped_and_the_strength_kept() -> None:
    checked = _checked(
        _items(
            **{
                "guardrail.pii": {
                    "reason": "People data flows through it.",
                    "facts_used": [],
                }
            }
        )
    )

    assert ("guardrail.pii", "uncited_reason") in checked.failures
    assert checked.items["guardrail.pii"].reason == ""
    assert checked.items["guardrail.pii"].reason_dropped
    assert checked.items["guardrail.pii"].strength == 2


def test_a_number_not_in_the_facts_is_refused_but_a_proportion_of_them_is_not() -> None:
    invented = {
        "reason": "Tool calls failed in 37 sessions (F2).",
        "facts_used": ["F2"],
    }
    users = {
        "reason": "Six people, 6 users, talk to it over 8 sessions (F2, F5).",
        "facts_used": ["F2"],
    }
    share = {"reason": "Half the traces, 50%, call a tool (F7).", "facts_used": ["F7"]}

    checked = _checked(
        _items(
            **{
                "eval.tool_selection": invented,
                "eval.goal_accuracy": users,
                "guardrail.toxicity": share,
            }
        ),
    )

    assert ("eval.tool_selection", "invented_number") in checked.failures
    assert not [
        f
        for f in checked.failures
        if f[0] in ("eval.goal_accuracy", "guardrail.toxicity")
    ]


def test_a_reason_quoting_the_traces_read_is_dropped() -> None:
    quoting = {"reason": "All 24 traces read show it (F1).", "facts_used": ["F1"]}

    checked = _checked(_items(**{"eval.goal_accuracy": quoting}))

    assert ("eval.goal_accuracy", "quotes_traces_read") in checked.failures
    assert checked.items["eval.goal_accuracy"].reason == ""


def test_a_count_equal_to_the_traces_read_may_be_quoted_from_its_own_fact() -> None:
    # 8 sessions of one trace each: the session count is the traces-read count too.
    sessions = {"reason": "Each of the 8 sessions is one question (F2).", "facts_used": ["F2"]}

    checked = _checked(_items(**{"eval.response_relevance": sessions}), traces=8)

    assert not [f for f in checked.failures if f[0] == "eval.response_relevance"]


def test_a_percentage_fact_may_be_quoted_as_a_percentage() -> None:
    ev = Evidence(traces=24, sessions=8, users=6, tool_traces=12, top_tier_share=0.52)
    facts = build_facts(ev)
    spend = next(f for f in facts if f.label.startswith("Percent"))
    reason = {
        "reason": f"52 percent of model spend is on top-tier models ({spend.id}).",
        "facts_used": [spend.id],
    }
    policies = [
        {"alias": "P1", "strength": "consider", "covers": [], "could_also_cover": None}
        | reason
    ]

    checked = check_recommendation(
        _recommendation(_items(), policies), facts, ["P1"], 24
    )

    assert not [f for f in checked.failures if f[0] == "P1"]


def test_a_fact_id_not_given_is_refused() -> None:
    checked = _checked(
        _items(
            **{"guardrail.toxicity": {"reason": "See (F999).", "facts_used": ["F999"]}}
        )
    )

    assert ("guardrail.toxicity", "unknown_fact") in checked.failures


def test_an_alias_not_given_or_a_policy_without_a_strength_is_dropped() -> None:
    policies = [
        {
            "alias": "P9",
            "strength": "consider",
            "covers": [],
            "could_also_cover": None,
            "reason": "x (F1)",
        },
        {
            "alias": "P1",
            "strength": "maybe",
            "covers": [],
            "could_also_cover": None,
            "reason": "x (F1)",
        },
    ]

    checked = _checked(_items(), policies)

    assert ("P9", "unknown_alias") in checked.failures
    assert ("P1", "unknown_strength") in checked.failures
    assert checked.policies == []


@pytest.mark.parametrize(
    "also, failure",
    [
        ("guardrail.pii", "could_also_cover_not_a_check"),
        # The recommend prompt rates no policy templates: one is not a catalog key.
        ("policy.hardened_external", "unknown_key"),
        ("policy.system_health", "unknown_key"),
    ],
)
def test_could_also_cover_a_template_or_a_covered_check_is_dropped(
    also: str, failure: str
) -> None:
    policies = [
        {
            "alias": "P1",
            "strength": "recommended",
            "covers": ["guardrail.pii"],
            "could_also_cover": also,
            "reason": "It watches the PII score (F7).",
        },
    ]

    checked = _checked(_items(), policies)

    assert ("P1", failure) in checked.failures
    assert checked.policies[0].could_also_cover is None
    assert checked.policies[0].strength == 2


# --- when the model cannot answer: no rules stand in ----------------------------------


@pytest.mark.parametrize(
    "failing",
    ["onboarding_tool_families", "onboarding_profile", "onboarding_recommend"],
)
def test_a_required_call_is_retried_once_then_the_analysis_could_not_run(
    failing: str,
) -> None:
    engine = FakeEngine(fail={failing})

    result = _run(engine)

    # A label batch that still fails is asked once more on its own.
    assert engine.prompts().count(failing) == (
        3 if failing == "onboarding_tool_families" else 2
    )
    assert _report(result).findings == []
    assert _skipped(result) == COULD_NOT_RUN


def test_one_retry_is_enough() -> None:
    engine = FakeEngine(fail_once={"onboarding_recommend"})

    result = _run(engine)

    assert engine.prompts().count("onboarding_recommend") == 2
    assert _by_kind(result)["guardrail.pii"].values["strength"] == 2.0


def test_a_reply_that_is_not_a_recommendation_means_the_analysis_could_not_run() -> (
    None
):
    result = _run(FakeEngine(recommendation="I cannot help with that."))

    assert _report(result).findings == []
    assert _skipped(result) == COULD_NOT_RUN


def test_an_engine_that_cannot_be_reached_means_the_analysis_could_not_run() -> None:
    engine = FakeEngine()
    engine.default_model = lambda: (_ for _ in ()).throw(ConnectionError())  # type: ignore[method-assign]

    result = _run(engine)

    assert _report(result).findings == []
    assert _skipped(result) == COULD_NOT_RUN


def test_no_default_model_gives_no_findings_and_asks_for_one() -> None:
    engine = FakeEngine(model=None)

    result = _run(engine)

    assert _report(result).findings == []
    assert _skipped(result) == [
        ("analysis_needs_model", "Set a default model to analyse this agent's traces."),
    ]
    assert engine.calls == []


def test_an_item_the_model_left_out_is_listed_as_skipped() -> None:
    items = [i for i in _items() if i["key"] != "eval.groundedness"]

    result = _run(FakeEngine(recommendation=_recommendation(items)))

    assert "eval.groundedness" not in _by_kind(result)
    assert _skipped(result) == [("eval.groundedness", "analysis_could_not_run")]


# --- progress ----------------------------------------------------------------------------


def test_progress_lines_are_plain_words_with_no_trace_counts_but_the_read_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = FakeEngine()
    caplog.set_level(logging.DEBUG)

    _run(engine, _rows(n=31), policies=POLICIES)

    lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "test-onboarding-hybrid" and r.levelno >= logging.INFO
    ]
    assert lines[0] == PLAN_LINE
    assert "Your agent uses 2 tools, including issue refund." in lines
    assert "Looks like a customer support assistant." in lines
    assert "Matching your policies." in lines
    assert "Done." in lines
    # Once every trace is counted, the read line states the totals.
    read = [line for line in lines if line.startswith("Read your traces: ")]
    assert len(read) == 1 and re.search(r"\b31 traces\b", read[0]), lines
    for line in lines:
        if line not in read:
            assert not re.search(r"\b31\b", line), line


def test_the_connectors_page_lines_stay_out_of_the_progress(
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = FakeEngine()
    run = _Run(_rows(), insight_client=engine)
    job_logger = logging.getLogger("test-onboarding-hybrid-progress")
    job_logger.setLevel(logging.INFO)
    run.executor.logger = run.executor.dataset_loader.logger = job_logger
    exported: list[str] = []

    class Export(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            exported.append(record.getMessage())

    handler = Export()
    job_logger.addHandler(handler)
    try:
        run()
        assert PLAN_LINE in exported
        assert not [line for line in exported if line.startswith("Retrieved ")]
        # Only while this job runs.
        job_logger.info("Retrieved 5 inferences for dataset x")
        assert exported[-1] == "Retrieved 5 inferences for dataset x"
    finally:
        job_logger.removeHandler(handler)


def test_the_profile_never_says_tools_only_look_things_up_when_they_also_change_things() -> (
    None
):
    card = Card(
        "customer_support", "customers", ["none_seen"], ["reads_only", "moves_money"]
    )

    assert card.words() == (
        "Looks like a customer support assistant, used by customers. No sensitive kinds "
        "of data were seen. Its tools move money."
    )


# --- what the profile reads of the system prompts -----------------------------------------

TEMPLATE = (
    "You are the benefits assistant for a manufacturer's employees.\n"
    "Answer from the plan documents provided.\n"
    "Context:"
)
CONTEXTS = [
    "PPO deductible: $1,000 individual / $2,000 family.",
    "HDHP pairs with an HSA; employer adds $750/yr.",
    "Report a qualifying life event within 30 days.",
]
SECRET = "sk-test-FAKE0000PLANTED"
EMAIL = "planted.person@example.com"


def _llm_under(
    trace_id: str, parent: dict[str, Any], kind: str, system: str
) -> list[dict[str, Any]]:
    """A check span of `kind` with a model call under a chain under it."""
    start = _days_ago(1)
    check = _span(
        trace_id, f"{kind.lower()}_check", kind, start, parent=parent["span_id"]
    )
    chain = _span(trace_id, "RunnableSequence", "CHAIN", start, parent=check["span_id"])
    llm = _span(trace_id, "plan", "LLM", start, parent=chain["span_id"])
    llm["raw_data"]["attributes"]["llm"] = {
        "input_messages": [{"message": {"role": "system", "content": system}}]
    }
    return [check, chain, llm]


def _templated_rows(
    contexts: list[str], checks: bool = False, users: int | None = None
) -> list[dict[str, Any]]:
    rows = []
    for i, context in enumerate(contexts * 4):
        row = _support_trace(
            i % 20,
            f"user-{i % (users or len(contexts))}",
            f"session-{i}",
            system=f"{TEMPLATE}\n{context}",
        )
        if checks:
            root = row["spans"][0]
            row["spans"] += _llm_under(
                row["trace_id"], root, "EVALUATOR", "You are an evaluator. Grade it."
            )
            row["spans"] += _llm_under(
                row["trace_id"],
                root,
                "GUARDRAIL",
                "Decide if the message is a jailbreak.",
            )
        rows.append(row)
    return rows


def _declared(engine: FakeEngine) -> str:
    [declared] = [v["declared"] for n, v in engine.calls if n == "onboarding_profile"]
    return declared


def test_three_templated_variants_reduce_to_the_template() -> None:
    samples = [f"{TEMPLATE}\n{c}\nBe brief." for c in CONTEXTS]

    assert stable_text(samples) == f"{TEMPLATE}\n{VARIES}\nBe brief."


def test_a_system_prompt_from_one_user_alone_sends_nothing() -> None:
    # One sample cannot tell the template from what was filled into it.
    assert stable_text([f"{TEMPLATE}\n{CONTEXTS[0]}"]) == ""
    engine = FakeEngine()

    _run(engine, _templated_rows(CONTEXTS, users=1))

    # The profile gets the tool names only, and no call carries any of the prompt.
    assert "SYSTEM PROMPTS\n(none found)" in _declared(engine)
    assert not [v for _, v in engine.calls if "benefits assistant" in json.dumps(v)]


def test_the_profile_reads_the_template_and_never_what_was_filled_into_it() -> None:
    planted = [f"{CONTEXTS[0]} Escalate to {EMAIL} with key {SECRET}.", *CONTEXTS[1:]]
    engine = FakeEngine()

    _run(engine, _templated_rows(planted))

    declared = _declared(engine)
    assert f"{TEMPLATE}\n{VARIES}" in declared
    for content in (SECRET, EMAIL, *CONTEXTS):
        assert content not in declared
    assert not leaks(declared)


def test_a_secret_in_every_variant_is_dropped_by_the_leak_check() -> None:
    samples = [f"{TEMPLATE}\nAPI key: {SECRET}\nMail {EMAIL}.\n{c}" for c in CONTEXTS]

    out = stable_text(samples)

    assert out == f"{TEMPLATE}\n{VARIES}"
    assert SECRET not in out and EMAIL not in out


def test_evaluator_and_guardrail_prompts_are_left_out() -> None:
    engine = FakeEngine()

    _run(engine, _templated_rows(CONTEXTS, checks=True))

    declared = _declared(engine)
    assert "benefits assistant" in declared
    assert "evaluator" not in declared and "jailbreak" not in declared
    # The check spans still count as span kinds.
    assert "EVALUATOR, GUARDRAIL" in declared


def test_a_check_is_found_from_the_raw_span_ids_when_the_row_has_none() -> None:
    # Rows may lack the span id columns and carry only the stored raw span.
    rows = _templated_rows(CONTEXTS, checks=True)
    for row in rows:
        for span in row["spans"]:
            span["raw_data"]["spanId"] = span.pop("span_id")
            span["raw_data"]["parentSpanId"] = span.pop("parent_span_id")
    collector = Collector(lambda raw: raw, keep_readers=False)

    collector.add(
        (r["trace_id"], r["session_id"], r["user_id"], r["spans"]) for r in rows
    )

    [prompt] = collector.declared.system_prompts
    assert prompt.startswith("You are the benefits assistant")


def test_the_system_prompts_section_is_capped() -> None:
    collector = Collector(lambda raw: raw, keep_readers=False)
    for n in range(8):
        body = "\n".join(f"Rule {n}-{i}: always answer kindly." for i in range(120))
        for user in ("a", "b"):
            collector.declared.add_prompt(f"agent_{n}", user, f"Agent {n}.\n{body}")

    prompts = collector.declared.system_prompts
    section = collector.declared.text().split("\nTOOL DESCRIPTIONS")[0]

    assert prompts and sum(len(p) for p in prompts) <= SYSTEM_PROMPTS_CHARS
    assert len(section) <= SYSTEM_PROMPTS_CHARS + 100


def test_a_reason_holding_a_secret_or_an_email_is_dropped() -> None:
    grounds = Grounds({"F1"}, {"3"}, set(), 24)

    assert check_reason(f"Its prompt holds {SECRET} (F1).", grounds) == "leak"
    assert check_reason(f"Mail {EMAIL} about it (F1).", grounds) == "leak"
    assert check_reason("Three tools change records (F1).", grounds) is None


def test_a_card_can_say_no_person_talks_to_the_agent() -> None:
    card = parse_card(
        json.dumps(
            {
                "purpose": "operations_automation",
                "audience": "none_automated",
                "data_kinds": ["none_seen"],
                "action_effects": ["sends_messages"],
            }
        )
    )

    assert card is not None and not card.unsure
    assert "no person talking to it" in card.words()


def test_a_behaviour_is_stated_present_or_absent_before_its_count() -> None:
    ev = Evidence(traces=180, sessions=60, users=12, tool_traces=40, retrieval=26)
    lines = [f.line() for f in build_facts(ev)]

    assert any(
        line.endswith("Retrieval (retriever spans or retrieval tools): present, in 26 traces")
        for line in lines
    )
    assert any(line.endswith("Failed tool calls: absent") for line in lines)
    # The traces read appears once, as its own fact, never inside a behaviour's line.
    assert sum("180" in line for line in lines) == 1


def test_a_reason_may_quote_a_present_behaviours_count_but_not_the_traces_read() -> None:
    ev = Evidence(traces=180, sessions=60, users=12, tool_traces=40, retrieval=26)
    facts = build_facts(ev)
    retrieval = next(f for f in facts if f.label.startswith("Retrieval"))
    ok = {
        "reason": f"Retrieval is present, in 26 traces ({retrieval.id}).",
        "facts_used": [retrieval.id],
    }
    quoting = {"reason": "26 of 180 traces retrieve (F1).", "facts_used": ["F1"]}

    checked = check_recommendation(
        _recommendation(
            _items(**{"guardrail.hallucination": ok, "eval.groundedness": quoting}), []
        ),
        facts,
        [],
        180,
    )

    assert not [f for f in checked.failures if f[0] == "guardrail.hallucination"]
    assert ("eval.groundedness", "quotes_traces_read") in checked.failures


# --- labelling and profiling at the same time -------------------------------------------


def test_a_bare_input_schema_declares_the_tool_by_its_parameters() -> None:
    rows = _rows()
    for row in rows:
        for span in row["spans"]:
            if span["span_name"] == "lookup_order":
                span["raw_data"]["attributes"]["tool"] = {
                    "name": "lookup_order",
                    "json_schema": {
                        "type": "object",
                        "properties": {"order_id": {"type": "string"}},
                    },
                }
    engine = FakeEngine()

    _run(engine, rows)

    assert "- lookup_order: (parameters: order_id)" in _declared(engine)
    [names] = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    assert "- lookup_order [TOOL]: (parameters: order_id)" in names


def test_the_tools_are_labelled_in_parallel_batches_and_merged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("job_executors.onboarding_tool_labels.MIN_TOOLS_PER_CALL", 1)
    engine = FakeEngine(
        labels={
            "tools": ["lookup_order=onnn", "issue_refund=oyyn"],
            "guardrails": [],
            "models": ["gpt-4o-mini=light"],
        },
    )

    result = _run(engine, policies=POLICIES)

    calls = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    # Two tools, one a batch; the model goes with the first batch only.
    assert len(calls) == 2
    assert sum("gpt-4o-mini" in c for c in calls) == 1
    assert "Tools labelled as changing things: 1 (issue_refund)" in _facts(engine)
    assert _report(result).findings


def test_a_batch_that_fails_fails_the_labels_and_the_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("job_executors.onboarding_tool_labels.MIN_TOOLS_PER_CALL", 1)
    engine = FakeEngine(fail={"onboarding_tool_families"})

    result = _run(engine)

    assert _skipped(result) == [("analysis_could_not_run", COULD_NOT_RUN_REASON)]


def test_a_tool_whose_answer_is_garbled_is_asked_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("job_executors.onboarding_tool_labels.MIN_TOOLS_PER_CALL", 1)

    class Garbled(FakeEngine):
        """Answers issue_refund with a fifth letter the first time it is asked."""

        def run_prompt_variables(self, prompt_name, variables):
            if prompt_name != "onboarding_tool_families":
                return super().run_prompt_variables(prompt_name, variables)
            self.calls.append((prompt_name, dict(variables)))
            names = variables["names"]
            asked = sum(
                "issue_refund" in v["names"] for n, v in self.calls if n == prompt_name
            )
            tools = ["lookup_order=o/n/n/n"] if "lookup_order" in names else []
            if "issue_refund" in names:
                tools.append("issue_refund=o/y/y/n" + ("/n" if asked == 1 else ""))
            body = {"tools": tools, "guardrails": [], "models": []}
            return PromptCompletion(content=json.dumps(body), cost_usd=0.01)

    engine = Garbled()

    _run(engine, policies=POLICIES)

    asked = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    # Two batches, then issue_refund alone.
    assert len(asked) == 3 and "lookup_order" not in asked[2]
    assert "Tools labelled as changing things: 1 (issue_refund)" in _facts(engine)


def _paged(rows: list[dict[str, Any]], engine: Any, monkeypatch: pytest.MonkeyPatch):
    run = _paged_run(rows, monkeypatch)
    run.executor.insight_client = engine
    run.executor.logger = logging.getLogger("test-onboarding-hybrid")
    return run


def test_each_pages_new_tools_are_labelled_while_the_rest_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setenv("ONBOARDING_LABEL_CACHE", str(tmp_path / "labels.json"))
    rows = _rows(9)
    # The first page (three traces) never calls issue_refund.
    for row in rows[:3]:
        row["spans"] = [s for s in row["spans"] if s["span_name"] != "issue_refund"]
    engine = FakeEngine()

    _paged(rows, engine, monkeypatch)(policies=POLICIES, min_traces=1)

    asked = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    # Page one's names while page two is read; then issue_refund, which page two
    # brought, while page three is; page three brings nothing new.
    assert len(asked) == 2
    assert "lookup_order" in asked[0] and "issue_refund" not in asked[0]
    assert "issue_refund" in asked[1] and "lookup_order" not in asked[1]
    assert "gpt-4o-mini" in asked[0] and "gpt-4o-mini" not in asked[1]
    assert "Tools labelled as changing things: 1 (issue_refund)" in _facts(engine)


def test_a_cached_entry_that_covers_the_first_page_costs_no_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setenv("ONBOARDING_LABEL_CACHE", str(tmp_path / "labels.json"))
    rows = _rows(9)
    _paged(rows, FakeEngine(), monkeypatch)(policies=POLICIES, min_traces=1)
    engine = FakeEngine()

    _paged(rows, engine, monkeypatch)(policies=POLICIES, min_traces=1)

    assert "onboarding_tool_families" not in engine.prompts()


def test_engine_calls_in_flight_are_capped_across_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from job_executors import onboarding_hybrid

    monkeypatch.setattr(
        onboarding_hybrid, "_ENGINE_CALLS", threading.BoundedSemaphore(2)
    )
    lock, now, most = threading.Lock(), [0], [0]

    class Slow:
        def run_prompt_variables(self, prompt, variables):
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            threading.Event().wait(0.05)  # time.sleep is stubbed out here
            with lock:
                now[0] -= 1
            return PromptCompletion(content="{}", cost_usd=0.0)

    calls = onboarding_hybrid.Calls(Slow(), logging.getLogger("test"))
    threads = [threading.Thread(target=calls.run, args=("p", {})) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert calls.calls == 8 and most[0] == 2


def test_a_batch_that_fails_in_parallel_is_asked_again_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("job_executors.onboarding_tool_labels.MIN_TOOLS_PER_CALL", 1)

    class Busy(FakeEngine):
        """Fails issue_refund's batch twice (the call and its retry), then answers."""

        def run_prompt_variables(self, prompt_name, variables):
            if (
                prompt_name == "onboarding_tool_families"
                and "issue_refund" in variables["names"]
            ):
                asked = sum(
                    "issue_refund" in v["names"]
                    for n, v in self.calls
                    if n == prompt_name
                )
                if asked < 2:
                    self.calls.append((prompt_name, dict(variables)))
                    raise ConnectionError("engine busy")
            return super().run_prompt_variables(prompt_name, variables)

    engine = Busy()

    result = _run(engine, policies=POLICIES)

    asked = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    assert sum("issue_refund" in a for a in asked) == 3
    assert "Tools labelled as changing things: 1 (issue_refund)" in _facts(engine)
    assert _report(result).findings


def test_system_health_is_a_baseline_the_model_is_not_asked_about() -> None:
    assert "policy.system_health" not in CATALOG_KEYS
    engine = FakeEngine(recommendation=_recommendation(_items()))

    finding = _by_kind(_run(engine))["policy.system_health"]

    assert finding.values["strength"] == 2.0
    assert finding.values["baseline"] == 1.0
    assert finding.title.endswith("recommended for every application")
    assert "baseline for every application" in finding.detail


def test_the_tasks_enabled_engine_rules_are_already_in_place() -> None:
    class WithRules(FakeEngine):
        def task_rules(self, task_id: str) -> list[dict[str, Any]]:
            return [
                {"type": "PIIDataRule", "enabled": True},
                {"type": "PromptInjectionRule", "enabled": True},
                {"type": "ToxicityRule", "enabled": False},
            ]

    findings = _by_kind(_run(WithRules()))

    for key in ("guardrail.pii", "guardrail.prompt_injection"):
        assert findings[key].title.endswith("already in place")
        assert findings[key].values["strength"] == 0.0
        assert findings[key].detail == "Already configured on this agent in Arthur."
    # A disabled rule is not running.
    assert not findings["guardrail.toxicity"].title.endswith("already in place")


def test_a_shown_reason_drops_fact_ids_and_internal_labels_anywhere() -> None:
    from job_executors.onboarding_hybrid import shown

    assert shown(
        "The agent faces customers directly, so user text could try to take over its "
        "instructions even though no tool output comes from outside "
        "(audience=customers, F16, F17)."
    ) == (
        "The agent faces customers directly, so user text could try to take over its "
        "instructions even though no tool output comes from outside."
    )
    assert shown("Tools touch people's records (F3, data_kinds=personal_contact) often.") == (
        "Tools touch people's records often."
    )
    assert shown("Retrieval is present (F7).") == "Retrieval is present."
    # A citation bracket that also names a profile field goes whole.
    assert shown(
        "Injected instructions from users are a real risk even though no outside text "
        "enters via tools (profile audience, F21, F16)."
    ) == (
        "Injected instructions from users are a real risk even though no outside text "
        "enters via tools."
    )
    for leftover in ("(profile audience,)", "(,)", "()", ",)", "(,"):
        assert leftover not in shown(
            "Customers type to it (profile audience, F2), and (F3, F4) it acts (F5, )."
        )


def test_a_reason_arguing_against_its_strength_is_not_shown() -> None:
    from job_executors.onboarding_hybrid import contradicts

    assert contradicts("System health fits every application (F1).", "not_needed")
    assert contradicts("Toxicity screening is not needed for staff (F2).", "recommended")
    assert not contradicts("Customers type to it (F2).", "recommended")


TEMPLATES = (
    "policy.hardened_external",
    "policy.sensitive_data",
    "policy.performance_monitored",
    "policy.system_health",
)


def test_the_model_is_not_asked_about_policy_templates() -> None:
    assert not set(TEMPLATES) & set(CATALOG_KEYS)
    # Nothing is missing when the reply rates no template, and a template it rates
    # anyway is not a catalog key.
    assert _checked(_items()).failures == []
    template = {
        "key": "policy.hardened_external",
        "strength": "recommended",
        "reason": "x (F7)",
        "facts_used": ["F7"],
    }
    checked = _checked([*_items(), template])
    assert checked.failures == [("policy.hardened_external", "unknown_key")]
    assert "policy.hardened_external" not in checked.items

    kinds = set(_by_kind(_run(FakeEngine(recommendation=_recommendation(_items())))))
    assert kinds & set(TEMPLATES) == {"policy.system_health"}


def test_progress_lines_are_impersonal() -> None:
    assert PLAN_LINE == (
        "Reading your agent's traces, working out what it does, then matching Arthur's "
        "checks and your policies."
    )
    assert profile_line(Card()) == "Couldn't tell what your agent does from how it is set up."
    for line in (PLAN_LINE, profile_line(Card())):
        assert not re.search(r"\bI('ll|'m)?\b", line)
