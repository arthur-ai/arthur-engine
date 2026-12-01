import os
import time
from enum import Enum
from unittest.mock import patch

import pytest
from arthur_common.models.common_schemas import LLMTokenConsumption
from sqlalchemy import create_engine

from schemas.custom_exceptions import LLMTokensPerPeriodRateLimitException
from scorer import llm_client
from utils.utils import (
    get_auth_logout_uri,
    get_auth_metadata_uri,
    get_jwks_uri,
    get_postgres_connection_url,
    is_api_only_mode_enabled,
)


@pytest.mark.parametrize(
    "exceeds",
    [True, False],
)
@pytest.mark.unit_tests
def test_rate_limiter(exceeds: bool):
    limit = 1000
    expiration = 0.1
    rate_limiter = llm_client.LLMTokensPerPeriodRateLimiter(
        rate_limit=limit,
        period_seconds=expiration,
    )
    for i in range(5):
        rate_limiter.add_request(
            LLMTokenConsumption(
                prompt_tokens=limit // 5 + 1 if exceeds else -1,
                completion_tokens=0,
            ),
        )
    if exceeds:
        try:
            rate_limiter.request_allowed()
        except Exception as e:
            assert type(e) == LLMTokensPerPeriodRateLimitException
        # After requests leave the window, it should be available again
        time.sleep(expiration)
        assert rate_limiter.request_allowed()
    else:
        assert rate_limiter.request_allowed()


class UserType(str, Enum):
    ADMIN = "admin"
    NON_ADMIN = "non_admin"
    NO_NAME = "no_name"


@patch("utils.utils.get_env_var")
def test_is_api_only_mode_enabled(mock_get_env_var):
    assert not is_api_only_mode_enabled()

    mock_get_env_var.side_effect = ["true"]
    assert not is_api_only_mode_enabled()

    mock_get_env_var.side_effect = ["enabled"]
    assert is_api_only_mode_enabled()

    mock_get_env_var.side_effect = ["disabled"]
    assert not is_api_only_mode_enabled()


POSTGRES_ENV = {
    "POSTGRES_USER": "dummy_user",
    "POSTGRES_PASSWORD": "dummy_password",
    "POSTGRES_URL": "dummy_url",
    "POSTGRES_PORT": "123456",
    "POSTGRES_DB": "dummy_db",
}


@patch.dict(os.environ, POSTGRES_ENV, clear=True)
@pytest.mark.unit_tests
def test_get_postgres_connection_url():
    result = get_postgres_connection_url(use_ssl=True, ssl_key_path="some_dummy")
    assert (
        result.render_as_string(hide_password=False)
        == "postgresql+psycopg2://dummy_user:dummy_password@dummy_url:123456/dummy_db?sslmode=verify-full&sslrootcert=some_dummy"
    )


@patch.dict(os.environ, POSTGRES_ENV, clear=True)
@pytest.mark.unit_tests
def test_get_postgres_connection_url_masks_password():
    result = get_postgres_connection_url()
    for rendered in (str(result), repr(result), f"{result}"):
        assert "dummy_password" not in rendered
        assert "dummy_user:***@dummy_url" in rendered


# The settings used to be formatted into a string that create_engine parsed. Deployments
# depend on what that parse does to them, percent-decoding included, so it must not change.
@pytest.mark.parametrize(
    ("user", "password", "user_sent", "password_sent"),
    [
        ("dummy_user", "dummy_password", "dummy_user", "dummy_password"),
        # percent-encoded to get a special character through
        ("dummy_user", "p%40ss%3Aw%2Frd", "dummy_user", "p@ss:w/rd"),
        ("user%40server", "dummy_password", "user@server", "dummy_password"),
        # characters the parser has always passed through as they are
        ("dummy_user", "pa/ss:w?rd#&=+ '\"", "dummy_user", "pa/ss:w?rd#&=+ '\""),
        ("dummy_user", "100%", "dummy_user", "100%"),
        ("user@server", "dummy_password", "user@server", "dummy_password"),
    ],
)
@pytest.mark.parametrize("use_ssl", [True, False])
@pytest.mark.unit_tests
def test_get_postgres_connection_url_reads_settings_as_before(
    user: str,
    password: str,
    user_sent: str,
    password_sent: str,
    use_ssl: bool,
):
    ssl_key_path = "some_dummy" if use_ssl else None
    with patch.dict(
        os.environ,
        {**POSTGRES_ENV, "POSTGRES_USER": user, "POSTGRES_PASSWORD": password},
        clear=True,
    ):
        result = get_postgres_connection_url(use_ssl, ssl_key_path)

    # the string the engine was created from before this function returned a URL
    query = "sslmode=verify-full&sslrootcert=some_dummy" if use_ssl else ""
    previous = create_engine(
        f"postgresql+psycopg2://{user}:{password}@dummy_url:123456/dummy_db?{query}",
    )
    assert result == previous.url

    _, connect_kwargs = previous.dialect.create_connect_args(result)
    assert connect_kwargs["user"] == user_sent
    assert connect_kwargs["password"] == password_sent
    assert connect_kwargs["host"] == "dummy_url"
    assert connect_kwargs["port"] == 123456
    assert connect_kwargs["dbname"] == "dummy_db"


@pytest.mark.parametrize(
    "overrides",
    [
        # an unencoded @ in the password moves where the parser thinks the host starts
        {"POSTGRES_PASSWORD": "dummy@pass:word"},
        {"POSTGRES_PORT": "not_a_port"},
    ],
)
@pytest.mark.unit_tests
def test_get_postgres_connection_url_parse_error_hides_settings(
    overrides: dict[str, str],
):
    with patch.dict(os.environ, {**POSTGRES_ENV, **overrides}, clear=True):
        with pytest.raises(ValueError) as exc_info:
            get_postgres_connection_url()

    assert "must be percent-encoded" in str(exc_info.value)
    assert "word" not in str(exc_info.value)
    assert "not_a_port" not in str(exc_info.value)
    # the parser's error, which quotes the string, is not chained either
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__


@patch.dict(
    os.environ,
    {
        "KEYCLOAK_HOST_URI": "dummy_kc_uri",
        "KEYCLOAK_REALM": "dummy_realm",
    },
    clear=True,
)
@pytest.mark.unit_tests
def test_get_jwks_uri():
    result = get_jwks_uri()
    assert result == "dummy_kc_uri/realms/dummy_realm/protocol/openid-connect/certs"


@patch.dict(
    os.environ,
    {
        "KEYCLOAK_HOST_URI": "dummy_kc_uri",
        "KEYCLOAK_REALM": "dummy_realm",
    },
    clear=True,
)
@pytest.mark.unit_tests
def test_get_auth_metadata_uri():
    result = get_auth_metadata_uri()
    assert result == "dummy_kc_uri/realms/dummy_realm/.well-known/openid-configuration"


@patch.dict(
    os.environ,
    {
        "KEYCLOAK_HOST_URI": "dummy_kc_uri",
        "KEYCLOAK_REALM": "dummy_realm",
        "AUTH_CLIENT_ID": "dummy_client_id",
    },
    clear=True,
)
@pytest.mark.parametrize(
    "redirect_uri, id_token, expected_result",
    [
        (
            "dummy_redirect_url",
            "dummy_id_token",
            "dummy_kc_uri/realms/dummy_realm/protocol/openid-connect/logout?post_logout_redirect_uri=dummy_redirect_url&client_id=dummy_client_id&id_token_hint=dummy_id_token",
        ),
        (
            "dummy_redirect_url",
            None,
            "dummy_kc_uri/realms/dummy_realm/protocol/openid-connect/logout?post_logout_redirect_uri=dummy_redirect_url&client_id=dummy_client_id",
        ),
    ],
)
@pytest.mark.unit_tests
def test_get_auth_logout_uri(redirect_uri, id_token, expected_result):
    result = get_auth_logout_uri(redirect_uri=redirect_uri, id_token=id_token)
    assert result == expected_result
