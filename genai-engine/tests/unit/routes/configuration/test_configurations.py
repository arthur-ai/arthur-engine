import os
import re
from unittest.mock import patch

import pytest

from db_models.configuration_models import DatabaseApplicationConfiguration
from schemas.enums import ApplicationConfigurations
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)
from tests.unit.currency_settings import make_currency_config
from utils import utils


@pytest.mark.unit_tests
def test_removed_chat_settings_are_ignored(client: GenaiEngineTestClientBase):
    """Clients that still send the removed chat settings get a normal response without them."""
    headers = client.authorized_org_admin_api_key_headers
    update_resp = client.update_configs(
        {
            "chat_task_id": "00000000-0000-0000-0000-000000000000",
            "document_storage_configuration": {
                "environment": "aws",
                "bucket_name": "some-bucket",
                "assumable_role_arn": "arn:aws:iam::123456789012:role/some-role",
            },
        },
        headers=headers,
    )
    assert update_resp.status_code == 200

    for configs in (update_resp.json(), client.get_configs(headers=headers).json()):
        assert "chat_task_id" not in configs
        assert "document_storage_configuration" not in configs


@pytest.mark.unit_tests
def test_trace_retention_days_config(client: GenaiEngineTestClientBase):
    """GET config returns default trace_retention_days (90); POST can update it."""
    headers = client.authorized_org_admin_api_key_headers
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
        == ApplicationConfigurations.DEFAULT_CURRENCY,
    ).delete()
    db_session.commit()


@pytest.mark.unit_tests
def test_default_currency_accepts_only_supported_currencies(
    client: GenaiEngineTestClientBase,
):
    headers = client.authorized_org_admin_api_key_headers
    unconfigured = make_currency_config()
    try:
        with (
            patch("routers.v2.system_management_routes.currency_config", unconfigured),
            patch("schemas.internal_schemas.currency_config", unconfigured),
        ):
            rejected = client.update_configs(
                {"default_currency": "XYZ"},
                headers=headers,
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
    headers = client.authorized_org_admin_api_key_headers
    config = make_currency_config(SUPPORTED_CURRENCIES=["EUR"])
    try:
        with (
            patch("routers.v2.system_management_routes.currency_config", config),
            patch("schemas.internal_schemas.currency_config", config),
        ):
            offered = client.get_configs(headers=headers).json()["supported_currencies"]
            rejected = client.update_configs(
                {"default_currency": "JPY"},
                headers=headers,
            )
            saved = client.update_configs({"default_currency": "EUR"}, headers=headers)

        assert offered == ["USD", "EUR"]
        assert rejected.status_code == 400
        assert saved.status_code == 200
    finally:
        _forget_default_currency()
