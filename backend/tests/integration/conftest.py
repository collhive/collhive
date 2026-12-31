"""Redirect backend.services.audit.AsyncSessionLocal to the test database.

Creates a fresh engine per call so asyncpg connections are always bound to the
current test function's event loop (pytest-asyncio uses function-scoped loops).

Also installs the single global `get_db` override: every FastAPI
route built by any test's `create_app()` reads its DB session through
`backend.db.session.get_db`, which in turn calls the module-level
`AsyncSessionLocal()`. `get_db` looks that name up as a *module global* on
every call (it's defined in `backend.db.session`, not imported by reference
elsewhere), so patching `backend.db.session.AsyncSessionLocal` here affects
every `Depends(get_db)` call in the whole suite, regardless of which app
instance or test file it came from — no per-test `dependency_overrides`
needed, and no dependence on when `create_app()`/`get_db` were imported by a
given test module (which would be too late to patch reliably; see
`_AppSessionFactory` below and the comment there).
"""

import atexit
import os
import shutil
import tempfile
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.constants import ENV_BLOB_DIR
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    DEFAULT_TEST_DB_URL_SYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ENV_TEST_DATABASE_URL_SYNC,
)
from backend.db.models.automations import Automation
from backend.db.models.personas import Persona, UserPersona
from backend.services.actor import Actor
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.reaped_engine import EngineReaper, take_stranded

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
SYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_SYNC, DEFAULT_TEST_DB_URL_SYNC)


# ---------------------------------------------------------------------------
# Default BLOB_DIR for the whole integration suite
#
# DEFAULT_BLOB_STORE flipped to "filesystem" in this change, which means
# `get_blob_store()` (called by `persist_message_attachments`) now tries to
# create/write to `BLOB_DIR` — default `/data/blobs`, a production CONTAINER
# path that does not exist on a dev host or in CI.
#
# This MUST be set as a plain module-level side effect, at IMPORT time —
# NOT inside a fixture. `backend/worker.py` (imported by
# `test_worker.py`/`test_process_roles_lifespan.py`, among others) calls
# `_check_blob_store()` at its own MODULE level (mirroring
# `_check_process_role()`'s existing, earlier posture — see that module's
# docstring), and a `BlobStoreConfigError` there is caught and turned into
# `os._exit(1)` — a hard process kill, no exception, no pytest report, just
# the whole pytest process vanishing mid-collection with NO output at all
# (confirmed live: `pytest backend/tests/integration/test_worker.py
# --collect-only` alone reproduces it). A fixture — even a session-scoped
# autouse one — runs too late: pytest finishes IMPORTING every test module
# in a directory (which is what triggers `backend.worker`'s own
# module-level check, just by being imported) before any fixture in that
# session executes. Setting this at conftest IMPORT time works because
# pytest always imports a directory's `conftest.py` before any test module
# inside it.
#
# UNLESS a test already set its own value first (a test asserting
# `FilesystemBlobStore`'s OWN root/writability behaviour uses `monkeypatch`
# + its own `tmp_path`, which always wins for the DURATION of that test —
# this module-level default only ever fires once, here, before any test
# runs). One shared root for the whole session is fine — attachments
# accumulate there across tests (same posture as the shared Postgres test
# database), and nothing in this suite asserts on the TOTAL contents of
# that directory across files.
# ---------------------------------------------------------------------------

if os.environ.get(ENV_BLOB_DIR) is None:
    _default_blob_dir_path = tempfile.mkdtemp(prefix="collhive-test-blob-store-")
    os.environ[ENV_BLOB_DIR] = _default_blob_dir_path
    # This directory is otherwise never cleaned up —
    # one leaked temp dir per pytest run, per host, forever. Registered
    # with atexit (not a fixture teardown — see the paragraph above this
    # block for why the whole thing has to be a plain module-level side
    # effect, before any fixture could run).
    atexit.register(shutil.rmtree, _default_blob_dir_path, ignore_errors=True)


# ---------------------------------------------------------------------------
# An employee's own automation belongs to a persona
#
# ``automations.persona_id`` is NOT NULL for every automation with an owner
# (CHECK ``ck_automations_persona_owner``). ~150 older tests build such a
# row directly and never care which persona it is on. A test MODULE that does
# opts in with ``pytestmark = pytest.mark.default_own_automation_persona``:
# there, a plain ``Automation(user_id=...)`` insert gets the owner's first
# connected, enabled persona (or a fresh one they are connected to) filled in
# right before the INSERT. Everywhere else the default is OFF, so production
# code that creates an owned Automation without a persona fails under test
# instead of being papered over. A test that CARES passes ``persona_id``
# explicitly, which this never overrides.
# ---------------------------------------------------------------------------

_default_own_persona_enabled = False


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "default_own_automation_persona: give a directly-built owned Automation "
        "the owner's first persona",
    )
    config.addinivalue_line(
        "markers",
        "push_hooks: keep the turn runner's and the automation engine's phone and desktop "
        "notification hooks (they are switched off for every other test)",
    )


@pytest.fixture(autouse=True)
def _no_push_notification_hooks(request, monkeypatch):
    """A turn's end and an automation run's close each start a background push send. Under the
    suite's one shared session it would query beside the test; only the tests that are about the
    hooks (``@pytest.mark.push_hooks``) keep them."""
    if request.node.get_closest_marker("push_hooks") is not None:
        return
    monkeypatch.setattr(
        "backend.services._automations_engine._spawn_run_notification", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "backend.turns.in_process.InProcessTurnRunner._notify_device",
        lambda self, turn, activity: None,
    )


@pytest.fixture(autouse=True)
def _push_hosts_resolve_publicly(monkeypatch):
    """A push endpoint's name is resolved at send time (and must resolve to a global address);
    the suite has no network, so every name resolves to one public address."""

    async def _resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr("backend.services.webpush.resolve_public_addresses", _resolve)


@pytest.fixture(autouse=True)
def _own_automation_persona_default(request):
    global _default_own_persona_enabled
    _default_own_persona_enabled = (
        request.node.get_closest_marker("default_own_automation_persona") is not None
    )
    yield
    _default_own_persona_enabled = False


@sa.event.listens_for(Automation, "before_insert")
def _default_own_automation_persona(mapper, connection, target) -> None:
    if not _default_own_persona_enabled:
        return
    if target.user_id is None or target.persona_id is not None:
        return
    persona_id = connection.execute(
        sa.select(Persona.id)
        .join(UserPersona, UserPersona.persona_id == Persona.id)
        .where(UserPersona.user_id == target.user_id, Persona.enabled.is_(True))
        .order_by(Persona.created_at, Persona.id)
        .limit(1)
    ).scalar()
    if persona_id is None:
        persona_id = connection.execute(
            sa.insert(Persona)
            .values(id=uuid.uuid4(), name=f"own-automation-persona-{uuid.uuid4()}", prompt="")
            .returning(Persona.id)
        ).scalar_one()
        connection.execute(
            sa.insert(UserPersona).values(
                id=uuid.uuid4(), user_id=target.user_id, persona_id=persona_id
            )
        )
    target.persona_id = persona_id


# ---------------------------------------------------------------------------
# The one migration fixture
#
# Previously 90 test files each declared their own copy of this fixture
# (under the name `applied_migrations` or, in 8 files, `apply_migrations`) —
# `scope="session"` caches per *fixture definition object*, not per fixture
# *name*, so 90 distinct function objects meant 90 replays of the full
# migration chain (~2.1s each) instead of one. .
#
# Consolidated here as the single `applied_migrations` fixture. Every test
# file that used to define its own copy now picks this one up automatically
# (autouse=True) with no per-file reference needed; a few files still name it
# explicitly as a fixture *dependency* (e.g. `seeded_blocks(applied_migrations)`
# in the automation test files) — that still resolves correctly to this one
# shared definition.
# ---------------------------------------------------------------------------


# Also covers ``applied_migrations``'s own ``DROP SCHEMA public CASCADE``:
# a connection left "idle in
# transaction" by another test file (or, for THIS statement specifically,
# by anything left over from a PREVIOUS pytest invocation entirely, since
# this fixture runs first, before any test file's own teardown has had a
# chance to leak anything THIS run) — most commonly a fire-and-forget
# ``write_admin_action``/``insert_*`` task (``backend/telemetry/writer.py``,
# ``asyncio.create_task``) whose owning test function returned before that
# task actually finished — holds a lock (as little as ACCESS SHARE on one
# row's table) that a ``DROP SCHEMA``/``TRUNCATE`` needs ACCESS EXCLUSIVE
# on, and the default (no) lock_timeout means the wait is unbounded: a real
# hang, once observed deterministically on the six-file selection
# ``_clean_slate``'s own docstring lists (``pytest
# backend/tests/integration/test_auth_sources_api.py
# test_tenant_config_admin_tools.py test_tenant_config_service.py
# test_auth_local.py test_admin_users_service.py
# test_web_login_page.py -q``), not a flake — and
# ALSO reachable one statement earlier than ``_clean_slate``, if the wedge
# already existed before this run started (this fixture's own
# ``DROP SCHEMA`` is the very first statement any test in the whole suite
# issues). Draining every such fire-and-forget task before a test file's
# own teardown is the real, structural fix — see the ``_drain_pending_audit_writes``
# autouse fixture below. This constant remains,
# belt-and-suspenders: it makes any wedge that slips past that fixture (or
# predates this pytest invocation entirely) fail FAST and NAME the blocker
# instead of hanging a developer's or CI's shell indefinitely.
_CLEAN_SLATE_LOCK_TIMEOUT_MS = 5_000


def _rebuild_schema() -> None:
    """Drop the public schema and replay every migration."""
    from alembic import command
    from alembic.config import Config

    engine = sa.create_engine(SYNC_URL, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(sa.text(f"SET lock_timeout = '{_CLEAN_SLATE_LOCK_TIMEOUT_MS}ms'"))
        try:
            conn.execute(sa.text("DROP SCHEMA public CASCADE"))
        except sa.exc.OperationalError as exc:
            others = conn.execute(
                sa.text(
                    "SELECT pid, state, "
                    "COALESCE(now() - xact_start, interval '0')::text AS xact_age, "
                    "left(query, 200) AS query "
                    "FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                    "ORDER BY xact_start"
                )
            ).fetchall()
            raise RuntimeError(
                "applied_migrations's DROP SCHEMA public CASCADE was blocked for over "
                f"{_CLEAN_SLATE_LOCK_TIMEOUT_MS}ms (lock_timeout) — some other connection "
                "on this database is holding a lock this statement needs, most likely a "
                "leaked fire-and-forget audit write from a PREVIOUS pytest run against "
                "this database. Other connections open on this database "
                f"right now: {[dict(r._mapping) for r in others]!r}"
            ) from exc
        conn.execute(sa.text("CREATE SCHEMA public"))
    engine.dispose()

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", ASYNC_URL)
    command.upgrade(cfg, "head")


_head_revision: str | None = None


def _schema_is_at_head() -> bool:
    """True when the database's recorded revision is the newest migration."""
    global _head_revision
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    if _head_revision is None:
        _head_revision = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    engine = sa.create_engine(SYNC_URL, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            try:
                rows = conn.execute(sa.text("SELECT version_num FROM alembic_version")).fetchall()
            except sa.exc.ProgrammingError:
                return False
    finally:
        engine.dispose()
    return [r[0] for r in rows] == [_head_revision]


@pytest.fixture(scope="session", autouse=True)
def applied_migrations():
    """Drop and recreate the public schema, then apply all migrations — once per run.

    The work is ``_rebuild_schema`` below, which ``_clean_slate`` also calls
    when a contract test run earlier in the SAME process (under
    ``pytest -n`` a worker interleaves contract and integration files, where a
    serial run does every contract file first) left the schema at an older
    revision.

    (No logger re-enabling step: ``backend/db/migrations/env.py`` no longer lets
    ``fileConfig`` disable existing loggers or touch an already-configured root
    logger when alembic runs in-process.)

    ``lock_timeout``:
    the SAME constant and the SAME "name every other open connection"
    diagnostic ``_clean_slate`` below uses, applied to THIS fixture's own
    ``DROP SCHEMA public CASCADE`` — see ``_CLEAN_SLATE_LOCK_TIMEOUT_MS``'s
    own comment above for why a wedge can reach this statement too, one
    statement earlier than ``_clean_slate``'s own TRUNCATE.
    """
    _rebuild_schema()


@pytest.fixture(scope="module", autouse=True)
def _clean_slate(applied_migrations):
    """TRUNCATE every table before each test *file* runs.

    The migration chain now runs once for the whole suite (see
    ``applied_migrations`` above) instead of once per file, which removes
    the accidental cleanup the old per-file ``DROP SCHEMA public CASCADE``
    provided: most tests are isolated by the transactional ``db`` fixture
    (rolled back on teardown) and never need this, but a handful —
    concurrency tests, whose whole point is that two separate connections
    must observe the same row — deliberately commit outside that
    transaction. Left alone, those commits would now leak into every test
    file that runs afterward.

    A data-only ``TRUNCATE`` restores the old per-file guarantee cheaply
    (milliseconds, no DDL, no migration replay) at ``scope="module"`` — once
    per test file, matching the granularity of the fixture it replaces.
    ``RESTART IDENTITY`` resets any serial/identity sequences too, so a
    truncated table's next generated id doesn't depend on how many rows a
    prior file inserted.

    The table list is read from the live database (``information_schema``
    via SQLAlchemy's inspector) rather than hardcoded or taken from
    ``Base.metadata`` — the latter is missing at least three tables whose
    ORM models aren't imported by ``backend.db.models.__init__`` (verified:
    ``admin_chat_conversations``/``admin_chat_messages``,
    ``api_wrappers``/``api_wrapper_operation_tests``,
    ``oauth_consent_pending``), so it would silently under-truncate. Reading
    the live schema is also what makes this correct without maintenance: a
    future migration that adds a table is truncated automatically.

    ``alembic_version`` is deliberately excluded — it isn't test data, and
    truncating it would strand the connection with no recorded migration
    state.

    ``lock_timeout``:
    set on this connection BEFORE the ``TRUNCATE`` so a blocked wait fails
    after ``_CLEAN_SLATE_LOCK_TIMEOUT_MS`` instead of hanging forever — see
    that constant's own comment above for the mechanism, and the
    ``_drain_pending_audit_writes`` autouse fixture below for the structural
    fix that should make this timeout mostly
    theoretical from here on. On timeout, every other connection currently
    open on this database is listed (pid, state, how long its transaction
    has been open, and its query) so the failure names the blocker directly
    rather than leaving a bare ``QueryCanceledError`` for someone to
    re-diagnose by hand.
    """
    if not _schema_is_at_head():
        _rebuild_schema()
    engine = sa.create_engine(SYNC_URL, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(sa.text(f"SET lock_timeout = '{_CLEAN_SLATE_LOCK_TIMEOUT_MS}ms'"))
        # Nothing of ours is mid-transaction between two test files,
        # so a connection "idle in transaction" in this database was stranded by
        # an earlier test (a unit file on the same xdist worker, or a previous
        # integration file) - typically code that opened a session on the app's
        # own engine and had its task cancelled after BEGIN when the test's loop
        # closed. It would break the tests that count such connections, and it
        # hides the leaking test, so fail here, naming it, instead of ending it.
        strays = conn.execute(
            sa.text(
                "SELECT pid, left(query, 200), now() - state_change, backend_start, xact_start "
                "FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND state LIKE 'idle in transaction%'"
            )
        ).fetchall()
        if strays:
            listing = "; ".join(
                f"pid {pid}, last query {query!r}, idle for {idle}, connection opened {opened}, "
                f"transaction begun {begun}"
                for pid, query, idle, opened, begun in strays
            )
            raise RuntimeError(
                "a connection was left idle in a transaction in this test database "
                f"by an earlier test: {listing}. Probable source: a test that "
                "reaches the app's real engine (backend.db.session) without an "
                "override - a fire-and-forget task, or a helper that opens its own "
                "session - and whose event loop closed after BEGIN. Find the test: "
                "run the earlier unit files one at a time and look at "
                "pg_stat_activity afterwards; then patch the DB-touching call out, "
                "await/cancel the task, or dispose the engine at teardown."
            )
        tables = [
            name
            for name in sa.inspect(conn).get_table_names(schema="public")
            if name != "alembic_version"
        ]
        if tables:
            quoted = ", ".join(f'"{name}"' for name in tables)
            try:
                conn.execute(sa.text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))
            except sa.exc.OperationalError as exc:
                others = conn.execute(
                    sa.text(
                        "SELECT pid, state, "
                        "COALESCE(now() - xact_start, interval '0')::text AS xact_age, "
                        "left(query, 200) AS query "
                        "FROM pg_stat_activity "
                        "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                        "ORDER BY xact_start"
                    )
                ).fetchall()
                raise RuntimeError(
                    "_clean_slate's TRUNCATE was blocked for over "
                    f"{_CLEAN_SLATE_LOCK_TIMEOUT_MS}ms (lock_timeout) — some other "
                    "connection on this database is holding a lock this TRUNCATE needs, "
                    "most likely a leaked fire-and-forget audit write from a previous "
                    "test file's test. Other connections open on this "
                    f"database right now: {[dict(r._mapping) for r in others]!r}"
                ) from exc
        # `system_config` is a CHECK(id=1) singleton that migration 0001
        # seeds on a fresh database (`INSERT INTO system_config (id,
        # platform_version) VALUES (1, '0.0.0')`) — several services 404
        # without that row. The old per-file DROP SCHEMA + re-migrate put it
        # back for free by replaying migration 0001; TRUNCATE does not, so
        # restore it explicitly to keep the post-fixture state identical to
        # what a fresh migration run leaves.
        if "system_config" in tables:
            conn.execute(
                sa.text("INSERT INTO system_config (id, platform_version) VALUES (1, '0.0.0')")
            )
    engine.dispose()


@pytest.fixture(autouse=True)
def _block_real_user_tool_view_fetch(monkeypatch):
    """No test reaches a real upstream for an employee's tool view.

    ``backend.services.user_tool_views.fetch_view`` makes a ``tools/list``
    call with the employee's own credential whenever one is stored
    (``me.set_static_credential``) and lazily on every dispatch to a
    per-user static server — paths many tests drive against a fake
    ``https://mcp.example.com``. Unpatched, each would be a real HTTP call.
    This replaces that module's ``fetch_manifest`` with one that fails like
    an unreachable server (so the view stays absent: no filtering, the
    behaviour those tests were written against); a test that wants a view
    patches ``backend.services.user_tool_views.fetch_manifest`` itself,
    which wins inside its own ``with patch(...)`` block.
    """
    from backend.mcp_client.manifest import ManifestFetchError

    async def _blocked(base_url, **_kwargs):
        raise ManifestFetchError(
            f"real tools/list to {base_url!r} blocked in tests — patch "
            "backend.services.user_tool_views.fetch_manifest"
        )

    monkeypatch.setattr("backend.services.user_tool_views.fetch_manifest", _blocked)


@pytest.fixture(autouse=True)
def _block_real_oauth_discovery(monkeypatch):
    """No test reaches a real server through OAuth discovery.

    Saving an OAuth server with an empty authorize/token URL or client ID
    runs RFC 9728 / RFC 8414 discovery (and maybe RFC 7591 registration)
    against its ``base_url`` — unpatched, a real HTTP call to whatever host
    a test names (``api.githubcopilot.com`` answered for real while this was
    written). This installs a transport in ``backend.oauth.discovery`` that
    fails loudly, naming the URL; a test that wants discovery installs
    ``backend.tests.fixtures.fake_oauth_provider.FakeOAuthProvider``, which
    replaces it.
    """
    import httpx

    import backend.oauth.discovery as discovery_module
    from backend.tests.fixtures.fake_tools_list import _HttpxWithFakeTransport

    def _refuse(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(
            f"real OAuth discovery request to {request.url} blocked in tests — install "
            "FakeOAuthProvider (backend/tests/fixtures/fake_oauth_provider.py)"
        )

    monkeypatch.setattr(
        discovery_module, "httpx", _HttpxWithFakeTransport(httpx.MockTransport(_refuse))
    )


@pytest.fixture(autouse=True)
def _no_stranded_sessions():
    """Fail on a session the app opened that was still inside a transaction when
    its task was cancelled.

    ``_EngineDisposingSession`` terminates such a connection so it cannot break
    the next file, but terminating it silently would hide the product path that
    stranded it. ``EngineReaper`` records it (pid, where the session was opened,
    the test running); this fixture fails the test that is current when the
    record is found - at its start, for one stranded by an earlier test's closing
    loop. Sessions opened under a task the app itself cancels at shutdown (the
    chat runner, the orchestrator, ...) are only counted - see ``reaped_engine``.
    """
    _fail_on_stranded_sessions("by an earlier test")
    yield
    _fail_on_stranded_sessions("during this test")


def _fail_on_stranded_sessions(when: str) -> None:
    stranded = take_stranded()
    if stranded:
        listing = "; ".join(
            f"pid {e.pid}, opened by the task whose root coroutine is {e.root!r} at "
            f"{e.opened_at}, while the test {e.opened_in_test} was running "
            f"(found in a transaction during {e.ended_in_test})"
            for e in stranded
        )
        pytest.fail(
            f"a session was cancelled while inside a transaction, {when}: {listing}. "
            "Find the task that was cancelled mid-query; await it or cancel it "
            "before the test ends, or patch out the database call. (Only the app's own "
            "shutdown-cancelled background loops are excused: see "
            "reaped_engine._SHUTDOWN_CANCELLED_ROOTS.)",
            pytrace=False,
        )


@pytest_asyncio.fixture(autouse=True)
async def _drain_pending_audit_writes():
    """Drain outstanding fire-and-forget audit/trace write tasks after every test.

    the structural fix for the hazard
    ``_clean_slate``'s and ``applied_migrations``'s own ``lock_timeout``
    comments describe: a fire-and-forget ``write_audit_event`` /
    ``write_trace_event`` / ``write_admin_action`` / ``write_audit_tool_call_step``
    task (``backend/telemetry/writer.py``, ``asyncio.create_task``) can still
    be running when the test function that scheduled it returns, and — if
    that test committed its own DB work outside the rolled-back ``db``
    transaction — the write's own connection can still be "idle in
    transaction" by the time the NEXT test file's ``_clean_slate`` TRUNCATE
    (or ``applied_migrations``'s ``DROP SCHEMA``, for a wedge that outlives a
    whole pytest invocation) tries to take a lock it holds.

    This makes the drain a property of the SUITE, not of individual test
    authors' discipline for EVERY ASYNC test: pytest-asyncio gives each
    ``async def test_*`` its own event loop, and this fixture — itself
    async, so it runs on that SAME loop — awaits every still-pending write
    task that loop scheduled before control returns to pytest, instead of
    relying on each committed-session test to remember to drain by hand (see
    ``docs/claude-roles/CLAUDE-CODER.md``'s testing rules).

    a ``def test_*`` (sync) test is a narrower case:
    pytest-asyncio 1.x still runs this autouse async fixture for it (on a
    freshly-created loop of its own, since a sync test has none), but that
    loop is NOT the loop any ``TestClient`` request inside the sync test ran
    on — ``TestClient`` drives the ASGI app from its own internal portal
    thread/loop. ``drain_pending_writes``'s own loop filter (see its
    docstring) then correctly finds nothing of THIS fixture's loop to await,
    so the fixture drains zero tasks for a sync test, not "every" task. This
    is not currently a live gap — none of the five sync ``TestClient`` test
    files in this suite exercises a mutating endpoint that would schedule an
    audit/trace write — but it is a real, documented limit of this fixture,
    not "every test, sync or async".

    ``function``-scoped, not ``session``-scoped: asyncpg connections — and so
    the tasks these writes actually run as — are bound to the event loop
    they were created on, and pytest-asyncio (per this file's
    ``_PerCallSessionFactory`` docstring) uses a fresh event loop per test
    function. A session-scoped fixture's own teardown would run after every
    per-function loop except the last has already been closed, so it could
    not await those tasks at all; running this at `function` scope keeps the
    drain on the SAME loop that created the tasks, for every ASYNC test.
    """
    yield
    await drain_pending_writes()


def make_actor(user, *, is_admin: bool | None = True) -> Actor:
    """Build the ``Actor`` that ``get_current_user`` returns, from a test's ORM row.

    The auth boundary returns a frozen ``Actor``, so a
    ``dependency_overrides[get_current_user]`` (or ``get_admin_user``) override
    must return one too — an ORM ``User`` no longer matches what routes and
    services receive in production.

    ``is_admin`` defaults to True (``role='admin'``) because nearly every
    caller also overrides ``get_admin_user`` (bypassing the admin check
    entirely); ``False`` gives ``role='user'``.

    ⚠️ A test that exercises the REAL ``get_admin_user`` gate must pass
    ``is_admin=None``: the role is then read off the committed ``users.role``
    column (``Actor.from_user``), so the outcome is decided by DB state —
    asserting a 403/200 against a role the test handed itself proves
    nothing. See ``test_wrapper_test_operation_endpoint.py::_make_app``.
    """
    if is_admin is None:
        return Actor.from_user(user)
    return Actor(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        role="admin" if is_admin else "user",
    )


# Set by a test's transactional `db` fixture (see test files) to publish the
# current test's session so app-routed DB reads/writes join the same
# rolled-back transaction as the test's own assertions. Unset for tests that
# don't request `db` (e.g. test_health.py) — those fall back to a fresh
# session against the test database (never the app's default DB).
_current_test_session: ContextVar[AsyncSession | None] = ContextVar(
    "_current_test_session", default=None
)


class _PerCallSessionFactory:
    """Drop-in replacement for async_sessionmaker that creates a fresh engine per call.

    Needed because asyncpg connections are event-loop bound. With per-function event
    loops, a shared engine's pool connections become stale after the first test.
    """

    def __call__(self) -> "_EngineDisposingSession":
        engine = create_async_engine(ASYNC_URL)
        return _EngineDisposingSession(engine)


class _EngineDisposingSession:
    def __init__(self, engine):
        self._engine = engine
        # A fire-and-forget task cancelled while it holds this session
        # (the test's loop closing) unwinds through ``__aexit__`` and a second
        # cancellation can skip the ``dispose()`` below (SQLAlchemy shields the
        # session's own close), leaving the connection open on a closed loop -
        # "idle in a transaction" in the worker's database for every later file if
        # it was in one. Track what the engine opens so ``__aexit__`` can end it
        # synchronously; ``EngineReaper`` records the ones found in a transaction
        # (``_no_stranded_sessions`` fails the test), un-disposed idle ones are
        # silent cleanup.
        self._reaper = EngineReaper(engine)
        self._session: AsyncSession = async_sessionmaker(engine, expire_on_commit=False)()

    async def __aenter__(self) -> AsyncSession:
        return await self._session.__aenter__()

    async def __aexit__(self, *args):
        try:
            result = await self._session.__aexit__(*args)
            await self._engine.dispose()
            return result
        finally:
            self._reaper.terminate_open_connections()


@asynccontextmanager
async def _per_call_session():
    """A ``backend.services._session.session()`` stand-in on a fresh engine."""
    async with _PerCallSessionFactory()() as db:
        yield db


@pytest.fixture(scope="session", autouse=True)
def patch_writer_session():
    # The ORM row construction (and its own AsyncSessionLocal
    # usage) that backend.telemetry.writer used to do directly now lives in
    # backend.services.audit's insert_* functions — patch it there. writer.py
    # imports those functions under their original private names, so this
    # still governs every backend.telemetry.writer.write_* call in the suite.
    #
    # The running-turn heartbeat (backend.services.turn_heartbeat)
    # is the same kind of writer — concurrent with the turn, its own session
    # per beat — so it gets the same independent per-call connection, never
    # the turn's (shared, transactional) test session.
    import backend.services.audit as audit_service_module
    import backend.services.turn_heartbeat as heartbeat_module

    original = audit_service_module.AsyncSessionLocal
    original_heartbeat = heartbeat_module.AsyncSessionLocal
    audit_service_module.AsyncSessionLocal = _PerCallSessionFactory()
    heartbeat_module.AsyncSessionLocal = _PerCallSessionFactory()
    # bus_payloads is a writer of the same kind - the bus's sender
    # and receiver tasks call it concurrently with the turn - so it too gets a
    # per-call connection. It opens sessions through the service seam, which
    # ``patch_app_db_session`` points at the shared-session factory; this
    # override of the module-level name ``session``, which bus_payloads
    # resolves at call time, takes precedence over that.
    import backend.services.bus_payloads as bus_payloads_module

    original_bus_session = bus_payloads_module.session
    bus_payloads_module.session = _per_call_session
    yield
    bus_payloads_module.session = original_bus_session
    audit_service_module.AsyncSessionLocal = original
    heartbeat_module.AsyncSessionLocal = original_heartbeat


class _PassthroughSession:
    """Async context manager that hands out an already-open session unclosed.

    Used when the current test published its transactional session via
    `_current_test_session` — ownership (close + rollback) stays with that
    test's `db` fixture, so `__aexit__` here is a deliberate no-op. Mirrors
    the SQLAlchemy "join a Session into an external transaction" pattern that
    the `db` fixture already implements (session bound to a connection with
    a manually-started transaction) — closing/reusing the session mid-test
    does not affect that connection-level transaction, and app-route
    `db.commit()` calls join the same external transaction rather than
    escaping it, which is exactly what already made the old ad-hoc per-test
    `dependency_overrides[get_db] = <yield the db fixture>` pattern safe.
    """

    def __init__(self, session: AsyncSession):
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *args):
        return None


class _AppSessionFactory:
    """Drop-in replacement for `backend.db.session.AsyncSessionLocal` in tests.

    Every call (i.e. every `get_db()` invocation, i.e. every app-routed DB
    dependency in the whole suite) resolves through here:
    - a test that published a session via the `db` fixture reuses it
      (`_PassthroughSession`), joining the same rolled-back transaction;
    - a test that didn't (no `db` fixture requested) falls back to a fresh
      session against the *test* database — never the app's default DB.
    """

    def __call__(self):
        session = _current_test_session.get()
        if session is not None:
            return _PassthroughSession(session)
        return _EngineDisposingSession(create_async_engine(ASYNC_URL))


@pytest.fixture(scope="session", autouse=True)
def patch_app_db_session():
    """Route every app-opened session through the test's transaction.

    Two places must be patched, not one:

    - ``backend.db.session.AsyncSessionLocal`` — what ``get_db()`` and any
      module doing ``from backend.db.session import AsyncSessionLocal`` at call
      time resolves.
    - ``backend.services._session`` — the service layer's seam. It binds the
      factory at *import* time, so patching the module attribute above does
      not reach it. This is precisely the patch-where-imported hazard the seam
      exists to remove, and the seam's own ``set_session_factory`` is the
      supported way to override it.

    Miss the second and every service opens a real connection outside the
    test's transaction: it cannot see rows the test just created, and its
    commits escape the rollback and leak into the next test.
    """
    import backend.db.session as db_session_module
    from backend.services import _session as services_session

    factory = _AppSessionFactory()

    original = db_session_module.AsyncSessionLocal
    db_session_module.AsyncSessionLocal = factory
    services_session.set_session_factory(factory)
    yield
    db_session_module.AsyncSessionLocal = original
    services_session.reset_session_factory()


@pytest.fixture
def persona_selection_held_live():
    """Hold the chat handler's pre-persist persona check open.

    A turn in a conversation with no live persona selection is refused
    before anything is stored. Chat-turn tests whose subject is something else
    (streaming, failure persistence, token usage, attachments, …) drive
    conversations with no persona; they opt in with
    `pytestmark = pytest.mark.usefixtures("persona_selection_held_live")`.
    The refusal itself is covered for real in
    test_conversation_persona_selection.py.
    """
    from unittest.mock import AsyncMock, patch

    with patch("backend.api.chat.selection_state", AsyncMock(return_value="live")):
        yield


# ---------------------------------------------------------------------------
# A lock wait is bounded and names its holder
#
# A test's own session (the savepoint-wrapped ``db``, never committed) keeps every
# transaction-level lock it takes until the test ends. Code under test that takes the
# same lock on ANOTHER connection then waits for it on the loop that has to finish the
# test: nothing ends the wait, and a pre-push hook sat 78 minutes on
# ``pg_advisory_xact_lock``. Every connection to the test database now gives up a lock
# wait after ``TEST_LOCK_TIMEOUT_SECONDS``, and the failing test's report lists who held
# what (``pytest_runtest_makereport`` below).
# ---------------------------------------------------------------------------

TEST_LOCK_TIMEOUT_SECONDS = 30


def _set_lock_timeout(dbapi_connection, _record) -> None:
    """Pool ``connect`` listener: every new connection of this process gives up a lock wait.
    A session ``SET`` (``_clean_slate``, ``truncate_test_data``, the migrations fixture) made
    afterwards still wins. Nothing is written to the database (an ``ALTER DATABASE`` would
    outlive the run on the base database of a serial run)."""
    run_async = getattr(dbapi_connection, "run_async", None)  # asyncpg's adapted connection
    sql = f"SET lock_timeout = '{TEST_LOCK_TIMEOUT_SECONDS}s'"
    if run_async is not None:
        run_async(lambda raw: raw.execute(sql))
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(sql)
    finally:
        cursor.close()
    dbapi_connection.commit()  # psycopg2 opened a transaction for the SET: commit keeps it


sa.event.listen(sa.pool.Pool, "connect", _set_lock_timeout)


def lock_holders_report() -> str:
    """Who is connected to the test database, what each holds and what each waits for."""
    engine = sa.create_engine(SYNC_URL, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT a.pid, a.state, "
                    "COALESCE(now() - a.xact_start, interval '0')::text AS xact_age, "
                    "left(a.query, 160) AS last_query, "
                    "(SELECT string_agg(l.locktype || ':' || COALESCE(l.relation::regclass::text, "
                    "l.classid::text || '/' || l.objid::text) || ' ' || l.mode || "
                    "CASE WHEN l.granted THEN '' ELSE ' (WAITING)' END, ', ') "
                    "FROM pg_locks l WHERE l.pid = a.pid AND l.locktype IN ('advisory', 'relation')"
                    " AND l.mode <> 'AccessShareLock') AS locks "
                    "FROM pg_stat_activity a "
                    "WHERE a.datname = current_database() AND a.pid <> pg_backend_pid() "
                    "ORDER BY a.xact_start NULLS LAST"
                )
            ).fetchall()
    finally:
        engine.dispose()
    return "\n".join(str(dict(r._mapping)) for r in rows) or "(no other connection)"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed and call.excinfo is not None and "lock timeout" in str(call.excinfo.value):
        try:
            report.sections.append(
                (
                    "connections holding locks",
                    "a lock_timeout was hit; connections on this "
                    f"database:\n{lock_holders_report()}",
                )
            )
        except Exception as exc:  # noqa: BLE001 - the report is a courtesy, never a second failure
            report.sections.append(("connections holding locks", repr(exc)))


TRUNCATE_LOCK_TIMEOUT_MS = 30_000


def truncate_test_data() -> None:
    """TRUNCATE every table with a ``lock_timeout``.

    Synchronous: call it from async code only through ``clean_committed_world``
    (a blocked TRUNCATE on the loop thread keeps every task that could release
    its lock from running, which hung a pre-push hook for 6.5 hours). A timeout
    raises naming the connections that hold the lock.
    """
    engine = sa.create_engine(SYNC_URL, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SET lock_timeout = '{TRUNCATE_LOCK_TIMEOUT_MS}ms'"))
            tables = [
                n
                for n in sa.inspect(conn).get_table_names(schema="public")
                if n != "alembic_version"
            ]
            quoted = ", ".join(f'"{n}"' for n in tables)
            try:
                conn.execute(sa.text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))
            except sa.exc.OperationalError as exc:
                others = conn.execute(
                    sa.text(
                        "SELECT a.pid, a.state, "
                        "COALESCE(now() - a.xact_start, interval '0')::text AS xact_age, "
                        "left(a.query, 200) AS query, "
                        "(SELECT string_agg(l.mode || ' on ' || "
                        "COALESCE(l.relation::regclass::text, l.locktype), ', ') "
                        "FROM pg_locks l WHERE l.pid = a.pid AND l.granted) AS locks "
                        "FROM pg_stat_activity a "
                        "WHERE a.datname = current_database() AND a.pid <> pg_backend_pid() "
                        "ORDER BY a.xact_start"
                    )
                ).fetchall()
                raise RuntimeError(
                    f"truncate_test_data's TRUNCATE was blocked for over "
                    f"{TRUNCATE_LOCK_TIMEOUT_MS}ms (lock_timeout). Other connections on "
                    f"this database: {[dict(r._mapping) for r in others]!r}"
                ) from exc
    finally:
        engine.dispose()


async def clean_committed_world() -> None:
    """End-of-test cleanup for a test that committed its own world.

    Drains the fire-and-forget audit/trace writes first (one still holding a
    lock on a table the TRUNCATE needs would block it), then runs the TRUNCATE
    in a thread so the loop keeps running meanwhile.
    """
    import asyncio

    from backend.telemetry.writer import drain_pending_writes

    await drain_pending_writes()
    await asyncio.to_thread(truncate_test_data)


# ---------------------------------------------------------------------------
# Real-Docker tests: every sandbox a test's runner made goes, pass or fail
#
# The `*_docker.py` files drive a real `SandboxService` against the shared dev daemon, each with a
# runner id of its own (`test-<hex>`), so the runner acts only on what it labelled. A fixture's
# teardown removes the sandboxes it knows of by id; one a failed test never recorded (a create
# that died after the container existed, a job's sandbox) survived it - `sleep infinity`
# containers piled up on dev boxes. This fixture records every runner id a test constructs and,
# at the very end, removes whatever carries one of them: containers, then the sandbox networks.
# It touches nothing else (never the "default" runner's, never an unlabelled resource), so it is
# safe beside another agent's run on the same daemon.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _remove_the_sandboxes_this_test_made(request, monkeypatch):
    if not request.module.__name__.endswith("_docker"):
        yield
        return
    from backend.sandbox_runner.sandboxes import SandboxService
    from backend.sandbox_runner.service_calls import CallUidPool
    from backend.tests.fixtures import docker_uids

    runner_ids: list[str] = []
    original = SandboxService.__init__
    block = docker_uids.claim_block()
    docker_uids.CURRENT = block

    def recording_init(self, *args, **kwargs):
        # A pool of this test's own uids (see docker_uids): never the default 200000..200999 that
        # every other test's runner hands out too.
        kwargs.setdefault("uid_pool", CallUidPool(block.low, block.high))
        original(self, *args, **kwargs)
        runner_ids.append(self.runner_id)

    monkeypatch.setattr(SandboxService, "__init__", recording_init)
    yield
    monkeypatch.undo()
    docker_uids.CURRENT = None
    if runner_ids:
        import asyncio

        loop = asyncio.new_event_loop()  # not asyncio.run: it would reset the current loop
        try:
            loop.run_until_complete(_remove_runner_resources(runner_ids))
        finally:
            loop.close()
    block.release()


async def _remove_runner_resources(runner_ids: list[str]) -> None:
    import contextlib

    import aiodocker
    from aiodocker.exceptions import DockerError

    from backend.constants import (
        DEFAULT_SANDBOX_RUNNER_ID,
        ENVIRONMENT_LABEL_RUNNER_ID,
        ENVIRONMENT_LABEL_SANDBOX_NETWORK,
    )
    from backend.sandbox_runner.config import resolve_docker_host

    docker = aiodocker.Docker(url=resolve_docker_host())
    try:
        for runner_id in {r for r in runner_ids if r != DEFAULT_SANDBOX_RUNNER_ID}:
            label = f"{ENVIRONMENT_LABEL_RUNNER_ID}={runner_id}"
            with contextlib.suppress(Exception):
                for container in await docker.containers.list(all=True, filters={"label": [label]}):
                    with contextlib.suppress(DockerError):
                        await container.delete(force=True, v=True)
            with contextlib.suppress(Exception):
                for network in await docker.networks.list(
                    filters={"label": [label, ENVIRONMENT_LABEL_SANDBOX_NETWORK]}
                ):
                    with contextlib.suppress(DockerError):
                        await (await docker.networks.get(network["Id"])).delete()
    finally:
        await docker.close()
