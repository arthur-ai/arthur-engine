import os
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from config.database_config import DatabaseConfig

POSTGRES_ENV = {
    "POSTGRES_USER": "dummy_user",
    "POSTGRES_PASSWORD": "dummy_password",
    "POSTGRES_URL": "dummy_url",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "dummy_db",
    "TEST_DATABASE": "False",
}


@patch.dict(os.environ, POSTGRES_ENV, clear=True)
@pytest.mark.unit_tests
def test_url_masks_password():
    config = DatabaseConfig(_env_file=None)

    assert config.url.password == "dummy_password"
    assert "dummy_password" not in str(config.url)
    assert "dummy_password" not in str(config.get_connection_params())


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
