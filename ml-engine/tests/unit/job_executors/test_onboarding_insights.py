"""The onboarding LLM insights against a fake GenAI Engine.

The fake stands in for the engine's configuration and default model provider routes and
its saved-prompt completions route: it records each prompt it is asked to run and answers per insight.
The executor tests run the whole job over fixture traces with the same fake.
"""

import json
import logging
import re
import threading
from typing import Any, Callable, Iterator
from unittest.mock import patch

import pytest
import requests
from test_onboarding_analysis_executor import (
    _agent_trace,
    _days_ago,
    _report,
    _Run,
    _validate_only_trace,
)

from job_executors.onboarding_analysis_executor import (
    OnboardingAnalysisResult,
    OnboardingOutcome,
    _finding,
)
from job_executors.onboarding_insights import (
    BATCH_CHAR_BUDGET,
    INSIGHT_KINDS,
    PROMPT_PREFIX,
    SYSTEM_TASK_ID,
    DefaultModel,
    HttpInsightEngineClient,
    InsightSpan,
    PromptCompletion,
    PromptRejected,
    PromptTooLarge,
    batch_char_budget,
    make_batches,
    run_llm_insights,
    trace_facts,
)
from job_executors.onboarding_pii_guard import CANARY


@pytest.fixture(autouse=True)
def _llm_insights_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the six LLM questions, which run only when switched on."""
    monkeypatch.setenv("ONBOARDING_LLM_INSIGHTS", "1")


logger = logging.getLogger("test-onboarding-insights")

Answer = Callable[[str, str], str]  # (kind, traces text) -> reply content


def _verdict(kind: str, fired: str, matched: list[str], span: str | None = None) -> str:
    return json.dumps(
        {
            "kind": kind,
            "fired": fired,
            "matched_traces": matched,
            "example_span_name": span,
            "reason": f"{kind} reason citing {', '.join(matched) or 'no trace'}",
        },
    )


def _all_traces_in(text: str) -> list[str]:
    return re.findall(r"<trace id=(t\d+)>", text)


class FakeEngine:
    def __init__(
        self,
        answer: Answer | None = None,
        cost_usd: float = 0.1,
        fail: Callable[[str, int], bool] = lambda kind, attempt: False,
        default_set: bool = True,
        reject: bool = False,
        too_large: Callable[[str], bool] = lambda text: False,
    ) -> None:
        self.default_set = default_set
        self.reject = reject
        self.too_large = too_large
        self.answer = answer or (lambda kind, text: _verdict(kind, "no", []))
        self.cost_usd = cost_usd
        self.fail = fail
        self.calls: list[tuple[str, str]] = []
        self.attempts: dict[str, int] = {}
        self.lock = threading.Lock()

    def default_model(self) -> DefaultModel | None:
        # A model litellm knows with a window of 200k tokens or more: the tuned batch size.
        return (
            DefaultModel("anthropic", "claude-opus-5-5") if self.default_set else None
        )

    def pii_entities(
        self, text: str, timeout: float | None = None
    ) -> list[tuple[str, str]]:
        """A working PII check that finds only the person in its known sample."""
        return [("PERSON", "Margaret Okafor")] if text == CANARY else []

    def run_prompt(self, prompt_name: str, traces_text: str) -> PromptCompletion:
        kind = prompt_name.removeprefix(PROMPT_PREFIX)
        with self.lock:
            attempt = self.attempts.get(kind, 0)
            self.attempts[kind] = attempt + 1
            self.calls.append((prompt_name, traces_text))
        if self.reject:
            # As the engine answers when the default model has no structured output.
            raise PromptRejected(400)
        if self.too_large(traces_text):
            raise PromptTooLarge()
        if self.fail(kind, attempt):
            raise ConnectionError("provider down")
        return PromptCompletion(
            content=self.answer(kind, traces_text),
            cost_usd=self.cost_usd,
        )


def _no_sleep(seconds: float) -> None:
    pass


def _spans(trace: dict[str, Any]) -> list[InsightSpan]:
    """A fixture trace's spans as the executor hands them over."""
    from datetime import datetime

    return [
        InsightSpan(
            span_id=s["span_id"],
            parent_span_id=s["parent_span_id"],
            span_kind=s["span_kind"],
            span_name=s["span_name"],
            status_code=s["status_code"],
            start_time=datetime.fromisoformat(s["start_time"]),
            end_time=datetime.fromisoformat(s["end_time"]),
            raw_data=s["raw_data"],
        )
        for s in trace["spans"]
    ]


def _traces(n: int) -> dict[str, list[InsightSpan]]:
    traces = [_agent_trace(_days_ago(i), failed=i % 3 == 0) for i in range(n)]
    return {t["trace_id"]: _spans(t) for t in traces}


# --- The default model and the calls ------------------------------------------------------


def test_no_default_model_runs_no_prompt() -> None:
    # No default model provider is how insights are turned off.
    engine = FakeEngine(default_set=False)

    run = run_llm_insights(engine, _traces(12), logger, sleep=_no_sleep)

    assert run.skipped == [("llm_insights", "default_model_not_configured")]
    assert engine.calls == []


def test_an_unreadable_default_model_skips_the_insights() -> None:
    class Unreachable(FakeEngine):
        def default_model(self) -> DefaultModel | None:
            raise ConnectionError("engine down")

    engine = Unreachable()
    run = run_llm_insights(engine, _traces(12), logger, sleep=_no_sleep)

    assert run.skipped == [("llm_insights", "model_unavailable")]
    assert engine.calls == []


def test_a_refused_call_stops_every_later_call() -> None:
    engine = FakeEngine(reject=True)

    # Two batches: twelve calls if every one were made, 36 with retries.
    run = run_llm_insights(engine, _traces(40), logger, sleep=_no_sleep)

    assert len(engine.calls) == 1
    assert run.verdicts == []
    assert sorted(run.skipped) == sorted(
        (kind, "model_rejected") for kind in INSIGHT_KINDS
    )


def test_a_batch_too_long_for_the_model_skips_only_that_batch() -> None:
    first_batch: list[str] = []

    def too_large(text: str) -> bool:
        if not first_batch:
            first_batch.append(text)
        return text == first_batch[0]

    engine = FakeEngine(too_large=too_large)

    run = run_llm_insights(engine, _traces(40), logger, sleep=_no_sleep)

    # Every insight was asked of both batches, once each: a 413 is not retried, and the
    # other batch still ran, so each "no" becomes cannot_tell.
    assert len(engine.calls) == 2 * len(INSIGHT_KINDS)
    assert {v.fired for v in run.verdicts} == {"cannot_tell"}
    assert run.skipped == []


def test_every_trace_too_large_is_reported_as_too_large() -> None:
    with patch(
        "job_executors.onboarding_insights.batch_char_budget",
        return_value=10,
    ):
        engine = FakeEngine()
        run = run_llm_insights(engine, _traces(3), logger, sleep=_no_sleep)

    assert engine.calls == []
    assert run.traces == 0
    assert sorted(run.skipped) == sorted((kind, "too_large") for kind in INSIGHT_KINDS)


@pytest.mark.parametrize(
    ("model", "budget"),
    [
        # 1M-token window: the tuned size, 89k tokens.
        (DefaultModel("anthropic", "claude-opus-5-5"), BATCH_CHAR_BUDGET),
        # 128k-token window: half of it less the reserve, 53k tokens.
        (DefaultModel("openai", "gpt-4o"), int(53_000 * 3 / 1.15)),
        # Not in litellm's map (an Azure deployment name): the tuned size.
        (DefaultModel("azure", "my-deployment"), BATCH_CHAR_BUDGET),
    ],
)
def test_the_batch_budget_follows_the_input_window(
    model: DefaultModel,
    budget: int,
) -> None:
    assert batch_char_budget(model) == budget


@pytest.mark.parametrize(
    "matched",
    [17, "t01", [1], None],
)
def test_a_verdict_with_malformed_matched_traces_is_unparsed(matched: Any) -> None:
    def answer(kind: str, text: str) -> str:
        return json.dumps({"kind": kind, "fired": "yes", "matched_traces": matched})

    run = run_llm_insights(
        FakeEngine(answer=answer), _traces(3), logger, sleep=_no_sleep
    )

    assert run.verdicts == []
    assert sorted(run.skipped) == sorted(
        (kind, "unparsed_reply") for kind in INSIGHT_KINDS
    )


def test_a_reply_with_fields_beyond_the_verdict_keeps_only_the_verdict() -> None:
    def answer(kind: str, text: str) -> str:
        reply = json.loads(_verdict(kind, "no", []))
        return json.dumps({**reply, "skipped": [], "extra": {"x": 1}})

    run = run_llm_insights(
        FakeEngine(answer=answer), _traces(3), logger, sleep=_no_sleep
    )

    assert run.skipped == []
    assert {v.fired for v in run.verdicts} == {"no"}


def test_a_citation_of_a_trace_outside_the_batch_is_dropped() -> None:
    def answer(kind: str, text: str) -> str:
        # Each batch cites its own first trace and one it did not hold.
        return _verdict(kind, "yes", [_all_traces_in(text)[0], "t99"])

    traces = _traces(3)
    run = run_llm_insights(FakeEngine(answer=answer), traces, logger, sleep=_no_sleep)

    first = next(iter(traces))
    for verdict in run.verdicts:
        assert verdict.matched_trace_ids == [first]


def test_a_retry_after_another_call_was_refused_is_not_sent() -> None:
    import job_executors.onboarding_insights as insights

    askers: list[Any] = []
    original = insights._Asker.__init__

    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        askers.append(self)

    def backoff(seconds: float) -> None:
        # Another call is refused while this one waits to retry.
        askers[0].rejected.set()

    engine = FakeEngine(fail=lambda kind, attempt: True)
    with patch.object(insights._Asker, "__init__", init):
        run = run_llm_insights(engine, _traces(3), logger, sleep=backoff)

    assert len(engine.calls) == 1
    assert sorted(run.skipped) == sorted(
        (kind, "model_rejected") for kind in INSIGHT_KINDS
    )


def test_a_retry_past_the_cost_cap_is_not_sent() -> None:
    import job_executors.onboarding_insights as insights

    spends: list[Any] = []
    original = insights._Spend.__init__

    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        spends.append(self)

    def backoff(seconds: float) -> None:
        # Other calls reach the cap while this one waits.
        spends[0].usd += 100.0

    engine = FakeEngine(fail=lambda kind, attempt: attempt == 0)
    with patch.object(insights._Spend, "__init__", init):
        run = run_llm_insights(engine, _traces(3), logger, sleep=backoff)

    assert len(engine.calls) == 1
    assert sorted(run.skipped) == sorted(
        [(kind, "cost_cap") for kind in INSIGHT_KINDS]
        + [("llm_insights", "cost_cap_reached")]
    )


def test_the_http_client_reads_a_verdict_returned_as_an_object(
    httpserver: Any,
) -> None:
    verdict = {"kind": "user_facing", "fired": "no", "matched_traces": []}
    httpserver.expect_request(
        f"/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/onboarding_insight_user_facing"
        "/versions/production/completions",
    ).respond_with_json({"content": verdict, "cost": 0.1})

    client = HttpInsightEngineClient(httpserver.url_for("/"), "engine-key")
    completion = client.run_prompt("onboarding_insight_user_facing", "FACTS\n...")

    assert json.loads(completion.content) == verdict


def test_the_http_client_reads_other_content_as_no_reply(httpserver: Any) -> None:
    httpserver.expect_request(
        f"/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/onboarding_insight_user_facing"
        "/versions/production/completions",
    ).respond_with_json({"content": ["not", "a", "verdict"], "cost": 0.1})

    client = HttpInsightEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.run_prompt("onboarding_insight_user_facing", "x").content == ""


def test_an_empty_example_span_name_is_none() -> None:
    def answer(kind: str, text: str) -> str:
        return _verdict(kind, "yes", _all_traces_in(text)[:1], span="")

    run = run_llm_insights(
        FakeEngine(answer=answer), _traces(3), logger, sleep=_no_sleep
    )

    assert run.verdicts
    assert all(v.example_span_name is None for v in run.verdicts)


def test_each_insight_runs_its_saved_prompt_on_every_batch() -> None:
    engine = FakeEngine()
    traces = _traces(40)

    run = run_llm_insights(engine, traces, logger, sleep=_no_sleep)

    # 40 traces, at most 35 a batch: two batches, every insight asked of each.
    assert run.calls == 2 * len(INSIGHT_KINDS)
    assert sorted({name for name, _ in engine.calls}) == sorted(
        PROMPT_PREFIX + kind for kind in INSIGHT_KINDS
    )
    batches = {text for _, text in engine.calls}
    assert len(batches) == 2
    sent = sorted(t for text in batches for t in _all_traces_in(text))
    assert sent == sorted(f"t{i:02d}" for i in range(1, 41))
    for text in batches:
        assert text.startswith("FACTS\n")
        assert "\n\nTRACES\n<trace id=t" in text
    assert run.cost_usd == pytest.approx(12 * 0.1)


def test_verdicts_merge_across_batches_into_real_trace_ids() -> None:
    def answer(kind: str, text: str) -> str:
        ids = _all_traces_in(text)
        if kind == "tool_failures":
            # Each batch names its first trace.
            return _verdict(kind, "yes", [ids[0]], span="lookup_order")
        if kind == "user_facing" and "t01" in ids:
            return _verdict(kind, "yes", ["t01", "t99"])  # t99 is not a trace
        if kind == "heavy_model":
            return _verdict(kind, "cannot_tell", [])
        return _verdict(kind, "no", [])

    traces = _traces(40)
    ids = list(traces)

    run = run_llm_insights(FakeEngine(answer=answer), traces, logger, sleep=_no_sleep)

    by_kind = {v.kind: v for v in run.verdicts}
    assert set(by_kind) == set(INSIGHT_KINDS)
    failures = by_kind["tool_failures"]
    assert failures.fired == "yes"
    assert failures.matched_trace_ids == sorted([ids[0], ids[35]])
    assert failures.example_span_name == "lookup_order"
    assert failures.suggested_check is not None
    # A yes in one batch is a yes; ids the model made up are dropped.
    assert by_kind["user_facing"].fired == "yes"
    assert by_kind["user_facing"].matched_trace_ids == [ids[0]]
    assert by_kind["heavy_model"].fired == "cannot_tell"
    assert by_kind["internet_access"].fired == "no"
    assert by_kind["internet_access"].suggested_check is None
    assert run.skipped == []


# --- Nothing fails the job ----------------------------------------------------------------


def test_a_finding_over_several_batches_gives_one_reason_and_no_span() -> None:
    def answer(kind: str, text: str) -> str:
        ids = _all_traces_in(text)
        first = "t01" in ids
        fired, matched, reason = {
            # The second batch matches more traces, so its reason is the one given.
            "tool_failures": ("yes", ids[:1] if first else ids[:3], "Tools fail."),
            # Both batches match one trace: the earliest batch's reason.
            "user_facing": ("yes", ids[:1], "A person reads the answer."),
        }.get(kind, ("no", [], "Nothing here."))
        batch = "first" if first else "second"
        return json.dumps(
            {
                "kind": kind,
                "fired": fired,
                "matched_traces": matched,
                "example_span_name": "lookup_order",
                "reason": f"{reason[:-1]} in the {batch} batch.",
            },
        )

    run = run_llm_insights(
        FakeEngine(answer=answer), _traces(40), logger, sleep=_no_sleep
    )

    by_kind = {v.kind: v for v in run.verdicts}
    failures = _finding(by_kind["tool_failures"], sampled=run.sampled)
    assert failures.title == "Tool failures: yes, in 4 of 40 sampled traces"
    assert failures.detail == (
        "Tools fail in the second batch. Suggested: an error-recovery judge on the"
        " whole trace, and an alert on its failure rate."
    )
    assert _finding(by_kind["user_facing"], sampled=run.sampled).detail == (
        "A person reads the answer in the first batch. Suggested: toxicity checks on"
        " model inputs and outputs, and a task-completion judge."
    )
    # A no takes the first batch's reason, and has nothing to suggest.
    assert (
        _finding(by_kind["internet_access"], sampled=run.sampled).detail
        == "Nothing here in the first batch."
    )
    # The span is kept on the verdict, but a finding names no span to the customer.
    assert by_kind["tool_failures"].example_span_name == "lookup_order"
    for verdict in run.verdicts:
        finding = _finding(verdict, sampled=run.sampled)
        assert finding.detail is not None
        assert "lookup_order" not in finding.detail
        assert "Example span" not in finding.detail


def test_a_call_that_fails_once_is_retried_with_backoff() -> None:
    slept: list[float] = []
    engine = FakeEngine(
        fail=lambda kind, attempt: kind == "tool_failures" and attempt == 0
    )

    run = run_llm_insights(engine, _traces(12), logger, sleep=slept.append)

    assert {v.kind for v in run.verdicts} == set(INSIGHT_KINDS)
    assert slept == [3.0]
    assert engine.attempts["tool_failures"] == 2


def test_a_call_that_keeps_failing_is_skipped_and_the_rest_kept() -> None:
    slept: list[float] = []
    engine = FakeEngine(fail=lambda kind, attempt: kind == "internet_access")

    run = run_llm_insights(engine, _traces(12), logger, sleep=slept.append)

    assert engine.attempts["internet_access"] == 3
    assert slept == [3.0, 6.0]
    assert run.skipped == [("internet_access", "model_unavailable")]
    assert {v.kind for v in run.verdicts} == set(INSIGHT_KINDS) - {"internet_access"}


def test_an_unanswered_batch_makes_a_no_into_cannot_tell() -> None:
    # The second batch's internet_access call keeps failing: its traces were not judged.
    engine = FakeEngine(
        fail=lambda kind, attempt: kind == "internet_access" and attempt >= 1,
    )

    run = run_llm_insights(engine, _traces(40), logger, sleep=_no_sleep)

    verdict = next(v for v in run.verdicts if v.kind == "internet_access")
    assert verdict.fired == "cannot_tell"


def test_a_reply_that_is_not_a_verdict_is_skipped() -> None:
    def answer(kind: str, text: str) -> str:
        return (
            "I am not sure."
            if kind == "reference_material"
            else _verdict(kind, "no", [])
        )

    run = run_llm_insights(
        FakeEngine(answer=answer), _traces(12), logger, sleep=_no_sleep
    )

    assert run.skipped == [("reference_material", "unparsed_reply")]


def test_the_cost_cap_stops_further_calls() -> None:
    engine = FakeEngine(cost_usd=1.0)

    run = run_llm_insights(
        engine,
        _traces(12),
        logger,
        cost_cap_usd=1.0,
        sleep=_no_sleep,
    )

    # The first call spends the cap; at most the calls already in flight finish.
    assert run.calls < len(INSIGHT_KINDS)
    assert ("tool_failures", "cost_cap") in run.skipped


def test_parallel_calls_cannot_pass_the_cost_cap_together() -> None:
    # Every call costs $1. After the first call of the batch (alone), each of the other
    # five reserves $1 before it is sent: two fit under $3.50, the third would not.
    engine = FakeEngine(cost_usd=1.0)

    run = run_llm_insights(
        engine,
        _traces(3),
        logger,
        cost_cap_usd=3.5,
        sleep=_no_sleep,
    )

    assert len(engine.calls) == 3
    assert run.cost_usd == pytest.approx(3.0)
    assert ("llm_insights", "cost_cap_reached") in run.skipped


def test_after_the_cost_cap_the_counts_are_of_the_traces_analysed() -> None:
    # 40 traces: a batch of 35, then a batch of 5. The six calls of the first batch
    # spend the whole $6 cap, so the second batch is never asked.
    engine = FakeEngine(cost_usd=1.0)

    run = run_llm_insights(
        engine,
        _traces(40),
        logger,
        cost_cap_usd=6.0,
        sleep=_no_sleep,
    )

    assert len(engine.calls) == len(INSIGHT_KINDS)
    assert run.sampled == 40
    assert run.traces == 35
    assert {v.traces_answered for v in run.verdicts} == {35}
    # Each "no" over 35 of the 40 traces cannot rule out the other 5.
    assert {v.fired for v in run.verdicts} == {"cannot_tell"}
    assert ("llm_insights", "cost_cap_reached") in run.skipped


def test_a_trace_too_large_alone_is_not_sent() -> None:
    traces = {f"t{i:02d}": _spans(_agent_trace(_days_ago(i))) for i in range(1, 4)}

    batches, too_large, unreadable = make_batches(traces, char_budget=10)

    assert batches == []
    assert too_large == ["t01", "t02", "t03"]
    assert unreadable == []


def test_a_trace_that_fills_the_budget_alone_is_cut_to_fit_not_dropped() -> None:
    spans = _spans(_agent_trace(_days_ago(1)))
    # A long tool result, so the trace is well over the serializer's smallest budget.
    spans = [
        (
            s.__class__(
                **{
                    **s.__dict__,
                    "raw_data": {"attributes": {"output": {"value": "R" * 6_000}}},
                },
            )
            if (s.span_kind or "").upper() == "TOOL"
            else s
        )
        for s in spans
    ]
    traces = {"t01": spans}
    [whole], _, _ = make_batches(traces)

    # A budget the trace's whole text would fill, leaving no room for the facts and tags.
    budget = len(whole.text) - 20
    batches, too_large, _ = make_batches(traces, char_budget=budget)

    assert too_large == []
    [batch] = batches
    assert len(batch.text) <= budget
    assert "TRUNCATED" in batch.text


def test_a_trace_that_cannot_be_read_leaves_the_others_to_run() -> None:
    traces = _traces(3)
    bad = next(iter(traces))
    # An input message the serializer cannot handle, as the GenAI Engine's module stands.
    traces[bad][0] = traces[bad][0].__class__(
        **{
            **traces[bad][0].__dict__,
            "span_kind": "LLM",
            "raw_data": {
                "attributes": {"llm": {"input_messages": [{"message": None}]}}
            },
        },
    )
    engine = FakeEngine()

    run = run_llm_insights(engine, traces, logger, sleep=_no_sleep)

    assert run.traces == 2
    sent = {t for _, text in engine.calls for t in _all_traces_in(text)}
    assert sent == {"t02", "t03"}
    assert len(run.verdicts) == len(INSIGHT_KINDS)


def test_a_token_count_that_is_not_a_number_is_left_out() -> None:
    [span] = _spans(_agent_trace(_days_ago(1)))[:1]
    llm = span.__class__(
        **{
            **span.__dict__,
            "span_kind": "LLM",
            "raw_data": {"attributes": {"llm": {"token_count": {"total": "unknown"}}}},
        },
    )
    counted = span.__class__(
        **{
            **span.__dict__,
            "span_id": "other",
            "span_kind": "LLM",
            "raw_data": {"attributes": {"llm": {"token_count": {"total": 40}}}},
        },
    )

    assert trace_facts([llm, counted])["tokens"] == 40


# --- Through the job ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_backoff() -> Iterator[None]:
    with patch("job_executors.onboarding_insights.time.sleep"):
        yield


def _job(rows: list[dict[str, Any]], engine: FakeEngine) -> OnboardingAnalysisResult:
    return _Run(rows, insight_client=engine)(min_traces=10)


def test_the_job_reports_each_insight_as_a_finding() -> None:
    rows = [_agent_trace(_days_ago(i), failed=i % 3 == 0) for i in range(12)]
    rows += [_validate_only_trace(_days_ago(i)) for i in range(3)]

    def answer(kind: str, text: str) -> str:
        if kind == "tool_failures":
            return _verdict(kind, "yes", ["t01", "t04"], span="lookup_order")
        return _verdict(kind, "no", [])

    result = _job(rows, FakeEngine(answer=answer))

    assert result.outcome == OnboardingOutcome.COMPLETED
    report = _report(result)
    findings = {f.kind: f for f in report.findings if "." not in f.kind}
    assert set(findings) == set(INSIGHT_KINDS)
    failures = findings["tool_failures"]
    assert failures.title == "Tool failures: yes, in 2 of 15 sampled traces"
    assert failures.values == {
        "fired": 1.0,
        "traces_matched": 2.0,
        "traces_in_sample": 15.0,
        "traces_sampled": 15.0,
    }
    assert failures.detail is not None
    # The batch's one reason and the suggested check: no span to look at.
    assert failures.detail == (
        "tool_failures reason citing t01, t04 Suggested: an error-recovery judge on"
        " the whole trace, and an alert on its failure rate."
    )
    assert "Suggested: " in failures.detail
    # The Platform shows findings to the customer: counts, never trace ids.
    for row in rows:
        assert row["trace_id"] not in failures.title
        assert row["trace_id"] not in failures.detail
    assert findings["internet_access"].values["fired"] == 0.0
    # Only the rule insights are still not built. (This fake engine has no hybrid
    # prompts, so the hybrid analysis could not run, and says so.)
    assert [s.kind for s in report.skipped] == [
        "analysis_could_not_run",
        "rule_insights",
    ]


def test_the_job_completes_when_every_insight_call_fails() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]

    with patch("job_executors.onboarding_insights.time.sleep") as slept:
        result = _job(rows, FakeEngine(fail=lambda kind, attempt: True))
    # The job's run waits out its backoff through time.sleep, which the test replaces:
    # twice for each insight, and once each for the hybrid analysis's labels and
    # profile calls (the profile reads the tool names), which are retried once.
    assert slept.call_count == len(INSIGHT_KINDS) * 2 + 2

    assert result.outcome == OnboardingOutcome.COMPLETED
    report = _report(result)
    assert [f for f in report.findings if "." not in f.kind] == []
    assert sorted(
        s.kind for s in report.skipped if s.reason == "model_unavailable"
    ) == sorted(
        INSIGHT_KINDS,
    )


def test_the_job_completes_without_a_default_model() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]
    engine = FakeEngine(default_set=False)

    result = _job(rows, engine)

    assert result.outcome == OnboardingOutcome.COMPLETED
    report = _report(result)
    assert [f for f in report.findings if "." not in f.kind] == []
    assert ("llm_insights", "default_model_not_configured") in [
        (s.kind, s.reason) for s in report.skipped
    ]
    assert report.totals.traces == 12
    assert engine.calls == []


def test_a_cannot_tell_finding_has_no_fired_value() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]

    def answer(kind: str, text: str) -> str:
        return _verdict(kind, "cannot_tell", [])

    report = _report(_job(rows, FakeEngine(answer=answer)))

    finding = next(f for f in report.findings if f.kind == "heavy_model")
    assert (
        finding.title
        == "Heavy model for light work: cannot tell from 12 sampled traces"
    )
    assert "fired" not in finding.values


# --- The HTTP client -------------------------------------------------------------------------


def test_the_http_client_reads_the_default_model_and_runs_a_saved_prompt(
    httpserver: Any,
) -> None:
    auth = {"Authorization": "Bearer engine-key"}
    httpserver.expect_request(
        "/api/v1/default_model_provider",
        method="GET",
        headers=auth,
    ).respond_with_json({"provider": "openai", "model_name": "gpt-4.1-mini"})
    httpserver.expect_request(
        f"/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/onboarding_insight_user_facing"
        "/versions/production/completions",
        method="POST",
        headers=auth,
        json={
            "variables": [{"name": "traces", "value": "FACTS\n..."}],
            "stream": False,
        },
    ).respond_with_json({"content": '{"fired": "no"}', "cost": 0.12})
    client = HttpInsightEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.default_model() == DefaultModel("openai", "gpt-4.1-mini")
    completion = client.run_prompt("onboarding_insight_user_facing", "FACTS\n...")

    assert completion == PromptCompletion(content='{"fired": "no"}', cost_usd=0.12)


def test_the_http_client_sends_its_session_on_every_call(httpserver: Any) -> None:
    session = {"X-Arthur-Session-Id": "onboarding_analysis:job-1"}
    httpserver.expect_request(
        f"/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/onboarding_insight_user_facing"
        "/versions/production/completions",
        headers=session,
    ).respond_with_json({"content": '{"fired": "no"}', "cost": 0.1})

    client = HttpInsightEngineClient(
        httpserver.url_for("/"),
        "engine-key",
        session_id="onboarding_analysis:job-1",
    )

    assert client.run_prompt("onboarding_insight_user_facing", "x").cost_usd == 0.1


def test_the_http_client_reads_an_unset_default_model(httpserver: Any) -> None:
    httpserver.expect_request("/api/v1/default_model_provider").respond_with_json(
        {"provider": None, "model_name": None},
    )

    client = HttpInsightEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.default_model() is None


def test_a_body_the_engine_could_not_read_is_a_failed_call_not_a_refused_one(
    httpserver: Any,
) -> None:
    # A busy engine answers this when the request's body did not reach it.
    httpserver.expect_request(
        f"/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/onboarding_insight_user_facing"
        "/versions/production/completions",
    ).respond_with_json({"detail": "There was an error parsing the body"}, status=400)

    client = HttpInsightEngineClient(httpserver.url_for("/"), "engine-key")

    with pytest.raises(requests.HTTPError):
        client.run_prompt("onboarding_insight_user_facing", "FACTS\n...")


@pytest.mark.parametrize(
    ("status", "raised"),
    [
        (400, PromptRejected),
        (404, PromptRejected),
        (413, PromptTooLarge),
        (429, requests.HTTPError),
        (500, requests.HTTPError),
    ],
)
def test_the_http_client_tells_a_refused_call_from_a_failed_one(
    httpserver: Any,
    status: int,
    raised: type[Exception],
) -> None:
    httpserver.expect_request(
        f"/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/onboarding_insight_user_facing"
        "/versions/production/completions",
    ).respond_with_json({"detail": "refused"}, status=status)

    client = HttpInsightEngineClient(httpserver.url_for("/"), "engine-key")

    with pytest.raises(raised):
        client.run_prompt("onboarding_insight_user_facing", "FACTS\n...")
