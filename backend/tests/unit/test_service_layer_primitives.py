"""Unit tests for the service-layer primitives.

These cover the two pieces every future service depends on: the session seam
(``backend/services/_session.py``) and the caller identity
(``backend/services/actor.py``). Neither touches a real database — which is
itself the point of the seam.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from uuid import uuid4

import pytest

from backend.db.session import AsyncSessionLocal
from backend.services._session import (
    override_session_factory,
    reset_session_factory,
    session,
    set_session_factory,
)
from backend.services.actor import Actor
from backend.services.usage_boxes import UsageBoxes


class _FakeSession:
    """Stands in for an AsyncSession without a database behind it."""

    def __init__(self) -> None:
        self.exited = False

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_: object) -> bool:
        self.exited = True
        return False


@pytest.fixture
def fake_factory():
    """Override the seam, and always restore it.

    The factory is process-global; a fixture that leaks it makes unrelated
    tests fail confusingly. Teardown is not optional. Uses
    ``override_session_factory`` (restores whatever factory was installed
    before this fixture ran) rather than ``reset_session_factory`` (which
    unconditionally restores the REAL ``AsyncSessionLocal`` and would
    clobber a session-scoped test override installed earlier in the run —
    see ``backend/services/_session.py``'s own docstring on that function).
    """
    created: list[_FakeSession] = []

    def factory() -> _FakeSession:
        s = _FakeSession()
        created.append(s)
        return s

    with override_session_factory(factory):  # type: ignore[arg-type]
        yield created


# ---------------------------------------------------------------------------
# Session seam
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_yields_from_the_overridden_factory(fake_factory) -> None:
    async with session() as db:
        assert isinstance(db, _FakeSession)
    assert len(fake_factory) == 1


@pytest.mark.asyncio
async def test_session_closes_the_session_on_exit(fake_factory) -> None:
    async with session():
        pass
    assert fake_factory[0].exited is True


@pytest.mark.asyncio
async def test_session_closes_the_session_when_the_body_raises(fake_factory) -> None:
    """A service that fails mid-call must not leak its connection."""
    with pytest.raises(ValueError, match="boom"):
        async with session():
            raise ValueError("boom")
    assert fake_factory[0].exited is True


@pytest.mark.asyncio
async def test_each_call_gets_its_own_session(fake_factory) -> None:
    """Services own their sessions individually — no sharing across calls."""
    async with session() as first:
        pass
    async with session() as second:
        pass
    assert first is not second


def test_reset_restores_the_real_factory() -> None:
    """Guards the teardown contract every fixture above relies on.

    This is the one test in the file that legitimately calls
    ``reset_session_factory()`` itself — it IS the function under test, and
    "restores the real factory" is exactly the behaviour being asserted. But
    that behaviour is also the hazard the function's own docstring warns
    about: it clobbers whatever was installed before, not just this test's
    own override. So the previous factory is saved and restored afterwards,
    the same as every other test in this file — proving the SUT's contract
    without leaking process-global state to whatever runs next.
    """
    from backend.services import _session

    previous = _session._factory
    try:
        set_session_factory(_FakeSession)  # type: ignore[arg-type]
        reset_session_factory()
        assert _session._factory is AsyncSessionLocal
    finally:
        _session._factory = previous


# ---------------------------------------------------------------------------
# Actor
# ---------------------------------------------------------------------------


class _User:
    def __init__(
        self,
        *,
        role: str,
        sso_subject: str | None = None,
        debug_enabled: bool = False,
        usage_show_tokens: bool = False,
        detail_level: str | None = None,
    ) -> None:
        self.id = uuid4()
        self.email = "dev@collhive.local"
        self.display_name = "Dev"
        self.role = role
        self.sso_subject = sso_subject
        self.debug_enabled = debug_enabled
        self.usage_show_model = False
        self.usage_show_tokens = usage_show_tokens
        self.usage_show_cost = True
        self.detail_level = detail_level


def test_actor_from_user_copies_the_identity_fields() -> None:
    user = _User(role="user")

    actor = Actor.from_user(user)  # type: ignore[arg-type]

    assert actor.id == user.id
    assert actor.email == "dev@collhive.local"
    assert actor.display_name == "Dev"
    assert actor.role == "user"
    assert actor.is_dev_seed is False
    assert actor.debug_enabled is False


def test_actor_marks_the_dev_bypass_seed_user() -> None:
    """``is_dev_seed`` follows ``sso_subject`` alone; it no
    longer gates debug."""
    assert Actor.from_user(_User(role="admin", sso_subject="dev:bypass")).is_dev_seed is True  # type: ignore[arg-type]
    assert Actor.from_user(_User(role="admin", sso_subject="sub-1")).is_dev_seed is False  # type: ignore[arg-type]


def test_actor_carries_the_debug_grant() -> None:
    """``debug_enabled`` copies ``users.debug_enabled`` — the
    one input the debug gate reads; the dev seed without it has none."""
    assert Actor.from_user(_User(role="user", debug_enabled=True)).debug_enabled is True  # type: ignore[arg-type]
    seed = Actor.from_user(_User(role="admin", sso_subject="dev:bypass"))  # type: ignore[arg-type]
    assert seed.debug_enabled is False


def test_actor_carries_the_usage_boxes() -> None:
    """``usage`` copies ``users.usage_show_*``."""
    assert Actor.from_user(_User(role="user")).usage == UsageBoxes(cost=True)  # type: ignore[arg-type]
    actor = Actor.from_user(_User(role="user", usage_show_tokens=True))  # type: ignore[arg-type]
    assert actor.usage == UsageBoxes(tokens=True, cost=True)


def test_actor_carries_the_detail_level() -> None:
    """``detail_level`` copies ``users.detail_level``; unset stays ``None``."""
    assert Actor.from_user(_User(role="user")).detail_level is None  # type: ignore[arg-type]
    actor = Actor.from_user(_User(role="user", detail_level="plain"))  # type: ignore[arg-type]
    assert actor.detail_level == "plain"


def test_actor_is_frozen() -> None:
    """A service must not be able to mutate its caller's identity."""
    actor = Actor.from_user(_User(role="user"))  # type: ignore[arg-type]
    with pytest.raises(FrozenInstanceError):
        actor.role = "admin"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# The detached-User safety argument — enforced, not assumed
# ---------------------------------------------------------------------------


def test_user_declares_no_relationships() -> None:
    """`User` must declare no relationships — nothing may lazy-load off one.

    `get_current_user` no longer returns a detached `User` (it builds a frozen
    `Actor` inside its own session), so the HTTP boundary is out
    of danger. But ORM `User` rows still travel inside the WebSocket paths
    (`chat.py::_auth`; the admin socket's `authenticate_admin_ws` resolves an
    `Actor` at the auth boundary) and their turn
    loops, where a `relationship()` added to `User` would reintroduce lazy
    loads that raise `MissingGreenlet` / `DetachedInstanceError` at runtime —
    and most of the suite would not catch it, because the transactional
    harness keeps instances attached.

    So this still pins the premise. If it fails, do not delete it: either drop
    the relationship or make those paths resolve what they need explicitly,
    the way `Actor.from_user` takes its `role` as a parameter.
    """
    from sqlalchemy import inspect as sa_inspect

    from backend.db.models.identity import User

    relationships = [r.key for r in sa_inspect(User).relationships]
    assert relationships == [], (
        f"User now declares relationship(s) {relationships}. "
        "backend/auth/jwt.py returns a DETACHED User whose safety depends on "
        "there being none — see its docstring before proceeding."
    )
