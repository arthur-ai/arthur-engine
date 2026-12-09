"""The GenAI Engine as the onboarding analysis uses it: one call to its onboarding
analysis route, whose answer is a stream of server-sent events.

The engine reads the task's traces and runs the saved onboarding prompts itself; it
streams a `progress` event per line the wizard shows, a `heartbeat` while a step runs
long, then one `result` or one `error`. See the GenAI Engine's
`services/onboarding/analysis_service.py`.
"""

import os
from typing import Iterable, Iterator, Literal, Protocol

import requests
from pydantic import BaseModel

ANALYSIS_PATH = "/api/v1/tasks/{task_id}/onboarding/analysis"
# Analysis route for external agents (e.g. GCP), which have no GenAI Engine task
EXTERNAL_ANALYSIS_PATH = "/api/v1/onboarding/analysis/external"
# Which version of a system-task prompt runs, when not `production`: comma-separated
# `prompt_name=version` pairs, the version a number or a tag, so a candidate version can
# be tried on one engine without tagging it production. Empty by default.
PROMPT_VERSIONS_ENV = "ONBOARDING_PROMPT_VERSIONS"
CONNECT_TIMEOUT_SECONDS = 30
# The longest the stream may go without a byte. The engine says something at least
# every few seconds while it works, so a silence this long is a stream that is gone.
CALL_TIMEOUT_SECONDS = 300


def prompt_versions() -> dict[str, str]:
    pairs = (
        p.partition("=") for p in os.environ.get(PROMPT_VERSIONS_ENV, "").split(",")
    )
    return {
        name.strip(): v.strip() for name, _, v in pairs if name.strip() and v.strip()
    }


class StreamEvent(BaseModel):
    """One server-sent event: its name and its data, as sent."""

    event: str
    data: str


# The events' data, as the engine sends them.


class OnboardingProgressEvent(BaseModel):
    line: str
    level: Literal["info", "warning"] = "info"


class OnboardingHeartbeatEvent(BaseModel):
    # The last line said, marked with how long the analysis has been on it.
    line: str


class OnboardingErrorEvent(BaseModel):
    # The type of the exception the analysis failed with, and nothing it said.
    message: str


def parse_events(lines: Iterable[str]) -> Iterator[StreamEvent]:
    """The events in a server-sent event stream's lines. An event is complete at the
    blank line after it: one cut off before it is not an event."""
    event: str | None = None
    data: list[str] = []
    for line in lines:
        if line == "":
            if event is not None or data:
                yield StreamEvent(event=event or "message", data="\n".join(data))
            event, data = None, []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            value = line[len("data:") :]
            data.append(value[1:] if value.startswith(" ") else value)


class EngineClient(Protocol):
    def analyse(self, task_id: str, body: BaseModel) -> Iterator[StreamEvent]: ...

    def analyse_external(self, body: BaseModel) -> Iterator[StreamEvent]: ...


class HttpEngineClient:
    """The GenAI Engine's onboarding analysis route, called over plain HTTP: it is newer
    than the generated client."""

    def __init__(self, host: str, api_key: str) -> None:
        self.host = host.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
        }

    def analyse(self, task_id: str, body: BaseModel) -> Iterator[StreamEvent]:
        """The analysis of `task_id`, its events as they arrive. A refused call, a
        connection that drops or a stream gone quiet raises."""
        return self._stream(ANALYSIS_PATH.format(task_id=task_id), body)

    def analyse_external(self, body: BaseModel) -> Iterator[StreamEvent]:
        """Analyze traces from an external provider"""
        return self._stream(EXTERNAL_ANALYSIS_PATH, body)

    def _stream(self, path: str, body: BaseModel) -> Iterator[StreamEvent]:
        with requests.post(
            f"{self.host}{path}",
            headers=self.headers,
            data=body.model_dump_json(),
            stream=True,
            timeout=(CONNECT_TIMEOUT_SECONDS, CALL_TIMEOUT_SECONDS),
        ) as resp:
            resp.raise_for_status()
            # The engine writes UTF-8; without a charset, requests would read Latin-1.
            resp.encoding = "utf-8"
            yield from parse_events(resp.iter_lines(decode_unicode=True))
