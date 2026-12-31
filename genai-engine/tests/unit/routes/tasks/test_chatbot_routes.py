import json
from unittest.mock import patch

import litellm
import pytest
from arthur_common.models.llm_model_providers import (
    MessageRole,
    ModelProvider,
    OpenAIMessage,
)
from arthur_common.models.response_schemas import TaskResponse
from fastapi import HTTPException
from litellm import CustomStreamWrapper

from clients.llm.llm_client import PROMPT_TOO_LONG_DETAIL, PromptTooLongError
from repositories.agentic_prompts_repository import AgenticPromptRepository
from schemas.response_schemas import AgenticPromptRunResponse
from services.chatbot.api_call_service import ApiCallResult
from services.chatbot.tool_result_budget import (
    MAX_TOOL_RESULT_CHARS,
    NARROW_HINT,
    max_tool_result_chars,
)
from services.prompt.chat_completion_service import ChatCompletionService
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)
from tests.unit.routes.tasks.helpers import (
    final_response_events,
    make_stream,
    make_token_count_response,
    make_tool_call,
    parse_sse_event,
)
from utils.constants import ARTHUR_SYSTEM_TASK_ID, CHATBOT_PROMPT_NAME

# The chatbot runs on the default model provider, which is instance-wide state
pytestmark = pytest.mark.xdist_group("default_model_provider")

# Differs from the model the chatbot prompts are seeded with, so a test can tell
# the default apart from the stored model.
DEFAULT_MODEL = "claude-opus-5-5"


@pytest.fixture
def anthropic_default(client: GenaiEngineTestClientBase):
    """Make Anthropic the default model provider for the test, then remove both."""
    headers = client.authorized_user_api_key_headers
    response = client.base_client.put(
        "/api/v1/model_providers/anthropic",
        json={"api_key": "test-key"},
        headers=headers,
    )
    assert response.status_code == 201
    response = client.base_client.put(
        "/api/v1/default_model_provider",
        json={"provider": "anthropic", "model_name": DEFAULT_MODEL},
        headers=headers,
    )
    assert response.status_code == 204
    yield
    # the default first: the API refuses to delete the default provider's credentials
    client.base_client.delete("/api/v1/default_model_provider", headers=headers)
    client.base_client.delete("/api/v1/model_providers/anthropic", headers=headers)


def _get_chatbot_config(client: GenaiEngineTestClientBase):
    return client.base_client.get(
        "/api/v1/chatbot/config",
        headers=client.authorized_org_admin_api_key_headers,
    )


def _put_chatbot_config(client: GenaiEngineTestClientBase, body: dict):
    return client.base_client.put(
        "/api/v1/chatbot/config",
        json=body,
        headers=client.authorized_org_admin_api_key_headers,
    )


@pytest.mark.unit_tests
def test_chatbot_without_default_model_provider(client: GenaiEngineTestClientBase):
    headers = client.authorized_user_api_key_headers
    client.base_client.delete("/api/v1/default_model_provider", headers=headers)
    _, task = client.create_task("chatbot_task_no_default", is_agentic=True)

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "hello"}]},
        headers=headers,
    )
    assert response.status_code == 400
    assert "No default model provider is set" in response.json()["detail"]

    # the config has no model to show
    response = _get_chatbot_config(client)
    assert response.status_code == 200
    config = response.json()
    assert config["model_provider"] is None
    assert config["model_name"] is None


@pytest.mark.unit_tests
def test_chatbot_config_shows_default_model(
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
):
    response = _get_chatbot_config(client)
    assert response.status_code == 200
    config = response.json()
    assert config["model_provider"] == "anthropic"
    assert config["model_name"] == DEFAULT_MODEL
    assert "uses_default_model" not in config


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "body",
    [
        {"model_provider": "openai", "model_name": "gpt-4o"},
        {"model_name": "gpt-4o"},
        {"model_provider": "openai", "blacklist_endpoints": []},
    ],
)
def test_chatbot_config_rejects_a_model(
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
    body: dict,
):
    blacklist_before = _get_chatbot_config(client).json()["blacklist_endpoints"]

    response = _put_chatbot_config(client, body)
    assert response.status_code == 400
    assert "Model Providers page" in response.json()["detail"]
    # nothing in the request was applied
    assert _get_chatbot_config(client).json()["blacklist_endpoints"] == blacklist_before


@pytest.mark.unit_tests
def test_chatbot_config_updates_blacklist_only(
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
):
    try:
        response = _put_chatbot_config(
            client,
            {"blacklist_endpoints": ["/api/v2/tasks"]},
        )
        assert response.status_code == 200
        config = response.json()
        assert config["blacklist_endpoints"] == ["/api/v2/tasks"]
        assert config["model_name"] == DEFAULT_MODEL
    finally:
        _put_chatbot_config(client, {"blacklist_endpoints": []})


@pytest.mark.unit_tests
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_calls_default_not_stored_model(
    mock_stream,
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
):
    db = override_get_db_session()
    try:
        stored = AgenticPromptRepository(db).get_llm_item_by_tag(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=CHATBOT_PROMPT_NAME,
            tag="production",
        )
    finally:
        db.close()
    assert stored.model_name != DEFAULT_MODEL

    _, task = client.create_task("chatbot_task_default_model", is_agentic=True)
    mock_stream.return_value = make_stream(final_response_events("hi"))

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "hello"}]},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    prompt = mock_stream.call_args.args[0]
    assert (prompt.model_provider, prompt.model_name) == ("anthropic", DEFAULT_MODEL)


@pytest.mark.unit_tests
@patch(
    "repositories.model_provider_repository.ModelProviderRepository.get_model_provider_client",
    side_effect=HTTPException(
        status_code=400,
        detail="model provider anthropic is not configured",
    ),
)
def test_chatbot_no_provider_configured(
    mock_get_client,
    client: GenaiEngineTestClientBase,
    anthropic_default,
):
    """With a default set, a provider client that can't be built returns its error."""
    task_name = "chatbot_task_no_provider"
    _, task = client.create_task(task_name, is_agentic=True)

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "hello"}]},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "model provider anthropic is not configured"
    mock_get_client.assert_called_once()


@pytest.mark.unit_tests
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_simple_response(
    mock_stream,
    client: GenaiEngineTestClientBase,
    anthropic_default,
):
    task_name = "chatbot_task_simple_response"
    _, task = client.create_task(task_name, is_agentic=True)

    mock_stream.return_value = make_stream(
        final_response_events("Here are your results."),
    )

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "list my tasks"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    assert "final_response" in response.text
    assert "Here are your results." in response.text


@pytest.mark.unit_tests
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_search_tool_emits_search_complete(
    mock_stream,
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
):
    task_name = "chatbot_task_search_tool"
    _, task = client.create_task(task_name, is_agentic=True)

    search_tool_call = make_tool_call("tc1", "search_arthur_api", '{"query": "evals"}')
    search_response = AgenticPromptRunResponse(
        content=None,
        tool_calls=[search_tool_call],
        cost="0.0",
    ).model_dump_json()
    first_call_events = [f"event: final_response\ndata: {search_response}\n\n"]
    second_call_events = final_response_events("Found your evals.")

    responses = [make_stream(first_call_events), make_stream(second_call_events)]
    mock_stream.side_effect = lambda *args, **kwargs: responses.pop(0)

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "find my evals"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    assert "search_complete" in response.text
    assert "Found your evals." in response.text


@pytest.mark.unit_tests
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_tool_loop_reads_the_previous_iterations_cache(
    mock_stream,
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
):
    _, task = client.create_task("chatbot_task_prompt_caching", is_agentic=True)

    search_response = AgenticPromptRunResponse(
        content=None,
        tool_calls=[make_tool_call("tc1", "search_arthur_api", '{"query": "evals"}')],
        cost="0.0",
    ).model_dump_json()
    responses = [
        make_stream([f"event: final_response\ndata: {search_response}\n\n"]),
        make_stream(final_response_events("Found your evals.")),
    ]
    sent: list[list[dict]] = []

    def stream(prompt, llm_client, completion_request, **kwargs):
        # what stream_chat_completion would send the provider
        _, params = ChatCompletionService()._get_completion_params(
            prompt,
            completion_request,
        )
        kwargs["prepare_params"](params)
        sent.append(params["messages"])
        return responses.pop(0)

    mock_stream.side_effect = stream

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "find my evals"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    first, second = sent

    def marked(messages: list[dict]) -> list[int]:
        return [
            i
            for i, message in enumerate(messages)
            if "cache_control" in str(message.get("content"))
        ]

    # the system prompt, and the last message of each iteration
    assert marked(first) == [0, len(first) - 1]
    assert marked(second) == [0, len(second) - 1]
    assert second[-1]["role"] == "tool"
    # the second request re-sends the first one's messages, which it reads cached
    assert len(second) > len(first)


@pytest.mark.unit_tests
@patch("services.chatbot.api_call_service.ApiCallService.call")
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_api_tool_emits_tool_call_and_result(
    mock_stream,
    mock_api_call,
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
):
    task_name = "chatbot_task_api_tool"
    _, task = client.create_task(task_name, is_agentic=True)

    mock_api_call.return_value = ApiCallResult(
        method="GET",
        path="/api/v2/tasks",
        status_code=200,
        body='{"items": []}',
    )

    api_tool_call = make_tool_call(
        "tc2",
        "call_arthur_api",
        '{"method": "GET", "path": "/api/v2/tasks"}',
    )
    api_response = AgenticPromptRunResponse(
        content=None,
        tool_calls=[api_tool_call],
        cost="0.0",
    ).model_dump_json()
    first_call_events = [f"event: final_response\ndata: {api_response}\n\n"]
    second_call_events = final_response_events("You have no tasks.")

    responses = [make_stream(first_call_events), make_stream(second_call_events)]
    mock_stream.side_effect = lambda *args, **kwargs: responses.pop(0)

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "list my tasks"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    assert "tool_call" in response.text
    assert "tool_result" in response.text
    assert "You have no tasks." in response.text
    mock_api_call.assert_called_once()

    # Verify the enriched fields are present in the SSE events so the FE can rebuild
    # OpenAI-shaped history without re-fetching.
    tool_call_event = parse_sse_event(response.text, "tool_call")
    assert tool_call_event["tool_call_id"] == "tc2"
    assert tool_call_event["name"] == "call_arthur_api"
    assert json.loads(tool_call_event["arguments"]) == {
        "method": "GET",
        "path": "/api/v2/tasks",
    }

    tool_result_event = parse_sse_event(response.text, "tool_result")
    assert tool_result_event["tool_call_id"] == "tc2"
    assert tool_result_event["content"] == 'HTTP 200\n{"items": []}'


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.LLMClient.acount_tokens")
@patch("services.chatbot.base_chatbot_service.litellm.get_model_info")
@patch("services.chatbot.base_chatbot_service.BaseChatbotService.summarize_history")
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_emits_history_replace_when_over_token_limit(
    mock_stream,
    mock_summarize_history,
    mock_get_model_info,
    mock_acount_tokens,
    client: GenaiEngineTestClientBase,
    anthropic_default: None,
):
    task_name = "chatbot_task_history_replace_over"
    _, task = client.create_task(task_name, is_agentic=True)

    mock_stream.return_value = make_stream(final_response_events("Done."))
    mock_get_model_info.return_value = {"max_input_tokens": 10}
    mock_acount_tokens.return_value = make_token_count_response(1000)
    mock_summarize_history.return_value = [
        OpenAIMessage(role=MessageRole.SYSTEM, content="sys"),
        OpenAIMessage(
            role=MessageRole.AI,
            content="Summary of previous conversation:\nabc",
        ),
        OpenAIMessage(role=MessageRole.USER, content="kept user"),
        OpenAIMessage(role=MessageRole.AI, content="kept assistant"),
    ]

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "hi"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    assert "event: history_replace" in response.text

    replace_event = parse_sse_event(response.text, "history_replace")
    # System message must be stripped from the FE-bound history.
    assert all(m["role"] != "system" for m in replace_event["history"])
    assert replace_event["history"][0]["content"].startswith(
        "Summary of previous conversation:",
    )
    assert replace_event["history"][-1]["content"] == "kept assistant"
    mock_summarize_history.assert_called_once()


@pytest.mark.unit_tests
@patch("services.chatbot.api_call_service.ApiCallService.call")
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_caps_an_oversized_tool_result(
    mock_stream,
    mock_api_call,
    client: GenaiEngineTestClientBase,
    anthropic_default,
    create_agentic_task: TaskResponse,
):
    """A multi-megabyte API response reaches the model as a bounded preview."""
    task = create_agentic_task
    big_body = json.dumps(
        {"count": 50, "traces": [{"output_content": "a" * 120_000}] * 50},
    )
    mock_api_call.return_value = ApiCallResult(
        method="GET",
        path="/api/v1/traces",
        status_code=200,
        body=big_body,
    )
    api_tool_call = make_tool_call(
        "tc3",
        "call_arthur_api",
        '{"method": "GET", "path": "/api/v1/traces"}',
    )
    first_call_events = [
        "event: final_response\ndata: "
        + AgenticPromptRunResponse(
            content=None,
            tool_calls=[api_tool_call],
            cost="0.0",
        ).model_dump_json()
        + "\n\n",
    ]
    responses = [
        make_stream(first_call_events),
        make_stream(final_response_events("Here is a summary.")),
    ]
    prompts = []

    def next_stream(prompt, *args, **kwargs):
        prompts.append(prompt)
        return responses.pop(0)

    mock_stream.side_effect = next_stream

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "show my traces"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    assert "Here is a summary." in response.text
    # The loop appends its final answer to the same prompt afterwards, so find by role
    tool_message = next(
        m for m in prompts[1].messages if m.role == MessageRole.TOOL.value
    )
    assert len(big_body) > 6_000_000
    assert len(tool_message.content) <= MAX_TOOL_RESULT_CHARS
    assert NARROW_HINT in tool_message.content
    # The browser gets the same preview, not the full body
    assert parse_sse_event(response.text, "tool_result")["content"] == (
        tool_message.content
    )


@pytest.mark.unit_tests
@patch(
    "services.chatbot.base_chatbot_service.model_input_window",
    return_value=8_192,
)
@patch("services.chatbot.api_call_service.ApiCallService.call")
@patch(
    "services.prompt.chat_completion_service.ChatCompletionService.stream_chat_completion",
)
def test_chatbot_caps_a_tool_result_to_a_small_model_window(
    mock_stream,
    mock_api_call,
    _,
    client: GenaiEngineTestClientBase,
    anthropic_default,
    create_agentic_task: TaskResponse,
):
    """On a model with an 8,192-token window, one result stays within its share."""
    task = create_agentic_task
    mock_api_call.return_value = ApiCallResult(
        method="GET",
        path="/api/v1/traces",
        status_code=200,
        body=json.dumps(
            {"count": 50, "traces": [{"output_content": "a" * 2_000}] * 50}
        ),
    )
    first_call_events = [
        "event: final_response\ndata: "
        + AgenticPromptRunResponse(
            content=None,
            tool_calls=[
                make_tool_call(
                    "tc4",
                    "call_arthur_api",
                    '{"method": "GET", "path": "/api/v1/traces"}',
                ),
            ],
            cost="0.0",
        ).model_dump_json()
        + "\n\n",
    ]
    responses = [
        make_stream(first_call_events),
        make_stream(final_response_events("Here is a summary.")),
    ]
    prompts = []

    def next_stream(prompt, *args, **kwargs):
        prompts.append(prompt)
        return responses.pop(0)

    mock_stream.side_effect = next_stream

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "show my traces"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    tool_message = next(
        m for m in prompts[1].messages if m.role == MessageRole.TOOL.value
    )
    assert len(tool_message.content) <= max_tool_result_chars(8_192)
    assert NARROW_HINT in tool_message.content


@pytest.mark.unit_tests
@patch(
    "clients.llm.llm_client.LLMClient.acompletion",
    side_effect=PromptTooLongError(
        model="anthropic/claude-opus-5-5",
        provider=ModelProvider.ANTHROPIC,
    ),
)
def test_chatbot_prompt_too_long_shows_a_plain_message(
    _,
    client: GenaiEngineTestClientBase,
    anthropic_default,
    create_agentic_task: TaskResponse,
):
    task = create_agentic_task

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "hello"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    assert f"event: error\ndata: {PROMPT_TOO_LONG_DETAIL}" in response.text
    assert "Bad request to provider" not in response.text


class _StreamFailingOnFirstRead(CustomStreamWrapper):
    """A stream whose provider request only runs, and fails, when first read."""

    def __init__(self) -> None:
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise litellm.ContextWindowExceededError(
            message="prompt is too long: 2556402 tokens > 1000000 maximum",
            model="claude-opus-5-5",
            llm_provider="anthropic",
        )


@pytest.mark.unit_tests
@patch(
    "clients.llm.llm_client.LLMClient.acompletion",
    return_value=_StreamFailingOnFirstRead(),
)
def test_chatbot_prompt_too_long_while_streaming_shows_a_plain_message(
    _,
    client: GenaiEngineTestClientBase,
    anthropic_default,
    create_agentic_task: TaskResponse,
):
    task = create_agentic_task

    response = client.base_client.post(
        f"/api/v1/tasks/{task.id}/chatbot/stream",
        json={"history": [{"role": "user", "content": "hello"}]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    assert f"event: error\ndata: {PROMPT_TOO_LONG_DETAIL}" in response.text
    assert "2556402" not in response.text
