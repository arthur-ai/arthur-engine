from typing import Any
from urllib.parse import urlencode

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import StaticPool
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

POSTGRES_SSL_ROOT_CERT = "postgres-cert.pem"


class DatabaseConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # A validation error prints the values it was given, POSTGRES_PASSWORD included
        hide_input_in_errors=True,
    )

    POSTGRES_DB: str | None = None
    POSTGRES_URL: str | None = None
    POSTGRES_PASSWORD: str | None = None
    POSTGRES_PORT: int | str | None = None
    POSTGRES_USER: str | None = None
    POSTGRES_USE_SSL: bool = False
    # Sign in with RDS IAM tokens instead of POSTGRES_PASSWORD (see utils.rds_iam_auth)
    POSTGRES_IAM_AUTH_ENABLED: bool = False
    POSTGRES_CLIENT_CONNECTION_POOL_SIZE: int = 5
    POSTGRES_CLIENT_CONNECTION_POOL_MAX_OVERFLOW: int = 15
    TEST_DATABASE: bool = False

    @property
    def url(self) -> URL:
        if self.TEST_DATABASE:
            return make_url("sqlite+pysqlite:///:memory:")

        params = {}
        if self.POSTGRES_USE_SSL:
            params["sslmode"] = "verify-full"
            params["sslrootcert"] = POSTGRES_SSL_ROOT_CERT

        # under IAM auth there is no password; each connection signs in with a fresh token
        credentials = (
            f"{self.POSTGRES_USER}"
            if self.POSTGRES_IAM_AUTH_ENABLED
            else f"{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
        )
        connection_string = (
            f"postgresql+psycopg2://{credentials}@{self.POSTGRES_URL}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}?"
            + urlencode(params)
        )

        # Parsed here the way create_engine parses a string, so every setting still means what
        # it always has (the user and password are percent-decoded). What callers get is the
        # URL object, whose str() and repr() mask the password.
        try:
            return make_url(connection_string)
        except (ArgumentError, ValueError):
            # The parser's own message can quote part of the string, password included
            raise ValueError(
                "Could not parse the database URL built from the POSTGRES_* settings. "
                "Special characters in POSTGRES_USER and POSTGRES_PASSWORD must be percent-encoded.",
            ) from None

    def get_connection_params(self) -> dict[str, Any]:
        params = {
            "url": self.url,
            "echo": False,
            "future": True,
        }
        if not self.TEST_DATABASE:
            params.update(
                {
                    "pool_size": self.POSTGRES_CLIENT_CONNECTION_POOL_SIZE,
                    "max_overflow": self.POSTGRES_CLIENT_CONNECTION_POOL_MAX_OVERFLOW,
                    "pool_pre_ping": True,
                    "pool_recycle": 3600,
                    "connect_args": {
                        "keepalives": 1,
                        "keepalives_idle": 30,
                        "keepalives_interval": 10,
                        "keepalives_count": 5,
                    },
                },
            )
            if self.POSTGRES_USE_SSL:
                connect_args: dict[str, Any] = params.get("connect_args", {})  # type: ignore[assignment]
                connect_args["sslrootcert"] = POSTGRES_SSL_ROOT_CERT
                params["connect_args"] = connect_args
        else:
            params.update(
                {
                    "url": "sqlite+pysqlite:///:memory:",
                    "connect_args": {
                        "check_same_thread": False,
                    },
                    "poolclass": StaticPool,
                },
            )
        return params

    @model_validator(mode="after")
    def validate_parameters(self) -> "DatabaseConfig":
        if self.TEST_DATABASE:
            return self
        if self.POSTGRES_IAM_AUTH_ENABLED:
            # The token is a bearer credential, so it is only sent to a server whose
            # certificate was verified
            if not self.POSTGRES_USE_SSL:
                raise ValueError(
                    "POSTGRES_USE_SSL must be true when POSTGRES_IAM_AUTH_ENABLED is true",
                )
            if not all(
                [
                    self.POSTGRES_DB,
                    self.POSTGRES_URL,
                    self.POSTGRES_PORT,
                    self.POSTGRES_USER,
                ],
            ):
                raise ValueError(
                    "POSTGRES_DB, POSTGRES_URL, POSTGRES_PORT, and POSTGRES_USER must be provided when TEST_DATABASE is False",
                )
        elif not all(
            [
                self.POSTGRES_DB,
                self.POSTGRES_URL,
                self.POSTGRES_PASSWORD,
                self.POSTGRES_PORT,
                self.POSTGRES_USER,
            ],
        ):
            raise ValueError(
                "POSTGRES_DB, POSTGRES_URL, POSTGRES_PASSWORD, POSTGRES_PORT, and POSTGRES_USER must be provided when TEST_DATABASE is False",
            )
        return self

    @field_validator("POSTGRES_PORT")
    def validate_postgres_port(cls, v: Any) -> int | None:
        if not v:
            return None
        elif isinstance(v, str):
            try:
                return int(v)
            except ValueError:
                raise ValueError("POSTGRES_PORT must be an integer or a string")
        elif isinstance(v, int):
            return v
        else:
            raise ValueError("POSTGRES_PORT must be an integer or a string")
