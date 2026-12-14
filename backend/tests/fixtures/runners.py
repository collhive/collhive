"""Fake sandbox runners for tests.

Every caller reaches a runner through ``backend.services.sandbox_runners``
(``client_for_record`` for a record's new work, ``client_for_recorded`` for a live thing's own
runner, ``unavailable_reason*`` for the chokepoint's backstop, ``sweep_runner_ids`` for the
sweeps), which resolve the runner from the ``sandbox_runners`` table.

Two harnesses:

- ``use_fake_runner(runner)`` - ONE fake serves every call, whatever runner is asked for (what the
  tests that predate several runners need: there is no runner row, the records have no runner).
  ``fake_runner_patches`` is the same as a list of patches for ``monkeypatch``-style tests.
- ``RunnerWorld`` - several fakes, each with a REAL ``sandbox_runners`` row; the resolution is real
  (default, disabled, recorded runner), only the client at the end is the fake of that row. A fake
  marked ``down`` fails every call with the typed "not reachable" error, naming the runner.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import patch

from sqlalchemy.ext.asyncio import AsyncSession

from backend.sandbox_runner.client import RunnerEndpoint, SandboxRunnerUnavailableError
from backend.schemas.sandbox_runners import SandboxRunnerCreate, SandboxRunnerResponse
from backend.services import sandbox_runners
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user

_SR = "backend.services.sandbox_runners"


def fake_runner_patches(runner: Any) -> list:
    """The patches that make *runner* every runner (see the module docstring)."""

    async def client_for_record(record_runner_id=None):
        return runner

    async def client_for_recorded(recorded_runner_id=None, *, allow_disabled):
        return runner

    async def none(*args, **kwargs):
        return None

    async def true(*args, **kwargs):
        return True

    async def sweep_ids():
        return [None]

    return [
        patch(f"{_SR}.client_for_record", client_for_record),
        patch(f"{_SR}.client_for_recorded", client_for_recorded),
        patch(f"{_SR}.unavailable_reason", none),
        patch(f"{_SR}.unavailable_reason_for_server", none),
        patch(f"{_SR}.runner_problem", none),
        patch(f"{_SR}.sweep_runner_ids", sweep_ids),
    ]


@contextmanager
def use_fake_runner(runner: Any) -> Iterator[None]:
    """*runner* is every runner a caller asks for."""
    with ExitStack() as stack:
        for p in fake_runner_patches(runner):
            stack.enter_context(p)
        yield


def use_fake_runner_monkeypatch(monkeypatch, runner: Any) -> None:
    """``use_fake_runner`` for a test that patches with ``monkeypatch``."""
    for target, replacement in (
        (
            "client_for_record",
            lambda record_runner_id=None: _awaitable(runner),
        ),
        (
            "client_for_recorded",
            lambda recorded_runner_id=None, *, allow_disabled: _awaitable(runner),
        ),
        ("unavailable_reason", lambda *a, **k: _awaitable(None)),
        ("unavailable_reason_for_server", lambda *a, **k: _awaitable(None)),
        ("runner_problem", lambda *a, **k: _awaitable(None)),
        ("sweep_runner_ids", lambda: _awaitable([None])),
    ):
        monkeypatch.setattr(sandbox_runners, target, replacement)


async def _awaitable(value: Any) -> Any:
    return value


class RunnerWorld:
    """Several fake runners, each behind a real ``sandbox_runners`` row.

    ``world.add("Render box", fake)`` creates the row (the first is the default) and routes that
    row's endpoint to *fake*; ``world.down(name)`` makes every call to that runner fail like an
    unreachable one. Use as a context manager: it patches ``get_runner_client`` for the duration.
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.fakes: dict[uuid.UUID | None, Any] = {}
        self.rows: dict[str, SandboxRunnerResponse] = {}
        self.down_ids: set[uuid.UUID | None] = set()
        self.endpoints: list[RunnerEndpoint] = []
        self._stack = ExitStack()

    def __enter__(self) -> RunnerWorld:
        self._stack.enter_context(patch(f"{_SR}.get_runner_client", self._client))
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    def _client(self, endpoint: RunnerEndpoint, **_kwargs: Any) -> Any:
        self.endpoints.append(endpoint)
        if endpoint.runner_id in self.down_ids:
            return _DownRunner(endpoint)
        return self.fakes[endpoint.runner_id]

    async def add(
        self,
        name: str,
        fake: Any,
        *,
        base_url: str = "http://localhost:8100",
        enabled: bool = True,
        token: str | None = "tok",
        **sizes: int,
    ) -> SandboxRunnerResponse:
        """*sizes*: the runner's ``default_cpus`` ... ``max_work_mib``."""
        admin = make_actor(await make_user(self.db, is_admin=True))
        row = await sandbox_runners.create_runner(
            admin,
            SandboxRunnerCreate(display_name=name, base_url=base_url, enabled=enabled, **sizes),
        )
        if token is not None:
            row = await sandbox_runners.set_token(admin, row.id, token)
        self.fakes[row.id] = fake
        self.rows[name] = row
        return row

    def id_of(self, name: str) -> uuid.UUID:
        return self.rows[name].id

    def down(self, name: str) -> None:
        self.down_ids.add(self.id_of(name))

    def up(self, name: str) -> None:
        self.down_ids.discard(self.id_of(name))


class _DownRunner:
    """A runner that cannot be reached: every call raises the client's own typed error, in the
    words the real client uses (it names the runner)."""

    def __init__(self, endpoint: RunnerEndpoint) -> None:
        self._endpoint = endpoint

    def __getattr__(self, name: str) -> Any:
        async def refuse(*args: Any, **kwargs: Any) -> Any:
            raise SandboxRunnerUnavailableError(
                f"The {self._endpoint.name} runner is not reachable (ConnectError)."
                f"{self._endpoint.check_note}"
            )

        return refuse
