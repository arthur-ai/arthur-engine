import os
from unittest.mock import patch

import pytest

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


@pytest.mark.parametrize("iam_auth_enabled", [True, False])
@pytest.mark.unit_tests
def test_get_db_engine_uses_iam_auth_only_when_enabled(iam_auth_enabled: bool):
    env = {
        **POSTGRES_ENV,
        "POSTGRES_USE_SSL": "true",
        "POSTGRES_IAM_AUTH_ENABLED": str(iam_auth_enabled),
    }
    with patch.dict(os.environ, env):
        db_config = DatabaseConfig(_env_file=None)

    # get_db_engine only builds an engine when none exists yet; the suite's own is put back
    with (
        patch.object(dependencies, "SINGLETON_DB_ENGINE", None),
        patch.object(dependencies, "use_rds_iam_auth") as use_rds_iam_auth,
    ):
        engine = dependencies.get_db_engine(db_config)

    if iam_auth_enabled:
        use_rds_iam_auth.assert_called_once_with(engine)
        assert engine.url.password is None
    else:
        use_rds_iam_auth.assert_not_called()
        assert engine.url.password == "dummy_password"
