import os
import re
from unittest.mock import patch

import pytest

from db_models.configuration_models import DatabaseApplicationConfiguration
from schemas.enums import ApplicationConfigurations
from tests.clients.base_test_client import (
    MASTER_KEY_AUTHORIZED_HEADERS,
    GenaiEngineTestClientBase,
    override_get_db_session,
)
from tests.unit.currency_settings import make_currency_config
from utils import utils


@pytest.mark.parametrize(
    ("environment"),
    [
        pytest.param("test", marks=pytest.mark.unit_tests),
        pytest.param(
            "azure",
            marks=pytest.mark.azure_live,
        ),
        pytest.param(
            "aws",
            marks=pytest.mark.aws_live,
        ),
    ],
)
def test_config_update_get(environment, client: GenaiEngineTestClientBase):
    status_code, task_response = client.create_task("TestTask123")
    task_id = task_response.id
    new_config = {"chat_task_id": task_id}

    document_config = None
    if environment == "azure":
        document_config = {
            "environment": "azure",
            "connection_string": os.environ["AZURE_STORAGE_CONNECTION_STRING"],
            "container_name": os.environ["AZURE_STORAGE_CONTAINER_NAME"],
        }
        headers = MASTER_KEY_AUTHORIZED_HEADERS
    elif environment == "aws":
        document_config = {
            "environment": "aws",
            "bucket_name": os.environ["AWS_BUCKET_NAME"],
            "assumable_role_arn": os.environ["AWS_ASSUMABLE_ROLE_ARN"],
        }
        headers = MASTER_KEY_AUTHORIZED_HEADERS
    else:
        headers = {"Authorization": "Bearer admin_0"}

    if document_config is not None:
        new_config["document_storage_configuration"] = document_config
    config_update_response = client.update_configs(
        new_config,
        headers=headers,
    )

    assert config_update_response.status_code == 200
    assert config_update_response.json()["chat_task_id"] == task_id

    _, task2 = client.create_task("TestTask456")
    task_id_2 = task2.id
    updated_config = {"chat_task_id": task_id_2}
    config_update2_response = client.update_configs(
        updated_config,
        headers=headers,
    )

    assert config_update2_response.status_code == 200
    assert config_update2_response.json()["chat_task_id"] == task_id_2

    get_configs_response = client.get_configs(headers=headers)
    assert get_configs_response.status_code == 200
    configs = get_configs_response.json()
    assert configs["chat_task_id"] == task_id_2

    doc_storage_config_response = configs["document_storage_configuration"]
    if document_config is not None and document_config["environment"] == "aws":
        assert (
            doc_storage_config_response["bucket_name"] == document_config["bucket_name"]
        )
    if document_config is not None and document_config["environment"] == "azure":
        assert (
            doc_storage_config_response["container_name"]
            == document_config["container_name"]
        )
        assert "connection_string" not in doc_storage_config_response


@pytest.mark.unit_tests
def test_trace_retention_days_config(client: GenaiEngineTestClientBase):
    """GET config returns default trace_retention_days (90); POST can update it."""
    headers = {"Authorization": "Bearer admin_0"}
    get_resp = client.get_configs(headers=headers)
    assert get_resp.status_code == 200
    configs = get_resp.json()
    assert "trace_retention_days" in configs
    assert configs["trace_retention_days"] == 90

    update_resp = client.update_configs(
        {"trace_retention_days": 30},
        headers=headers,
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["trace_retention_days"] == 30

    get_resp2 = client.get_configs(headers=headers)
    assert get_resp2.status_code == 200
    assert get_resp2.json()["trace_retention_days"] == 30

    # Invalid value is rejected
    invalid_resp = client.update_configs(
        {"trace_retention_days": 99},
        headers=headers,
    )
    assert invalid_resp.status_code == 400


@pytest.mark.unit_tests
def test_version_read_env_var_not_present():
    version = utils.get_genai_engine_version()
    semver_regex = r"^\d+\.\d+\.\d+$"
    assert (
        re.match(semver_regex, version) is not None
    ), "Version is not a valid semantic version"


@pytest.mark.unit_tests
def test_display_settings_scope_url_absent(client: GenaiEngineTestClientBase):
    """scope_url is None when SCOPE_FE_INGRESS_URI is not set."""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SCOPE_FE_INGRESS_URI", None)
        response = client.base_client.get("/api/v2/display-settings")
    assert response.status_code == 200
    assert response.json()["scope_url"] is None


@pytest.mark.unit_tests
def test_display_settings_scope_url_empty_string(client: GenaiEngineTestClientBase):
    """scope_url is None when SCOPE_FE_INGRESS_URI is set to empty string."""
    with patch.dict(os.environ, {"SCOPE_FE_INGRESS_URI": ""}):
        response = client.base_client.get("/api/v2/display-settings")
    assert response.status_code == 200
    assert response.json()["scope_url"] is None


@pytest.mark.unit_tests
def test_display_settings_scope_url_https(client: GenaiEngineTestClientBase):
    """scope_url is returned when SCOPE_FE_INGRESS_URI is a valid https URL."""
    with patch.dict(
        os.environ,
        {"SCOPE_FE_INGRESS_URI": "https://platform.example.com"},
    ):
        response = client.base_client.get("/api/v2/display-settings")
    assert response.status_code == 200
    assert response.json()["scope_url"] == "https://platform.example.com"


@pytest.mark.unit_tests
def test_display_settings_scope_url_non_https_rejected(
    client: GenaiEngineTestClientBase,
):
    """scope_url is None when SCOPE_FE_INGRESS_URI is not https."""
    with patch.dict(
        os.environ,
        {"SCOPE_FE_INGRESS_URI": "http://platform.example.com"},
    ):
        response = client.base_client.get("/api/v2/display-settings")
    assert response.status_code == 200
    assert response.json()["scope_url"] is None


@pytest.mark.unit_tests
def test_display_settings_usd_needs_no_rate(client: GenaiEngineTestClientBase):
    """USD costs are shown as they are, so the rate is 1 with no fetch time."""
    with patch(
        "routers.v2.system_management_routes.get_display_currency",
        return_value="USD",
    ):
        response = client.base_client.get("/api/v2/display-settings")
    assert response.status_code == 200
    assert response.json()["default_currency"] == "USD"
    assert response.json()["usd_exchange_rate"] == 1.0
    assert response.json()["exchange_rate_updated_at"] is None
    assert response.json()["rate_status"] == "not_needed"


def _forget_default_currency() -> None:
    """Remove the saved currency, so the engine falls back to its env default again."""
    db_session = override_get_db_session()
    db_session.query(DatabaseApplicationConfiguration).filter(
        DatabaseApplicationConfiguration.name
        == ApplicationConfigurations.DEFAULT_CURRENCY
    ).delete()
    db_session.commit()


@pytest.mark.unit_tests
def test_default_currency_accepts_only_supported_currencies(
    client: GenaiEngineTestClientBase,
):
    headers = {"Authorization": "Bearer admin_0"}
    unconfigured = make_currency_config()
    try:
        with (
            patch("routers.v2.system_management_routes.currency_config", unconfigured),
            patch("schemas.internal_schemas.currency_config", unconfigured),
        ):
            rejected = client.update_configs(
                {"default_currency": "XYZ"}, headers=headers
            )
            saved = client.update_configs({"default_currency": "EUR"}, headers=headers)
            config = client.get_configs(headers=headers).json()

        assert rejected.status_code == 400
        assert saved.status_code == 200
        assert config["default_currency"] == "EUR"
        assert "EUR" in config["supported_currencies"]
    finally:
        _forget_default_currency()


@pytest.mark.unit_tests
def test_default_currency_follows_the_currencies_the_engine_offers(
    client: GenaiEngineTestClientBase,
):
    """CURRENCY_SUPPORTED_CURRENCIES limits what admins can pick, not only what is fetched."""
    headers = {"Authorization": "Bearer admin_0"}
    config = make_currency_config(SUPPORTED_CURRENCIES=["EUR"])
    try:
        with (
            patch("routers.v2.system_management_routes.currency_config", config),
            patch("schemas.internal_schemas.currency_config", config),
        ):
            offered = client.get_configs(headers=headers).json()["supported_currencies"]
            rejected = client.update_configs(
                {"default_currency": "JPY"}, headers=headers
            )
            saved = client.update_configs({"default_currency": "EUR"}, headers=headers)

        assert offered == ["USD", "EUR"]
        assert rejected.status_code == 400
        assert saved.status_code == 200
    finally:
        _forget_default_currency()
