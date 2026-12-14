"""Own-logger views of pytest's ``caplog``.

``caplog`` hangs its handler on the ROOT logger, so it also collects whatever
an unrelated, already-leaked object logs when the garbage collector finalises
it during this test -- typically asyncio's "Future exception was never
retrieved" for another test's dead asyncpg connection (ERROR, with exc_info).
A test that asserts "nothing was logged" must only look at the loggers of the
code under test.
"""

from __future__ import annotations

import logging


def own_records(caplog, *logger_names: str) -> list[logging.LogRecord]:
    """The captured records written by one of *logger_names* (or a child)."""
    return [
        r
        for r in caplog.records
        if any(r.name == n or r.name.startswith(n + ".") for n in logger_names)
    ]
