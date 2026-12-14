"""Unit tests for the startup DB probe's pure parts.

DSN redaction and the two CRITICAL message shapes never touch a database —
`redact_database_url` and `format_*_message` are plain string functions, so
these live in `backend/tests/unit/` per docs/claude-roles/CLAUDE-CODER.md's split (never
touches a real database). The probe's actual retry/connect/schema-check
behaviour is covered by `backend/tests/integration/test_startup_probe.py`.
"""

import pytest

from backend.db.constants import ENV_DATABASE_URL
from backend.db.startup_probe import (
    DatabaseNotMigratedError,
    DatabaseSchemaAheadError,
    DatabaseUnreachableError,
    check_database_ready,
    format_not_migrated_message,
    format_schema_ahead_message,
    format_unexpected_probe_error_message,
    format_unreachable_message,
    redact_database_url,
)

# ---------------------------------------------------------------------------
# redact_database_url
# ---------------------------------------------------------------------------


def test_redact_strips_password_from_tcp_url():
    url = "postgresql+asyncpg://collhive_user:s3cr3t-pw@db.internal:5432/collhive"
    redacted = redact_database_url(url)
    assert redacted == "postgresql+asyncpg://collhive_user@db.internal:5432/collhive"
    assert "s3cr3t-pw" not in redacted


def test_redact_tcp_url_with_no_password_and_no_user():
    url = "postgresql+asyncpg://db.internal:5432/collhive"
    assert redact_database_url(url) == "postgresql+asyncpg://db.internal:5432/collhive"


def test_redact_tcp_url_preserves_user_with_no_password():
    url = "postgresql+asyncpg://collhive_user@db.internal:5432/collhive"
    assert (
        redact_database_url(url) == "postgresql+asyncpg://collhive_user@db.internal:5432/collhive"
    )


def test_redact_unix_socket_url_has_no_password_to_begin_with():
    # The default local dev/test shape: no host at all (peer auth).
    url = "postgresql+asyncpg:///collhive_test_e"
    assert redact_database_url(url) == "postgresql+asyncpg://[socket]/collhive_test_e"


def test_redact_unix_socket_url_with_explicit_user_and_password():
    url = "postgresql+asyncpg://svc:hunter2@/collhive"
    redacted = redact_database_url(url)
    assert redacted == "postgresql+asyncpg://svc@[socket]/collhive"
    assert "hunter2" not in redacted


def test_redact_url_with_no_database_name():
    url = "postgresql+asyncpg://user:pw@host:5432/"
    redacted = redact_database_url(url)
    assert redacted == "postgresql+asyncpg://user@host:5432/(unspecified)"
    assert "pw" not in redacted


# ---------------------------------------------------------------------------
# format_unreachable_message / format_not_migrated_message
# ---------------------------------------------------------------------------


def test_unreachable_message_shape():
    dsn = "postgresql+asyncpg://user:pw@127.0.0.1:1/collhive"
    error = DatabaseUnreachableError("ConnectionRefusedError: [Errno 111] Connection refused")
    msg = format_unreachable_message(dsn, error)

    assert msg.count("\n") == 0  # exactly one line
    assert "pw" not in msg
    assert "postgresql+asyncpg://user@127.0.0.1:1/collhive" in msg
    assert "Connection refused" in msg
    assert ENV_DATABASE_URL in msg
    # Distinct wording from the not-migrated message — a reader must be able
    # to tell the two failure modes apart at a glance.
    assert "unreachable" in msg.lower()
    assert "alembic" not in msg.lower()


def test_not_migrated_message_shape():
    dsn = "postgresql+asyncpg://user:pw@127.0.0.1:5432/collhive"
    error = DatabaseNotMigratedError("schema at 'abc123', migration head is 'def456'")
    msg = format_not_migrated_message(dsn, error)

    assert msg.count("\n") == 0
    assert "pw" not in msg
    assert "postgresql+asyncpg://user@127.0.0.1:5432/collhive" in msg
    assert "abc123" in msg and "def456" in msg
    assert ENV_DATABASE_URL in msg
    assert "alembic upgrade head" in msg
    # Distinct wording from the unreachable message.
    assert "unreachable" not in msg.lower()


def test_messages_collapse_multiline_underlying_errors_to_one_line():
    dsn = "postgresql+asyncpg:///collhive"
    multiline_error = DatabaseUnreachableError(
        "OSError: Multiple exceptions: [Errno 111] Connect call failed\nand a second line"
    )
    msg = format_unreachable_message(dsn, multiline_error)
    assert msg.count("\n") == 0
    assert "Multiple exceptions" in msg
    assert "and a second line" in msg  # collapsed onto the same line, not dropped


# ---------------------------------------------------------------------------
# redact_database_url NEVER raises — DSN shapes that broke the old
# urlsplit-based implementation, and content it must never leak even when it
# can't fully parse the input.
# ---------------------------------------------------------------------------


def test_redact_never_raises_on_unencoded_slash_in_password():
    # SQLAlchemy (and postgres) parse this password correctly by splitting on
    # the LAST '@' — urlsplit splits the netloc on the FIRST unescaped '/'
    # instead, which used to (a) raise trying to cast "pa" to a port and,
    # once THAT was guarded, (b) silently leak the "ss" tail of the password
    # into the redacted "database" field. Neither must happen.
    url = "postgresql+asyncpg://collhiveuser:pa/ss@127.0.0.1:5432/collhivedb"
    redacted = redact_database_url(url)  # must not raise
    assert redacted == "postgresql+asyncpg://collhiveuser@127.0.0.1:5432/collhivedb"
    assert "pa" not in redacted
    assert "ss" not in redacted


def test_redact_never_raises_on_unexpanded_env_var_as_port():
    # An unexpanded `${PGPORT}` compose/systemd placeholder — not a numeric
    # port, so both `urlsplit(...).port` and `make_url(...)` reject it; the
    # function must still return a safe string, never raise.
    url = "postgresql+asyncpg://u@host:${PGPORT}/db"
    redacted = redact_database_url(url)  # must not raise
    assert isinstance(redacted, str)
    assert "${PGPORT}" not in redacted


def test_redact_never_raises_on_garbage_input():
    for garbage in ("not a url at all :::: [[[", "", "   ", "://///"):
        redacted = redact_database_url(garbage)  # must not raise
        assert isinstance(redacted, str)
        assert redacted  # never empty — always a placeholder or a real redaction


def test_redact_still_drops_query_string_entirely():
    # The query string can carry a `?password=...`/`?sslmode=...` — must
    # never be echoed, regardless of parsing strategy.
    url = "postgresql://user:pw@host/db?sslmode=require&password=leak123"
    redacted = redact_database_url(url)
    assert "leak123" not in redacted
    assert "sslmode" not in redacted.lower()
    assert "password" not in redacted.lower()


# ---------------------------------------------------------------------------
# format_schema_ahead_message / format_unexpected_probe_error_message
# ---------------------------------------------------------------------------


def test_schema_ahead_message_shape():
    dsn = "postgresql+asyncpg://user:pw@127.0.0.1:5432/collhive"
    error = DatabaseSchemaAheadError(
        "schema at '0099' is unknown to this build; migration head is '0096'"
    )
    msg = format_schema_ahead_message(dsn, error)

    assert msg.count("\n") == 0
    assert "pw" not in msg
    assert "0099" in msg and "0096" in msg
    assert ENV_DATABASE_URL in msg
    # Distinct remedy from the "behind head" message — must NOT tell the
    # operator to run `alembic upgrade head` (it cannot help here).
    assert "alembic upgrade head" not in msg
    assert "newer" in msg.lower() or "ahead" in msg.lower()
    assert "downgrade" in msg.lower() or "deploy" in msg.lower()


def test_schema_ahead_message_is_distinct_wording_from_not_migrated():
    dsn = "postgresql+asyncpg:///collhive"
    ahead_msg = format_schema_ahead_message(dsn, DatabaseSchemaAheadError("x"))
    behind_msg = format_not_migrated_message(dsn, DatabaseNotMigratedError("x"))
    assert ahead_msg != behind_msg


def test_unexpected_probe_error_message_shape():
    dsn = "postgresql+asyncpg://user:pw@127.0.0.1:5432/collhive"
    error = RuntimeError("something the probe's own guards didn't anticipate")
    msg = format_unexpected_probe_error_message(dsn, error)

    assert msg.count("\n") == 0
    assert "pw" not in msg
    assert ENV_DATABASE_URL in msg
    assert "unexpectedly" in msg.lower() or "bug" in msg.lower()


# ---------------------------------------------------------------------------
# check_database_ready's unreachable message carries attempt count + timeout
# — pure/unit-testable by faking the connect step so no real
# engine or database is ever touched.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unreachable_error_message_carries_attempts_and_timeout(monkeypatch):
    import backend.db.startup_probe as startup_probe

    async def always_times_out(engine, timeout_seconds):
        raise TimeoutError

    monkeypatch.setattr(startup_probe, "_select_1", always_times_out)

    with pytest.raises(startup_probe.DatabaseUnreachableError) as exc_info:
        await check_database_ready(engine=object(), retries=2, timeout_seconds=3.5)

    message = str(exc_info.value)
    assert "2" in message  # attempt count
    assert "3.5" in message  # per-attempt timeout
    assert "TimeoutError" in message
