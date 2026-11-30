import os
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from config.database_config import DatabaseConfig

POSTGRES_ENV = {
    "POSTGRES_USER": "dummy_user",
    "POSTGRES_PASSWORD": "dummy_password",
    "POSTGRES_URL": "dummy_url",
    "POSTGRES_PORT": "123456",
    "POSTGRES_DB": "dummy_db",
    "TEST_DATABASE": "False",
}
IAM_ENV = {
    key: value for key, value in POSTGRES_ENV.items() if key != "POSTGRES_PASSWORD"
} | {"POSTGRES_IAM_AUTH_ENABLED": "true", "POSTGRES_USE_SSL": "true"}


@patch.dict(os.environ, {**POSTGRES_ENV, "POSTGRES_USE_SSL": "true"}, clear=True)
@pytest.mark.unit_tests
def test_url():
    config = DatabaseConfig(_env_file=None)

    assert (
        config.url
        == "postgresql+psycopg2://dummy_user:dummy_password@dummy_url:123456/dummy_db?sslmode=verify-full&sslrootcert=postgres-cert.pem"
    )


@patch.dict(os.environ, POSTGRES_ENV, clear=True)
@pytest.mark.unit_tests
def test_url_without_ssl():
    config = DatabaseConfig(_env_file=None)

    assert (
        config.url
        == "postgresql+psycopg2://dummy_user:dummy_password@dummy_url:123456/dummy_db?"
    )


# The user and password go into the URL exactly as they are set, as they always have.
# Deployments depend on how the engine then reads them (it percent-decodes both).
@pytest.mark.parametrize(
    ("user", "password"),
    [
        ("dummy_user", "p%40ss%3Aw%2Frd"),
        ("user%40server", "dummy_password"),
        ("dummy_user", "pa/ss:w?rd#&=+ '\""),
        ("dummy_user", "100%"),
        ("user@server", "dummy_password"),
    ],
)
@pytest.mark.unit_tests
def test_url_takes_user_and_password_as_set(user: str, password: str):
    env = {**POSTGRES_ENV, "POSTGRES_USER": user, "POSTGRES_PASSWORD": password}
    with patch.dict(os.environ, env, clear=True):
        config = DatabaseConfig(_env_file=None)

    assert (
        config.url
        == f"postgresql+psycopg2://{user}:{password}@dummy_url:123456/dummy_db?"
    )


@pytest.mark.unit_tests
def test_url_test_database():
    config = DatabaseConfig(_env_file=None, TEST_DATABASE=True)

    assert config.url == "sqlite+pysqlite:///:memory:"


# Few enough settings that pydantic would print them all, where it shortens a long list
@patch.dict(os.environ, {"POSTGRES_PASSWORD": "dummy_password"}, clear=True)
@pytest.mark.unit_tests
def test_validation_error_does_not_print_the_settings():
    with pytest.raises(ValidationError) as exc_info:
        DatabaseConfig(_env_file=None)

    assert "must be provided when TEST_DATABASE is False" in str(exc_info.value)
    assert "dummy_password" not in str(exc_info.value)


@pytest.mark.parametrize(
    "missing",
    [
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_URL",
        "POSTGRES_PORT",
        "POSTGRES_DB",
    ],
)
@pytest.mark.unit_tests
def test_password_auth_requires_every_setting(missing: str):
    env = {key: value for key, value in POSTGRES_ENV.items() if key != missing}
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(ValidationError, match="POSTGRES_PASSWORD, POSTGRES_PORT"):
            DatabaseConfig(_env_file=None)


@patch.dict(os.environ, IAM_ENV, clear=True)
@pytest.mark.unit_tests
def test_iam_auth_needs_no_password():
    config = DatabaseConfig(_env_file=None)

    assert config.POSTGRES_IAM_AUTH_ENABLED is True
    assert (
        config.url
        == "postgresql+psycopg2://dummy_user@dummy_url:123456/dummy_db?sslmode=verify-full&sslrootcert=postgres-cert.pem"
    )
    url = make_url(config.url)
    assert url.username == "dummy_user"
    assert url.password is None


# A password left in the environment must not reach the driver alongside the token
@patch.dict(os.environ, {**IAM_ENV, "POSTGRES_PASSWORD": "dummy_password"}, clear=True)
@pytest.mark.unit_tests
def test_iam_auth_ignores_a_configured_password():
    config = DatabaseConfig(_env_file=None)

    assert "dummy_password" not in config.url
    assert make_url(config.url).password is None


@pytest.mark.parametrize("use_ssl", [None, "false"])
@pytest.mark.unit_tests
def test_iam_auth_requires_ssl(use_ssl: str | None):
    env = {key: value for key, value in IAM_ENV.items() if key != "POSTGRES_USE_SSL"}
    if use_ssl is not None:
        env["POSTGRES_USE_SSL"] = use_ssl
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(
            ValidationError,
            match="POSTGRES_USE_SSL must be true when POSTGRES_IAM_AUTH_ENABLED is true",
        ):
            DatabaseConfig(_env_file=None)


@pytest.mark.parametrize(
    "missing",
    ["POSTGRES_USER", "POSTGRES_URL", "POSTGRES_PORT", "POSTGRES_DB"],
)
@pytest.mark.unit_tests
def test_iam_auth_requires_every_other_setting(missing: str):
    env = {key: value for key, value in IAM_ENV.items() if key != missing}
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(ValidationError) as exc_info:
            DatabaseConfig(_env_file=None)

    assert "must be provided when TEST_DATABASE is False" in str(exc_info.value)
    assert "POSTGRES_PASSWORD" not in str(exc_info.value)


@pytest.mark.unit_tests
def test_iam_auth_setting_is_ignored_for_the_test_database():
    config = DatabaseConfig(
        _env_file=None,
        TEST_DATABASE=True,
        POSTGRES_IAM_AUTH_ENABLED=True,
    )

    assert config.url == "sqlite+pysqlite:///:memory:"
