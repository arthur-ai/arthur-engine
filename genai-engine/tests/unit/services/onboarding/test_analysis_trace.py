"""An analysis is recorded as one trace in the Arthur system task, written once.

The analysis runs over the in-memory test database: its trace reads, default model and
task rules are the fake engine's, and its tool loop's model calls run in-process on a
fake provider client, so each call is recorded as the LLM span a real one would be.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Generator, Optional
from unittest.mock import MagicMock, patch
from uuid import uuid4

import litellm
import pytest
from arthur_common.models.llm_model_providers import (
    LLMConfigSettings,
    LLMResponseFormat,
    LLMResponseFormatEnum,
    MessageRole,
    ModelProvider,
    OpenAIMessage,
    ToolChoiceEnum,
)
from fastapi import HTTPException
from litellm.llms.anthropic.common_utils import AnthropicModelInfo
from litellm.utils import type_to_response_format_param
from sqlalchemy.orm import Session

from catalog.checks import catalog_text
from clients.llm.llm_client import LLMClient, LLMModelResponse
from clients.trace_providers import PageRequest, SentTraceSource, TraceQuery
from db_models.onboarding_models import DatabaseOnboardingAnalysis
from db_models.telemetry_models import DatabaseSpan, DatabaseTraceMetadata
from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.onboarding_analysis_repository import OnboardingAnalysisRepository
from repositories.system_task_repository import SystemTaskRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.onboarding_schemas import (
    OnboardingAnalysisRequest,
    OnboardingAnalysisResult,
    OnboardingOutcome,
)
from schemas.request_schemas import CreateAgenticPromptRequest
from services.internal_agent.internal_tools import InternalToolSet
from services.internal_agent.sub_agent_tool import DELEGATE
from services.onboarding.analysis_executor import OnboardingAnalysisExecutor
from services.onboarding.analysis_explore import (
    AGENT_PROMPT_NAME,
    EXPLORE_ATTEMPTS,
    EXPLORE_NAME,
    EXTERNAL_SOURCE_TEXT,
    READER_NAME,
    READER_PROMPT_NAME,
    SOURCE_TEXT,
)
from services.onboarding.analysis_service import (
    ANALYSIS_NAME,
    OnboardingAnalysis,
    OnboardingAnalysisService,
)
from services.onboarding.answer import AgentAnswer
from services.onboarding.in_process_engine import (
    ExternalTraceReader,
    InProcessEngine,
    TaskTraceReader,
    shape_is_native,
)
from services.trace.internal_trace_service import InternalTraceService
from services.trace_tools.catalog_tools import (
    catalog_tools,
    trace_and_catalog_definitions,
)
from tests.clients.base_test_client import override_get_db_session
from tests.unit.services.onboarding.analysis_fixtures import (
    NOW,
    SURE,
    TASK_ID,
    FakeEngine,
    _recommendation,
    _rows,
)
from utils.constants import (
    ARTHUR_SYSTEM_TASK_ID,
    PRODUCTION_TAG,
)

pytestmark = pytest.mark.unit_tests

GET_CLIENT = (
    "repositories.agentic_prompts_repository.ModelProviderRepository"
    ".get_model_provider_client"
)


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    session = override_get_db_session()
    SystemTaskRepository(session).initialize_system_tasks()
    yield session
    session.close()


def _on_default_model(_: AgenticPromptRepository, prompt: AgenticPrompt) -> Any:
    """The seeded prompts run on the default model; here, gpt-4o."""
    return prompt.model_copy(
        update={"model_name": "gpt-4o", "model_provider": ModelProvider.OPENAI},
    )


# The model's answer to the tool loop, at once and with no tool call, on a run given
# no policies.
ANSWER = {
    **SURE,
    **json.loads(_recommendation()),
    "policies": [],
}
# The assistant message that gives it.
ANSWER_MESSAGE: dict[str, Any] = {"role": "assistant", "content": json.dumps(ANSWER)}


def _client(
    error: Optional[Exception] = None,
    answer: Optional[AgentAnswer] = None,
) -> LLMClient:
    """A provider client answering the tool loop as the fake engine would."""
    client = LLMClient(provider=ModelProvider.OPENAI, api_key="key")
    message = (
        ANSWER_MESSAGE
        if answer is None
        else {"role": "assistant", "content": answer.model_dump_json()}
    )

    def completion(**kwargs: Any) -> LLMModelResponse:
        if error is not None:
            raise error
        response = litellm.ModelResponse(
            choices=[{"message": message}],
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        )
        return LLMModelResponse(response=response, cost="0.0125")

    client.completion = MagicMock(side_effect=completion)  # type: ignore[method-assign]
    return client


class _Analysis:
    """One analysis of fixture traces through the service, writing its trace to the
    test database under a session id of its own."""

    def __init__(self, db_session: Session, rows: list[dict[str, Any]]) -> None:
        self.db_session = db_session
        self.session_id = f"onboarding_analysis:{uuid4()}"
        self.logger = logging.Logger("test-onboarding-trace", level=logging.INFO)
        task = MagicMock(id=TASK_ID)
        self.analysis: OnboardingAnalysis = OnboardingAnalysisService(
            db_session,
            task,
        ).analysis(self.request(), self.logger)
        self.analysis.now = lambda: NOW
        fake = FakeEngine(rows)
        engine = self.analysis.engine
        engine.get = fake.get  # type: ignore[method-assign]
        engine.default_model = fake.default_model  # type: ignore[method-assign]
        engine.task_rules = lambda task_id: []  # type: ignore[method-assign]
        self.client = _client()

    def request(self) -> OnboardingAnalysisRequest:
        return OnboardingAnalysisRequest(session_id=self.session_id)

    def run(self) -> Any:
        with (
            patch(GET_CLIENT, return_value=self.client),
            patch.object(
                AgenticPromptRepository,
                "_with_resolved_model",
                _on_default_model,
            ),
        ):
            return self.analysis.run(self.request())

    def spans(self) -> list[DatabaseSpan]:
        [root] = (
            self.db_session.query(DatabaseSpan)
            .filter(DatabaseSpan.session_id == self.session_id)
            .filter(DatabaseSpan.parent_span_id.is_(None))
            .all()
        )
        return (
            self.db_session.query(DatabaseSpan)
            .filter(DatabaseSpan.trace_id == root.trace_id)
            .all()
        )


def _delete_trace(db_session: Session, session_id: str) -> None:
    trace_ids = {
        s.trace_id
        for s in db_session.query(DatabaseSpan).filter(
            DatabaseSpan.session_id == session_id,
        )
    }
    db_session.query(DatabaseSpan).filter(DatabaseSpan.trace_id.in_(trace_ids)).delete(
        synchronize_session=False,
    )
    db_session.query(DatabaseTraceMetadata).filter(
        DatabaseTraceMetadata.trace_id.in_(trace_ids),
    ).delete(synchronize_session=False)
    db_session.commit()


@pytest.fixture
def analysis(db_session: Session) -> Generator[_Analysis, None, None]:
    run = _Analysis(db_session, _rows())
    yield run
    _delete_trace(db_session, run.session_id)


def _root(spans: list[DatabaseSpan]) -> DatabaseSpan:
    [root] = [s for s in spans if s.parent_span_id is None]
    return root


def _attributes(span: DatabaseSpan) -> dict[str, Any]:
    attributes: dict[str, Any] = span.raw_data["attributes"]
    return attributes


def test_a_run_is_one_trace_with_an_agent_root_and_its_model_calls_under_it(
    analysis: _Analysis,
) -> None:
    flushes = MagicMock(wraps=analysis.analysis.tracer.flush)  # type: ignore[union-attr]
    analysis.analysis.tracer.flush = flushes  # type: ignore[union-attr, method-assign]

    result = analysis.run()

    assert result.outcome == OnboardingOutcome.COMPLETED
    flushes.assert_called_once()
    spans = analysis.spans()
    root = _root(spans)
    assert (root.span_name, root.span_kind, root.status_code) == (
        ANALYSIS_NAME,
        "AGENT",
        "Ok",
    )
    assert root.task_id == ARTHUR_SYSTEM_TASK_ID
    # The session id is an attribute; the trace id is the tracer's own, random one.
    assert root.session_id == analysis.session_id
    # Under the root: model calls (and tool calls, when the model makes any), as a
    # coding agent's turn is recorded. No CHAIN step sits between.
    others = [s for s in spans if s is not root]
    assert [(s.span_name, s.span_kind) for s in others] == [(EXPLORE_NAME, "LLM")]
    assert all(s.parent_span_id == root.span_id for s in others)
    metadata = analysis.db_session.get(DatabaseTraceMetadata, root.trace_id)
    assert metadata is not None and metadata.span_count == len(spans)
    # What the read before the model counted is on the root. No traces are outlined
    # for the model: it reads them with its tools.
    output = _attributes(root)["output"]["value"]
    assert output["llm_calls"] == 1
    assert output["cost_usd"] == pytest.approx(0.0125)
    assert output["read"]["traces"] > 0 and "outline" not in output
    assert output["traces_opened"] == 0
    assert _attributes(root)["input"]["value"] == {"agent_task_id": TASK_ID}


def test_a_model_call_is_recorded_with_its_reply_tokens_and_cost(
    analysis: _Analysis,
) -> None:
    analysis.run()

    [span] = [s for s in analysis.spans() if s.span_name == EXPLORE_NAME]
    assert span.status_code == "Ok"
    assert (span.prompt_token_count, span.completion_token_count) == (100, 20)
    assert span.total_token_count == 120
    attributes = _attributes(span)
    assert "gpt-4o" in json.dumps(attributes)
    assert attributes["llm"]["cost"]["total"] == pytest.approx(0.0125)
    assert attributes["metadata"]["prompt_name"] == EXPLORE_NAME
    assert attributes["output"]["value"] == ANSWER


def test_a_call_asked_to_answer_now_keeps_the_tools_and_may_call_none(
    analysis: _Analysis,
) -> None:
    engine = analysis.analysis.engine
    tracer = analysis.analysis.tracer
    assert tracer is not None
    engine.parent = tracer.start_agent_span(name=ANALYSIS_NAME, agent_name="test")
    tools = InternalToolSet(catalog_tools()).definitions()
    messages = [OpenAIMessage(role=MessageRole.USER, content="Which checks?")]

    with (
        patch(GET_CLIENT, return_value=analysis.client),
        patch.object(
            AgenticPromptRepository,
            "_with_resolved_model",
            _on_default_model,
        ),
    ):
        engine.run_tools(messages, {}, tools, response_format=AgentAnswer)
        engine.run_tools(
            messages,
            {},
            tools,
            answer_only=True,
            response_format=AgentAnswer,
        )

    asked, answer_only = (
        call.kwargs for call in analysis.client.completion.call_args_list
    )
    # The same tools on both requests, so a provider's cache of them holds.
    assert [t["function"]["name"] for t in answer_only["tools"]] == [
        t["function"]["name"] for t in asked["tools"]
    ]
    assert asked.get("tool_choice") != "none"
    assert answer_only["tool_choice"] == "none"
    # Both ask for the answer's shape, as the schema LiteLLM builds from the class.
    shape = type_to_response_format_param(AgentAnswer)
    assert asked["response_format"] == answer_only["response_format"] == shape


def _requests_on(
    analysis: _Analysis,
    provider: ModelProvider,
    model_name: str,
    *calls: dict[str, Any],
    tool_choice: Optional[ToolChoiceEnum] = None,
) -> tuple[list[dict[str, Any]], list[OpenAIMessage]]:
    """What each of `calls` (run_tools's keyword arguments) sends the provider when the
    seeded prompts run on `model_name`, saved with `tool_choice`, all given the same
    messages; and those messages afterwards."""
    engine = analysis.analysis.engine
    tracer = analysis.analysis.tracer
    assert tracer is not None
    engine.parent = tracer.start_agent_span(name=ANALYSIS_NAME, agent_name="test")
    tools = InternalToolSet(catalog_tools()).definitions()
    messages = [
        OpenAIMessage(role=MessageRole.SYSTEM, content="You read an agent's traces."),
        OpenAIMessage(role=MessageRole.USER, content="Which checks?"),
    ]

    def on_model(_: AgenticPromptRepository, prompt: AgenticPrompt) -> Any:
        return prompt.model_copy(
            update={
                "model_name": model_name,
                "model_provider": provider,
                "config": LLMConfigSettings(tool_choice=tool_choice),
            },
        )

    with (
        patch(GET_CLIENT, return_value=analysis.client),
        patch.object(AgenticPromptRepository, "_with_resolved_model", on_model),
    ):
        for kwargs in calls:
            engine.run_tools(messages, {}, tools, **kwargs)
    sent = [call.kwargs for call in analysis.client.completion.call_args_list]
    return sent, messages


@pytest.mark.parametrize(
    "provider, model_name",
    [
        (ModelProvider.ANTHROPIC, "claude-haiku-5-5"),
        (ModelProvider.ANTHROPIC, "claude-sonnet-5-5"),
        (ModelProvider.OPENAI, "gpt-5.6-luna"),
        (ModelProvider.OPENAI, "gpt-4o"),
        (ModelProvider.GEMINI, "gemini-2.5-pro"),
        (ModelProvider.BEDROCK, "us.anthropic.claude-sonnet-4-5-20250929-v1:0"),
    ],
)
def test_a_model_held_to_the_shape_is_sent_it_with_the_messages_unchanged(
    analysis: _Analysis,
    provider: ModelProvider,
    model_name: str,
) -> None:
    (shaped, words), _ = _requests_on(
        analysis,
        provider,
        model_name,
        {"response_format": AgentAnswer},
        {},
    )

    assert shaped["response_format"] == type_to_response_format_param(AgentAnswer)
    # The shape is the response format alone: the messages are those of a request
    # asking for no shape.
    assert json.dumps(shaped["messages"]) == json.dumps(words["messages"])


@pytest.mark.parametrize(
    "provider, model_name",
    [
        (ModelProvider.ANTHROPIC, "claude-sonnet-4-20250514"),
        (ModelProvider.ANTHROPIC, "claude-3-5-haiku-20241022"),
        (ModelProvider.VERTEX_AI, "claude-sonnet-4@20250514"),
        (ModelProvider.BEDROCK, "anthropic.claude-3-5-haiku-20241022-v1:0"),
        (ModelProvider.BEDROCK, "meta.llama3-1-70b-instruct-v1:0"),
    ],
)
def test_a_model_not_held_to_the_shape_is_told_it_once_in_the_system_message(
    analysis: _Analysis,
    provider: ModelProvider,
    model_name: str,
) -> None:
    shape = type_to_response_format_param(AgentAnswer)
    assert shape is not None
    told = json.dumps(shape["json_schema"]["schema"])

    sent, messages = _requests_on(
        analysis,
        provider,
        model_name,
        {"response_format": AgentAnswer},
        {"response_format": AgentAnswer},
    )

    # Two calls on the same messages, as two rounds of a loop: each request tells the
    # shape once, and the messages the loop keeps do not.
    for request in sent:
        assert "response_format" not in request
        [system] = [m for m in request["messages"] if m["role"] == "system"]
        assert json.dumps(system).count(json.dumps(told)[1:-1]) == 1
        assert json.dumps(request["messages"]).count("one JSON object") == 1
        assert request["messages"][-1]["role"] == "user"
    assert all(told not in str(m.content) for m in messages)


def test_a_bedrock_call_asked_to_answer_now_names_no_tool_choice(
    analysis: _Analysis,
) -> None:
    (asked, answer_only), _ = _requests_on(
        analysis,
        ModelProvider.BEDROCK,
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        {"response_format": AgentAnswer},
        {"answer_only": True, "response_format": AgentAnswer},
    )

    # Bedrock refuses none; the same tools stay on the request.
    assert "tool_choice" not in asked and "tool_choice" not in answer_only
    assert answer_only["tools"] == asked["tools"]


def test_a_bedrock_call_asked_to_answer_now_is_not_held_to_a_saved_tool_choice(
    analysis: _Analysis,
) -> None:
    (asked, answer_only), _ = _requests_on(
        analysis,
        ModelProvider.BEDROCK,
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        {"response_format": AgentAnswer},
        {"answer_only": True, "response_format": AgentAnswer},
        tool_choice=ToolChoiceEnum.REQUIRED,
    )

    assert asked["tool_choice"] == "required"
    assert answer_only["tool_choice"] == "auto"


@pytest.mark.parametrize(
    "provider, model_name",
    [
        (ModelProvider.ANTHROPIC, "claude-haiku-5-5"),
        (ModelProvider.VERTEX_AI, "claude-sonnet-5-5"),
        (ModelProvider.BEDROCK, "us.anthropic.claude-sonnet-4-5-20250929-v1:0"),
    ],
)
def test_a_model_that_cannot_be_looked_up_is_not_held_to_the_shape(
    provider: ModelProvider,
    model_name: str,
) -> None:
    assert shape_is_native(provider, model_name)
    with (
        patch(
            "services.onboarding.in_process_engine.supports_native_structured_output",
            side_effect=Exception("not mapped"),
        ),
        patch.object(
            AnthropicModelInfo,
            "supports_model_capability",
            side_effect=Exception("not mapped"),
        ),
    ):
        assert not shape_is_native(provider, model_name)


def _first_request(db_session: Session, broken: bool = False) -> dict[str, Any]:
    """What the first model call of a run sends the provider; when `broken`, the run
    is given the production version without its user message, so it sends the
    prompt shipped with the code instead, on the same model."""
    run = _Analysis(db_session, _rows())
    try:
        if broken:
            engine = run.analysis.engine
            given = engine.agent_prompt

            def without_user_message() -> AgenticPrompt:
                saved = given()
                return saved.model_copy(update={"messages": saved.messages[:1]})

            engine.agent_prompt = without_user_message  # type: ignore[method-assign]
        run.run()
    finally:
        _delete_trace(db_session, run.session_id)
    kwargs: dict[str, Any] = run.client.completion.call_args_list[0].kwargs  # type: ignore[attr-defined]
    return kwargs


def test_a_freshly_seeded_prompt_sends_what_the_code_built_byte_for_byte(
    db_session: Session,
) -> None:
    seeded = _first_request(db_session)
    built = _first_request(db_session, broken=True)

    for key in ("messages", "tools", "model", "response_format"):
        assert json.dumps(seeded[key]) == json.dumps(built[key]), key
    # The answer's shape is the code's, whichever version runs.
    assert seeded["response_format"] == type_to_response_format_param(AgentAnswer)


def test_an_edited_production_version_is_what_runs(db_session: Session) -> None:
    prompts = AgenticPromptRepository(db_session)
    seeded = prompts.get_llm_item(ARTHUR_SYSTEM_TASK_ID, AGENT_PROMPT_NAME, "1")
    assert seeded.tools is not None
    tools = [t.model_copy(deep=True) for t in seeded.tools]
    [read] = [t for t in tools if t.function.name == "catalog_read"]
    read.function.description = "Read one check, as the editor wrote it."
    try:
        edited = prompts.save_llm_item(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=AGENT_PROMPT_NAME,
            item=CreateAgenticPromptRequest(
                model_name="gpt-4o",
                model_provider=ModelProvider.OPENAI,
                messages=[
                    OpenAIMessage(
                        role=MessageRole.SYSTEM,
                        content="The editor's instructions.",
                    ),
                    seeded.messages[1],
                ],
                tools=tools,
            ),
        )
        prompts.add_tag_to_llm_item_version(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=AGENT_PROMPT_NAME,
            item_version=str(edited.version),
            tag=PRODUCTION_TAG,
        )
        sent = _first_request(db_session)
    finally:
        prompts.delete_llm_item(ARTHUR_SYSTEM_TASK_ID, AGENT_PROMPT_NAME)
        SystemTaskRepository(db_session).initialize_system_tasks()

    assert "The editor's instructions." in json.dumps(sent["messages"][0])
    [described] = [t for t in sent["tools"] if t["function"]["name"] == "catalog_read"]
    assert described["function"]["description"] == (
        "Read one check, as the editor wrote it."
    )


def test_a_failed_model_call_is_recorded_with_its_error_type_only(
    analysis: _Analysis,
) -> None:
    analysis.client = _client(HTTPException(status_code=413, detail="the user's text"))

    result = analysis.run()

    assert [s.kind for s in result.report.skipped] == ["analysis_could_not_run"]
    failed = [s for s in analysis.spans() if s.span_kind == "LLM"]
    # The model call and its retries.
    assert len(failed) == EXPLORE_ATTEMPTS
    for span in failed:
        assert span.status_code == "Error"
        assert "HTTPException 413" in json.dumps(span.raw_data)
        assert "user's text" not in json.dumps(span.raw_data)


def test_no_traces_makes_no_model_call(db_session: Session) -> None:
    run = _Analysis(db_session, [])
    try:
        result = run.run()
        statuses = [s.status_code for s in run.spans()]
    finally:
        _delete_trace(db_session, run.session_id)

    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    run.client.completion.assert_not_called()  # type: ignore[attr-defined]
    # The root alone.
    assert statuses == ["Ok"]


def test_a_failure_ends_the_root_with_its_type_and_still_writes_the_trace(
    analysis: _Analysis,
) -> None:
    analysis.analysis.engine.get = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("customer text from a trace"),
    )

    with pytest.raises(RuntimeError):
        analysis.run()

    spans = analysis.spans()
    root = _root(spans)
    assert root.status_code == "Error"
    assert "RuntimeError" in json.dumps(root.raw_data)
    assert "customer text" not in json.dumps(root.raw_data)
    assert _attributes(root)["output"]["value"]["outcome"] == "failed"


def test_the_reader_reads_only_the_task_it_was_started_for(
    db_session: Session,
) -> None:
    reader = TaskTraceReader(db_session, MagicMock(id=TASK_ID))
    params = {"page": 0, "page_size": 10}

    listed = reader.get("/api/v1/traces", {**params, "task_ids": TASK_ID})
    assert (listed["count"], listed["traces"]) == (0, [])
    with pytest.raises(PermissionError):
        reader.get("/api/v1/traces", {**params, "task_ids": str(uuid4())})
    with pytest.raises(ValueError):
        reader.get("/api/v1/traces", {**params, "task_ids": TASK_ID, "user_ids": "u"})
    with pytest.raises(ValueError):
        reader.get("/api/v1/tasks", {})


def test_a_trace_reader_answers_with_the_trace_routes_json(
    db_session: Session,
) -> None:
    tracer = InternalTraceService(
        db_session,
        task_id=TASK_ID,
        service_name="test onboarding reader",
    )
    root = tracer.start_agent_span(name="support_agent", agent_name="support_agent")
    tracer.end_span(root)
    tracer.flush()
    trace_id = root.trace_id.hex()
    reader = TaskTraceReader(db_session, MagicMock(id=TASK_ID, org_id=None))
    try:
        listed = reader.get(
            "/api/v1/traces",
            {"task_ids": TASK_ID, "page": 0, "page_size": 10},
        )
        spans = reader.get(
            "/api/v1/traces/spans",
            {"task_ids": TASK_ID, "page": 0, "page_size": 10},
        )
    finally:
        db_session.query(DatabaseSpan).filter(
            DatabaseSpan.trace_id == trace_id,
        ).delete(synchronize_session=False)
        db_session.query(DatabaseTraceMetadata).filter(
            DatabaseTraceMetadata.trace_id == trace_id,
        ).delete(synchronize_session=False)
        db_session.commit()

    assert listed["count"] == 1
    assert listed["traces"][0]["trace_id"] == trace_id
    assert [s["span_name"] for s in spans["spans"]] == ["support_agent"]


def external_trace(
    trace_id: str,
    start: str,
    spans: list[dict[str, Any]],
) -> dict[str, Any]:
    """A trace as the ML engine's connectors return it: its spans flat."""
    return {
        "trace_id": trace_id,
        "session_id": "session-1",
        "start_time": start,
        "end_time": start,
        "span_count": len(spans),
        "spans": [
            {
                "id": span["span_id"],
                "trace_id": trace_id,
                "session_id": "session-1",
                "raw_data": {},
                "created_at": span["start_time"],
                "updated_at": span["end_time"],
                **span,
            }
            for span in spans
        ],
    }


EXTERNAL_TRACES = [
    external_trace(
        "trace-new",
        "2026-12-08T12:00:00+00:00",
        [
            {
                "span_id": "agent",
                "parent_span_id": None,
                "span_kind": "AGENT",
                "span_name": "invoke_agent order_helper",
                "status_code": "Unset",
                "start_time": "2026-12-08T12:00:00+00:00",
                "end_time": "2026-12-08T12:00:03+00:00",
            },
            {
                "span_id": "tool",
                "parent_span_id": "agent",
                "span_kind": "TOOL",
                "span_name": "execute_tool get_order_status",
                "status_code": "Error",
                "start_time": "2026-12-08T12:00:01+00:00",
                "end_time": "2026-12-08T12:00:02+00:00",
                "raw_data": {"attributes": {"tool": {"name": "get_order_status"}}},
            },
        ],
    ),
    external_trace(
        "trace-old",
        "2026-10-01T12:00:00+00:00",
        [
            {
                "span_id": "old",
                "parent_span_id": None,
                "span_kind": "AGENT",
                "span_name": "invoke_agent order_helper",
                "status_code": "Unset",
                "start_time": "2026-10-01T12:00:00+00:00",
                "end_time": "2026-10-01T12:00:01+00:00",
            },
        ],
    ),
]


def test_an_external_reader_answers_the_trace_routes_from_the_traces_sent() -> None:
    reader = ExternalTraceReader(EXTERNAL_TRACES)
    window = {
        "task_ids": "",
        "page": 0,
        "page_size": 10,
        "start_time": "2026-12-01T00:00:00.000000Z",
        "end_time": "2026-12-09T00:00:00.000000Z",
    }

    listed = reader.get("/api/v1/traces", window)
    spans = reader.get("/api/v1/traces/spans", window)

    assert listed["count"] == 1
    assert [t["trace_id"] for t in listed["traces"]] == ["trace-new"]
    assert "spans" not in listed["traces"][0]
    # A trace matches a filter when one of its spans does
    assert (
        reader.get("/api/v1/traces", {**window, "status_code": "Error"})["count"] == 1
    )
    assert reader.get("/api/v1/traces", {**window, "span_types": "LLM"})["count"] == 0
    # Newest first, without raw data, with what the span list derives
    assert [s["span_id"] for s in spans["spans"]] == ["tool", "agent"]
    assert "raw_data" not in spans["spans"][0]
    assert spans["spans"][0]["tool_name"] == "get_order_status"
    assert spans["spans"][0]["duration_ms"] == 1000.0
    assert spans["spans"][0]["session_id"] == "session-1"


class _NotScanned(list[Any]):
    def __iter__(self) -> Any:
        raise AssertionError("every span was scanned to filter the traces")


def test_an_external_reader_filters_traces_without_scanning_every_span() -> None:
    reader = ExternalTraceReader(EXTERNAL_TRACES)
    reader.spans = _NotScanned(reader.spans)
    window = {
        "task_ids": "",
        "page": 0,
        "page_size": 10,
        "start_time": "2026-09-01T00:00:00.000000Z",
        "end_time": "2026-12-09T00:00:00.000000Z",
    }

    assert reader.get("/api/v1/traces", window)["count"] == 2
    errors = reader.get("/api/v1/traces", {**window, "status_code": "Error"})
    assert [t["trace_id"] for t in errors["traces"]] == ["trace-new"]
    agents = reader.get("/api/v1/traces", {**window, "span_types": "AGENT"})
    assert agents["count"] == 2


def test_an_external_reader_reads_a_span_time_without_an_offset_as_utc() -> None:
    reader = ExternalTraceReader(
        [
            *EXTERNAL_TRACES,
            external_trace(
                "trace-naive",
                "2026-12-08T13:00:00",
                [
                    {
                        "span_id": "naive",
                        "parent_span_id": None,
                        "span_kind": "AGENT",
                        "span_name": "invoke_agent order_helper",
                        "status_code": "Unset",
                        "start_time": "2026-12-08T13:00:01",
                        "end_time": "2026-12-08T13:00:02+00:00",
                    },
                ],
            ),
        ],
    )
    window = {
        "task_ids": "",
        "page": 0,
        "page_size": 10,
        "start_time": "2026-12-01T00:00:00.000000Z",
        "end_time": "2026-12-09T00:00:00.000000Z",
    }

    spans = reader.get("/api/v1/traces/spans", window)
    after = reader.get(
        "/api/v1/traces/spans",
        {**window, "start_time": "2026-12-08T13:00:01.500000Z"},
    )
    before = reader.get(
        "/api/v1/traces/spans",
        {**window, "end_time": "2026-12-08T13:00:00.500000Z"},
    )

    # Newest first, among the spans that carry an offset.
    assert [s["span_id"] for s in spans["spans"]] == ["naive", "tool", "agent"]
    assert spans["spans"][0]["duration_ms"] == 1000.0
    assert after["count"] == 0
    assert "naive" not in [s["span_id"] for s in before["spans"]]
    # The trace tools read the same spans.
    assert all(s.start_time.tzinfo and s.end_time.tzinfo for s in reader.spans)


def test_an_external_reader_refuses_what_the_analysis_does_not_read() -> None:
    reader = ExternalTraceReader(EXTERNAL_TRACES)

    with pytest.raises(ValueError):
        reader.get("/api/v1/traces", {"page": 0, "page_size": 10, "user_ids": "u"})
    # Whole traces are the tool loop's to read, through its trace source.
    with pytest.raises(ValueError):
        reader.get("/api/v1/traces/trace-new", {})
    with pytest.raises(ValueError):
        reader.get("/api/v1/tasks", {})


def test_the_run_holds_no_database_connection_between_its_reads(
    db_session: Session,
) -> None:
    # Between its reads the run waits on model calls, while its progress lines and
    # tool reads take connections from the same pool.
    engine = InProcessEngine(db_session, MagicMock(id=TASK_ID), MagicMock())

    engine.get("/api/v1/traces", {"task_ids": TASK_ID, "page": 0, "page_size": 10})
    assert not db_session.in_transaction()
    engine.get(
        "/api/v1/traces/spans",
        {"task_ids": TASK_ID, "page": 0, "page_size": 10},
    )
    assert not db_session.in_transaction()
    engine.default_model()
    assert not db_session.in_transaction()
    engine.task_evals(TASK_ID)
    assert not db_session.in_transaction()
    with (
        patch(GET_CLIENT, return_value=_client()),
        patch.object(
            AgenticPromptRepository,
            "_with_resolved_model",
            _on_default_model,
        ),
    ):
        engine.agent_prompt()
    assert not db_session.in_transaction()


def test_the_run_holds_no_database_connection_when_it_starts(
    db_session: Session,
) -> None:
    # Its first progress line takes a connection from the same pool, before its
    # first read.
    analysis_id = str(uuid4())
    # Its own session, so the trace of the run that fails is found and deleted.
    session_id = f"onboarding-start-{analysis_id}"
    OnboardingAnalysisRepository(db_session).create_analysis(
        task_id=TASK_ID,
        analysis_id=analysis_id,
    )
    held: list[bool] = []

    def analyse(*_: Any) -> Any:
        held.append(db_session.in_transaction())
        raise RuntimeError("stop")

    try:
        with patch.object(OnboardingAnalysis, "_analyse", analyse):
            OnboardingAnalysisExecutor(
                MagicMock(id=TASK_ID),
            )._execute_analysis_with_session(
                db_session,
                analysis_id,
                OnboardingAnalysisRequest(session_id=session_id),
            )
    finally:
        db_session.query(DatabaseOnboardingAnalysis).filter(
            DatabaseOnboardingAnalysis.id == analysis_id,
        ).delete(synchronize_session=False)
        db_session.commit()
        _delete_trace(db_session, session_id)

    assert held == [False]


def test_traces_sent_with_the_request_have_no_task_rules(db_session: Session) -> None:
    engine = InProcessEngine(
        db_session,
        None,
        MagicMock(),
        reader=ExternalTraceReader(EXTERNAL_TRACES),
    )

    assert engine.task_rules(None) == []
    assert engine.task_evals(None) == []
    assert engine.get("/api/v1/traces", {"page": 0, "page_size": 10})["count"] == 2


def test_the_tool_loop_reads_traces_sent_with_the_request(db_session: Session) -> None:
    engine = InProcessEngine(
        db_session,
        None,
        MagicMock(),
        reader=ExternalTraceReader(EXTERNAL_TRACES),
    )
    source = engine.trace_source()
    december = TraceQuery(
        start_time=datetime(2026, 12, 1, tzinfo=timezone.utc),
        end_time=datetime(2026, 12, 9, tzinfo=timezone.utc),
    )

    assert isinstance(source, SentTraceSource)
    listed = source.list_traces(TraceQuery(), PageRequest(size=10))
    assert [row.trace_id for row in listed.items] == ["trace-new", "trace-old"]
    assert [row.failed for row in listed.items] == [True, False]
    assert source.list_traces(december, PageRequest(size=10)).total == 1
    overview = source.overview(december)
    assert overview.trace_count == 1
    assert overview.failed_trace_count == 1
    assert [(t.tool_name, t.calls, t.errors) for t in overview.tool_stats] == [
        ("execute_tool get_order_status", 1, 1),
    ]
    calls = source.list_tool_calls(
        "execute_tool get_order_status",
        TraceQuery(failed_only=True),
        PageRequest(size=5),
    )
    assert [span.span_id for span in calls.items] == ["tool"]
    whole = source.get_trace("trace-new")
    assert whole is not None
    assert [child.span_id for child in whole.root_spans[0].children] == ["tool"]
    assert source.get_trace("trace-missing") is None


def test_a_saved_versions_response_format_is_never_sent(
    analysis: _Analysis,
) -> None:
    engine = analysis.analysis.engine
    tracer = analysis.analysis.tracer
    assert tracer is not None
    engine.parent = tracer.start_agent_span(name=ANALYSIS_NAME, agent_name="test")
    messages = [OpenAIMessage(role=MessageRole.USER, content="Which checks?")]
    tools = InternalToolSet(catalog_tools()).definitions()

    with (
        patch(GET_CLIENT, return_value=analysis.client),
        patch.object(
            AgenticPromptRepository,
            "_with_resolved_model",
            _on_default_model,
        ),
    ):
        saved, llm_client = engine._runnable_prompt(AGENT_PROMPT_NAME)
        # A version edited to ask for any JSON object.
        engine._runnable[AGENT_PROMPT_NAME] = (
            saved.model_copy(
                update={
                    "config": LLMConfigSettings(
                        response_format=LLMResponseFormat(
                            type=LLMResponseFormatEnum.JSON_OBJECT,
                        ),
                    ),
                },
            ),
            llm_client,
        )
        engine.run_tools(messages, {}, tools)
        engine.run_tools(messages, {}, tools, response_format=AgentAnswer)

    words, shaped = (call.kwargs for call in analysis.client.completion.call_args_list)
    assert "response_format" not in words
    assert shaped["response_format"] == type_to_response_format_param(AgentAnswer)


def test_the_tools_sent_are_the_six_the_code_sent_before_then_delegate(
    db_session: Session,
) -> None:
    sent = _first_request(db_session)
    run = _Analysis(db_session, _rows())
    engine = run.analysis.engine
    tracer = run.analysis.tracer
    assert tracer is not None
    engine.parent = tracer.start_agent_span(name=ANALYSIS_NAME, agent_name="test")
    with (
        patch(GET_CLIENT, return_value=run.client),
        patch.object(
            AgenticPromptRepository,
            "_with_resolved_model",
            _on_default_model,
        ),
    ):
        # What the loop sent before sub-agents existed: the tool set's definitions.
        engine.run_tools(
            [OpenAIMessage(role=MessageRole.USER, content="x")],
            {},
            trace_and_catalog_definitions(),
        )
    before = run.client.completion.call_args_list[0].kwargs  # type: ignore[attr-defined]

    assert json.dumps(sent["tools"][:-1]) == json.dumps(before["tools"])
    assert [t["function"]["name"] for t in sent["tools"]] == [
        "agent_profile",
        "traces_search",
        "trace_read",
        "tool_calls_search",
        "catalog_read",
        DELEGATE,
    ]
    # The answer's shape is asked for beside the tools, and the code's alone is sent.
    assert sent["response_format"] == type_to_response_format_param(AgentAnswer)
    assert "response_format" not in before


def _delegating_client() -> LLMClient:
    """A provider client on which the agent hands one slice to a sub-agent, the sub-agent
    reports at once, and the agent then answers."""
    client = LLMClient(provider=ModelProvider.OPENAI, api_key="key")

    def completion(**kwargs: Any) -> LLMModelResponse:
        names = [t["function"]["name"] for t in kwargs.get("tools") or []]
        answered = any(m.get("role") == "tool" for m in kwargs["messages"])
        if DELEGATE in names and not answered:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "d1",
                        "type": "function",
                        "function": {
                            "name": DELEGATE,
                            "arguments": json.dumps({"task": "Read failed runs."}),
                        },
                    },
                ],
            }
        elif DELEGATE in names:
            message = ANSWER_MESSAGE
        else:
            # A sub-agent reports in words: its requests ask for no shape.
            assert "response_format" not in kwargs
            message = {"role": "assistant", "content": "- Nothing failed."}
        response = litellm.ModelResponse(
            choices=[{"message": message}],
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        )
        return LLMModelResponse(response=response, cost="0.0125")

    client.completion = MagicMock(side_effect=completion)  # type: ignore[method-assign]
    return client


def test_a_sub_agents_run_is_an_agent_span_under_its_delegate_step(
    analysis: _Analysis,
) -> None:
    analysis.client = _delegating_client()

    result = analysis.run()

    assert result.outcome == OnboardingOutcome.COMPLETED
    spans = analysis.spans()
    root = _root(spans)
    [delegate] = [s for s in spans if s.span_name == DELEGATE]
    assert (delegate.span_kind, delegate.parent_span_id) == ("TOOL", root.span_id)
    [sub_agent] = [s for s in spans if s.span_name == READER_PROMPT_NAME]
    assert (sub_agent.span_kind, sub_agent.parent_span_id) == (
        "AGENT",
        delegate.span_id,
    )
    attributes = _attributes(sub_agent)
    assert attributes["agent"]["name"] == READER_PROMPT_NAME
    assert attributes["graph"]["node"] == {
        "id": READER_PROMPT_NAME,
        "parent_id": ANALYSIS_NAME,
    }
    assert attributes["input"]["value"] == "Read failed runs."
    assert attributes["output"]["value"] == "- Nothing failed."
    [call] = [s for s in spans if s.span_name == READER_NAME]
    assert (call.span_kind, call.parent_span_id) == ("LLM", sub_agent.span_id)
    assert {s.parent_span_id for s in spans if s.span_name == EXPLORE_NAME} == {
        root.span_id,
    }
    output = _attributes(root)["output"]["value"]
    assert output["sub_agents_run"] == 1
    assert output["llm_calls"] == 3


def test_an_external_run_neither_offers_nor_decides_evals(
    db_session: Session,
    analysis: _Analysis,
) -> None:
    request = OnboardingAnalysisRequest(session_id=f"onboarding_analysis:{uuid4()}")
    external = OnboardingAnalysisService(
        db_session,
        None,
        traces=EXTERNAL_TRACES,
    ).analysis(request, logging.Logger("test-onboarding-external"))
    external.now = lambda: NOW
    external.engine.default_model = FakeEngine([]).default_model  # type: ignore[method-assign]
    client = _client(
        answer=AgentAnswer.model_validate(
            {
                **ANSWER,
                "items": [
                    i for i in ANSWER["items"] if not i["key"].startswith("eval.")
                ],
            },
        ),
    )
    try:
        with (
            patch(GET_CLIENT, return_value=client),
            patch.object(
                AgenticPromptRepository,
                "_with_resolved_model",
                _on_default_model,
            ),
        ):
            external_result = external.run(request)
    finally:
        _delete_trace(db_session, request.session_id or "")
    engine_result = analysis.run()

    def kinds(result: OnboardingAnalysisResult) -> list[str]:
        assert result.report is not None
        return [finding.kind for finding in result.report.findings]

    eval_entries = set(catalog_text().splitlines()) - set(
        catalog_text(include_evals=False).splitlines(),
    )
    external_prompt = str(client.completion.call_args_list)
    engine_prompt = str(analysis.client.completion.call_args_list)
    assert eval_entries
    assert EXTERNAL_SOURCE_TEXT in external_prompt
    assert SOURCE_TEXT in engine_prompt
    assert not [entry for entry in eval_entries if entry in external_prompt]
    assert all(entry in engine_prompt for entry in eval_entries)
    assert not [kind for kind in kinds(external_result) if kind.startswith("eval.")]
    assert "eval." not in json.dumps(
        client.completion.call_args.kwargs["response_format"],
        default=str,
    )
    assert [kind for kind in kinds(engine_result) if kind.startswith("eval.")]
