"""The three-step harness, run against a fake engine: what it reads and prints."""

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any, Mapping

import pytest

from tests.unit.services.onboarding.analysis_fixtures import (
    SURE,
    ThreeStepEngine,
    _recommendation,
    _rows,
)
from tests.unit.services.onboarding.test_three_step import NOT_SURE, _probe_rows

pytestmark = pytest.mark.unit_tests

HARNESS = Path(__file__).parents[4] / "scripts" / "onboarding_three_step_harness.py"


def _harness() -> Any:
    spec = importlib.util.spec_from_file_location("three_step_harness", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeHarnessEngine(ThreeStepEngine):
    """The fake engine behind the harness's `Engine` interface."""

    rows: list[dict[str, Any]] = []
    asked = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(self.rows or _rows(n=60), [NOT_SURE, SURE], asked=self.asked)
        self.bytes_read = 0
        self.bytes_by_address: dict[str, int] = {}

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        body = super().get(path, params)
        address = (
            path
            if path in ("/api/v1/traces", "/api/v1/traces/spans")
            else ("/api/v1/traces/{trace_id}")
        )
        size = len(json.dumps(body, default=str))
        self.bytes_read += size
        self.bytes_by_address[address] = self.bytes_by_address.get(address, 0) + size
        return body

    def run_prompt(self, name: str, variables: Mapping[str, str]) -> dict[str, Any]:
        self.calls.append((name, dict(variables)))
        if name == "onboarding_recommendation":
            answer = json.loads(_recommendation())
        else:
            answer = self.answers.pop(0)
        return {"answer": answer, "input_tokens": 1, "output_tokens": 1, "cost": 0.0}


def _args(tmp_path: Path, **kwargs: Any) -> argparse.Namespace:
    return argparse.Namespace(
        **{
            "task_id": "task-1",
            "call_model": True,
            "out": str(tmp_path),
            "scenario": "shop",
            "days": 30,
            "traces": 500,
            "picked": 5,
            "more": 10,
            **kwargs,
        }
    )


def test_the_harness_prints_seconds_bytes_picks_and_sizes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    harness = _harness()
    monkeypatch.setattr(harness, "Engine", FakeHarnessEngine)
    monkeypatch.setenv(harness.KEY_ENV, "not-a-real-key")

    harness.run(_args(tmp_path))

    printed = capsys.readouterr().out
    assert "read: trace list" in printed and "understand_more" in printed
    assert "TOTAL" in printed
    for address in (
        "/api/v1/traces ",
        "/api/v1/traces/spans",
        "/api/v1/traces/{trace_id}",
    ):
        assert address in printed
    result = json.loads((tmp_path / "shop.json").read_text())
    assert len(result["picked"]) == 5
    assert result["picked"][0]["why"].startswith("tools+")
    for pick in result["picked"] + result["picked_more"]:
        assert f"  {pick['trace_id']}  {pick['why']}" in printed
    # The follow-up shows only traces not shown before.
    first = {p["trace_id"] for p in result["picked"]}
    assert first.isdisjoint(p["trace_id"] for p in result["picked_more"])
    for title in (
        "understand input:",
        "understand_more input:",
        "recommendation input:",
    ):
        assert title in printed
    assert "  more_traces    " in printed and "  can_block      " in printed
    # The items only the organization can set up are given as the job gives them.
    assert result["organization_only"] == {
        "guardrail.sensitive_data": "consider",
        "guardrail.keyword_regex": "consider",
    }
    # How the input budget fell is printed and kept.
    assert result["budget"]["picked"] == 5
    assert 1 <= result["budget"]["shown"] <= 5
    assert result["budget"]["traces_limit"] == 24_000
    assert "budget: {'picked': 5" in printed
    # The key is never printed.
    assert "not-a-real-key" not in printed


class ProbeEngine(FakeHarnessEngine):
    rows = _probe_rows(4)
    asked = False


class FewTracesEngine(FakeHarnessEngine):
    rows = _rows(n=2)


def test_the_harness_asks_no_model_about_traces_that_record_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    harness = _harness()
    engines: list[Any] = []
    monkeypatch.setattr(
        harness, "Engine", lambda *a: engines.append(ProbeEngine()) or engines[-1]
    )
    monkeypatch.setenv(harness.KEY_ENV, "not-a-real-key")

    harness.run(_args(tmp_path))

    assert engines[0].calls == []
    assert "Not enough recorded activity to tell" in capsys.readouterr().out
    result = json.loads((tmp_path / "shop.json").read_text())
    assert result["skipped"].startswith("Not enough recorded activity")


def test_the_harness_skips_the_follow_up_with_no_traces_left(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    harness = _harness()
    engines: list[Any] = []
    monkeypatch.setattr(
        harness, "Engine", lambda *a: engines.append(FewTracesEngine()) or engines[-1]
    )
    monkeypatch.setenv(harness.KEY_ENV, "not-a-real-key")

    harness.run(_args(tmp_path))

    assert [name for name, _ in engines[0].calls] == [
        "onboarding_understand",
        "onboarding_recommendation",
    ]
    # Not sure, with nothing left to show: said plainly in the output and the result.
    assert "follow-up: none. Not sure, and no further traces would help." in (
        capsys.readouterr().out
    )
    result = json.loads((tmp_path / "shop.json").read_text())
    assert result["follow_up"] == "Not sure, and no further traces would help."
    assert harness.summary(result)["no_further_traces"] is True


def test_a_check_already_in_place_recommended_again_is_a_miss(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    harness = _harness()
    strengths = {
        "guardrail.toxicity": "recommended",
        "guardrail.pii": "consider",
        "eval.groundedness": "recommended",
        "guardrail.prompt_injection": "recommended",
    }
    result = {
        "scenario": "desk",
        "recommendation": {
            "answer": {
                "items": [{"key": k, "strength": v} for k, v in strengths.items()],
            },
        },
    }
    key = {
        "id": "desk",
        "should": ["toxicity", "pii"],
        "should_not": ["groundedness"],
        "already_has": ["prompt_injection", "hardened_external"],
    }
    (tmp_path / "desk.json").write_text(json.dumps(result))
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({"scenarios": [key]}))

    row = harness.score_one(result, key)
    harness.score(str(keys), str(tmp_path))

    assert row["recommended"] == ["toxicity"]
    assert row["missed"] == {"pii": "consider"}
    assert row["wrong"] == {"groundedness": "recommended"}
    # A policy template is not scored; a check already in place given again is.
    assert row["already_in_place"] == ["prompt_injection"]
    assert row["recommended_again"] == ["prompt_injection"]
    printed = capsys.readouterr().out
    assert "    wanted and recommended:     ['toxicity']" in printed
    assert "    wanted but not:             {'pii': 'consider'}" in printed
    assert "    unwanted but given:         {'groundedness': 'recommended'}" in printed
    assert "already in place, given again: ['prompt_injection']" in printed
    assert "counted as one: 2" in printed
    # With no dispute named, no section and one total.
    assert "key disputed" not in printed


def test_disputed_key_items_are_reported_apart_and_both_totals_printed(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    harness = _harness()
    items = {
        "guardrail.toxicity": "recommended",
        "guardrail.pii": "consider",
        "eval.groundedness": "recommended",
        "guardrail.prompt_injection": "recommended",
    }
    _write_result(
        tmp_path,
        "t1",
        "desk",
        recommendation={
            "answer": {"items": [{"key": k, "strength": v} for k, v in items.items()]},
        },
    )
    key = {
        "id": "desk",
        "should": ["toxicity", "pii"],
        "should_not": ["groundedness"],
        "already_has": ["prompt_injection"],
    }
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({"scenarios": [key]}))
    before = keys.read_text()
    disputed = harness.parse_disputed(
        "desk:groundedness, desk:prompt_injection,desk:toxicity,other:pii,desk:goal_accuracy"
    )

    harness.score(str(keys), str(tmp_path), disputed)

    printed = capsys.readouterr().out
    # The keyed totals are as without the dispute: nothing changed silently.
    assert (
        "ALL                                          1 of 2       0 of 1     1 of 1  "
        in printed
    )
    assert "counted as one: 2" in printed
    assert "key disputed (5), each still counted in ALL above:" in printed
    assert (
        "    desk:groundedness  key: unwanted; given: recommended; a miss by the key"
        in printed
    )
    assert (
        "    desk:prompt_injection  key: already in place; given: recommended; "
        "a miss by the key" in printed
    )
    assert (
        "    desk:toxicity  key: wanted; given: recommended; as the key says" in printed
    )
    assert "    desk:goal_accuracy  not in this scenario's key" in printed
    assert "    other:pii  no result scored for this scenario" in printed
    # Left out of every number: toxicity, groundedness and prompt_injection.
    assert (
        "ALL, disputed left out                       0 of 1       0 of 0     0 of 0  "
        in printed
    )
    assert "misses, disputed left out: 1" in printed
    # The key file is test data: never written.
    assert keys.read_text() == before


def test_a_disputed_item_must_name_a_scenario_and_a_check() -> None:
    harness = _harness()

    assert harness.parse_disputed("") == frozenset()
    assert harness.parse_disputed("a:b:pii") == frozenset({("a:b", "pii")})
    for bad in ("desk", "desk:not_a_check", ":pii"):
        with pytest.raises(SystemExit):
            harness.parse_disputed(bad)


def _write_result(folder: Path, task_id: str, scenario: str, **extra: Any) -> None:
    (folder / f"{scenario}.json").write_text(
        json.dumps({"task_id": task_id, "scenario": scenario, **extra}),
    )


def test_the_score_is_printed_the_same_whatever_the_order_of_files_and_answers(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    harness = _harness()
    keys = tmp_path / "keys.json"
    keys.write_text(
        json.dumps(
            {
                "scenarios": [
                    {"id": "b_desk", "should": ["toxicity", "pii"], "should_not": []},
                    {"id": "a_desk", "should": ["pii"], "should_not": ["toxicity"]},
                ],
            },
        ),
    )
    printed = []
    for order in (1, -1):
        folder = tmp_path / f"out{order}"
        folder.mkdir()
        items = [
            {"key": "guardrail.pii", "strength": "consider"},
            {"key": "guardrail.toxicity", "strength": "consider"},
        ][::order]
        for task_id, scenario in [("t2", "b_desk"), ("t1", "a_desk")][::order]:
            _write_result(
                folder, task_id, scenario, recommendation={"answer": {"items": items}}
            )
        harness.score(str(keys), str(folder))
        printed.append(capsys.readouterr().out)

    assert printed[0] == printed[1]
    assert printed[0].index("a_desk") < printed[0].index("b_desk")
    assert "{'pii': 'consider', 'toxicity': 'consider'}" in printed[0]


def test_compare_prints_the_earlier_values_beside_the_new(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    harness = _harness()
    earlier = tmp_path / "earlier.csv"
    earlier.write_text(
        "task_id,name,in_all_chars,model_calls,followup_used,sure_final,"
        "total_cost_usd,wanted_recommended,wanted_total,unwanted_not_recommended,"
        "unwanted_total\n"
        "t1,Lodge desk,9000,3,True,True,0.2,1,2,0,1\n",
    )
    keys = tmp_path / "keys.json"
    keys.write_text(
        json.dumps(
            {"scenarios": [{"id": "lodge", "should": ["pii"], "should_not": []}]}
        ),
    )
    out = tmp_path / "out"
    out.mkdir()
    sure = {**NOT_SURE, "sure": True}
    _write_result(
        out,
        "t1",
        "lodge",
        sizes={"declared": 100, "traces": 400},
        understand={"answer": sure, "cost": 0.03},
        recommendation={
            "answer": {"items": [{"key": "guardrail.pii", "strength": "recommended"}]},
            "cost": 0.01,
        },
    )

    harness.compare(str(earlier), str(out), str(keys))

    printed = capsys.readouterr().out
    assert "t1  Lodge desk" in printed
    assert "    in_all_chars           9000 -> 500" in printed
    assert "    model_calls               3 -> 2" in printed
    assert "    followup_used          True -> False" in printed
    assert "    total_cost_usd          0.2 -> 0.04" in printed
    assert "    score               1/2 0/1 -> 1/1 0/0  again 0/0" in printed
    assert "cost of these agents: 0.200 -> 0.040 dollars" in printed
