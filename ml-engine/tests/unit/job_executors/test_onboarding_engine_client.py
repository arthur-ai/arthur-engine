"""The GenAI Engine client the onboarding analysis uses, against a local HTTP server:
one POST whose answer is a stream of server-sent events."""

import json
from typing import Any

import pytest
import requests
from pydantic import BaseModel

from job_executors.onboarding_engine_client import (
    ANALYSIS_PATH,
    HttpEngineClient,
    StreamEvent,
    parse_events,
    prompt_versions,
)

TASK_ID = "task-1"


class _Body(BaseModel):
    session_id: str
    eval_paths: list[str]


def test_the_client_posts_the_body_with_its_key_and_reads_the_events_in_order(
    httpserver: Any,
) -> None:
    stream = (
        "event: progress\n"
        'data: {"line": "Finding your agent\'s recent traces…", "level": "info"}\n\n'
        ": a comment line is not an event\n\n"
        "event: heartbeat\n"
        'data: {"line": "Done. (still working, 0:08)"}\n\n'
        "event: result\n"
        'data: {"outcome": "insufficient_traces"}\n\n'
    )
    httpserver.expect_request(
        ANALYSIS_PATH.format(task_id=TASK_ID),
        method="POST",
        headers={"Authorization": "Bearer engine-key"},
        json={"session_id": "onboarding_analysis:job:run", "eval_paths": ["a"]},
    ).respond_with_data(stream.encode(), content_type="text/event-stream")
    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    events = list(
        client.analyse(
            TASK_ID,
            _Body(session_id="onboarding_analysis:job:run", eval_paths=["a"]),
        )
    )

    assert [e.event for e in events] == ["progress", "heartbeat", "result"]
    # UTF-8 read as UTF-8, though the stream names no charset.
    assert json.loads(events[0].data)["line"] == "Finding your agent's recent traces…"
    assert json.loads(events[1].data) == {"line": "Done. (still working, 0:08)"}


def test_a_refused_call_raises(httpserver: Any) -> None:
    httpserver.expect_request(ANALYSIS_PATH.format(task_id=TASK_ID)).respond_with_json(
        {"detail": "Task not found"},
        status=404,
    )
    client = HttpEngineClient(httpserver.url_for("/"), "engine-key")

    with pytest.raises(requests.HTTPError):
        list(client.analyse(TASK_ID, _Body(session_id="s", eval_paths=[])))


def test_an_event_cut_off_before_its_blank_line_is_not_an_event() -> None:
    lines = [
        "event: progress",
        'data: {"line": "Done."}',
        "",
        "event: result",
        'data: {"outcome": "comp',
    ]

    assert list(parse_events(lines)) == [
        StreamEvent(event="progress", data='{"line": "Done."}'),
    ]


def test_a_multi_line_data_field_is_joined_with_newlines() -> None:
    lines = ["event: result", "data: {", 'data:  "a": 1', "data: }", ""]

    [event] = parse_events(lines)

    assert event.data == '{\n "a": 1\n}'


def test_prompt_versions_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "ONBOARDING_PROMPT_VERSIONS",
        " onboarding_recommendation=3 , a_candidate_prompt=candidate,broken",
    )

    assert prompt_versions() == {
        "onboarding_recommendation": "3",
        "a_candidate_prompt": "candidate",
    }
