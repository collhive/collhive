import asyncio
import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from backend.env import load_backend_env

load_backend_env()

from backend.constants import env_str  # noqa: E402
from backend.db.constants import DEFAULT_DB_URL_ASYNC, ENV_DATABASE_URL  # noqa: E402

config = context.config

# alembic.ini's logging sections exist for the `alembic` CLI, which runs in its
# own process. When alembic is driven in-process (the migration tests, a host
# that already configured logging) two things would leak into the host: the
# default `disable_existing_loggers=True` silences every logger created earlier
# and the ini's root section (level WARN, one stderr handler)
# strips the host's root handlers (pytest's caplog) and resets its level. So
# never disable existing loggers (this alone also covers an in-process host
# whose root logger has no handlers yet), and leave a root logger that
# already has handlers alone.
if config.config_file_name is not None and not logging.getLogger().handlers:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Only set from env if not already configured (e.g. by a test fixture or CI).
if not config.get_main_option("sqlalchemy.url", None):
    config.set_main_option("sqlalchemy.url", env_str(ENV_DATABASE_URL, DEFAULT_DB_URL_ASYNC))

# Import all models so Base.metadata is populated before autogenerate runs.
import backend.db.models  # noqa: E402, F401
from backend.db.base import Base  # noqa: E402

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = create_async_engine(
        config.get_main_option("sqlalchemy.url"),
        echo=False,
        hide_parameters=True,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
