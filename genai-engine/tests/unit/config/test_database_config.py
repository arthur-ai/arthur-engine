import os
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine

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
        config.url.render_as_string(hide_password=False)
        == "postgresql+psycopg2://dummy_user:dummy_password@dummy_url:123456/dummy_db?sslmode=verify-full&sslrootcert=postgres-cert.pem"
    )


@patch.dict(os.environ, POSTGRES_ENV, clear=True)
@pytest.mark.unit_tests
def test_url_without_ssl():
    config = DatabaseConfig(_env_file=None)

    assert (
        config.url.render_as_string(hide_password=False)
        == "postgresql+psycopg2://dummy_user:dummy_password@dummy_url:123456/dummy_db"
    )


@patch.dict(os.environ, POSTGRES_ENV, clear=True)
@pytest.mark.unit_tests
def test_url_masks_password():
    config = DatabaseConfig(_env_file=None)

    for rendered in (str(config.url), repr(config.url), f"{config.url}"):
        assert "dummy_password" not in rendered
        assert "dummy_user:***@dummy_url" in rendered
    assert "dummy_password" not in str(config.get_connection_params())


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
def test_url_reads_settings_as_before(
    user: str,
    password: str,
    user_sent: str,
    password_sent: str,
    use_ssl: bool,
):
    env = {
        **POSTGRES_ENV,
        "POSTGRES_USER": user,
        "POSTGRES_PASSWORD": password,
        "POSTGRES_USE_SSL": str(use_ssl),
    }
    with patch.dict(os.environ, env, clear=True):
        url = DatabaseConfig(_env_file=None).url

    # the string the engine was created from before the URL was built here
    query = "sslmode=verify-full&sslrootcert=postgres-cert.pem" if use_ssl else ""
    previous = create_engine(
        f"postgresql+psycopg2://{user}:{password}@dummy_url:123456/dummy_db?{query}",
    )
    assert url == previous.url

    _, connect_kwargs = previous.dialect.create_connect_args(url)
    assert connect_kwargs["user"] == user_sent
    assert connect_kwargs["password"] == password_sent
    assert connect_kwargs["host"] == "dummy_url"
    assert connect_kwargs["port"] == 123456
    assert connect_kwargs["dbname"] == "dummy_db"


# An unencoded @ in the password moves where the parser thinks the host starts
@patch.dict(
    os.environ,
    {**POSTGRES_ENV, "POSTGRES_PASSWORD": "dummy@pass:word"},
    clear=True,
)
@pytest.mark.unit_tests
def test_url_parse_error_hides_settings():
    config = DatabaseConfig(_env_file=None)

    with pytest.raises(ValueError) as exc_info:
        config.url

    assert "must be percent-encoded" in str(exc_info.value)
    assert "word" not in str(exc_info.value)
    # the parser's error, which quotes the string, is not chained either
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__


@pytest.mark.unit_tests
def test_url_test_database():
    config = DatabaseConfig(_env_file=None, TEST_DATABASE=True)

    assert config.url.render_as_string() == "sqlite+pysqlite:///:memory:"


# Only the password is set: pydantic shortens long inputs in its error text, and a short
# one like this is printed whole.
@patch.dict(os.environ, {"POSTGRES_PASSWORD": "dummy_password"}, clear=True)
@pytest.mark.unit_tests
def test_validation_error_hides_password():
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
    assert config.url.password is None
    assert config.url.username == "dummy_user"
    assert config.url.query["sslmode"] == "verify-full"


# A password left in the environment must not reach the driver alongside the token
@patch.dict(os.environ, {**IAM_ENV, "POSTGRES_PASSWORD": "dummy_password"}, clear=True)
@pytest.mark.unit_tests
def test_iam_auth_ignores_a_configured_password():
    config = DatabaseConfig(_env_file=None)

    assert config.url.password is None
    assert "dummy_password" not in config.url.render_as_string(hide_password=False)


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

    assert config.url.render_as_string() == "sqlite+pysqlite:///:memory:"
