import os
from typing import Any

import boto3
from sqlalchemy import Engine, event
from sqlalchemy.engine import Dialect
from sqlalchemy.pool import ConnectionPoolEntry

# RDS refuses IAM auth over plaintext, and the token is a bearer credential, so the server
# must be verified too: under require, whoever answers on the host gets a reusable token
IAM_AUTH_SSL_MODES = ("verify-ca", "verify-full")


def use_rds_iam_auth(engine: Engine) -> None:
    """Log every new connection in with a fresh RDS IAM token in place of a static password.

    Used by the app's engine (dependencies.get_db_engine) and by the alembic migrations, so
    neither needs a database password under POSTGRES_IAM_AUTH_ENABLED.
    """
    url = engine.url
    if url.query.get("sslmode") not in IAM_AUTH_SSL_MODES:
        raise ValueError(
            "RDS IAM database auth requires POSTGRES_USE_SSL to be true",
        )
    # credentials and region come from the default chain (the ECS task role on AWS); its own
    # session, because boto3's default one isn't thread-safe and engines are built lazily.
    # boto3 reads AWS_DEFAULT_REGION but not AWS_REGION, so that one is handed over here
    rds_client = boto3.session.Session().client(
        "rds",
        region_name=os.environ.get("AWS_REGION") or None,
    )

    @event.listens_for(engine, "do_connect")
    def _set_iam_auth_token(
        dialect: Dialect,
        conn_rec: ConnectionPoolEntry,
        cargs: tuple[Any, ...],
        cparams: dict[str, Any],
    ) -> None:
        # tokens expire after 15 minutes but are only checked at connect time,
        # so pooled connections outlive them; minting is a local signature, not an API call
        cparams["password"] = rds_client.generate_db_auth_token(
            DBHostname=url.host,
            Port=url.port,
            DBUsername=url.username,
        )
