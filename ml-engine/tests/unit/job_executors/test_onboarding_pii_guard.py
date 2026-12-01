"""The onboarding PII guard: Arthur's own PII check first, `leaks` as the backup.

The PII check is a fake that answers with findings as the engine reports them (its
punctuation cleaned out), so these tests run without the engine's models.
"""

import json
import logging
import socket
import time
from typing import Any, Mapping

import pytest

from job_executors import onboarding_pii_guard as g
from job_executors.onboarding_analysis_executor import (
    PII_CHECK_UNAVAILABLE_LINE,
    PII_CHECK_UNAVAILABLE_REASON,
)
from job_executors.onboarding_hybrid import (
    CATALOG_KEYS,
    MAX_REASON_CHARS,
    PROFILE_PROMPT,
    READER_PROMPT,
    RECOMMEND_PROMPT,
    TOOL_LABELS_PROMPT,
    CallFailed,
    Calls,
    Fact,
    check_recommendation,
)
from job_executors.onboarding_insights import (
    HttpInsightEngineClient,
    PromptCompletion,
)
from job_executors.onboarding_tool_labels import labeller_input
from tests.unit.job_executors.test_onboarding_analysis_executor import TASK_ID
from tests.unit.job_executors.test_onboarding_hybrid import (
    LABELS,
    UNSURE_CARD,
    FakeEngine,
    _by_kind,
    _rows,
    _run,
    _skipped,
    _tool,
)


@pytest.fixture(autouse=True)
def _every_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests here screen what goes out to a model, which the PII check is asked
    about only when ONBOARDING_PII_CHECK_POINTS names those points; the analysis's
    default (the reasons alone) is set where a test says so."""
    monkeypatch.setenv(g.CHECK_POINTS_ENV, "all")


class FakeCheck:
    """Finds each of `finds` present in the text, as the engine reports it."""

    def __init__(self, finds: Mapping[str, tuple[str, str]], down: bool = False):
        self.finds = finds
        self.down = down
        self.texts: list[str] = []
        self.timeouts: list[float | None] = []

    def pii_entities(
        self, text: str, timeout: float | None = None
    ) -> list[tuple[str, str]]:
        self.texts.append(text)
        self.timeouts.append(timeout)
        if self.down:
            raise g.CheckUnavailable("ConnectionError")
        return [found for needle, found in self.finds.items() if needle in text]


FINDS = {
    "Margaret Okafor": ("PERSON", "Margaret Okafor"),
    "100 Example Street, Suite 300, Springfield": (
        "LOCATION",
        "100 Example Street Suite 300 Springfield",
    ),
    "(415) 555-0132": ("PHONE_NUMBER", "415 555-0132"),
    "Arthur": ("PERSON", "Arthur"),
}


def test_findings_reported_without_punctuation_are_masked_in_the_text():
    text = (
        "Mail from 100 Example Street, Suite 300, Springfield or call (415) 555-0132."
    )
    out = g.PiiGuard("arthur", FakeCheck(FINDS)).screen("declared", text)
    assert out == "Mail from [LOCATION] or call ([PHONE_NUMBER]."


def test_arthur_then_leaks_removes_a_line_the_check_missed():
    text = "Escalate to Margaret Okafor.\nThe key is sk-test-FAKE0000PLANTED.\nBe brief."
    guard = g.PiiGuard("arthur_then_leaks", FakeCheck(FINDS))
    out = guard.screen("readers", text)
    assert out == f"Escalate to [PERSON].\n{g.REMOVED_LINE}\nBe brief."
    record = guard.record()["readers"]
    assert record["masked"] == {"PERSON": 1}
    assert record["lines_removed"] == 1
    assert record["check_calls"] == 1


def test_arthur_alone_keeps_what_only_leaks_would_catch():
    text = "The key is sk-test-FAKE0000PLANTED."
    assert g.PiiGuard("arthur", FakeCheck(FINDS)).screen("readers", text) == text


def test_leaks_mode_screens_reader_lines_but_leaves_declared_material_to_its_builders():
    guard = g.PiiGuard("leaks", None)
    text = "write to a@b.com\nMargaret Okafor"
    assert guard.screen("readers", text) == f"{g.REMOVED_LINE}\nMargaret Okafor"
    assert guard.screen("declared", text) == text


def test_an_allowed_word_is_dropped_only_as_the_whole_finding():
    finds = {
        "Margaret Okafor": ("PERSON", "Margaret Okafor"),
        "Arthur Pendleton": ("PERSON", "Arthur Pendleton"),
        "You are Arthur": ("PERSON", "Arthur"),
    }
    guard = g.PiiGuard("arthur", FakeCheck(finds), allow=["arthur"])
    assert guard.screen("declared", "You are Arthur.") == "You are Arthur."
    assert guard.screen("declared", "Ask Arthur Pendleton.") == "Ask [PERSON]."
    assert guard.record()["declared"]["allowed"] == 1


def test_a_check_that_goes_down_leaves_only_what_leaks_screens():
    check = FakeCheck(FINDS, down=True)
    guard = g.PiiGuard("arthur_then_leaks", check)
    assert not guard.leaks_where_built
    # Declared material built without `leaks` may not go: the caller builds it again.
    with pytest.raises(g.CheckUnavailable):
        guard.screen("declared", "anything")
    assert guard.down and guard.leaks_where_built
    # Built with `leaks`, it goes as built; so do the facts and the policies.
    assert guard.screen("declared", "Margaret Okafor", leaks_applied=True) == (
        "Margaret Okafor"
    )
    assert guard.screen("recommend", "F1 Tools: 2") == "F1 Tools: 2"
    # A trace excerpt never goes unscreened.
    with pytest.raises(g.CheckUnavailable):
        guard.screen("readers", "hi, I am Margaret Okafor", leaks_applied=True)
    # The check is not asked again after the canary failed.
    assert check.texts == [g.CANARY]
    record = guard.record()
    assert record["check_down"] is True
    assert record["declared"]["unavailable"] == 1
    assert record["readers"]["unavailable"] == 1


def test_the_canary_has_a_short_timeout_and_the_texts_the_default():
    check = FakeCheck(FINDS)
    g.PiiGuard("arthur", check).screen("declared", "Ask Margaret Okafor.")
    assert check.timeouts == [g.CANARY_TIMEOUT_SECONDS, None]
    assert g.CANARY_TIMEOUT_SECONDS == 10


def test_the_defaults_check_first_skip_dates_and_allow_product_names(monkeypatch):
    for env in (g.GUARD_ENV, g.SKIP_ENV, g.ALLOW_ENV):
        monkeypatch.delenv(env, raising=False)
    assert g.guard_mode() == "arthur_then_leaks"
    assert g.skipped_entities() == ["DATE_TIME"]
    assert g.allowed_words() == ["Arthur", "AI agent", "Claude", "Gemini", "Mistral"]
    # Each can still be chosen.
    monkeypatch.setenv(g.GUARD_ENV, "leaks")
    monkeypatch.setenv(g.SKIP_ENV, "")
    monkeypatch.setenv(g.ALLOW_ENV, "Acme Bot")
    assert g.guard_mode() == "leaks"
    assert g.skipped_entities() == []
    assert g.allowed_words()[-1] == "Acme Bot"


def test_product_and_session_model_names_are_allowed_only_as_the_whole_finding():
    finds = {
        "Claude.": ("PERSON", "Claude"),
        "Claude Monet": ("PERSON", "Claude Monet"),
        "gemini": ("PERSON", "gemini"),
        "Sonnet Harbor": ("PERSON", "Sonnet Harbor"),
        "Sonnet 5": ("PERSON", "Sonnet 5"),
        "Margaret Okafor": ("PERSON", "Margaret Okafor"),
    }
    guard = g.PiiGuard("arthur", FakeCheck(finds), allow=g.ALLOWED)
    guard.allow_names(["sonnet 5", " "])
    assert guard.screen("readers", "Answered by Claude.") == "Answered by Claude."
    assert guard.screen("readers", "routed to gemini") == "routed to gemini"
    assert guard.screen("readers", "on Sonnet 5") == "on Sonnet 5"
    # Never a substring: a name holding an allowed word is still masked.
    assert guard.screen("readers", "Claude Monet called") == "[PERSON] called"
    assert guard.screen("readers", "to Sonnet Harbor") == "to [PERSON]"
    assert guard.record()["readers"]["allowed"] == 3


class _Client:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, str]]] = []

    def run_prompt_variables(
        self, prompt: str, variables: Mapping[str, str]
    ) -> PromptCompletion:
        self.sent.append((prompt, dict(variables)))
        return PromptCompletion(content="{}", cost_usd=0.0)


def test_calls_send_the_screened_variables():
    client = _Client()
    guard = g.PiiGuard("arthur", FakeCheck(FINDS))
    calls = Calls(client, logging.getLogger("t"), guard=guard)
    calls.run(READER_PROMPT, {"spans": "in: hi, I am Margaret Okafor"})
    assert client.sent == [(READER_PROMPT, {"spans": "in: hi, I am [PERSON]"})]


def test_with_the_check_down_no_excerpt_is_sent_and_declared_material_is_rebuilt():
    client = _Client()
    guard = g.PiiGuard("arthur_then_leaks", FakeCheck(FINDS, down=True))
    calls = Calls(client, logging.getLogger("t"), guard=guard).child(attempts=1)
    with pytest.raises(CallFailed, match="PII check is unavailable"):
        calls.run(READER_PROMPT, {"spans": "in: hi, I am Margaret Okafor"})
    built: list[bool] = []

    def declared(leaks_first: bool) -> dict[str, str]:
        built.append(leaks_first)
        return {"declared": "leaks applied" if leaks_first else "as written"}

    calls.run(PROFILE_PROMPT, declared)
    assert built == [True]
    assert client.sent == [(PROFILE_PROMPT, {"declared": "leaks applied"})]


def test_declared_material_built_before_the_check_went_down_is_built_again():
    client = _Client()
    guard = g.PiiGuard("arthur_then_leaks", FakeCheck(FINDS, down=True))
    calls = Calls(client, logging.getLogger("t"), guard=guard)
    built: list[bool] = []

    def names(leaks_first: bool) -> dict[str, str]:
        built.append(leaks_first)
        return {"names": f"leaks first: {leaks_first}"}

    calls.run(TOOL_LABELS_PROMPT, names)
    assert built == [False, True]
    assert client.sent == [(TOOL_LABELS_PROMPT, {"names": "leaks first: True"})]


def test_the_recommend_facts_and_policies_are_screened_and_the_profile_is_not():
    client = _Client()
    guard = g.PiiGuard("arthur_then_leaks", FakeCheck(FINDS))
    calls = Calls(client, logging.getLogger("t"), guard=guard)
    calls.run(
        RECOMMEND_PROMPT,
        {
            "facts": "F3 Guardrail or evaluator named Margaret Okafor: 2",
            "profile": "purpose=Margaret Okafor",
            "policies": "P1 Escalations: to Margaret Okafor at mo@example.com",
        },
    )
    [(_, sent)] = client.sent
    assert sent["facts"] == "F3 Guardrail or evaluator named [PERSON]: 2"
    assert sent["profile"] == "purpose=Margaret Okafor"
    assert sent["policies"] == g.REMOVED_LINE
    assert guard.record()["recommend"]["texts"] == 2


def _recommendation(reasons: list[str]) -> str:
    return json.dumps(
        {
            "items": [
                {"key": k, "strength": "consider", "reason": r, "facts_used": ["F1"]}
                for k, r in zip(CATALOG_KEYS, reasons)
            ]
        }
    )


FACTS = [Fact("F1", "Tools that change things", 3)]


@pytest.mark.parametrize(
    "mode,down,expected",
    [
        ("arthur", False, ["pii", None]),
        # Down, the reasons fall back to `leaks`, which does not look for names.
        ("arthur_then_leaks", True, [None, None]),
    ],
)
def test_reasons_the_check_flags_are_dropped(monkeypatch, mode, down, expected):
    monkeypatch.setenv(g.GUARD_ENV, mode)
    guard = g.PiiGuard(mode, FakeCheck(FINDS, down=down))
    reasons = [
        "[F1] Payments go to Margaret Okafor, so this fits.",
        "[F1] The agent calls tools that change things.",
    ]
    checked = check_recommendation(_recommendation(reasons), FACTS, [], 100, guard)
    problems = dict(checked.failures)
    assert [problems.get(k) for k in CATALOG_KEYS[:2]] == expected
    # A check that is down is not asked again after the canary.
    assert guard.record()["reasons"]["check_calls"] == (0 if down else 1)


def test_the_engine_client_reads_findings_and_treats_no_verdict_as_unavailable(
    monkeypatch,
):
    class Resp:
        def __init__(self, body: dict[str, Any]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return self.body

    answers = [
        {
            "results": [
                {
                    "result": "Fail",
                    "details": {"pii_entities": [{"entity": "PERSON", "span": "Ann"}]},
                }
            ]
        },
        {"results": [{"result": "Pass"}]},
        {"results": [{"result": "Model Not Available"}]},
    ]
    sent: list[dict[str, Any]] = []

    def post(url: str, **kw: Any) -> Resp:
        sent.append({"url": url, **kw})
        return Resp(answers.pop(0))

    monkeypatch.setattr("job_executors.onboarding_insights.requests.post", post)
    client = HttpInsightEngineClient("http://engine", "k", session_id="s")
    assert client.pii_entities("Ann") == [("PERSON", "Ann")]
    assert client.pii_entities("x") == []
    with pytest.raises(g.CheckUnavailable, match="Model Not Available"):
        client.pii_entities("y")
    assert sent[0]["url"] == "http://engine/api/v2/validate"
    assert sent[0]["json"]["checks"][0]["type"] == "PIIDataRule"
    assert "X-Arthur-Session-Id" not in sent[0]["headers"]


def test_the_engine_client_is_unavailable_when_unreachable():
    client = HttpInsightEngineClient("http://127.0.0.1:9", "k")
    with pytest.raises(g.CheckUnavailable):
        client.pii_entities("Margaret Okafor")


def test_a_check_that_finds_nothing_in_the_canary_is_unavailable():
    """An engine with its PII models off passes every text."""
    check = FakeCheck({})
    guard = g.PiiGuard("arthur_then_leaks", check)
    with pytest.raises(g.CheckUnavailable, match="known sample"):
        guard.screen("declared", "Escalate to Margaret Okafor.")
    with pytest.raises(g.CheckUnavailable):
        guard.screen("readers", "anything")
    assert not guard.available()
    # Asked once per analysis.
    assert check.texts == [g.CANARY]
    assert guard.record()["check_working"] is False


def test_a_finding_across_an_underscore_is_masked_and_a_tool_name_is_kept():
    finds = {
        "Margaret Okafor": ("PERSON", "Margaret Okafor"),
        "j_smith": ("EMAIL_ADDRESS", "j_smith@example.com"),
        "get_candidate": ("PERSON", "get_candidate"),
    }
    guard = g.PiiGuard("arthur", FakeCheck(finds))
    out = guard.screen("readers", "get_candidate wrote to j_smith@example.com")
    assert out == "get_candidate wrote to [EMAIL_ADDRESS]"
    assert guard.record()["readers"]["identifiers_kept"] == 1


def test_a_finding_that_cannot_be_found_as_reported_has_its_words_masked():
    text, unlocated = g.mask("Call Ann Lee now", [("PERSON", "Lee Ann")])
    assert (text, unlocated) == ("Call [PERSON] [PERSON] now", 1)


def test_a_lowercase_person_is_a_role_in_written_text_but_not_in_trace_excerpts():
    finds = {
        "Margaret Okafor": ("PERSON", "Margaret Okafor"),
        "internal staff": ("PERSON", "internal staff"),
        "rebecca": ("PERSON", "rebecca lindqvist"),
    }
    guard = g.PiiGuard("arthur", FakeCheck(finds))
    assert guard.flag("reasons", ["[F5] The users are internal staff."]) == {}
    out = guard.screen("readers", "hi im rebecca lindqvist, internal staff")
    assert out == "hi im [PERSON], [PERSON]"


# --- the whole analysis with the PII check down ---------------------------------------


UNSURE_LABELS = {
    **LABELS,
    "tools": [
        _tool("lookup_order", people="cannot_tell"),
        _tool("issue_refund", changes="yes"),
    ],
}
LEAKY_SYSTEM = (
    "You are a support agent for an online shop. Escalate to help@shop.example."
)


class EngineWithCheckAt(FakeEngine):
    """The fake engine, its PII check the real client's, pointed at `host`."""

    def __init__(self, host: str, **kw: Any) -> None:
        super().__init__(card=UNSURE_CARD, labels=UNSURE_LABELS, **kw)
        self.check = HttpInsightEngineClient(host, "k")

    def pii_entities(
        self, text: str, timeout: float | None = None
    ) -> list[tuple[str, str]]:
        return self.check.pii_entities(text, timeout)


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def hanging_port():
    """A port that takes the connection and never answers."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(8)
        yield s.getsockname()[1]


def _analyse_with_check_down(
    engine: FakeEngine, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> tuple[Any, list[str]]:
    monkeypatch.delenv(g.GUARD_ENV, raising=False)
    monkeypatch.delenv(g.CHECK_POINTS_ENV, raising=False)
    caplog.set_level(logging.INFO)
    result = _run(engine, _rows(system=LEAKY_SYSTEM))
    lines = [
        r.getMessage() for r in caplog.records if r.name == "test-onboarding-hybrid"
    ]
    return result, lines


def _assert_ran_on_leaks_alone(engine: FakeEngine, result: Any, lines: list[str]):
    # The analysis ran: labels, profile, both kinds of reader (screened by `leaks`,
    # never waiting on the check) and recommend.
    assert engine.prompts().count("onboarding_recommend") == 1
    assert "onboarding_profile" in engine.prompts()
    assert "onboarding_reader" in engine.prompts()
    assert "onboarding_tool_reader" in engine.prompts()
    pii = _by_kind(result)["guardrail.pii"]
    # The strength stands; the reason falls back to `leaks` and is shown.
    assert pii.values["strength"] == 2.0
    assert "reason_withheld" not in pii.values
    # The declared material was built with `leaks`, as without the PII check.
    [declared] = [v["declared"] for n, v in engine.calls if n == "onboarding_profile"]
    assert "help@shop.example" not in declared
    assert g.REMOVED_LINE not in declared
    # Said once in the progress, and in the report.
    assert lines.count(PII_CHECK_UNAVAILABLE_LINE) == 1
    assert PII_CHECK_UNAVAILABLE_LINE == (
        "Arthur's PII check wasn't available, so the reasons were checked only for "
        "emails, links, ids and secrets."
    )
    assert _skipped(result) == [("pii_check_unavailable", PII_CHECK_UNAVAILABLE_REASON)]
    [summary] = engine.summaries
    [step] = [s for s in summary["steps"] if s["name"] == "pii_guard"]
    assert step["attributes"]["check_down"] is True
    assert step["attributes"]["check_working"] is False


def test_with_a_working_check_the_same_agent_is_read(monkeypatch, caplog):
    """The control: the readers below are skipped because of the check, not the agent."""
    engine = FakeEngine(card=UNSURE_CARD, labels=UNSURE_LABELS)
    result, lines = _analyse_with_check_down(engine, monkeypatch, caplog)
    assert "onboarding_tool_reader" in engine.prompts()
    assert "onboarding_reader" in engine.prompts()
    [declared] = [v["declared"] for n, v in engine.calls if n == "onboarding_profile"]
    assert "help@shop.example" not in declared
    assert PII_CHECK_UNAVAILABLE_LINE not in lines
    assert _skipped(result) == []


def test_a_refused_check_runs_the_analysis_on_leaks_alone(monkeypatch, caplog):
    engine = EngineWithCheckAt(f"http://127.0.0.1:{_closed_port()}")
    started = time.monotonic()
    result, lines = _analyse_with_check_down(engine, monkeypatch, caplog)
    assert time.monotonic() - started < 5
    _assert_ran_on_leaks_alone(engine, result, lines)


def test_a_hanging_check_waits_out_the_canary_once(monkeypatch, caplog, hanging_port):
    monkeypatch.setattr(g, "CANARY_TIMEOUT_SECONDS", 0.5)
    engine = EngineWithCheckAt(f"http://127.0.0.1:{hanging_port}")
    started = time.monotonic()
    result, lines = _analyse_with_check_down(engine, monkeypatch, caplog)
    # One canary timeout, then no call waits on the check again.
    assert time.monotonic() - started < 3
    _assert_ran_on_leaks_alone(engine, result, lines)
    [summary] = engine.summaries
    [step] = [s for s in summary["steps"] if s["name"] == "pii_guard"]
    assert 0.5 <= step["attributes"]["canary_seconds"] < 1.5


def test_the_models_the_traces_call_are_not_masked(monkeypatch):
    """The session's own model names (llm.model_name) join the allowlist."""
    seen: list[str] = []

    class FindsTheModel(FakeEngine):
        def pii_entities(self, text, timeout=None):
            seen.append(text)
            if text == g.CANARY:
                return [("PERSON", "Margaret Okafor")]
            return [("LOCATION", "gpt-4o-mini")] if "gpt-4o-mini" in text else []

    monkeypatch.delenv(g.GUARD_ENV, raising=False)
    engine = FindsTheModel()
    _run(engine)
    [names] = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    assert "- gpt-4o-mini" in names
    assert any("gpt-4o-mini" in t for t in seen)


def test_a_tool_name_the_analysis_sends_is_kept_and_a_real_url_is_masked():
    finds = {
        **FINDS,
        "ai.toolCall": ("URL", "ai.toolCall"),
        "https://evil.example/x": ("URL", "https://evil.example/x"),
        "ai.toolCall.example.com/x": ("URL", "ai.toolCall.example.com/x"),
    }
    client = _Client()
    guard = g.PiiGuard("arthur_then_leaks", FakeCheck(finds), g.ALLOWED)
    guard.allow_names(["AI.TOOLCALL"])
    calls = Calls(client, logging.getLogger("t"), guard=guard)
    names = labeller_input(
        {"ai.toolCall": {"TOOL"}},
        {"ai.toolCall": "Fetches https://evil.example/x for the agent."},
        [],
        [],
        leaks_first=False,
    )
    calls.run(TOOL_LABELS_PROMPT, {"names": names})
    [(_, sent)] = client.sent
    assert "- ai.toolCall [TOOL]: Fetches [URL] for the agent." in sent["names"]
    assert "evil.example" not in sent["names"]
    # Never a substring: a finding that only holds the tool name is still masked.
    assert guard.screen("readers", "see ai.toolCall.example.com/x") == "see [URL]"
    assert guard.screen("readers", "ai.toolCall") == "ai.toolCall"


def test_the_tool_names_the_traces_call_are_not_masked(monkeypatch):
    """The analysis's own tool names join the allowlist, as its model names do."""

    class ReadsUrls(FakeEngine):
        def pii_entities(self, text, timeout=None):
            if text == g.CANARY:
                return [("PERSON", "Margaret Okafor")]
            return [("URL", "ai.toolCall")] if "ai.toolCall" in text else []

    rows = _rows()
    for row in rows:
        for s in row["spans"]:
            if s["span_name"] == "lookup_order":
                s["span_name"] = "ai.toolCall"
    monkeypatch.delenv(g.GUARD_ENV, raising=False)
    engine = ReadsUrls(
        labels={
            **LABELS,
            "tools": [_tool("ai.toolCall"), _tool("issue_refund", changes="yes")],
        }
    )
    _run(engine, rows)
    [names] = [v["names"] for n, v in engine.calls if n == "onboarding_tool_families"]
    assert "- ai.toolCall [TOOL]" in names
    [declared] = [v["declared"] for n, v in engine.calls if n == "onboarding_profile"]
    assert "ai.toolCall" in declared
    assert "[URL]" not in names + declared


# --- one PII check, on the reasons, at the end -----------------------------------------


def test_by_default_only_the_reasons_are_asked_about(monkeypatch):
    monkeypatch.delenv(g.CHECK_POINTS_ENV, raising=False)
    assert g.check_points() == ["reasons"]
    check = FakeCheck(FINDS)
    guard = g.PiiGuard("arthur_then_leaks", check)
    # What goes to the agent's own model is not asked about: declared material is built
    # with `leaks`, the facts and the policies go as built, and a trace excerpt loses
    # each line `leaks` flags.
    assert guard.leaks_where_built
    assert guard.screen("declared", "Ask Margaret Okafor.", leaks_applied=True) == (
        "Ask Margaret Okafor."
    )
    assert guard.screen("recommend", "F3 Named Margaret Okafor: 2") == (
        "F3 Named Margaret Okafor: 2"
    )
    assert guard.screen("readers", "in: hi, I am Margaret Okafor\nout: mo@example.com") == (
        "in: hi, I am Margaret Okafor\n" + g.REMOVED_LINE
    )
    assert check.texts == []
    # The reasons are: one call, after the canary.
    flagged = guard.flag(
        "reasons", ["Payments go to Margaret Okafor (F1).", "Fine (F1)."]
    )
    assert flagged == {"Payments go to Margaret Okafor (F1).": "pii"}
    assert check.texts[0] == g.CANARY and len(check.texts) == 2
    assert check.timeouts[1] == g.REASONS_TIMEOUT_SECONDS == 15


def test_every_point_can_still_be_asked_about(monkeypatch):
    monkeypatch.setenv(g.CHECK_POINTS_ENV, "declared,readers,recommend,reasons")
    guard = g.PiiGuard("arthur_then_leaks", FakeCheck(FINDS))
    assert not guard.leaks_where_built
    assert guard.screen("readers", "in: hi, I am Margaret Okafor") == (
        "in: hi, I am [PERSON]"
    )


def test_with_the_check_down_excerpts_still_go_and_reasons_fall_back_to_leaks():
    check = FakeCheck(FINDS, down=True)
    guard = g.PiiGuard("arthur_then_leaks", check, points=["reasons"])
    # A trace excerpt is not asked about, so the check being down does not stop it.
    assert guard.screen("readers", "in: what's open today?") == "in: what's open today?"
    reasons = [
        "Customers reach it (F1).",
        "Tools change records (F2).",
        "Replies go to help@shop.example (F3).",
    ]
    # Only what `leaks` flags is dropped; the other reasons are shown.
    assert guard.flag("reasons", reasons) == {reasons[2]: "leak"}
    assert guard.down
    assert guard.record()["reasons"]["unavailable"] == 1


def test_a_check_that_times_out_on_the_reasons_falls_back_to_leaks():
    class SlowOnReasons(FakeCheck):
        def pii_entities(self, text, timeout=None):
            if text != g.CANARY:
                raise g.CheckUnavailable("ReadTimeout")
            return super().pii_entities(text, timeout)

    guard = g.PiiGuard("arthur_then_leaks", SlowOnReasons(FINDS), points=["reasons"])
    reasons = ["Customers reach it (F1).", "Write to help@shop.example (F1)."]
    assert guard.flag("reasons", reasons) == {reasons[1]: "leak"}


def test_a_reason_past_the_cap_is_dropped_and_not_sent_to_the_check():
    check = FakeCheck(FINDS)
    guard = g.PiiGuard("arthur_then_leaks", check, points=["reasons"])
    long = "Tools change records (F1). " + "x" * MAX_REASON_CHARS
    checked = check_recommendation(
        _recommendation([long, "[F1] The agent calls tools that change things."]),
        FACTS,
        [],
        100,
        guard,
    )
    assert dict(checked.failures)[CATALOG_KEYS[0]] == "reason_too_long"
    assert all(long not in t for t in check.texts)
