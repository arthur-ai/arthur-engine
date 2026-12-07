"""The GenAI Engine client the onboarding analysis uses, against a local HTTP server, and
the required prompt calls (`Calls`) it runs through."""

import logging
import os
import subprocess
import sys
import threading
from typing import Any

import pytest
import requests

from job_executors import onboarding_engine_client
from job_executors.onboarding_engine_client import (
    SYSTEM_TASK_ID,
    CallFailed,
    Calls,
    DefaultModel,
    HttpEngineClient,
    PromptCompletion,
    PromptRejected,
    PromptTooLarge,
)
from job_executors.onboarding_result import shown

PROMPT = "onboarding_understand"
COMPLETIONS = f"/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/{PROMPT}/versions/production/completions"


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
        COMPLETIONS,
        method="POST",
        headers=auth,
        json={
            "variables": [{"name": "traces", "value": "TRACE 1"}],
            "stream": False,
        },
    ).respond_with_json({"content": '{"sure": true}', "cost": 0.12})
    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.default_model() == DefaultModel("openai", "gpt-4.1-mini")
    completion = client.run_prompt_variables(PROMPT, {"traces": "TRACE 1"})

    assert completion == PromptCompletion(content='{"sure": true}', cost_usd=0.12)


def test_the_http_client_reads_an_answer_returned_as_an_object(
    httpserver: Any,
) -> None:
    httpserver.expect_request(COMPLETIONS).respond_with_json(
        {"content": {"sure": False}, "cost": 0.1}
    )

    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.run_prompt_variables(PROMPT, {}).content == '{"sure": false}'


def test_the_http_client_reads_other_content_as_no_reply(httpserver: Any) -> None:
    httpserver.expect_request(COMPLETIONS).respond_with_json(
        {"content": ["not", "an", "answer"], "cost": 0.1}
    )

    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.run_prompt_variables(PROMPT, {}).content == ""


def test_the_http_client_sends_its_session_on_every_prompt_run(
    httpserver: Any,
) -> None:
    session = {"X-Arthur-Session-Id": "onboarding_analysis:job-1"}
    httpserver.expect_request(COMPLETIONS, headers=session).respond_with_json(
        {"content": "{}", "cost": 0.1}
    )

    client = HttpEngineClient(
        httpserver.url_for("/"),
        "engine-key",
        session_id="onboarding_analysis:job-1",
    )

    assert client.run_prompt_variables(PROMPT, {}).cost_usd == 0.1


def test_the_http_client_reads_an_unset_default_model(httpserver: Any) -> None:
    httpserver.expect_request("/api/v1/default_model_provider").respond_with_json(
        {"provider": None, "model_name": None},
    )

    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.default_model() is None


@pytest.mark.parametrize("rules", [7, "PIIDataRule", {"type": "PIIDataRule"}])
def test_the_http_client_reads_rules_that_are_not_a_list_as_none(
    httpserver: Any, rules: Any
) -> None:
    httpserver.expect_request("/api/v2/tasks/task-1").respond_with_json(
        {"rules": rules},
    )

    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    assert client.task_rules("task-1") == []


def test_a_body_the_engine_could_not_read_is_a_failed_call_not_a_refused_one(
    httpserver: Any,
) -> None:
    # A busy engine answers this when the request's body did not reach it.
    httpserver.expect_request(COMPLETIONS).respond_with_json(
        {"detail": "There was an error parsing the body"}, status=400
    )

    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    with pytest.raises(requests.HTTPError):
        client.run_prompt_variables(PROMPT, {})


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
    httpserver.expect_request(COMPLETIONS).respond_with_json(
        {"detail": "refused"}, status=status
    )

    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    with pytest.raises(raised):
        client.run_prompt_variables(PROMPT, {})


class _Replies:
    """Fails the first `failures` calls, then answers."""

    def __init__(self, failures: int, error: Exception = ConnectionError()) -> None:
        self.failures = failures
        self.error = error
        self.calls = 0

    def run_prompt_variables(self, prompt: str, variables: Any) -> PromptCompletion:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return PromptCompletion(content="{}", cost_usd=0.01)


def test_a_required_call_is_retried_once() -> None:
    once = _Replies(failures=1)
    calls = Calls(once, logging.getLogger("test"))  # type: ignore[arg-type]

    assert calls.run(PROMPT, {}).content == "{}"
    assert once.calls == 2 and calls.calls == 1

    twice = _Replies(failures=2)
    with pytest.raises(CallFailed):
        Calls(twice, logging.getLogger("test")).run(PROMPT, {})  # type: ignore[arg-type]
    assert twice.calls == 2


def test_a_refused_call_is_not_retried() -> None:
    refused = _Replies(failures=1, error=PromptRejected(400))

    with pytest.raises(CallFailed, match="refused"):
        Calls(refused, logging.getLogger("test")).run(PROMPT, {})  # type: ignore[arg-type]
    assert refused.calls == 1


def test_a_zero_engine_call_limit_still_lets_a_call_through() -> None:
    code = (
        "from job_executors import onboarding_engine_client as c;"
        "print(c._ENGINE_CALLS.acquire(timeout=1))"
    )
    env = {
        **os.environ,
        "ONBOARDING_MAX_ENGINE_CALLS": "0",
        "PYTHONPATH": os.pathsep.join(sys.path),
    }

    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120
    )

    assert out.stdout.strip() == "True", out.stderr[-500:]


def test_engine_calls_in_flight_are_capped_across_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        onboarding_engine_client, "_ENGINE_CALLS", threading.BoundedSemaphore(2)
    )
    lock, now, most = threading.Lock(), [0], [0]
    # Two calls are held in flight until both have entered; a third may not enter
    # until they are let go.
    both_in, release = threading.Barrier(2), threading.Event()

    class Held:
        def run_prompt_variables(self, prompt: str, variables: Any) -> PromptCompletion:
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            try:
                both_in.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
            assert release.wait(timeout=5)
            with lock:
                now[0] -= 1
            return PromptCompletion(content="{}", cost_usd=0.0)

    calls = Calls(Held(), logging.getLogger("test"), attempts=1)  # type: ignore[arg-type]
    threads = [threading.Thread(target=calls.run, args=("p", {})) for _ in range(8)]
    for t in threads:
        t.start()
    for _ in range(50):
        if most[0] == 2:
            break
        threading.Event().wait(0.02)
    in_flight = now[0]
    release.set()
    for t in threads:
        t.join(timeout=5)

    assert in_flight == 2
    assert calls.calls == 8 and most[0] == 2


def test_a_shown_reason_drops_fact_ids_and_internal_labels_anywhere() -> None:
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
    for leftover in ("(profile audience,)", "(,)", "()", ",)", "(,"):
        assert leftover not in shown(
            "Customers type to it (profile audience, F2), and (F3, F4) it acts (F5, )."
        )
