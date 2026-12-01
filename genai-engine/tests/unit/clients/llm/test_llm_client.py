import functools
import json
import logging
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
from arthur_common.models.llm_model_providers import ModelProvider
from litellm.litellm_core_utils.fallback_generalizations import (
    get_fallback_generalization_rules,
    set_fallback_generalizations,
)
from litellm.litellm_core_utils.get_model_cost_map import (
    GetModelCostMap,
    _cost_map_source_info,
    adopt_model_cost_map,
    get_model_cost_map,
)
from litellm.types.utils import ModelResponse, TokenCountResponse, Usage
from pydantic import BaseModel, Field

from clients.llm import llm_client as llm_client_module
from clients.llm.llm_client import LLMClient, LLMModelResponse
from utils.constants import DEFAULT_ORG_ID
from utils.token_count import compute_cost_from_tokens


def _make_token_count_response(total: int = 42) -> TokenCountResponse:
    return TokenCountResponse(
        total_tokens=total,
        request_model="test-model",
        model_used="test-model",
        tokenizer_type="test",
    )


class TestGetWeatherResponseClass(BaseModel):
    city: str = Field(..., description="The city to get the weather for.")
    temperature: int = Field(
        ...,
        description="The temperature in farenheit for the city.",
    )


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost")
@patch("clients.llm.llm_client.litellm.completion")
def test_llm_client_completion_response_format(
    mock_completion,
    mock_completion_cost,
):
    """
    Tests the LLM Client properly returns the BaseModel proivded for structured outputs
    or a ModelResponse for json_schema outputs/unstructured outputs
    """
    # create the mock llm client
    llm_client = LLMClient(provider="openai", api_key="test-key")

    # unstructured outputs response
    mock_response = MagicMock(spec=ModelResponse)
    mock_response.choices = [MagicMock()]
    mock_response.choices[0].message = {
        "content": "Test response",
    }
    mock_completion.return_value = mock_response
    mock_completion_cost.return_value = 0.000123

    completion_request = {
        "messages": [{"role": "user", "content": "Hello"}],
    }

    response = llm_client.completion(
        model="openai/gpt-4o",
        org_id=DEFAULT_ORG_ID,
        **completion_request,
    )
    assert isinstance(response, LLMModelResponse)
    assert isinstance(response.response, ModelResponse)
    assert response.response.choices[0].message.get("content") == "Test response"
    assert response.cost == "0.000123"

    # Test json_schema structured outputs
    completion_request["response_format"] = (
        {
            "type": "json_schema",
            "json_schema": {
                "name": "user_schema",
                "description": "User information",
                "schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "User's name"},
                    },
                    "required": ["name"],
                },
            },
        },
    )
    mock_response.choices[0].message = {
        "content": '{"name": "John Doe"}',
    }

    response = llm_client.completion(
        model="openai/gpt-4o",
        org_id=DEFAULT_ORG_ID,
        **completion_request,
    )
    assert isinstance(response, LLMModelResponse)
    assert isinstance(response.response, ModelResponse)
    assert response.response.choices[0].message.get("content") == '{"name": "John Doe"}'
    assert response.cost == "0.000123"

    # Test pydantic response format
    completion_request["response_format"] = TestGetWeatherResponseClass
    mock_response.choices[0].message = {
        "content": '{"city": "New York", "temperature": 70}',
    }

    response = llm_client.completion(
        model="openai/gpt-4o",
        org_id=DEFAULT_ORG_ID,
        **completion_request,
    )
    assert isinstance(response, LLMModelResponse)
    assert response.structured_output_response is not None
    assert isinstance(response.structured_output_response, TestGetWeatherResponseClass)
    assert response.structured_output_response.city == "New York"
    assert response.structured_output_response.temperature == 70
    assert response.cost == "0.000123"


# ---------------------------------------------------------------------------
# completion / acompletion with tools — run LiteLLM for real (via its built-in
# mock_response) instead of patching it out.
#
# Regression coverage for UP-5288: whenever `tools` is passed, LiteLLM imports
# its MCP gateway handler, which since 1.106.0 needs the `mcp` package from the
# litellm[mcp] extra. Every tool-calling feature (AI Assistant, playground,
# experiments) 500'd while the mocked tests above stayed green.
# ---------------------------------------------------------------------------

_FUNCTION_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "parameters": {"type": "object", "properties": {}},
    },
}


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.record_org_token_usage")
@patch("clients.llm.llm_client.enforce_token_quota")
def test_llm_client_completion_with_tools(
    mock_enforce_token_quota,
    mock_record_org_token_usage,
):
    llm_client = LLMClient(provider=ModelProvider.OPENAI, api_key="test-key")

    response = llm_client.completion(
        model="openai/gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello"}],
        tools=[_FUNCTION_TOOL],
        mock_response="Test response",
        org_id=DEFAULT_ORG_ID,
    )

    assert response.response.choices[0].message.get("content") == "Test response"


@pytest.mark.unit_tests
@pytest.mark.asyncio
@patch("clients.llm.llm_client.record_org_token_usage")
@patch("clients.llm.llm_client.enforce_token_quota")
async def test_llm_client_acompletion_with_tools(
    mock_enforce_token_quota,
    mock_record_org_token_usage,
):
    llm_client = LLMClient(provider=ModelProvider.OPENAI, api_key="test-key")

    response = await llm_client.acompletion(
        model="openai/gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello"}],
        tools=[_FUNCTION_TOOL],
        mock_response="Test response",
        org_id=DEFAULT_ORG_ID,
    )

    assert response.choices[0].message.get("content") == "Test response"


# ---------------------------------------------------------------------------
# acount_tokens — verify provider-specific kwargs are forwarded to LiteLLM.
#
# Regression coverage for the fix in src/clients/llm/llm_client.py that routes
# acount_tokens through _add_provider_credentials, matching completion /
# acompletion. Before the fix, only api_key + api_base were forwarded, which
# broke summarize_and_emit_replace on every non-OpenAI provider.
# ---------------------------------------------------------------------------


@pytest.mark.unit_tests
@pytest.mark.asyncio
async def test_acount_tokens_forwards_provider_credentials():
    """Single consolidated coverage for the acount_tokens credential-routing fix.

    Each sub-case re-instantiates the AsyncMock for litellm.acount_tokens via a
    fresh ``patch(...)`` context so we get a clean call history per provider,
    while keeping fixture setup (helper, imports, asyncio marker) amortized.

    Sub-case label is asserted alongside each check so a failure pinpoints the
    provider that regressed.
    """
    vertex_creds = {"type": "service_account", "project_id": "my-project"}
    messages = [{"role": "user", "content": "hi"}]

    # ---- OpenAI ---------------------------------------------------------
    case = "openai"
    with patch(
        "clients.llm.llm_client.litellm.acount_tokens",
        new_callable=AsyncMock,
    ) as mock_acount_tokens:
        mock_acount_tokens.return_value = _make_token_count_response()
        llm_client = LLMClient(provider=ModelProvider.OPENAI, api_key="openai-key")

        result = await llm_client.acount_tokens(
            model="openai/gpt-4o",
            messages=messages,
        )

        assert isinstance(result, TokenCountResponse), case
        mock_acount_tokens.assert_awaited_once()
        kwargs = mock_acount_tokens.await_args.kwargs
        assert kwargs["model"] == "openai/gpt-4o", case
        assert kwargs["messages"] == messages, case
        assert kwargs["api_key"] == "openai-key", case
        # No Azure / Vertex / Bedrock keys should be present for OpenAI.
        for forbidden in (
            "api_version",
            "api_base",
            "vertex_project",
            "vertex_location",
            "vertex_credentials",
            "aws_access_key_id",
            "aws_secret_access_key",
            "aws_region_name",
        ):
            assert forbidden not in kwargs, f"{case}: unexpected kwarg {forbidden}"

    # ---- Azure (success) ------------------------------------------------
    case = "azure"
    with patch(
        "clients.llm.llm_client.litellm.acount_tokens",
        new_callable=AsyncMock,
    ) as mock_acount_tokens:
        mock_acount_tokens.return_value = _make_token_count_response()
        llm_client = LLMClient(
            provider=ModelProvider.AZURE,
            api_key="azure-key",
            api_base="https://example.openai.azure.com",
            api_version="2024-02-15-preview",
        )

        await llm_client.acount_tokens(
            model="azure/gpt-4o",
            messages=messages,
        )

        mock_acount_tokens.assert_awaited_once()
        kwargs = mock_acount_tokens.await_args.kwargs
        assert kwargs["api_key"] == "azure-key", case
        assert kwargs["api_base"] == "https://example.openai.azure.com", case
        assert kwargs["api_version"] == "2024-02-15-preview", case

    # ---- Azure (missing api_version raises BEFORE the await) ------------
    case = "azure-missing-api-version"
    with patch(
        "clients.llm.llm_client.litellm.acount_tokens",
        new_callable=AsyncMock,
    ) as mock_acount_tokens:
        llm_client = LLMClient(
            provider=ModelProvider.AZURE,
            api_key="azure-key",
            api_base="https://example.openai.azure.com",
            api_version=None,
        )

        with pytest.raises(
            ValueError,
            match="api_version is required for Azure provider",
        ):
            await llm_client.acount_tokens(
                model="azure/gpt-4o",
                messages=messages,
            )

        mock_acount_tokens.assert_not_awaited(), case

    # ---- Vertex AI ------------------------------------------------------
    case = "vertex_ai"
    with patch(
        "clients.llm.llm_client.litellm.acount_tokens",
        new_callable=AsyncMock,
    ) as mock_acount_tokens:
        mock_acount_tokens.return_value = _make_token_count_response()
        llm_client = LLMClient(
            provider=ModelProvider.VERTEX_AI,
            project_id="my-project",
            region="us-central1",
            vertex_credentials=vertex_creds,
        )

        await llm_client.acount_tokens(
            model="vertex_ai/gemini-pro",
            messages=messages,
        )

        mock_acount_tokens.assert_awaited_once()
        kwargs = mock_acount_tokens.await_args.kwargs
        assert kwargs["vertex_project"] == "my-project", case
        assert kwargs["vertex_location"] == "us-central1", case
        assert kwargs["vertex_credentials"] == vertex_creds, case

    # ---- Bedrock --------------------------------------------------------
    case = "bedrock"
    with patch(
        "clients.llm.llm_client.litellm.acount_tokens",
        new_callable=AsyncMock,
    ) as mock_acount_tokens:
        mock_acount_tokens.return_value = _make_token_count_response()
        llm_client = LLMClient(
            provider=ModelProvider.BEDROCK,
            region="us-east-1",
            aws_bedrock_credentials={
                "aws_access_key_id": "AKIAFAKE",
                "aws_secret_access_key": "SECRET",
            },
        )

        await llm_client.acount_tokens(
            model="bedrock/anthropic.claude-3-sonnet-20240229-v1:0",
            messages=messages,
        )

        mock_acount_tokens.assert_awaited_once()
        kwargs = mock_acount_tokens.await_args.kwargs
        assert kwargs["aws_access_key_id"] == "AKIAFAKE", case
        assert kwargs["aws_secret_access_key"] == "SECRET", case
        assert kwargs["aws_region_name"] == "us-east-1", case


# ---------------------------------------------------------------------------
# refresh_models_and_prices — run LiteLLM's reload for real against a fake
# price-map download.
#
# Regression coverage for UP-5494: the 8-hourly refresh downloaded the price
# map but only rebuilt the model list from it, so cost calculation kept the
# prices from process start until the engine was restarted.
# ---------------------------------------------------------------------------

REPRICED_MODEL = "gpt-4o-mini"
DROPPED_MODEL = "gpt-3.5-turbo-0125"
REGISTERED_MODEL = "arthur-test-registered-model"
NEW_INPUT_COST_PER_TOKEN = 0.001
NEW_OUTPUT_COST_PER_TOKEN = 0.002


@pytest.fixture
def restore_price_map():
    """Put LiteLLM's process-wide price map and the engine's model list back after a refresh."""
    model_cost = litellm.model_cost
    loaded_catalog = GetModelCostMap._loaded_catalog
    loaded_catalog_fields = GetModelCostMap._loaded_catalog_fields
    source_info = dict(vars(_cost_map_source_info))
    generalization_rules = get_fallback_generalization_rules()
    supported_text_models = llm_client_module.SUPPORTED_TEXT_MODELS
    supported_models_source = llm_client_module._supported_models_source
    registered_model_cost = dict(litellm.utils._runtime_registered_model_cost)
    yield
    # before the map is put back, which re-applies these registrations to it
    litellm.utils._runtime_registered_model_cost.clear()
    litellm.utils._runtime_registered_model_cost.update(registered_model_cost)
    set_fallback_generalizations(generalization_rules)
    GetModelCostMap._loaded_catalog = loaded_catalog
    GetModelCostMap._loaded_catalog_fields = loaded_catalog_fields
    vars(_cost_map_source_info).clear()
    vars(_cost_map_source_info).update(source_info)
    adopt_model_cost_map(model_cost)
    llm_client_module.SUPPORTED_TEXT_MODELS = supported_text_models
    llm_client_module._supported_models_source = supported_models_source


def _serve_price_map(monkeypatch, status_code: int, body: bytes = b"") -> list:
    """Answer the refresh's download with the given response; returns the requests it made."""
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status_code, content=body)

    # The environment running the tests may itself be offline (the OSS scanner image is).
    monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
    monkeypatch.delenv("LITELLM_OFFLINE_MODE", raising=False)
    monkeypatch.setattr(
        llm_client_module.httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
    )
    return requests


def _changed_price_map() -> bytes:
    """LiteLLM's bundled price map with one model repriced and another removed."""
    price_map = GetModelCostMap.load_local_model_cost_map()
    price_map[REPRICED_MODEL]["input_cost_per_token"] = NEW_INPUT_COST_PER_TOKEN
    price_map[REPRICED_MODEL]["output_cost_per_token"] = NEW_OUTPUT_COST_PER_TOKEN
    del price_map[DROPPED_MODEL]
    return json.dumps(price_map).encode()


def _cost_of_1000_in_100_out() -> tuple[float | None, str]:
    """REPRICED_MODEL's cost through both of the engine's cost paths."""
    response = ModelResponse(
        model=REPRICED_MODEL,
        usage=Usage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100),
    )
    return (
        compute_cost_from_tokens(REPRICED_MODEL, input_tokens=1000, output_tokens=100),
        LLMClient(provider=ModelProvider.OPENAI).calculate_cost(response),
    )


@pytest.mark.unit_tests
def test_refresh_updates_prices_and_model_list_from_one_download(
    monkeypatch,
    restore_price_map,
):
    expected = 1000 * NEW_INPUT_COST_PER_TOKEN + 100 * NEW_OUTPUT_COST_PER_TOKEN
    # Pricing before the refresh also fills LiteLLM's model-info caches with the old price.
    assert _cost_of_1000_in_100_out()[0] != pytest.approx(expected)
    requests = _serve_price_map(monkeypatch, 200, _changed_price_map())

    llm_client_module.refresh_models_and_prices()

    span_cost, completion_cost = _cost_of_1000_in_100_out()
    assert span_cost == pytest.approx(expected)
    assert completion_cost == f"{expected:.6f}"

    openai_models = llm_client_module.get_static_catalog(ModelProvider.OPENAI)
    assert REPRICED_MODEL in openai_models
    assert DROPPED_MODEL not in openai_models
    assert len(requests) == 1


@pytest.mark.unit_tests
def test_refresh_lists_chat_models_added_with_register_model(
    monkeypatch,
    restore_price_map,
):
    # A self-hosted model priced at runtime; LiteLLM keeps it across reloads of its map.
    # Registered on a copy of the map, so the one restore_price_map puts back is untouched.
    adopt_model_cost_map(dict(litellm.model_cost))
    litellm.register_model(
        {
            f"{ModelProvider.VLLM.value}/{REGISTERED_MODEL}": {
                "litellm_provider": ModelProvider.VLLM.value,
                "mode": "chat",
                "input_cost_per_token": NEW_INPUT_COST_PER_TOKEN,
                "output_cost_per_token": NEW_OUTPUT_COST_PER_TOKEN,
            },
        },
    )
    _serve_price_map(monkeypatch, 200, _changed_price_map())

    llm_client_module.refresh_models_and_prices()

    assert llm_client_module.get_static_catalog(ModelProvider.VLLM) == [
        REGISTERED_MODEL,
    ]
    assert DROPPED_MODEL not in llm_client_module.get_static_catalog(
        ModelProvider.OPENAI,
    )


@pytest.mark.unit_tests
def test_supported_models_skips_malformed_entries():
    # One malformed upstream entry must not fail the refresh and leave prices stale.
    models = llm_client_module.supported_models(
        {
            "no-provider-model": {"mode": "chat"},
            "mistyped-provider-model": {"mode": "chat", "litellm_provider": ["openai"]},
            "not-an-entry": "chat",
            REPRICED_MODEL: {"mode": "chat", "litellm_provider": "openai"},
        },
    )

    assert models == {"openai": [REPRICED_MODEL]}


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "status_code, body, reason",
    [
        (404, b"", "HTTP 404"),
        (200, b"not json", "invalid JSON"),
        (
            200,
            json.dumps({REPRICED_MODEL: {"input_cost_per_token": 0.001}}).encode(),
            "failed integrity validation",
        ),
    ],
    ids=["download fails", "download is not JSON", "download is not a full price map"],
)
def test_failed_refresh_keeps_prices_and_model_list(
    monkeypatch,
    caplog,
    restore_price_map,
    status_code,
    body,
    reason,
):
    model_cost = litellm.model_cost
    supported_text_models = llm_client_module.SUPPORTED_TEXT_MODELS
    cost = _cost_of_1000_in_100_out()
    _serve_price_map(monkeypatch, status_code, body)

    with caplog.at_level(logging.WARNING, logger="clients.llm.llm_client"):
        llm_client_module.refresh_models_and_prices()

    assert litellm.model_cost is model_cost
    assert llm_client_module.SUPPORTED_TEXT_MODELS is supported_text_models
    assert _cost_of_1000_in_100_out() == cost
    assert any(reason in record.message for record in caplog.records)


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "env_var",
    ["LITELLM_LOCAL_MODEL_COST_MAP", "LITELLM_OFFLINE_MODE"],
)
def test_refresh_uses_bundled_price_map_without_a_download_when_offline(
    monkeypatch,
    restore_price_map,
    env_var,
):
    # Start from downloaded prices, so the bundled ones are a visible change.
    requests = _serve_price_map(monkeypatch, 200, _changed_price_map())
    llm_client_module.refresh_models_and_prices()
    assert len(requests) == 1

    monkeypatch.setenv(env_var, "true")
    llm_client_module.refresh_models_and_prices()

    assert len(requests) == 1
    bundled = GetModelCostMap.load_local_model_cost_map()[REPRICED_MODEL]
    expected = (
        1000 * bundled["input_cost_per_token"] + 100 * bundled["output_cost_per_token"]
    )
    assert _cost_of_1000_in_100_out()[0] == pytest.approx(expected)
    assert DROPPED_MODEL in llm_client_module.get_static_catalog(ModelProvider.OPENAI)


@pytest.mark.unit_tests
def test_model_list_follows_the_price_map_litellm_swaps_in_after_a_failed_startup_download(
    monkeypatch,
    restore_price_map,
):
    # LiteLLM's own start-up load, run for real: the first download fails, so it falls back
    # to its bundled map, then its background retry downloads the map and swaps it in.
    responses = iter(
        [httpx.Response(503), httpx.Response(200, content=_changed_price_map())],
    )
    transport = httpx.MockTransport(lambda request: next(responses))
    monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
    monkeypatch.delenv("LITELLM_OFFLINE_MODE", raising=False)
    threads_before = set(threading.enumerate())

    with httpx.Client(transport=transport) as client:
        get_model_cost_map(
            url=litellm.model_cost_map_url,
            sleep=lambda seconds: None,
            client=client,
        )
        for retry_thread in set(threading.enumerate()) - threads_before:
            retry_thread.join()

    assert litellm.model_cost[REPRICED_MODEL]["input_cost_per_token"] == (
        NEW_INPUT_COST_PER_TOKEN
    )
    openai_models = llm_client_module.get_static_catalog(ModelProvider.OPENAI)
    assert REPRICED_MODEL in openai_models
    assert DROPPED_MODEL not in openai_models


@pytest.mark.unit_tests
def test_model_list_is_kept_when_it_cannot_be_built_from_a_swapped_price_map(
    monkeypatch,
    caplog,
    restore_price_map,
):
    supported_text_models = llm_client_module.get_supported_text_models()
    supported_models = MagicMock(side_effect=ValueError("malformed entry"))
    monkeypatch.setattr(llm_client_module, "supported_models", supported_models)
    adopt_model_cost_map(dict(litellm.model_cost))

    with caplog.at_level(logging.WARNING, logger="clients.llm.llm_client"):
        assert llm_client_module.get_supported_text_models() is supported_text_models
        assert llm_client_module.get_supported_text_models() is supported_text_models

    # The failed build is reported once, not retried on every read.
    supported_models.assert_called_once()
    assert any("malformed entry" in record.message for record in caplog.records)
