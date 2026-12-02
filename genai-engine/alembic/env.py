import os
from logging.config import fileConfig

from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool

from alembic import context
from config.database_config import DatabaseConfig
from db_models import Base
from utils.rds_iam_auth import use_rds_iam_auth

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config


load_dotenv()
# The same settings, read the same way, as the server's own engine (dependencies.get_db_config)
db_config = DatabaseConfig(_env_file=os.environ.get("DATABASE_CONFIG_PATH", ".env"))
# Kept as a URL object and handed to the engine directly, instead of being written to the
# "sqlalchemy.url" ini option, which would hold the password in plain text.
db_url = db_config.url

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)


# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    context.configure(
        url=db_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        url=db_url,
    )
    # under IAM auth the URL has no password; each connection signs in with a fresh token
    if db_config.POSTGRES_IAM_AUTH_ENABLED:
        use_rds_iam_auth(connectable)

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
