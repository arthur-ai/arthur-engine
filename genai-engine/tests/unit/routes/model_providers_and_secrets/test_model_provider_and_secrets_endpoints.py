import os
from unittest.mock import MagicMock, patch

import pytest
from arthur_common.models.llm_model_providers import ModelProvider
from litellm.types.utils import ModelResponse

from clients.llm.llm_client import get_supported_text_models
from db_models.secret_storage_models import DatabaseSecretStorage
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost")
def test_model_provider_lifecycle(
    mock_completion_cost,
    client: GenaiEngineTestClientBase,
    monkeypatch,
):
    mock_completion_cost.return_value = 0.001234

    # other tests configure providers without removing them; start from none
    for provider in ModelProvider:
        response = client.base_client.delete(
            f"/api/v1/model_providers/{provider.value}",
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 204

    # first validate listing providers shows all disabled
    response = client.base_client.get(
        f"/api/v1/model_providers",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    assert len(response.json()["providers"]) == len(ModelProvider)
    for provider in response.json()["providers"]:
        assert provider["provider"] in ModelProvider
        assert not provider["enabled"]

    # enable the openai provider
    response = client.base_client.put(
        f"/api/v1/model_providers/openai",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # first validate all are disabled except openai
    response = client.base_client.get(
        f"/api/v1/model_providers",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    assert len(response.json()["providers"]) == len(ModelProvider)
    for provider in response.json()["providers"]:
        assert provider["provider"] in ModelProvider
        assert (
            provider["enabled"]
            if provider["provider"] == ModelProvider.OPENAI
            else not provider["enabled"]
        )

    # validate we can list models for the provider
    # mock returned list
    monkeypatch.setitem(
        get_supported_text_models(),
        ModelProvider.OPENAI,
        ["gpt-5", "gpt-4.1"],
    )
    response = client.base_client.get(
        f"/api/v1/model_providers/openai/available_models",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    assert response.json()["provider"] == "openai"
    assert response.json()["available_models"] == ["gpt-5", "gpt-4.1"]

    # validate we can cannot list models for disabled provider
    response = client.base_client.get(
        f"/api/v1/model_providers/anthropic/available_models",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # enable the anthropic provider
    response = client.base_client.put(
        f"/api/v1/model_providers/anthropic",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # first validate all are disabled except openai and anthropic
    response = client.base_client.get(
        f"/api/v1/model_providers",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    assert len(response.json()["providers"]) == len(ModelProvider)
    for provider in response.json()["providers"]:
        assert provider["provider"] in ModelProvider
        assert (
            provider["enabled"]
            if provider["provider"] in [ModelProvider.OPENAI, ModelProvider.ANTHROPIC]
            else not provider["enabled"]
        )

    # overwrite the openai provider
    response = client.base_client.put(
        f"/api/v1/model_providers/openai",
        json={"api_key": "test-key2"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # remove the openai provider
    response = client.base_client.delete(
        f"/api/v1/model_providers/openai",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 204

    # first validate all are disabled except anthropic
    response = client.base_client.get(
        f"/api/v1/model_providers",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    assert len(response.json()["providers"]) == len(ModelProvider)
    for provider in response.json()["providers"]:
        assert provider["provider"] in ModelProvider
        assert (
            provider["enabled"]
            if provider["provider"] == ModelProvider.ANTHROPIC
            else not provider["enabled"]
        )


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost")
def test_secret_rotation(mock_completion_cost, client: GenaiEngineTestClientBase):
    mock_completion_cost.return_value = 0.001234
    # set the encryption key to key1
    with patch.dict(
        os.environ,
        {"GENAI_ENGINE_SECRET_STORE_KEY": "originalEncryptionKey"},
    ):
        # enable the openai provider
        response = client.base_client.put(
            f"/api/v1/model_providers/openai",
            json={"api_key": "openaiKey"},
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 201

        # Mock litellm.completion to verify the API key is passed correctly
        with patch("litellm.completion") as mock_litellm_completion:
            # Configure the mock to return a successful response
            mock_response = MagicMock(spec=ModelResponse)
            mock_response.choices = [MagicMock()]
            mock_message = MagicMock()
            mock_message.content = "test response"
            mock_message.tool_calls = None
            mock_response.choices[0].message = mock_message
            mock_litellm_completion.return_value = mock_response

            # run a completion to verify the api key is retrieved as key1
            completion_request = {
                "model_provider": "openai",
                "model_name": "gpt-3.5-turbo",
                "messages": [{"role": "user", "content": "Hello"}],
                "completion_request": {"stream": False},
            }

            response = client.base_client.post(
                "/api/v1/completions",
                json=completion_request,
                headers=client.authorized_user_api_key_headers,
            )
            assert response.status_code == 200

            # Verify that litellm.completion was called with the correct API key
            mock_litellm_completion.assert_called_once()
            call_args = mock_litellm_completion.call_args
            assert call_args[1]["api_key"] == "openaiKey"

    # Phase 2: Rotate secrets with new key format
    with patch.dict(
        os.environ,
        {"GENAI_ENGINE_SECRET_STORE_KEY": "newKey::originalEncryptionKey"},
    ):
        # Call the secrets rotation API with invalid role
        response = client.base_client.post(
            "/api/v1/secrets/rotation",
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 403

        # Call the secrets rotation API with org admin
        response = client.base_client.post(
            "/api/v1/secrets/rotation",
            headers=client.authorized_org_admin_api_key_headers,
        )
        assert response.status_code == 204

    # Phase 3: Use only the new key and verify completion still works
    with patch.dict(
        os.environ,
        {"GENAI_ENGINE_SECRET_STORE_KEY": "newKey"},
    ):
        # Mock litellm.completion to verify the API key is still correctly retrieved
        with patch("litellm.completion") as mock_litellm_completion_after_rotation:
            # Configure the mock to return a successful response
            mock_response = MagicMock(spec=ModelResponse)
            mock_response.choices = [MagicMock()]
            mock_message = MagicMock()
            mock_message.content = "test response after rotation"
            mock_message.tool_calls = None
            mock_response.choices[0].message = mock_message
            mock_litellm_completion_after_rotation.return_value = mock_response

            # run a completion to verify the api key is still retrieved as key1 after rotation
            completion_request = {
                "model_provider": "openai",
                "model_name": "gpt-3.5-turbo",
                "messages": [{"role": "user", "content": "Hello after rotation"}],
                "completion_request": {"stream": False},
            }

            response = client.base_client.post(
                "/api/v1/completions",
                json=completion_request,
                headers=client.authorized_user_api_key_headers,
            )
            assert response.status_code == 200

            # Verify that litellm.completion was called with the correct API key after rotation
            mock_litellm_completion_after_rotation.assert_called_once()
            call_args = mock_litellm_completion_after_rotation.call_args
            assert call_args[1]["api_key"] == "openaiKey"


@pytest.mark.unit_tests
def test_put_model_provider_validations(client: GenaiEngineTestClientBase):
    # verify attempting to add an api key for vertex ai fails
    response = client.base_client.put(
        f"/api/v1/model_providers/vertex_ai",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # verify attempting to add an aws access key without a secret access key fails for bedrock
    response = client.base_client.put(
        f"/api/v1/model_providers/bedrock",
        json={"aws_access_key_id": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # verify attempting to add an aws secret access key without an aws access key fails for bedrock
    response = client.base_client.put(
        f"/api/v1/model_providers/bedrock",
        json={"aws_secret_access_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # verify other providers outside of bedrock fail if no api key is provided
    response = client.base_client.put(
        f"/api/v1/model_providers/anthropic",
        json={},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400


@pytest.mark.unit_tests
def test_setting_vertex_ai_provider_credentials(client: GenaiEngineTestClientBase):
    db_session = override_get_db_session()

    # Enabling vertex ai without any credentials should work since it will default to using the default credentials
    response = client.base_client.put(
        f"/api/v1/model_providers/vertex_ai",
        json={},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Enabling vertex ai with json credentials file
    response = client.base_client.put(
        f"/api/v1/model_providers/vertex_ai",
        json={
            "credentials_file": {
                "type": "service_account",
                "project_id": "test-project",
                "private_key_id": "test-key",
                "private_key": "test-key",
                "client_email": "test-email",
                "client_id": "test-id",
                "auth_uri": "test-auth-uri",
                "token_uri": "test-token-uri",
                "auth_provider_x509_cert_url": "test-auth-provider-x509-cert-url",
                "client_x509_cert_url": "test-client-x509-cert-url",
                "universe_domain": "test-universe-domain",
            },
        },
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Verify adding other models does not set vertex ai credentials
    response = client.base_client.put(
        f"/api/v1/model_providers/anthropic",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Verify in the database that aws_bedrock_credentials is None for other providers
    secret = (
        db_session.query(DatabaseSecretStorage)
        .filter(DatabaseSecretStorage.name == "anthropic")
        .first()
    )
    assert secret is not None
    assert secret.vertex_credentials is None

    # Cleanup
    response = client.base_client.delete(
        f"/api/v1/model_providers/vertex_ai",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 204

    db_session.close()


@pytest.mark.unit_tests
def test_setting_bedrock_provider_credentials(client: GenaiEngineTestClientBase):
    db_session = override_get_db_session()

    # Enabling bedrock with no credentials should work because it will default to using attached credentials
    response = client.base_client.put(
        f"/api/v1/model_providers/bedrock",
        json={},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Enabling bedrock with an api key
    response = client.base_client.put(
        f"/api/v1/model_providers/bedrock",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Enabling bedrock with access key, secret access key and optional region
    response = client.base_client.put(
        f"/api/v1/model_providers/bedrock",
        json={
            "aws_access_key_id": "test-key",
            "aws_secret_access_key": "test-key",
            "region": "us-east-1",
        },
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Enabling bedrock with endpoint
    response = client.base_client.put(
        f"/api/v1/model_providers/bedrock",
        json={"aws_bedrock_runtime_endpoint": "test-endpoint"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Enabling bedrock with role and session name
    response = client.base_client.put(
        f"/api/v1/model_providers/bedrock",
        json={"aws_role_name": "test-role", "aws_session_name": "test-session"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Verify adding other models does not set bedrock credentials
    response = client.base_client.put(
        f"/api/v1/model_providers/anthropic",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Verify in the database that aws_bedrock_credentials is None for other providers
    secret = (
        db_session.query(DatabaseSecretStorage)
        .filter(DatabaseSecretStorage.name == "anthropic")
        .first()
    )
    assert secret is not None
    assert secret.aws_bedrock_credentials is None

    # Cleanup
    response = client.base_client.delete(
        f"/api/v1/model_providers/bedrock",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 204

    db_session.close()


@pytest.mark.unit_tests
def test_setting_vllm_provider_credentials(client: GenaiEngineTestClientBase):
    db_session = override_get_db_session()

    # Enabling vllm with no credentials should fail since api_base is required
    response = client.base_client.put(
        f"/api/v1/model_providers/hosted_vllm",
        json={},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # Enabling vllm with only api_base should work
    response = client.base_client.put(
        f"/api/v1/model_providers/hosted_vllm",
        json={"api_base": "test-api-base"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Enabling vllm with api_base and api_key should work
    response = client.base_client.put(
        f"/api/v1/model_providers/hosted_vllm",
        json={
            "api_base": "test-api-base",
            "api_key": "test-api-key",
        },
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Enabling vllm with just an api_key should fail
    response = client.base_client.put(
        f"/api/v1/model_providers/hosted_vllm",
        json={"api_key": "test-api-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # Verify adding other models does not set vertex ai credentials
    response = client.base_client.put(
        f"/api/v1/model_providers/anthropic",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Verify in the database that api_base is None for other providers
    secret = (
        db_session.query(DatabaseSecretStorage)
        .filter(DatabaseSecretStorage.name == "anthropic")
        .first()
    )
    assert secret is not None
    assert secret.api_base is None

    # Cleanup
    response = client.base_client.delete(
        f"/api/v1/model_providers/hosted_vllm",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 204

    db_session.close()


@pytest.mark.unit_tests
def test_setting_azure_provider_credentials(client: GenaiEngineTestClientBase):
    db_session = override_get_db_session()

    # Enabling azure with no credentials should fail
    response = client.base_client.put(
        f"/api/v1/model_providers/azure",
        json={},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # Enabling azure with only api_key (no api_base) should fail
    response = client.base_client.put(
        f"/api/v1/model_providers/azure",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # Enabling azure with only api_base (no api_key) should fail
    response = client.base_client.put(
        f"/api/v1/model_providers/azure",
        json={"api_base": "https://my-deployment.openai.azure.com/"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # Enabling azure with api_key and api_base but no api_version should fail
    response = client.base_client.put(
        f"/api/v1/model_providers/azure",
        json={
            "api_key": "test-key",
            "api_base": "https://my-deployment.openai.azure.com/",
        },
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400

    # Enabling azure with api_key, api_base, and api_version should work
    response = client.base_client.put(
        f"/api/v1/model_providers/azure",
        json={
            "api_key": "test-key",
            "api_base": "https://my-deployment.openai.azure.com/",
            "api_version": "2024-02-01",
        },
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    # Verify api_version is stored in the database
    secret = (
        db_session.query(DatabaseSecretStorage)
        .filter(DatabaseSecretStorage.name == "azure")
        .first()
    )
    assert secret is not None
    assert secret.api_version == "2024-02-01"

    # Verify adding other models does not set api_version
    response = client.base_client.put(
        f"/api/v1/model_providers/anthropic",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201

    secret = (
        db_session.query(DatabaseSecretStorage)
        .filter(DatabaseSecretStorage.name == "anthropic")
        .first()
    )
    assert secret is not None
    assert secret.api_version is None

    # Cleanup
    response = client.base_client.delete(
        f"/api/v1/model_providers/anthropic",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 204

    response = client.base_client.delete(
        f"/api/v1/model_providers/azure",
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 204

    db_session.close()


@pytest.fixture
def stub_catalog(monkeypatch):
    """Stub a provider's litellm-derived catalog. setitem restores it afterwards."""

    def _set(provider: ModelProvider, models: list[str]) -> None:
        monkeypatch.setitem(get_supported_text_models(), provider, models)

    return _set


@pytest.mark.unit_tests
def test_model_whitelist_lifecycle(
    client: GenaiEngineTestClientBase,
    stub_catalog,
):
    stub_catalog(ModelProvider.OPENAI, ["gpt-5", "gpt-4.1", "gpt-4o"])
    assert client.set_model_provider("openai", {"api_key": "test-key"}) == 201

    # unset whitelist reads back as null, with the full catalog alongside it
    status_code, whitelist = client.get_model_provider_whitelist("openai")
    assert status_code == 200
    assert whitelist.whitelist is None
    assert whitelist.catalog == ["gpt-5", "gpt-4.1", "gpt-4o"]

    # setting a whitelist narrows available_models
    status_code, _ = client.set_model_provider_whitelist(
        "openai",
        ["gpt-4o", "gpt-5"],
    )
    assert status_code == 204

    status_code, models = client.get_model_provider_available_models("openai")
    assert status_code == 200
    assert models.available_models == ["gpt-5", "gpt-4o"]

    # the editor still sees the whole catalog
    _, whitelist = client.get_model_provider_whitelist("openai")
    assert whitelist.whitelist == ["gpt-4o", "gpt-5"]
    assert whitelist.catalog == ["gpt-5", "gpt-4.1", "gpt-4o"]

    # null clears it
    status_code, _ = client.set_model_provider_whitelist("openai", None)
    assert status_code == 204

    _, models = client.get_model_provider_available_models("openai")
    assert models.available_models == ["gpt-5", "gpt-4.1", "gpt-4o"]

    # Cleanup
    assert client.delete_model_provider("openai") == 204


@pytest.mark.unit_tests
def test_model_whitelist_rejects_unknown_model(
    client: GenaiEngineTestClientBase,
    stub_catalog,
):
    stub_catalog(ModelProvider.OPENAI, ["gpt-5"])
    client.set_model_provider("openai", {"api_key": "test-key"})

    status_code, body = client.set_model_provider_whitelist(
        "openai",
        ["gpt-5", "gpt-nonexistent"],
    )
    assert status_code == 400
    assert "gpt-nonexistent" in body["detail"]

    client.delete_model_provider("openai")


@pytest.mark.unit_tests
def test_model_whitelist_rejects_empty_list(
    client: GenaiEngineTestClientBase,
    stub_catalog,
):
    stub_catalog(ModelProvider.OPENAI, ["gpt-5"])
    client.set_model_provider("openai", {"api_key": "test-key"})

    status_code, _ = client.set_model_provider_whitelist("openai", [])
    assert status_code == 400

    client.delete_model_provider("openai")


@pytest.mark.unit_tests
def test_model_whitelist_readable_before_provider_is_configured(
    client: GenaiEngineTestClientBase,
    stub_catalog,
):
    stub_catalog(ModelProvider.GEMINI, ["gemini-2.5-pro", "gemini-2.5-flash"])

    status_code, whitelist = client.get_model_provider_whitelist("gemini")
    assert status_code == 200
    assert whitelist.whitelist is None
    assert whitelist.catalog == ["gemini-2.5-pro", "gemini-2.5-flash"]


@pytest.mark.unit_tests
def test_model_whitelist_write_still_requires_configured_provider(
    client: GenaiEngineTestClientBase,
    stub_catalog,
):
    stub_catalog(ModelProvider.GEMINI, ["gemini-2.5-pro"])

    status_code, _ = client.set_model_provider_whitelist(
        "gemini",
        ["gemini-2.5-pro"],
    )
    assert status_code == 400


@pytest.mark.unit_tests
def test_model_whitelist_read_is_admin_only(
    client: GenaiEngineTestClientBase,
    stub_catalog,
):
    stub_catalog(ModelProvider.OPENAI, ["gpt-5", "gpt-5.4-nano"])
    assert client.set_model_provider("openai", {"api_key": "test-key"}) == 201

    try:
        with patch.dict(os.environ, {"GENAI_ENGINE_DEMO_MODE": "enabled"}):
            status_code, signup = client.signup_tenant()
            assert status_code == 200
            assert signup is not None

        tenant_headers = {"Authorization": f"Bearer {signup.api_key}"}

        status_code, _ = client.get_model_provider_whitelist(
            "openai",
            headers=tenant_headers,
        )
        assert status_code == 403

        # The same key still reads available_models, narrowed to the tenant
        # whitelist rather than the full catalog.
        status_code, models = client.get_model_provider_available_models(
            "openai",
            headers=tenant_headers,
        )
        assert status_code == 200
        assert models.available_models == ["gpt-5.4-nano"]
    finally:
        client.delete_model_provider("openai")


@pytest.mark.unit_tests
def test_model_provider_eval_defaults_lifecycle(client: GenaiEngineTestClientBase):
    # Other tests on this worker can leave anthropic configured; start clean.
    assert client.delete_model_provider("anthropic") == 204

    # Readable, and empty, before the provider is configured.
    status_code, defaults = client.get_model_provider_eval_defaults("anthropic")
    assert status_code == 200
    assert defaults.provider == ModelProvider.ANTHROPIC
    assert defaults.reasoning_effort is None
    assert defaults.thinking is None

    # Writing needs a configured provider.
    status_code, _ = client.set_model_provider_eval_defaults(
        "anthropic",
        {"thinking": {"type": "disabled"}},
    )
    assert status_code == 400

    assert client.set_model_provider("anthropic", {"api_key": "test-key"}) == 201
    try:
        status_code, _ = client.set_model_provider_eval_defaults(
            "anthropic",
            {"reasoning_effort": "low", "thinking": {"type": "disabled"}},
        )
        assert status_code == 204

        _, defaults = client.get_model_provider_eval_defaults("anthropic")
        assert defaults.reasoning_effort == "low"
        assert defaults.thinking == {"type": "disabled"}

        # Re-saving credentials keeps the defaults.
        assert client.set_model_provider("anthropic", {"api_key": "new-key"}) == 201
        _, defaults = client.get_model_provider_eval_defaults("anthropic")
        assert defaults.thinking == {"type": "disabled"}

        # Nulls clear them.
        status_code, _ = client.set_model_provider_eval_defaults(
            "anthropic",
            {"reasoning_effort": None, "thinking": None},
        )
        assert status_code == 204
        _, defaults = client.get_model_provider_eval_defaults("anthropic")
        assert defaults.reasoning_effort is None
        assert defaults.thinking is None
    finally:
        assert client.delete_model_provider("anthropic") == 204


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "defaults,detail",
    [
        ({"reasoning_effort": "default"}, "reasoning_effort"),
        ({"reasoning_effort": "extreme"}, "reasoning_effort"),
        ({"thinking": {"type": "enabled"}}, "budget_tokens"),
        ({"thinking": {"type": "enabled", "budget_tokens": 100}}, "budget_tokens"),
        ({"thinking": {"type": "sometimes"}}, "thinking"),
    ],
)
def test_model_provider_eval_defaults_validation(
    client: GenaiEngineTestClientBase,
    defaults,
    detail,
):
    assert client.set_model_provider("anthropic", {"api_key": "test-key"}) == 201
    try:
        status_code, body = client.set_model_provider_eval_defaults(
            "anthropic",
            defaults,
        )
        assert status_code == 400
        assert detail in str(body)
    finally:
        assert client.delete_model_provider("anthropic") == 204


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "provider,model_name,expected",
    [
        (
            "openai",
            "gpt-5-mini",
            {
                "reasoning_efforts": ["minimal", "low", "medium", "high"],
                "thinking": {"supported": False, "can_disable": False, "types": []},
            },
        ),
        (
            "anthropic",
            "claude-sonnet-5-5",
            {
                "reasoning_efforts": ["minimal", "low", "medium", "high"],
                "thinking": {
                    "supported": True,
                    "can_disable": False,
                    "types": ["enabled", "adaptive"],
                },
            },
        ),
        (
            "anthropic",
            "claude-haiku-4-5",
            {
                "reasoning_efforts": None,
                "thinking": {
                    "supported": True,
                    "can_disable": True,
                    "types": ["enabled", "adaptive", "disabled"],
                },
            },
        ),
        (
            "azure",
            "my-prod-deployment",
            {
                "reasoning_efforts": None,
                "thinking": {"supported": None, "can_disable": None, "types": None},
            },
        ),
    ],
)
def test_model_reasoning_options(
    client: GenaiEngineTestClientBase,
    provider,
    model_name,
    expected,
):
    # Readable without the provider configured: it only asks litellm.
    response = client.base_client.get(
        f"/api/v1/model_providers/{provider}/reasoning_options",
        params={"model_name": model_name},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    assert response.json() == {
        "provider": provider,
        "model_name": model_name,
        **expected,
    }


@pytest.mark.unit_tests
def test_available_models_judge_capable_filter(
    client: GenaiEngineTestClientBase,
    stub_catalog,
):
    stub_catalog(
        ModelProvider.SCALEDOWN,
        ["extract", "summarize", "compress", "classify", "decisions"],
    )
    stub_catalog(ModelProvider.OPENAI, ["gpt-4o", "gpt-3.5-turbo-instruct"])
    assert client.set_model_provider("scaledown", {"api_key": "test-key"}) == 201
    assert client.set_model_provider("openai", {"api_key": "test-key"}) == 201

    _, models = client.get_model_provider_available_models("scaledown")
    assert models.available_models == [
        "extract",
        "summarize",
        "compress",
        "classify",
        "decisions",
    ]
    _, models = client.get_model_provider_available_models(
        "scaledown",
        judge_capable=True,
    )
    assert models.available_models == ["decisions"]
    _, models = client.get_model_provider_available_models(
        "openai",
        judge_capable=True,
    )
    assert models.available_models == ["gpt-4o"]

    assert client.delete_model_provider("scaledown") == 204
    assert client.delete_model_provider("openai") == 204
