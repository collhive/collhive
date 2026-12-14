"""The Postgres ``Bus``: LISTEN / NOTIFY.

- **Receiving.** ONE dedicated asyncpg connection per process, outside the
  SQLAlchemy pool, LISTENs on every channel the process subscribed to
  (``add_listener``). It is held for the life of the process and counted in
  Postgres's ``max_connections`` (DEPLOYMENT.md). It needs a direct connection:
  PgBouncer in transaction mode does not support LISTEN, so ``BUS_DATABASE_URL``
  can point past it. When the connection drops it reconnects with a capped
  exponential backoff, LISTENs again on everything, and calls the gap listeners
  (notifications sent meanwhile are lost - Postgres keeps none for a
  disconnected listener).
- **"Connected" is proven, not assumed.** After every (re)connect and as the 30 s
  ping, the bus sends a NOTIFY on a channel private to this process and waits for
  it to come back through the LISTEN connection (``BUS_PROBE_TIMEOUT_SECONDS``).
  A pooler in transaction mode accepts LISTEN and delivers nothing: the probe
  fails, ``connected`` stays False, health says down, and the layer above serves
  this process's own sockets directly.
- **Sending.** ``pg_notify`` as a statement on a pooled connection: its own
  autocommit statement (the connection is back in the pool as soon as it
  returns), or inside the caller's transaction, in which case Postgres delivers
  it only if that transaction commits. Never held across a wait.
- **Payloads.** A notification carries text of at most 8000 bytes; the bus
  carries opaque bytes, so they are base64-encoded on the wire and
  ``max_payload_bytes`` is what fits.

This is the only module that imports ``asyncpg`` (import-linter contract) and
the only place ``pg_notify`` / ``LISTEN`` is spelled (``test_no_bare_bus_access``).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import uuid
from typing import Any

import asyncpg
import sqlalchemy as sa
from sqlalchemy.engine import make_url

from backend.bus.base import DispatchingBus
from backend.bus.protocol import BusError, BusPayloadTooLargeError, Callback
from backend.constants import (
    BUS_PROBE_TIMEOUT_SECONDS,
    BUS_RECONNECT_BACKOFF_INITIAL_SECONDS,
    BUS_RECONNECT_BACKOFF_MAX_SECONDS,
    DEFAULT_BUS_APPLICATION_NAME,
    ENV_BUS_DATABASE_URL,
    env_str,
)
from backend.db.constants import DEFAULT_DB_URL_ASYNC, ENV_DATABASE_URL

logger = logging.getLogger(__name__)

# A notification's payload is at most 8000 bytes of text; base64 turns 3 bytes
# into 4 characters.
POSTGRES_NOTIFY_LIMIT = 8000
POSTGRES_MAX_PAYLOAD_BYTES = 5900
assert (POSTGRES_MAX_PAYLOAD_BYTES + 2) // 3 * 4 < POSTGRES_NOTIFY_LIMIT

CONNECT_TIMEOUT_SECONDS = 10.0
# A listen connection that has been silent this long is pinged; a failed ping
# counts as lost (a half-open TCP connection raises no error by itself).
PING_INTERVAL_SECONDS = 30.0
PING_TIMEOUT_SECONDS = 10.0
START_WAIT_SECONDS = 5.0

_NOTIFY = sa.text("SELECT pg_notify(:channel, :payload)")


def _connect_kwargs(url_text: str) -> dict[str, Any]:
    """asyncpg connect arguments from a SQLAlchemy-style URL (the same
    ``DATABASE_URL`` shape, host-less unix-socket form included)."""
    url = make_url(url_text)
    host = url.query.get("host") or url.host
    kwargs: dict[str, Any] = {
        "user": url.username,
        "password": url.password,
        "database": url.database,
        "host": host,
        "port": url.port,
    }
    ssl = url.query.get("ssl") or url.query.get("sslmode")
    if ssl:
        kwargs["ssl"] = ssl
    return {k: v for k, v in kwargs.items() if v is not None}


class PostgresBus(DispatchingBus):
    def __init__(
        self,
        url: str | None = None,
        *,
        session_factory: Any | None = None,
        application_name: str | None = None,
    ) -> None:
        super().__init__()
        # The LISTEN connection's name in pg_stat_activity: the
        # process passes `<its application_name>:listen` so the Activity view can
        # attribute the connection to its process.
        self._application_name = application_name or DEFAULT_BUS_APPLICATION_NAME
        self._url = (
            url
            or env_str(ENV_BUS_DATABASE_URL, None)
            or env_str(ENV_DATABASE_URL, DEFAULT_DB_URL_ASYNC)
        )
        self._session_factory = session_factory
        self._conn: asyncpg.Connection | None = None
        self._listening: set[str] = set()
        self._lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._connected = False
        self._ever_connected = False
        self._probe_channel = f"bus_probe_{uuid.uuid4().hex}"
        self._probe_event = asyncio.Event()
        self._closing = False
        self._task: asyncio.Task[None] | None = None

    @property
    def max_payload_bytes(self) -> int:
        return POSTGRES_MAX_PAYLOAD_BYTES

    @property
    def connected(self) -> bool:
        return self._connected

    # --- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        self._closing = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), START_WAIT_SECONDS)
        except TimeoutError:
            logger.error(
                "The bus could not connect within %.0fs; it keeps retrying "
                "(/api/health reports bus=down meanwhile)",
                START_WAIT_SECONDS,
            )

    async def stop(self) -> None:
        self._closing = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        conn, self._conn = self._conn, None
        self._connected = False
        self._listening.clear()
        self._ready.clear()
        if conn is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.close(), 2.0)
            conn.terminate()
        await self._stop_dispatcher()

    async def wait_connected(self, timeout: float = 10.0) -> None:
        """Wait until the listen connection is up (tests; startup)."""
        await asyncio.wait_for(self._ready.wait(), timeout)

    async def simulate_connection_loss(self) -> None:
        """Test hook: abort the listen connection as a network drop would."""
        conn = self._conn
        if conn is not None:
            conn.terminate()

    async def _run(self) -> None:
        backoff = BUS_RECONNECT_BACKOFF_INITIAL_SECONDS
        while not self._closing:
            try:
                conn = await asyncpg.connect(
                    **_connect_kwargs(self._url),
                    timeout=CONNECT_TIMEOUT_SECONDS,
                    server_settings={"application_name": self._application_name},
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("The bus cannot connect (%s: %s); retrying", type(exc).__name__, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BUS_RECONNECT_BACKOFF_MAX_SECONDS)
                continue
            lost = asyncio.Event()
            conn.add_termination_listener(lambda _c, lost=lost: lost.set())
            had_subscribers = bool(self._subs)
            try:
                async with self._lock:
                    for channel in list(self._subs):
                        await conn.add_listener(channel, self._on_notify)
                        self._listening.add(channel)
                    await conn.add_listener(self._probe_channel, self._on_notify)
                    self._conn = conn
            except asyncio.CancelledError:
                conn.terminate()
                raise
            except Exception as exc:
                logger.warning("The bus cannot LISTEN (%s: %s); retrying", type(exc).__name__, exc)
                conn.terminate()
                await asyncio.sleep(backoff)
                continue
            if not await self._probe():
                logger.warning(
                    "The bus's LISTEN connection delivers nothing (a pooler in transaction "
                    "mode? set BUS_DATABASE_URL to a direct Postgres URL); retrying"
                )
                async with self._lock:
                    if self._conn is conn:
                        self._conn = None
                        self._listening.clear()
                conn.terminate()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BUS_RECONNECT_BACKOFF_MAX_SECONDS)
                continue
            self._connected = True
            self._ready.set()
            backoff = BUS_RECONNECT_BACKOFF_INITIAL_SECONDS
            if self._ever_connected or had_subscribers:
                logger.warning("The bus (re)connected; subscribers may have missed notifications")
                self._fire_gap()
            self._ever_connected = True
            try:
                while not lost.is_set():
                    try:
                        await asyncio.wait_for(lost.wait(), PING_INTERVAL_SECONDS)
                    except TimeoutError:
                        if not await self._probe():
                            break
            finally:
                async with self._lock:
                    if self._conn is conn:
                        self._conn = None
                        self._connected = False
                        self._ready.clear()
                        self._listening.clear()
                conn.terminate()
            if not self._closing:
                logger.warning("The bus lost its LISTEN connection; reconnecting")
                await asyncio.sleep(backoff)

    async def _probe(self) -> bool:
        """A NOTIFY on this process's private channel, and its loopback."""
        self._probe_event.clear()
        try:
            await self._notify(self._probe_channel, "probe")
            await asyncio.wait_for(self._probe_event.wait(), BUS_PROBE_TIMEOUT_SECONDS)
            return True
        except Exception:
            return False

    # --- receiving -------------------------------------------------------------

    def _on_notify(self, _conn: Any, _pid: int, channel: str, payload: str) -> None:
        if channel == self._probe_channel:
            self._probe_event.set()
            return
        try:
            raw = base64.b64decode(payload.encode("ascii"), validate=True)
        except (binascii.Error, ValueError):
            logger.warning("A malformed notification on %s was dropped", channel)
            return
        self._enqueue(channel, raw)

    async def subscribe(self, channel: str, callback: Callback) -> None:
        self._add_subscriber(channel, callback)
        async with self._lock:
            conn = self._conn
            if conn is not None and channel not in self._listening:
                try:
                    await conn.add_listener(channel, self._on_notify)
                    self._listening.add(channel)
                except Exception:
                    # The connection is dying; the reconnect LISTENs on it.
                    logger.warning("LISTEN on %s failed", channel, exc_info=True)

    async def unsubscribe(self, channel: str, callback: Callback) -> None:
        last = self._remove_subscriber(channel, callback)
        if not last:
            return
        async with self._lock:
            conn = self._conn
            if conn is not None and channel in self._listening:
                self._listening.discard(channel)
                with contextlib.suppress(Exception):
                    await conn.remove_listener(channel, self._on_notify)

    # --- sending -----------------------------------------------------------------

    def _factory(self) -> Any:
        if self._session_factory is None:
            from backend.db.session import AsyncSessionLocal

            self._session_factory = AsyncSessionLocal
        return self._session_factory

    async def publish(self, channel: str, payload: bytes, *, session: Any | None = None) -> None:
        if len(payload) > POSTGRES_MAX_PAYLOAD_BYTES:
            raise BusPayloadTooLargeError(
                f"payload of {len(payload)} bytes is over the {POSTGRES_MAX_PAYLOAD_BYTES} limit"
            )
        try:
            await self._notify(channel, base64.b64encode(payload).decode("ascii"), session)
        except Exception as exc:
            raise BusError(f"publish on {channel} failed: {type(exc).__name__}: {exc}") from exc

    async def _notify(self, channel: str, text: str, session: Any | None = None) -> None:
        params = {"channel": channel, "payload": text}
        if session is not None:
            # Inside the caller's transaction: Postgres delivers it on commit.
            await session.execute(_NOTIFY, params)
            return
        async with self._factory()() as db:
            # One autocommit statement: the connection goes back at once.
            conn = await db.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
            await conn.execute(_NOTIFY, params)
