"""The single point where the service layer obtains a database session.

Every service opens its own session through ``session()`` — callers never pass
a ``db`` in. See ``docs/claude-roles/CLAUDE-CODER.md`` § "All database access goes through
backend/services/".

Why this module exists rather than each service importing ``AsyncSessionLocal``
directly: tests that need to avoid a real database would then have to patch
``backend.services.<module>.AsyncSessionLocal`` — *the name as imported into
that module* — across ~20 modules. ``docs/claude-roles/CLAUDE-CODER.md`` calls patch-where-imported
"the highest-value rule in this file" precisely because a wrong patch path
**silently no-ops: the test passes while the real call fires.** Twenty patch
targets is twenty chances to hit that invisibly.

One seam means one substitution point and no patch string to spell, so that
failure mode does not apply to this dependency at all. It is also the natural
place to add session reuse, pool limits, or instrumentation later — see the
connection-pool cost.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, contextmanager

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from backend.db.session import AsyncSessionLocal
from backend.db.session import dispose_engine as _dispose_engine
from backend.db.session import engine as _engine

_factory: Callable[[], AsyncSession] = AsyncSessionLocal


def set_session_factory(factory: Callable[[], AsyncSession]) -> None:
    """Override the session factory. **Test-only.**

    Always restore it on teardown (``set_session_factory(AsyncSessionLocal)``)
    — this is process-global state, so a fixture that leaks it will make
    unrelated tests fail in confusing ways.
    """
    global _factory
    _factory = factory


def reset_session_factory() -> None:
    """Restore the REAL factory.

    ⚠️ This restores ``AsyncSessionLocal``, **not** whatever was installed
    before you overrode it. In the integration suite that is almost never what
    you want: ``conftest.patch_app_db_session`` is *session-scoped* and points
    this seam at the test factory once, at the start of the run. Calling this in
    a per-test teardown un-patches it for **every test that runs afterwards** —
    their services then open real connections outside the test transaction, and
    they fail in a heap while each still passes in isolation.

    Use :func:`override_session_factory` instead. This function exists for the
    session-scoped fixture that owns the outermost override.
    """
    global _factory
    _factory = AsyncSessionLocal


@contextmanager
def override_session_factory(factory: Callable[[], AsyncSession]):
    """Temporarily install *factory*, restoring the PREVIOUS one on exit.

    The safe way to override the seam in a test: it nests correctly inside the
    session-scoped override rather than clobbering it.
    """
    global _factory
    previous = _factory
    _factory = factory
    try:
        yield
    finally:
        _factory = previous


@asynccontextmanager
async def session() -> AsyncIterator[AsyncSession]:
    """Yield a database session owned by the calling service function."""
    async with _factory() as db:
        yield db


async def release_transaction(db: AsyncSession) -> None:
    """End *db*'s open transaction (commit), so its pooled connection goes back
    to the pool.

    A chat turn calls this right before it waits on something outside the
    database - a model call, a tool call, a sandbox command - because an
    ``AsyncSession`` keeps its connection from its first statement until a
    commit or rollback: a read followed by a model call would hold one pooled
    connection "idle in transaction" for the whole call. A no-op when no
    transaction is open. ``expire_on_commit=False`` on the production factory
    keeps the session's loaded rows usable afterwards."""
    # (Duck-typed: callers' tests hand the tool paths stand-in sessions.)
    in_transaction = getattr(db, "in_transaction", None)
    if in_transaction is not None and in_transaction():
        await db.commit()


def get_default_session_factory() -> Callable[[], AsyncSession]:
    """Return the REAL session factory (``AsyncSessionLocal``) as a plain
    callable — for the one shape of caller that needs a factory OBJECT
    rather than the ``session()`` context-manager seam above.

    ``backend.automations.manual_run``'s detached background task is the
    motivating case: its session must survive past the coroutine that
    creates it (``start_manual_run`` acquires the advisory lock, spawns the
    task, and returns — an ``async with session(): ...`` block cannot span
    that boundary, since its ``__aexit__`` would close the session before
    the background task ever ran; see that module's docstring). Every real
    call site there receives its factory via FastAPI
    ``Depends(get_manual_run_session_factory)``, and every test passes its
    own ``session_factory=`` explicitly — this is a safety-net default for
    a hypothetical direct caller, exactly as ``AsyncSessionLocal`` was
    before this function existed. Always the real factory, ignoring any
    test override installed via ``set_session_factory`` — callers that need
    test injectability take an explicit ``session_factory`` parameter
    instead (as ``manual_run.py`` already does).
    """
    return AsyncSessionLocal


@asynccontextmanager
async def held_connection_session() -> AsyncIterator[AsyncSession]:
    """Yield an ``AsyncSession`` bound to ONE held ``AsyncConnection`` for its
    entire lifetime.

    The production default ``db_factory`` for
    ``backend.automations.scheduler._claim_and_run_batch``. A plain
    ``AsyncSessionLocal()`` (bound to the *engine*, not a specific
    connection) checks its physical DBAPI connection back into the pool on
    every ``commit()`` and transparently checks out whatever the pool hands
    it next — which can be a DIFFERENT physical connection. A per-automation
    PostgreSQL advisory lock (``backend.services._automations_lock``) is
    scoped to the CONNECTION (Postgres backend), not to the SQLAlchemy
    session object, so a run whose session migrates connections mid-run
    acquires the lock on one connection and releases (or rather, fails to
    release — ``release_run_lock`` finds nothing to unlock) on another,
    silently and permanently stranding the lock. See that module's
    docstring for the full failure mode.

    The fix is exactly what this function does: hold ONE ``AsyncConnection``
    (checked out via ``engine.connect()``, the SAME production ``engine``
    ``AsyncSessionLocal`` is itself built from — see ``backend/db/session.py``)
    for the whole scheduler batch, and bind the batch's session to it.

    ``commit()`` on a session bound to an explicit ``Connection`` (rather
    than an ``Engine``) commits that connection's current transaction and
    immediately begins a new one on the SAME connection — it does not check
    the connection back into the pool the way an engine-bound session's
    commit does. Every existing ``commit()`` in the scheduler/runner stays a
    real commit; binding to a held connection changes nothing about *when*
    or *whether* something is durably written, only which physical
    connection it's written through — so the multi-commit crash-safety
    design (clear-cursor-before-run, a persisted user message surviving an
    ``OAuthConsentRequired`` pause, failed-run persistence) is unaffected.

    ``expire_on_commit=False`` mirrors ``AsyncSessionLocal``'s own option
    (``backend/db/session.py``) — the only non-default option that factory
    sets, so this is "the same options the factory sets" for a session
    additionally pinned to one connection.
    """
    async with _engine.connect() as conn:
        async with AsyncSession(bind=conn, expire_on_commit=False) as db:
            yield db


async def open_held_connection_session() -> tuple[AsyncSession, AsyncConnection]:
    """Open and start ONE connection from the production engine and return an
    ``AsyncSession`` bound to it, together with the connection itself.

    Unlike :func:`held_connection_session` (a context manager whose
    ``__aexit__`` closes both the session and the connection together), this
    is for a caller whose session must OUTLIVE the coroutine that opens it —
    ``backend.automations.manual_run.start_manual_run`` acquires the
    advisory lock, spawns a detached background task, and returns; an
    ``async with held_connection_session(): ...`` block cannot span that
    boundary, since its ``__aexit__`` would close the connection before the
    background task ever ran (the same reason ``get_default_session_factory``
    exists at all — see its own docstring).

    The caller owns BOTH returned objects and must close BOTH when the run
    is done, in either order — see :func:`close_held_connection_session`.
    Closing only the session leaves the connection checked out of the pool
    forever (confirmed: ``AsyncSession.close()`` does not close a connection
    it did not itself open).

    See :func:`held_connection_session`'s docstring for why binding to one
    held connection is the whole fix, why ``commit()`` staying a real commit
    is exactly what preserves the crash-safety design, and why
    ``expire_on_commit=False`` is used here too.
    """
    conn = await _engine.connect()
    db = AsyncSession(bind=conn, expire_on_commit=False)
    return db, conn


async def close_held_connection_session(db: AsyncSession, conn: AsyncConnection | None) -> None:
    """Close a session opened by :func:`open_held_connection_session`, and
    the connection it was bound to.

    ``conn`` is ``None`` when the caller's ``session_factory`` was NOT the
    production default (every test override — see
    ``backend.automations.manual_run.start_manual_run``'s own docstring on
    the ``session_factory is _DEFAULT_SESSION_FACTORY`` check) — in that
    case there is no separately-owned connection to close; ``db.close()``
    alone is exactly what already ran before this function existed.
    """
    await db.close()
    if conn is not None:
        await conn.close()


async def dispose_engine() -> None:
    """Dispose the process-wide engine's connection pool.

    A thin re-export of ``backend.db.session.dispose_engine`` — the app
    lifespan's shutdown path in ``backend/main.py`` calls this to close the
    pool on process exit. ``main.py`` may not import ``backend.db.session``
    directly (``scripts/check-db-access.py`` bans it outside
    ``backend/db/``, ``backend/services/``, and ``backend/tests/``, even for
    a function scoped exactly for an outside caller), so this seam — already
    the one place outside ``backend/db/`` that talks about session/engine
    lifecycle to the rest of the app (see ``get_default_session_factory``
    above) — is where that single exception is exposed instead.
    """
    await _dispose_engine()
