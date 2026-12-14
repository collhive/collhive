"""Running alembic in-process must not disturb the host's logging.

``env.py`` used to call ``fileConfig(alembic.ini)`` with the default
``disable_existing_loggers=True`` (silencing every logger created earlier) and
let the ini's root section strip the host's root handlers.
"""

from __future__ import annotations

import logging
import os

from alembic import command
from alembic.config import Config

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


def test_in_process_alembic_does_not_disable_loggers_or_strip_caplog(caplog):
    app_logger = logging.getLogger("backend.tests.alembic_probe")
    root_level = logging.getLogger().level
    root_handlers = list(logging.getLogger().handlers)

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", ASYNC_URL)
    command.current(cfg)  # runs env.py, as every upgrade/downgrade does

    assert not app_logger.disabled
    assert logging.getLogger().level == root_level
    assert logging.getLogger().handlers == root_handlers
    with caplog.at_level(logging.WARNING, logger=app_logger.name):
        app_logger.warning("still captured")
    got = [r.getMessage() for r in caplog.records if r.name == app_logger.name]
    assert got == ["still captured"]
