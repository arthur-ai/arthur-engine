import os
from typing import Iterator
from unittest.mock import MagicMock, patch

import boto3
import pytest
from sqlalchemy import create_engine

from utils.rds_iam_auth import use_rds_iam_auth


@pytest.fixture
def fake_aws_credentials() -> Iterator[None]:
    # Signing a token is local arithmetic over the credentials: nothing here is ever sent
    with patch.dict(
        os.environ,
        {
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_SESSION_TOKEN": "testing",
            "AWS_DEFAULT_REGION": "us-east-1",
        },
    ):
        yield


@pytest.mark.unit_tests
def test_rds_iam_auth_mints_a_token_for_each_connection(fake_aws_credentials: None):
    engine = create_engine(
        "postgresql+psycopg2://genai_engine_iam@db.example.com:5432/genai?sslmode=verify-full",
    )
    # the real signer, observed: tokens minted in the same second are identical,
    # so counting mints is the only way to tell one per connection from one per engine
    mint = MagicMock(wraps=boto3.session.Session().client("rds").generate_db_auth_token)
    with patch("boto3.session.Session") as session:
        session.return_value.client.return_value.generate_db_auth_token = mint
        use_rds_iam_auth(engine)

    # stop at the driver: what matters is the password it would have been handed
    with patch.object(
        engine.dialect.loaded_dbapi,
        "connect",
        side_effect=RuntimeError("no db"),
    ) as connect:
        for _ in range(2):
            with pytest.raises(RuntimeError):
                engine.connect()

    assert mint.call_count == 2
    for call in mint.call_args_list:
        assert call.kwargs == {
            "DBHostname": "db.example.com",
            "Port": 5432,
            "DBUsername": "genai_engine_iam",
        }
    assert connect.call_count == 2
    for call in connect.call_args_list:
        assert call.kwargs["user"] == "genai_engine_iam"
        assert call.kwargs["password"].startswith(
            "db.example.com:5432/?Action=connect&DBUser=genai_engine_iam",
        )


@pytest.mark.parametrize(
    ("region_env", "signed_for"),
    [
        # boto3 on its own reads only AWS_DEFAULT_REGION
        ({"AWS_REGION": "eu-west-1"}, "eu-west-1"),
        ({"AWS_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "us-east-1"}, "eu-west-1"),
        ({"AWS_DEFAULT_REGION": "us-east-1"}, "us-east-1"),
    ],
)
@pytest.mark.unit_tests
def test_rds_iam_auth_signs_for_the_configured_region(
    fake_aws_credentials: None,
    region_env: dict[str, str],
    signed_for: str,
):
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in ("AWS_REGION", "AWS_DEFAULT_REGION")
    } | region_env
    with patch.dict(os.environ, env, clear=True):
        engine = create_engine(
            "postgresql+psycopg2://genai_engine_iam@db.example.com:5432/genai?sslmode=verify-full",
        )
        use_rds_iam_auth(engine)
        with patch.object(
            engine.dialect.loaded_dbapi,
            "connect",
            side_effect=RuntimeError("no db"),
        ) as connect:
            with pytest.raises(RuntimeError):
                engine.connect()

    # the region is part of the credential scope the token is signed with
    assert (
        f"%2F{signed_for}%2Frds-db%2Faws4_request"
        in connect.call_args.kwargs["password"]
    )


@pytest.mark.parametrize(
    "ssl_query",
    ["", "?sslmode=disable", "?sslmode=prefer", "?sslmode=require"],
)
@pytest.mark.unit_tests
def test_rds_iam_auth_refuses_connections_that_may_skip_tls(
    fake_aws_credentials: None,
    ssl_query: str,
):
    engine = create_engine(
        f"postgresql+psycopg2://genai_engine_iam@db.example.com:5432/genai{ssl_query}",
    )
    with pytest.raises(ValueError, match="POSTGRES_USE_SSL"):
        use_rds_iam_auth(engine)
