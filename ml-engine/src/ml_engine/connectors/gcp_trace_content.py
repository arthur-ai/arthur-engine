import json
from datetime import timedelta
from logging import Logger
from typing import Any

import google.auth
from arthur_common.tools.trace_builder import ProviderSpan
from google.api_core.exceptions import Forbidden, GoogleAPICallError
from google.auth.credentials import Credentials, with_scopes_if_required
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage  # type: ignore[attr-defined]
from requests.exceptions import RequestException

# OpenTelemetry GenAI attributes holding a model call's content, and the attributes
# the GenAI instrumentation's upload hook writes in their place: a gs:// object
# holding the same content as JSON Lines
GEN_AI_CONTENT_ATTRIBUTES = (
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
)
GEN_AI_CONTENT_REF_SUFFIX = "_ref"
# Operations whose spans are model calls, the spans that carry content
GEN_AI_MODEL_CALL_OPERATIONS = ("chat", "generate_content", "text_completion")
# Log events the GenAI instrumentation writes: one per model call in the current
# conventions, one per message in the earlier ones (Agent Engine wrote these to the
# reasoning engine's stdout log)
GEN_AI_OPERATION_DETAILS_EVENT = "gen_ai.client.inference.operation.details"
GEN_AI_SYSTEM_MESSAGE_EVENT = "gen_ai.system.message"
GEN_AI_CHOICE_EVENT = "gen_ai.choice"
GEN_AI_MESSAGE_EVENT_ROLES = {
    "gen_ai.user.message": "user",
    "gen_ai.assistant.message": "assistant",
    "gen_ai.tool.message": "tool",
}
CLOUD_LOGGING_ENTRIES_URL = "https://logging.googleapis.com/v2/entries:list"
CLOUD_LOGGING_PAGE_SIZE = 1000
# Traces looked up in one Cloud Logging query, to keep the filter short
CLOUD_LOGGING_TRACES_PER_QUERY = 50
# Log entries are timestamped when the event happened, within the span
CLOUD_LOGGING_WINDOW_MARGIN = timedelta(minutes=1)
GOOGLE_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class GoogleCloudTraceContentReader:
    """Fills in the prompts and responses of an agent's model calls, wherever the
    agent's GenAI instrumentation keeps them.

    The instrumentation puts content on the span itself, in a Cloud Storage object it
    uploads and references from the span, or in a Cloud Logging event tied to the
    span, depending on how the agent is configured. Content is read from the span
    first, then from Cloud Storage, then from Cloud Logging. Content that cannot be
    read is left out of the span, and why is kept in problems.
    """

    def __init__(
        self,
        project_id: str,
        credentials: Credentials | None,
        logger: Logger,
    ):
        self.project_id = project_id
        self.credentials = credentials
        self.logger = logger
        self.problems: list[str] = []
        self._storage_client: storage.Client | None = None
        self._logging_session: AuthorizedSession | None = None
        self._unreadable_buckets: set[str] = set()
        self._logging_unreadable = False
        self._objects: dict[str, str | None] = {}

    def fill_content(self, spans: list[ProviderSpan]) -> None:
        """Sets the content attributes of the model call spans missing them. A span
        with its messages inline may still reference its system instructions, so every
        model call is read from Cloud Storage; only those still missing messages are
        looked up in Cloud Logging."""
        model_calls = [span for span in spans if self._is_model_call(span)]
        for span in model_calls:
            self._fill_from_storage(span["attributes"])
        self._fill_from_logging(
            [span for span in model_calls if not self._has_content(span)],
        )

    def _is_model_call(self, span: ProviderSpan) -> bool:
        attributes = span["attributes"]
        return attributes.get(
            "gen_ai.operation.name",
        ) in GEN_AI_MODEL_CALL_OPERATIONS or any(
            f"{key}{GEN_AI_CONTENT_REF_SUFFIX}" in attributes
            for key in GEN_AI_CONTENT_ATTRIBUTES
        )

    def _has_content(self, span: ProviderSpan) -> bool:
        attributes = span["attributes"]
        return bool(
            attributes.get("gen_ai.input.messages")
            and attributes.get("gen_ai.output.messages")
        )

    def _fill_from_storage(self, attributes: dict[str, Any]) -> None:
        for key in GEN_AI_CONTENT_ATTRIBUTES:
            uri = attributes.get(f"{key}{GEN_AI_CONTENT_REF_SUFFIX}")
            if not attributes.get(key) and uri:
                content = self._read_object(uri)
                if content is not None:
                    attributes[key] = content

    def _read_object(self, uri: str) -> str | None:
        """Returns the JSON Lines object at uri as a JSON array, the form the content
        takes on a span."""
        if uri in self._objects:
            return self._objects[uri]
        bucket_name, _, object_name = uri.removeprefix("gs://").partition("/")
        content = None
        if bucket_name not in self._unreadable_buckets:
            try:
                text = (
                    self._storage()
                    .bucket(bucket_name)
                    .blob(object_name)
                    .download_as_text()
                )
                content = json.dumps(
                    [json.loads(line) for line in text.splitlines() if line.strip()],
                )
            except Forbidden as e:
                self._unreadable_buckets.add(bucket_name)
                self._add_problem(
                    f"Could not read the agent's prompts and responses from Cloud "
                    f"Storage bucket {bucket_name}. The credentials need the Storage "
                    f"Object Viewer role (roles/storage.objectViewer) on the bucket. "
                    f"Error: {e}",
                )
            except (GoogleAPICallError, GoogleAuthError, ValueError) as e:
                self._add_problem(
                    f"Could not read the agent's prompts and responses from Cloud "
                    f"Storage object {uri}. Error: {e}",
                )
        self._objects[uri] = content
        return content

    def _fill_from_logging(self, spans: list[ProviderSpan]) -> None:
        trace_ids = sorted({span["trace_id"] for span in spans})
        for start in range(0, len(trace_ids), CLOUD_LOGGING_TRACES_PER_QUERY):
            if self._logging_unreadable:
                return
            batch = set(trace_ids[start : start + CLOUD_LOGGING_TRACES_PER_QUERY])
            batch_spans = [span for span in spans if span["trace_id"] in batch]
            # A span id is unique only within its trace: two traces of a batch may
            # share one.
            entries_by_span: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for entry in self._list_log_entries(batch_spans):
                key = (_entry_trace_id(entry), entry.get("spanId", ""))
                entries_by_span.setdefault(key, []).append(entry)
            for span in batch_spans:
                entries = entries_by_span.get((span["trace_id"], span["span_id"]))
                if entries:
                    self._fill_from_log_entries(span["attributes"], entries)

    def _list_log_entries(self, spans: list[ProviderSpan]) -> list[dict[str, Any]]:
        trace_filter = " OR ".join(
            f'trace:"{trace_id}"' for trace_id in sorted({s["trace_id"] for s in spans})
        )
        start_time = min(span["start_time"] for span in spans)
        end_time = max(span["end_time"] for span in spans)
        body: dict[str, Any] = {
            "resourceNames": [f"projects/{self.project_id}"],
            "filter": (
                f'labels."event.name":"gen_ai." AND ({trace_filter}) '
                f'AND timestamp>="{(start_time - CLOUD_LOGGING_WINDOW_MARGIN).isoformat()}" '
                f'AND timestamp<="{(end_time + CLOUD_LOGGING_WINDOW_MARGIN).isoformat()}"'
            ),
            "orderBy": "timestamp asc",
            "pageSize": CLOUD_LOGGING_PAGE_SIZE,
        }
        entries: list[dict[str, Any]] = []
        while True:
            try:
                response = self._logging().post(CLOUD_LOGGING_ENTRIES_URL, json=body)
            except (RequestException, GoogleAuthError) as e:
                # A timeout or a failed token refresh: like an error status, the
                # pages already read are kept and the next batch is still asked for.
                self._add_problem(
                    f"Could not read the agent's prompts and responses from Cloud "
                    f"Logging in GCP project {self.project_id}. Error: {e}",
                )
                return entries
            if response.status_code == 403:
                self._logging_unreadable = True
                self._add_problem(
                    f"Could not read the agent's prompts and responses from Cloud "
                    f"Logging in GCP project {self.project_id}. The credentials need "
                    f"the Logs Viewer role (roles/logging.viewer). Error: {response.text}",
                )
                return entries
            if not response.ok:
                # Not a lack of access, which no later request would fix: the next
                # batch is still asked for.
                self._add_problem(
                    f"Could not read the agent's prompts and responses from Cloud "
                    f"Logging in GCP project {self.project_id}. Error: "
                    f"{response.status_code} {response.text}",
                )
                return entries
            page = response.json()
            entries += page.get("entries", [])
            if not page.get("nextPageToken"):
                return entries
            body["pageToken"] = page["nextPageToken"]

    def _fill_from_log_entries(
        self,
        attributes: dict[str, Any],
        entries: list[dict[str, Any]],
    ) -> None:
        """Sets content from a span's log events, in either convention."""
        input_messages: list[dict[str, Any]] = []
        output_messages: list[dict[str, Any]] = []
        system_instructions: list[dict[str, Any]] = []
        for entry in entries:
            event_name = entry.get("labels", {}).get("event.name")
            payload = entry.get("jsonPayload") or {}
            if event_name == GEN_AI_OPERATION_DETAILS_EVENT:
                fields = {**entry.get("labels", {}), **payload}
                for key in GEN_AI_CONTENT_ATTRIBUTES:
                    value = fields.get(key)
                    if not attributes.get(key) and value:
                        attributes[key] = (
                            value if isinstance(value, str) else json.dumps(value)
                        )
                    ref = fields.get(f"{key}{GEN_AI_CONTENT_REF_SUFFIX}")
                    if ref and not attributes.get(f"{key}{GEN_AI_CONTENT_REF_SUFFIX}"):
                        attributes[f"{key}{GEN_AI_CONTENT_REF_SUFFIX}"] = ref
                self._fill_from_storage(attributes)
            elif event_name == GEN_AI_SYSTEM_MESSAGE_EVENT:
                content = payload.get("content")
                if isinstance(content, str) and content:
                    system_instructions.append({"type": "text", "content": content})
            elif event_name in GEN_AI_MESSAGE_EVENT_ROLES:
                input_messages.append(
                    self._to_message(
                        payload.get("content"),
                        GEN_AI_MESSAGE_EVENT_ROLES[event_name],
                    ),
                )
            elif event_name == GEN_AI_CHOICE_EVENT:
                message = self._to_message(payload.get("content"), "assistant")
                if payload.get("finish_reason"):
                    message["finish_reason"] = str(payload["finish_reason"]).lower()
                output_messages.append(message)
        for key, messages in (
            ("gen_ai.input.messages", input_messages),
            ("gen_ai.output.messages", output_messages),
            ("gen_ai.system_instructions", system_instructions),
        ):
            if messages and not attributes.get(key):
                attributes[key] = json.dumps(messages)

    def _to_message(self, content: Any, default_role: str) -> dict[str, Any]:
        """Converts a Gemini message, as the earlier log events hold it, to the
        current GenAI conventions' message."""
        if isinstance(content, str):
            return {
                "role": default_role,
                "parts": [{"type": "text", "content": content}],
            }
        content = content if isinstance(content, dict) else {}
        role = content.get("role") or default_role
        parts = []
        for part in content.get("parts") or []:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            if part.get("text"):
                parts.append({"type": "text", "content": part["text"]})
            elif call := part.get("function_call") or part.get("functionCall"):
                parts.append(
                    {
                        "type": "tool_call",
                        "id": call.get("id"),
                        "name": call.get("name"),
                        "arguments": call.get("args"),
                    },
                )
            elif response := part.get("function_response") or part.get(
                "functionResponse"
            ):
                parts.append(
                    {
                        "type": "tool_call_response",
                        "id": response.get("id"),
                        "response": response.get("response"),
                    },
                )
        return {"role": "assistant" if role == "model" else role, "parts": parts}

    def _storage(self) -> storage.Client:
        if self._storage_client is None:
            self._storage_client = storage.Client(
                project=self.project_id,
                credentials=self.credentials,
            )
        return self._storage_client

    def _logging(self) -> AuthorizedSession:
        if self._logging_session is None:
            credentials = self.credentials
            if credentials is None:
                credentials, _ = google.auth.default(
                    scopes=[GOOGLE_CLOUD_PLATFORM_SCOPE],
                )
            scoped = with_scopes_if_required(  # type: ignore[no-untyped-call]
                credentials,
                [GOOGLE_CLOUD_PLATFORM_SCOPE],
            )
            self._logging_session = AuthorizedSession(  # type: ignore[no-untyped-call]
                scoped,
            )
        return self._logging_session

    def _add_problem(self, problem: str) -> None:
        if problem not in self.problems:
            self.problems.append(problem)
            self.logger.warning(problem)


def _entry_trace_id(entry: dict[str, Any]) -> str:
    """The trace id of a log entry, whose trace field names it in full:
    projects/<project>/traces/<trace id>."""
    return str(entry.get("trace") or "").rpartition("/traces/")[2]
