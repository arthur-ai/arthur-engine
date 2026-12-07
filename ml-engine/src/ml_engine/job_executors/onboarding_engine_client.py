"""The GenAI Engine as the onboarding analysis uses it: its default model, its task's
rules, its trace addresses, and the saved prompts of its system task.

Each prompt is saved in the engine's system task; the version tagged `production` runs,
on the engine's default model. `Calls` runs the analysis's required prompt calls: each
is retried once, and at most ONBOARDING_MAX_ENGINE_CALLS are in flight to the engine at
once across every analysis in this process.
"""

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol

import requests

# The GenAI Engine's system task, present on every engine, where the prompts are saved.
SYSTEM_TASK_ID = "fcba8383-55ce-42ec-a5c3-528f3492ea8a"
# Groups one analysis's prompt runs in the engine's system task (one session, one trace).
SESSION_HEADER = "X-Arthur-Session-Id"
# Which version of a system-task prompt runs, when not `production`: comma-separated
# `prompt_name=version` pairs, the version a number or a tag, so a candidate version can
# be tried on one engine without tagging it production. Empty by default.
PROMPT_VERSIONS_ENV = "ONBOARDING_PROMPT_VERSIONS"
CALL_TIMEOUT_SECONDS = 300
FIRST_BACKOFF_SECONDS = 3.0
# A required call is retried once.
REQUIRED_ATTEMPTS = 2
# Prompt calls in flight to the GenAI Engine at once, across every analysis in this
# process. The engine holds a database connection for each call while the model runs,
# from a pool of 20.
MAX_ENGINE_CALLS_ENV = "ONBOARDING_MAX_ENGINE_CALLS"
# At least one: with none, every call would wait forever.
_ENGINE_CALLS = threading.BoundedSemaphore(
    max(1, int(os.environ.get(MAX_ENGINE_CALLS_ENV) or 3))
)

logger = logging.getLogger(__name__)


def prompt_versions() -> dict[str, str]:
    pairs = (
        p.partition("=") for p in os.environ.get(PROMPT_VERSIONS_ENV, "").split(",")
    )
    return {
        name.strip(): v.strip() for name, _, v in pairs if name.strip() and v.strip()
    }


@dataclass(frozen=True)
class PromptCompletion:
    content: str
    cost_usd: float
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class DefaultModel:
    """The GenAI Engine's default model provider, which runs the saved prompts."""

    provider: str
    model_name: str


class PromptTooLarge(Exception):
    """The prompt is longer than the model's input window (HTTP 413)."""


class PromptRejected(Exception):
    """The engine refused the call (a 4xx other than a timeout or rate limit): the same
    call would be refused again."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


# Client errors that a retry can get past.
_RETRYABLE_CLIENT_ERRORS = {408, 429}
_CONTENT_TOO_LARGE = 413
# What the GenAI Engine answers, with a 400, when it could not read a request's body
# before the connection dropped (a busy engine): the same call can succeed again.
_BODY_NOT_READ = "error parsing the body"


def _retryable(resp: requests.Response) -> bool:
    """A client error that a retry can get past."""
    return resp.status_code in _RETRYABLE_CLIENT_ERRORS or (
        resp.status_code == 400 and _BODY_NOT_READ in resp.text
    )


class EngineClient(Protocol):
    def default_model(self) -> Optional[DefaultModel]: ...

    def run_prompt_variables(
        self,
        prompt_name: str,
        variables: Mapping[str, str],
    ) -> PromptCompletion: ...


class HttpEngineClient:
    """The GenAI Engine's default model provider, task, trace and saved-prompt
    completions routes.

    Called over plain HTTP: they are newer than the generated client.
    Every prompt run carries `session_id` as X-Arthur-Session-Id: the engine records each
    run of a system task prompt as an LLM span there, and runs with one session id share
    a session and a trace, so one analysis's calls read as one trace.
    """

    def __init__(
        self,
        host: str,
        api_key: str,
        session_id: Optional[str] = None,
        versions: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.host = host.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.session_id = session_id
        # The version or tag to run, by prompt name; `production` for any not named.
        self.versions = dict(versions or {})
        if session_id:
            self.headers[SESSION_HEADER] = session_id

    def task_rules(self, task_id: str) -> list[dict[str, Any]]:
        """The task's own rules in the engine (type, enabled, where it applies): what
        the agent already runs through validate. Empty when the engine cannot say."""
        try:
            resp = requests.get(
                f"{self.host}/api/v2/tasks/{task_id}",
                headers=self.headers,
                timeout=30,
            )
            resp.raise_for_status()
            rules = resp.json().get("rules") or []
        except Exception as e:  # noqa: BLE001  (the analysis goes on without them)
            logger.warning(f"Could not read the task's rules ({type(e).__name__})")
            return []
        if not isinstance(rules, list):
            return []
        return [r for r in rules if isinstance(r, dict)]

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        """A GET on the engine, its JSON body: how the analysis reads the agent's
        traces (`onboarding_read`). Sent without the session id, which only the prompt
        runs carry."""
        resp = requests.get(
            f"{self.host}{path}",
            headers={"Authorization": self.headers["Authorization"]},
            params=dict(params),
            timeout=CALL_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json()

    def report_session(self, summary: dict[str, Any]) -> None:
        """Tell the engine what the whole analysis did, so its trace in the system task
        covers the job from start to end, like the chatbot's does a turn. Counts and
        verdicts only, never trace content."""
        if not self.session_id:
            return
        resp = requests.put(
            f"{self.host}/api/v1/tasks/{SYSTEM_TASK_ID}/prompt_sessions/"
            f"{self.session_id}/summary",
            headers=self.headers,
            json=summary,
            timeout=30,
        )
        resp.raise_for_status()

    def default_model(self) -> Optional[DefaultModel]:
        resp = requests.get(
            f"{self.host}/api/v1/default_model_provider",
            headers=self.headers,
            timeout=30,
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("provider") or not body.get("model_name"):
            return None
        return DefaultModel(provider=body["provider"], model_name=body["model_name"])

    def run_prompt_variables(
        self,
        prompt_name: str,
        variables: Mapping[str, str],
    ) -> PromptCompletion:
        """Run the `production` version of a system-task prompt with these variables,
        or the version or tag given for it here or in PROMPT_VERSIONS_ENV."""
        version = self.versions.get(prompt_name) or prompt_versions().get(
            prompt_name, "production"
        )
        resp = requests.post(
            f"{self.host}/api/v1/tasks/{SYSTEM_TASK_ID}/prompts/{prompt_name}"
            f"/versions/{version}/completions",
            headers=self.headers,
            json={
                "variables": [
                    {"name": name, "value": value} for name, value in variables.items()
                ],
                "stream": False,
            },
            timeout=CALL_TIMEOUT_SECONDS,
        )
        if resp.status_code == _CONTENT_TOO_LARGE:
            raise PromptTooLarge()
        if 400 <= resp.status_code < 500 and not _retryable(resp):
            raise PromptRejected(resp.status_code)
        resp.raise_for_status()
        body = resp.json()
        content = body.get("content")
        if isinstance(content, dict):
            # An answer returned as an object rather than as JSON text.
            content = json.dumps(content)
        return PromptCompletion(
            content=content if isinstance(content, str) else "",
            cost_usd=float(body.get("cost") or 0),
            input_tokens=int(body.get("input_tokens") or 0),
            output_tokens=int(body.get("output_tokens") or 0),
        )


class CallFailed(Exception):
    """A required prompt call that failed after its retry, was refused, or whose reply
    was not what the prompt asks for."""


@dataclass
class Calls:
    """Runs required prompt calls and counts them; safe to share between threads."""

    client: EngineClient
    logger: logging.Logger
    attempts: int = REQUIRED_ATTEMPTS
    # Waits out a retry's backoff; time.sleep, looked up when needed, by default.
    sleep: Optional[Callable[[float], None]] = None
    calls: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def counts(self) -> dict[str, Any]:
        """What the calls so far cost, for a step's record."""
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost_usd, 4),
        }

    def run(self, prompt: str, variables: Mapping[str, str]) -> PromptCompletion:
        for attempt in range(self.attempts):
            try:
                with _ENGINE_CALLS:
                    completion = self.client.run_prompt_variables(prompt, variables)
            except PromptRejected as e:
                raise CallFailed(f"{prompt} refused ({e})") from None
            except Exception as e:
                if attempt == self.attempts - 1:
                    raise CallFailed(f"{prompt} failed ({type(e).__name__})") from None
                (self.sleep or time.sleep)(FIRST_BACKOFF_SECONDS * 2**attempt)
            else:
                with self._lock:
                    self.calls += 1
                    self.cost_usd += completion.cost_usd
                    self.input_tokens += completion.input_tokens
                    self.output_tokens += completion.output_tokens
                return completion
        raise CallFailed(prompt)
