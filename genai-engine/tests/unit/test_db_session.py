import logging
import os
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from psycopg2 import OperationalError as Psycopg2OperationalError
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

import dependencies
from config.database_config import DatabaseConfig

POSTGRES_ENV = {
    "POSTGRES_USER": "dummy_user",
    "POSTGRES_PASSWORD": "dummy_password",
    "POSTGRES_URL": "dummy_url",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "dummy_db",
    "TEST_DATABASE": "False",
}


def _raise_into_db_session(db_config: DatabaseConfig, error: Exception) -> None:
    """Deliver the error the way FastAPI does when it is raised while the request is using
    the session: thrown into the dependency at its yield."""
    with (
        patch.object(dependencies, "get_db_config", return_value=db_config),
        patch.object(
            dependencies,
            "get_db_engine",
            return_value=create_engine("sqlite://"),
        ),
    ):
        session_generator = dependencies.get_db_session()
        next(session_generator)
        session_generator.throw(error)


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT 1", {}, Exception("connection refused")),
        Psycopg2OperationalError("connection refused"),
    ],
)
@pytest.mark.unit_tests
def test_get_db_session_error_hides_credentials(
    error: Exception,
    caplog: pytest.LogCaptureFixture,
):
    with patch.dict(os.environ, POSTGRES_ENV):
        db_config = DatabaseConfig(_env_file=None)
        with caplog.at_level(logging.ERROR, logger="dependencies"):
            with pytest.raises(HTTPException) as exc_info:
                _raise_into_db_session(db_config, error)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Error connecting to database"
    assert (
        "Error connecting to database: postgresql+psycopg2://dummy_url:5432/dummy_db"
        in caplog.messages
    )
    assert "dummy_password" not in caplog.text
    assert "dummy_user" not in caplog.text


@pytest.mark.unit_tests
def test_get_db_session_error_test_database(caplog: pytest.LogCaptureFixture):
    db_config = DatabaseConfig(_env_file=None, TEST_DATABASE=True)
    with caplog.at_level(logging.ERROR, logger="dependencies"):
        with pytest.raises(HTTPException) as exc_info:
            _raise_into_db_session(
                db_config,
                OperationalError("SELECT 1", {}, Exception("no such table")),
            )

    assert exc_info.value.detail == "Error connecting to database"
    assert (
        "Error connecting to database: sqlite+pysqlite:///:memory:" in caplog.messages
    )
