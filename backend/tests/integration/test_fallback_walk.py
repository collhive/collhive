"""The fallback engine walking the expanded backup list.

The engine (``backend.agents.llm``): the primary keeps its one retry; then
each backup in order gets one attempt plus one retry, an
unusable one is skipped with an ``llm_fallback_skipped`` row,
the list is exhausted into today's errors, and the mid-answer
regeneration runs ONCE on the first usable backup — never walking the list.

Then each model role, thinly: its run gets its setting's backups —
Supervisor (``test_persona_routing``), persona (``test_persona_model_
resolution``), and here the skill override's own list (with dedupe against
the running model), the guard, the Admin Assistant, the title generator and
an automation step's summary.
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.agents.groups.base import resolve_persona_skill_models
from backend.agents.llm import (
    SKIP_ATTACHMENTS_UNREADABLE,
    SKIP_MODEL_DISABLED,
    SKIP_PROVIDER_DISABLED,
    AnswerRegenerationFailedError,
    Backup,
    BackupList,
    FallbackCannotReadAttachmentsError,
    LLMTransientError,
    run_agent_with_retry_fallback,
)
from backend.agents.supervisor import synthesise_tool_calls
from backend.constants import ERROR_CODE_RETRYABLE
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.platform import SystemConfig
from backend.tests.fixtures.model_lists import set_skill_models, set_system_models
from backend.tests.fixtures.persona_access import (
    make_persona,
    set_persona_backups,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_persona_routing import _make_model, _make_provider, _make_user
from backend.tests.integration.test_stream_reset import (
    _CALLS,
    BACKUP_ANSWER,
    _Client,
    _StreamScript,
)

# These tests script "an attempt, its one retry, then the
# backup" — test doubles run with one retry (`one_retry_test_doubles`).
pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Scripted non-streaming models
# ---------------------------------------------------------------------------


class _Script:
    """A ``FunctionModel`` playing one step per request: ``"busy"`` (a
    transient 503), ``"bad"`` (a hard 400) or an answer."""

    def __init__(self, name: str, steps: list[str]) -> None:
        self.name = name
        self.steps = list(steps)
        self.requests = 0

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            step = self.steps[self.requests]
            self.requests += 1
            if step == "busy":
                raise ModelHTTPError(status_code=503, model_name=self.name, body="busy")
            if step == "bad":
                raise ModelHTTPError(status_code=400, model_name=self.name, body="bad")
            return ModelResponse(parts=[TextPart(step)])

        return FunctionModel(fn, model_name=self.name)

    def backup(self) -> Backup:
        return Backup(name=self.name, model=self.model())


def _skipped(name: str, reason: str) -> Backup:
    return Backup(name=name, skip_reason=reason)


async def _run(primary: _Script, backups: list[Backup]) -> tuple[Any, list[tuple]]:
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    with (
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        try:
            result = await run_agent_with_retry_fallback(
                Agent(primary.model(), output_type=str),
                "hello",
                backups=backups,
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="subagent",
            )
        except Exception as exc:  # noqa: BLE001 — the outcome is the assertion
            return exc, writes
    return result.output, writes


def _types(writes: list[tuple]) -> list[TraceEventType]:
    return [w[0] for w in writes]


# ---------------------------------------------------------------------------
# The walk
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_backup_gets_one_attempt_and_one_retry_then_the_next_answers():
    """The primary keeps its retry; the first backup fails transiently twice
    (one attempt + one retry) and only then does the second answer."""
    primary = _Script("primary", ["busy", "busy"])
    b1 = _Script("b1", ["busy", "busy"])
    b2 = _Script("b2", ["from b2"])
    out, writes = await _run(primary, [b1.backup(), b2.backup()])
    assert out == "from b2"
    assert (primary.requests, b1.requests, b2.requests) == (2, 2, 1)
    assert _types(writes) == [
        TraceEventType.LLM_RETRYING,
        TraceEventType.LLM_FALLBACK,
        TraceEventType.LLM_RETRYING,
        TraceEventType.LLM_FALLBACK,
    ]
    hops = [
        (p["from_model"], p["to_model"], p["reason"]) for t, p in writes if p and "to_model" in p
    ]
    assert hops == [("primary", "b1", "retry_exhausted"), ("b1", "b2", "retry_exhausted")]


@pytest.mark.asyncio
async def test_a_hard_error_moves_on_without_a_retry():
    primary = _Script("primary", ["bad"])
    b1 = _Script("b1", ["bad"])
    b2 = _Script("b2", ["from b2"])
    out, writes = await _run(primary, [b1.backup(), b2.backup()])
    assert out == "from b2"
    assert (primary.requests, b1.requests, b2.requests) == (1, 1, 1)
    assert [p["reason"] for t, p in writes if t == TraceEventType.LLM_FALLBACK] == [
        "model_error",
        "model_error",
    ]


@pytest.mark.asyncio
async def test_unusable_backups_are_skipped_and_traced_then_the_next_answers():
    """A disabled model, a disabled provider and a model that
    cannot read the turn's attachments are never called — each leaves an
    ``llm_fallback_skipped`` row with its reason — and the walk moves on."""
    primary = _Script("primary", ["bad"])
    # Built, but it cannot read the turn's attachments (`readable_by` marks
    # it): it must not be called even though a model is in hand.
    no_vision = _Script("no vision", ["WRONG — called despite the skip"])
    usable = _Script("usable", ["answered"])
    out, writes = await _run(
        primary,
        [
            _skipped("off", SKIP_MODEL_DISABLED),
            _skipped("provider off", SKIP_PROVIDER_DISABLED),
            no_vision.backup().unreadable(),
            usable.backup(),
        ],
    )
    assert out == "answered"
    assert no_vision.requests == 0
    skips = [p for t, p in writes if t == TraceEventType.LLM_FALLBACK_SKIPPED]
    assert [(p["model"], p["reason"]) for p in skips] == [
        ("off", "model_disabled"),
        ("provider off", "provider_disabled"),
        ("no vision", "attachments_unreadable"),
    ]
    # The one real hop names the backup actually called.
    assert [p["to_model"] for t, p in writes if t == TraceEventType.LLM_FALLBACK] == ["usable"]


@pytest.mark.asyncio
async def test_every_backup_exhausted_ends_on_todays_retryable_error():
    primary = _Script("primary", ["busy", "busy"])
    b1 = _Script("b1", ["busy", "busy"])
    out, _writes = await _run(primary, [b1.backup(), _skipped("off", SKIP_MODEL_DISABLED)])
    assert isinstance(out, LLMTransientError)
    assert out.model_name == "b1"  # the last backup's failure
    # chat.py answers LLMTransientError with `llm_transient`: retryable.
    assert ERROR_CODE_RETRYABLE["llm_transient"] is True
    # No backups at all: the primary's own error, unchanged.
    alone = _Script("alone", ["busy", "busy"])
    out, writes = await _run(alone, [])
    assert isinstance(out, LLMTransientError) and out.model_name == "alone"
    assert TraceEventType.LLM_FALLBACK not in _types(writes)


@pytest.mark.asyncio
async def test_only_attachment_incapable_backups_end_on_the_clear_refusal():
    """Attachments on a list: nothing could be called, and a backup was
    skipped only for the attachments — the clear refusal, never a provider
    rejection."""
    primary = _Script("primary", ["bad"])
    out, _writes = await _run(
        primary,
        [_skipped("no vision", SKIP_ATTACHMENTS_UNREADABLE), _skipped("off", SKIP_MODEL_DISABLED)],
    )
    assert isinstance(out, FallbackCannotReadAttachmentsError)
    assert out.fallback_model_name == "no vision"


# ---------------------------------------------------------------------------
# Streaming and the mid-answer regeneration
# ---------------------------------------------------------------------------


async def _synth(primary: _StreamScript, backups: list[Backup]) -> tuple[Any, list, _Client]:
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    with (
        _Client() as client,
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        try:
            text = await synthesise_tool_calls(
                primary.model(),
                "q",
                _CALLS,
                message_history=[],
                audit_event_id=uuid.uuid4(),
                seq=[0],
                backups=backups,
                actor="subagent",
            )
        except Exception as exc:  # noqa: BLE001
            return exc, writes, client
    return text, writes, client


def _stream_backup(script: _StreamScript) -> Backup:
    return Backup(name=script.name, model=script.model())


@pytest.mark.asyncio
async def test_streaming_walks_the_list_before_any_chunk():
    primary = _StreamScript("primary", ["busy", "busy"])
    b1 = _StreamScript("b1", ["busy", "busy"])
    b2 = _StreamScript("b2", [BACKUP_ANSWER])
    text, writes, client = await _synth(
        primary,
        [_stream_backup(b1), Backup(name="off", skip_reason="model_disabled"), _stream_backup(b2)],
    )
    assert text == BACKUP_ANSWER and client.text == BACKUP_ANSWER
    assert (primary.requests, b1.requests, b2.requests) == (2, 2, 1)
    assert TraceEventType.LLM_FALLBACK_SKIPPED in _types(writes)
    assert client.resets == []


@pytest.mark.asyncio
async def test_a_dropped_answer_is_regenerated_once_on_the_first_usable_backup_only():
    """Text was shown, then the stream dropped — ONE regeneration
    on the first USABLE backup (a skipped one ahead of it is passed over);
    the rest of the list is never walked mid-answer."""
    primary = _StreamScript("primary", ["drop"])
    b1 = _StreamScript("b1", [BACKUP_ANSWER])
    b2 = _StreamScript("b2", ["never"])
    text, writes, client = await _synth(
        primary,
        [
            Backup(name="off", skip_reason="provider_disabled"),
            _stream_backup(b1),
            _stream_backup(b2),
        ],
    )
    assert text == BACKUP_ANSWER and client.text == BACKUP_ANSWER
    assert client.resets == [("connection_dropped", "backup")]
    assert (b1.requests, b2.requests) == (1, 0)
    regen = [p for t, p in writes if t == TraceEventType.LLM_STREAM_REGENERATED]
    assert [(p["from_model"], p["to_model"]) for p in regen] == [("primary", "b1")]
    assert TraceEventType.LLM_FALLBACK not in _types(writes)


@pytest.mark.asyncio
async def test_a_failed_regeneration_never_walks_on_to_the_next_backup():
    primary = _StreamScript("primary", ["drop"])
    b1 = _StreamScript("b1", ["drop"])
    b2 = _StreamScript("b2", ["never"])
    out, _writes, client = await _synth(primary, [_stream_backup(b1), _stream_backup(b2)])
    assert isinstance(out, AnswerRegenerationFailedError)
    assert len(client.resets) == 1
    assert b2.requests == 0


@pytest.mark.asyncio
async def test_with_no_usable_backup_the_same_model_regenerates():
    primary = _StreamScript("primary", ["drop", BACKUP_ANSWER])
    text, _writes, client = await _synth(
        primary, [Backup(name="off", skip_reason="model_disabled")]
    )
    assert text == BACKUP_ANSWER
    assert client.resets == [("connection_dropped", "same")]


@pytest.mark.asyncio
async def test_the_streaming_wrapper_traces_the_leading_skips_before_the_first_call():
    """The streaming wrapper traces ``leading_skips`` too
    (``llm_fallback_skipped``, position 0, ahead of the first call)."""
    primary = _StreamScript("primary", [BACKUP_ANSWER])
    skipped = Backup(name="off", model_id=uuid.uuid4(), skip_reason="model_disabled")
    text, writes, _client = await _synth(primary, BackupList([], leading_skips=[skipped]))
    assert text == BACKUP_ANSWER
    rows = [p for t, p in writes if t == TraceEventType.LLM_FALLBACK_SKIPPED]
    assert [(p["model"], p["reason"], p["backup_position"]) for p in rows] == [
        ("off", "model_disabled", 0)
    ]
    assert writes[0][0] == TraceEventType.LLM_FALLBACK_SKIPPED


# ---------------------------------------------------------------------------
# The roles, thinly — each run gets its setting's backups
# ---------------------------------------------------------------------------


async def _fake_resolve(model_id, _db):
    return f"model:{model_id}"


@pytest.mark.asyncio
async def test_a_skill_override_uses_its_own_list_else_the_personas(db):
    """The rule: a skill with its own list runs on
    THAT list alone — its first model runs, the rest are the backups; with
    an empty list it runs on the offering persona's list."""
    from backend.db.models.configuration import Skill

    provider = await _make_provider(db)
    persona_m, override, own_b, persona_b = [await _make_model(db, provider.id) for _ in range(4)]
    persona = await make_persona(db, model_id=persona_m.id)
    # The persona's list: persona_m, then the override model, then persona_b.
    await set_persona_backups(db, persona.id, [override.id, persona_b.id])
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        # No own list: the persona's.
        run = await resolve_persona_skill_models(db, persona, skill)
        assert run.model_id == persona_m.id
        assert [b.model_id for b in run.backups] == [override.id, persona_b.id]

        await set_skill_models(db, skill.id, override.id, own_b.id)
        run = await resolve_persona_skill_models(db, persona, skill)
        assert run.model_id == override.id
        assert [b.model_id for b in run.backups] == [own_b.id]

        # The persona's own run (no skill): its list.
        run = await resolve_persona_skill_models(db, persona, None)
        assert run.model_id == persona_m.id
        assert [b.model_id for b in run.backups] == [override.id, persona_b.id]


@pytest.mark.asyncio
async def test_a_chain_as_the_first_entry_runs_its_first_member_then_the_rest(db):
    """A chain at entry 1 means its models in order, then
    the rest of the list — the run starts on the chain's first member and the
    chain's other members and the remaining entries are the backups, each
    carrying its chain."""
    from backend.db.models.providers import ModelChain, ModelChainMember

    provider = await _make_provider(db)
    m1, m2, m3, later = [await _make_model(db, provider.id) for _ in range(4)]
    chain = ModelChain(name=f"Lead {uuid.uuid4().hex[:6]}")
    db.add(chain)
    await db.flush()
    db.add_all(
        ModelChainMember(chain_id=chain.id, model_id=m.id, position=i)
        for i, m in enumerate([m1, m2, m3])
    )
    await db.flush()
    persona = await make_persona(db, model_id=later.id)
    await set_persona_models(db, persona.id, ("chain", chain.id), later.id)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        run = await resolve_persona_skill_models(db, persona, None)
    assert run.model_id == m1.id and run.model == f"model:{m1.id}"
    assert [(b.model_id, b.via_chain) for b in run.backups] == [
        (m2.id, chain.name),
        (m3.id, chain.name),
        (later.id, None),
    ]
    assert run.backups.leading_skips == ()


@pytest.mark.asyncio
async def test_the_engine_walks_a_chain_first_list_from_entry_1(db):
    """End to end through the real resolution and the real engine: the list
    is [chain(m1, m2), m3]. The run starts on the chain's first member; when
    it fails the walk goes to the chain's NEXT member (the fallback row names
    the chain), and only then to the rest of the list."""
    from backend.db.models.providers import ModelChain, ModelChainMember

    provider = await _make_provider(db)
    m1, m2, m3 = [await _make_model(db, provider.id) for _ in range(3)]
    chain = ModelChain(name=f"Lead {uuid.uuid4().hex[:6]}")
    db.add(chain)
    await db.flush()
    db.add_all(
        ModelChainMember(chain_id=chain.id, model_id=m.id, position=i)
        for i, m in enumerate([m1, m2])
    )
    await db.flush()
    persona = await make_persona(db, model_id=m3.id)
    await set_persona_models(db, persona.id, ("chain", chain.id), m3.id)

    scripts = {
        m1.id: _Script("m1", ["bad"]),
        m2.id: _Script("m2", ["bad"]),
        m3.id: _Script("m3", ["from the rest of the list"]),
    }

    async def _resolve(model_id, _db):
        return scripts[model_id].model()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        run = await resolve_persona_skill_models(db, persona, None)
    assert run.model_id == m1.id
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    with (
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        result = await run_agent_with_retry_fallback(
            Agent(run.model, output_type=str),
            "hello",
            backups=run.backups,
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
        )
    assert result.output == "from the rest of the list"
    assert [s.requests for s in scripts.values()] == [1, 1, 1]
    hops = [
        (p["from_model"], p["to_model"], p["via_chain"])
        for t, p in writes
        if t == TraceEventType.LLM_FALLBACK
    ]
    assert hops == [("m1", "m2", chain.name), ("m2", "m3", None)]


@pytest.mark.asyncio
async def test_a_disabled_first_choice_is_skipped_and_the_skip_travels_with_the_backups(db):
    """A disabled entry 1 (and a chain whose first member is disabled) is not
    the run's model: it starts on the first usable model of the expanded list
    and the skipped ones ride on ``backups.leading_skips`` so the engine can
    trace them (skip-and-trace)."""
    provider = await _make_provider(db)
    off, ok, after = [await _make_model(db, provider.id) for _ in range(3)]
    off.enabled = False
    persona = await make_persona(db, model_id=off.id)
    await set_persona_models(db, persona.id, off.id, ok.id, after.id)
    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        run = await resolve_persona_skill_models(db, persona, None)
    assert run.model_id == ok.id
    assert [b.model_id for b in run.backups] == [after.id]
    assert [(b.model_id, b.skip_reason) for b in run.backups.leading_skips] == [
        (off.id, "model_disabled")
    ]

    # Nothing usable at all: ModelUnavailableError; an empty list: ModelNotFoundError.
    from backend.providers.registry import ModelNotFoundError, ModelUnavailableError

    ok.enabled = False
    after.enabled = False
    await db.flush()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve),
        pytest.raises(ModelUnavailableError),
    ):
        await resolve_persona_skill_models(db, persona, None)
    await set_persona_models(db, persona.id)
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve),
        pytest.raises(ModelNotFoundError),
    ):
        await resolve_persona_skill_models(db, persona, None)


@pytest.mark.asyncio
async def test_the_engine_traces_the_leading_skips_before_the_first_call():
    """``BackupList.leading_skips`` — the unusable first choices — are traced
    as ``llm_fallback_skipped`` (position 0) before the run's first call, in
    both the plain and the streaming wrapper."""
    primary = _Script("primary", ["ok"])
    skipped = Backup(name="off", model_id=uuid.uuid4(), skip_reason="model_disabled")
    out, writes = await _run(primary, BackupList([], leading_skips=[skipped]))
    assert out == "ok"
    rows = [p for t, p in writes if t == TraceEventType.LLM_FALLBACK_SKIPPED]
    assert [(p["model"], p["reason"], p["backup_position"]) for p in rows] == [
        ("off", "model_disabled", 0)
    ]
    # The first call came after the skip row.
    assert [t for t, _ in writes][0] == TraceEventType.LLM_FALLBACK_SKIPPED


@pytest.mark.asyncio
async def test_disabled_backups_resolve_as_skipped_with_their_reason(db):
    provider = await _make_provider(db)
    off_provider = await _make_provider(db)
    off_provider.enabled = False
    primary, off_model = [await _make_model(db, provider.id) for _ in range(2)]
    off_model.enabled = False
    behind_off_provider = await _make_model(db, off_provider.id)
    ok = await _make_model(db, provider.id)
    persona = await make_persona(db, model_id=primary.id)
    await set_persona_backups(db, persona.id, [off_model.id, behind_off_provider.id, ok.id])
    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        run = await resolve_persona_skill_models(db, persona, None)
    assert [(b.model_id, b.skip_reason) for b in run.backups] == [
        (off_model.id, "model_disabled"),
        (behind_off_provider.id, "provider_disabled"),
        (ok.id, None),
    ]
    assert run.backups[2].model == f"model:{ok.id}"


async def _config(db) -> SystemConfig:
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, platform_version="0.0.0")
        db.add(config)
        await db.flush()
    return config


@pytest.mark.asyncio
async def test_the_guard_gets_its_settings_backups(db):
    from backend.agents.chat_policy import resolve_guard

    provider = await _make_provider(db)
    guard, guard_b, supervisor, supervisor_b = [
        await _make_model(db, provider.id) for _ in range(4)
    ]
    await set_system_models(db, "guard", guard.id, guard_b.id)
    await set_system_models(db, "supervisor", supervisor.id, supervisor_b.id)
    with patch("backend.agents.chat_policy.resolve_model", side_effect=_fake_resolve):
        model, backups = await resolve_guard(db, None)
        assert model == f"model:{guard.id}"
        assert [b.model_id for b in backups] == [guard_b.id]
        # Guard unset: the Supervisor model carries the Supervisor's list.
        await set_system_models(db, "guard")
        model, backups = await resolve_guard(db, None)
        assert model == f"model:{supervisor.id}"
        assert [b.model_id for b in backups] == [supervisor_b.id]
        # On a persona model the guard borrows the model only.
        model, backups = await resolve_guard(db, "PERSONA MODEL")
        assert (model, backups) == ("PERSONA MODEL", [])


@pytest.mark.asyncio
async def test_the_guard_starts_on_the_first_usable_model_of_a_chain_first_list(db):
    """The guard's list may lead with a chain — the guard runs on
    the chain's first usable member, the chain's others and the rest follow;
    a disabled first member is skipped, not the guard."""
    from backend.agents.chat_policy import resolve_guard
    from backend.db.models.providers import ModelChain, ModelChainMember

    provider = await _make_provider(db)
    off, a, b, tail = [await _make_model(db, provider.id) for _ in range(4)]
    off.enabled = False
    chain = ModelChain(name=f"Guards {uuid.uuid4().hex[:6]}")
    db.add(chain)
    await db.flush()
    db.add_all(
        ModelChainMember(chain_id=chain.id, model_id=m.id, position=i)
        for i, m in enumerate([off, a, b])
    )
    await db.flush()
    await set_system_models(db, "guard", ("chain", chain.id), tail.id)
    with patch("backend.agents.chat_policy.resolve_model", side_effect=_fake_resolve):
        model, backups = await resolve_guard(db, None)
    assert model == f"model:{a.id}"
    assert [b_.model_id for b_ in backups] == [b.id, tail.id]


@pytest.mark.asyncio
async def test_the_admin_assistant_falls_back_to_its_settings_backup(db):
    from backend.admin_agent.agent import AdminAgent

    admin = await _make_user(db)
    provider = await _make_provider(db)
    primary_row, backup_row = [await _make_model(db, provider.id) for _ in range(2)]
    await set_system_models(db, "admin_agent", primary_row.id, backup_row.id)
    primary = _Script("admin-primary", ["bad"])
    backup = _Script("admin-backup", ["Hello from the backup"])
    models = {primary_row.id: primary.model(), backup_row.id: backup.model()}

    async def _resolve(model_id, _db):
        return models[model_id]

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve),
        patch("backend.agents.llm.write_trace_event"),
    ):
        response = await AdminAgent().run(prompt="hi", actor=make_actor(admin), audit_event_id=None)
    assert response.text == "Hello from the backup"
    assert (primary.requests, backup.requests) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls(
    "the title call runs with no turn here — only its fallback is under test"
)
async def test_the_title_generator_falls_back_to_its_settings_backup(session_factory):
    from backend.db.models.conversations import Conversation, Message
    from backend.services._conversations_crypto import (
        decrypt_message_content,
        encrypt_message_content,
    )
    from backend.services._conversations_title_generator import generate_title

    async with session_factory() as s:
        user = await _make_user(s)
        provider = await _make_provider(s)
        primary_row, backup_row = [await _make_model(s, provider.id) for _ in range(2)]
        await _config(s)
        await set_system_models(s, "title_generator", primary_row.id, backup_row.id)
        conv = Conversation(user_id=user.id)
        s.add(conv)
        await s.flush()
        for seq_no, (role, text) in enumerate([("user", "hi"), ("assistant", "hello")]):
            s.add(
                Message(
                    conversation_id=conv.id,
                    sequence=seq_no,
                    role=role,
                    content=await encrypt_message_content(s, text, user.id),
                )
            )
        await s.commit()
    primary = _Script("title-primary", ["busy", "busy"])
    backup = _Script("title-backup", ["Greeting Exchange"])
    models = {primary_row.id: primary.model(), backup_row.id: backup.model()}

    async def _resolve(model_id, _db):
        return models[model_id]

    try:
        with (
            patch(
                "backend.services._conversations_title_generator.resolve_model",
                side_effect=_resolve,
            ),
            patch("backend.agents.llm.random.uniform", return_value=0.001),
        ):
            async with session_factory() as s:
                await generate_title(s, conv.id, user.id)
        async with session_factory() as s:
            stored = await s.get(Conversation, conv.id)
            assert await decrypt_message_content(s, stored.title, user.id) == "Greeting Exchange"
        assert (primary.requests, backup.requests) == (2, 1)
    finally:
        async with session_factory() as s:
            await set_system_models(s, "title_generator")
            await s.commit()


@pytest.mark.asyncio
async def test_an_automation_steps_summary_runs_with_the_personas_backups(db):
    """An automation AI step runs through the persona run (wired above); its
    step-limit summary resolves the same backups and hands them on."""
    from types import SimpleNamespace

    from backend.automations import ai_step_dispatch

    provider = await _make_provider(db)
    primary_row, backup_row = [await _make_model(db, provider.id) for _ in range(2)]
    persona = await make_persona(db, model_id=primary_row.id, backup_model_id=backup_row.id)
    captured: dict[str, Any] = {}

    async def _synth(model, prompt, calls, **kwargs):
        captured.update(kwargs)
        return "summary"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve),
        patch.object(ai_step_dispatch, "synthesise_tool_calls", side_effect=_synth),
        patch.object(ai_step_dispatch, "write_trace_event"),
    ):
        out = await ai_step_dispatch._persona_answer(
            db,
            persona_id=persona.id,
            skill_id=None,
            subagent_result=SimpleNamespace(
                direct_answer=None,
                final_text=None,
                calls=[],
                failed_calls=[],
                tool_call_limit=10,  # the step-limit row's cap
            ),
            prompt="p",
            audit_event_id=uuid.uuid4(),
            seq_ref=[0],
            usage_acc=[],
        )
    assert out == "summary"
    assert [b.model_id for b in captured["backups"]] == [backup_row.id]


# ---------------------------------------------------------------------------
# Backup chains: fallback rows and regeneration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_fallback_row_names_the_chain_its_backup_came_from():
    primary = _Script("primary", ["bad"])
    b = _Script("b", ["ok"])
    out, writes = await _run(primary, [Backup(name="b", model=b.model(), via_chain="EU only")])
    assert out == "ok"
    assert [p["via_chain"] for t, p in writes if t == TraceEventType.LLM_FALLBACK] == ["EU only"]


@pytest.mark.asyncio
async def test_regeneration_never_returns_to_a_backup_that_already_failed():
    """The primary and b1 fail before any text, b2
    streams and drops mid-answer — the one regeneration does NOT go back to
    b1 (it failed in this call); with no untried usable backup left it runs
    on the model that was streaming, b2."""
    primary = _StreamScript("primary", ["busy", "busy"])
    b1 = _StreamScript("b1", ["busy", "busy"])  # a third request would IndexError
    b2 = _StreamScript("b2", ["drop", BACKUP_ANSWER])
    text, writes, client = await _synth(primary, [_stream_backup(b1), _stream_backup(b2)])
    assert text == BACKUP_ANSWER
    assert (b1.requests, b2.requests) == (2, 2)
    assert client.resets == [("connection_dropped", "same")]
    regen = [p for t, p in writes if t == TraceEventType.LLM_STREAM_REGENERATED]
    assert [(p["from_model"], p["to_model"]) for p in regen] == [("b2", "b2")]


@pytest.mark.asyncio
async def test_regeneration_takes_the_next_untried_backup_when_there_is_one():
    primary = _StreamScript("primary", ["busy", "busy"])
    b1 = _StreamScript("b1", ["drop"])
    b2 = _StreamScript("b2", [BACKUP_ANSWER])
    text, _writes, client = await _synth(primary, [_stream_backup(b1), _stream_backup(b2)])
    assert text == BACKUP_ANSWER
    assert (b1.requests, b2.requests) == (1, 1)
    assert client.resets == [("connection_dropped", "backup")]


def _verdict_model(name: str, steps: list[str], calls: list[str]) -> FunctionModel:
    from pydantic_ai.messages import ToolCallPart

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step = steps[len(calls)]
        calls.append(step)
        if step == "busy":
            raise ModelHTTPError(status_code=503, model_name=name, body="busy")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="policy_verdict", args={"allowed": step == "allow", "reason": name}
                )
            ]
        )

    return FunctionModel(fn, model_name=name)


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls(
    "the guard runs with no trace here — only its backup walk is under test"
)
async def test_the_guard_on_the_persona_model_walks_that_runs_backups(db):
    """With no dedicated guard model the guard
    runs on the turn's persona model — and when that is down it falls back
    to the persona's first backup, the run's own list."""
    from backend.agents.chat_policy import EffectivePolicy, resolve_guard, run_policy_guard

    provider = await _make_provider(db)
    persona_m, backup_m = [await _make_model(db, provider.id) for _ in range(2)]
    await set_system_models(db, "guard")
    await db.flush()
    persona = await make_persona(db, model_id=persona_m.id, backup_model_id=backup_m.id)
    primary_calls: list[str] = []
    backup_calls: list[str] = []
    models = {
        persona_m.id: _verdict_model("persona", ["busy", "busy"], primary_calls),
        backup_m.id: _verdict_model("persona-backup", ["block"], backup_calls),
    }

    async def _resolve(model_id, _db):
        return models[model_id]

    with patch("backend.agents.chat_policy.resolve_model", side_effect=_resolve):
        guard_model, backups = await resolve_guard(db, None, persona=persona)
    assert [b.model_id for b in backups] == [backup_m.id]
    policy = EffectivePolicy(
        enabled=True, whitelist=None, blacklist="weather", refusal_message="no"
    )
    with (
        patch("backend.agents.llm.random.uniform", return_value=0.001),
        patch("backend.agents.llm.write_trace_event"),
    ):
        verdict = await run_policy_guard(
            "what's the weather",
            policy,
            guard_model,
            audit_event_id=None,
            seq=None,
            backups=backups,
        )
    assert verdict.allowed is False and verdict.reason == "persona-backup"
    assert (len(primary_calls), len(backup_calls)) == (2, 1)
    # A caller holding the run's list (a personal note screen) passes it through.
    held = [Backup(name="held")]
    _model, passed = await resolve_guard(db, "HELD MODEL", persona_backups=held)
    assert passed == held


@pytest.mark.asyncio
async def test_the_supervisor_pre_flight_guard_walks_the_personas_backups(db):
    """The wiring: ``Supervisor.run``'s pre-flight
    passes the turn's persona to ``resolve_guard``. No guard model, one
    selected persona whose primary is down: the verdict comes from the
    persona's backup — here a block — rather than the guard failing open
    and the turn running."""
    from backend.agents.supervisor import Supervisor
    from backend.tests.fixtures.persona_access import connect, conversation_selecting

    provider = await _make_provider(db)
    supervisor_m, persona_m, backup_m = [await _make_model(db, provider.id) for _ in range(3)]
    config = await _config(db)
    await set_system_models(db, "supervisor", supervisor_m.id)
    await set_system_models(db, "guard")
    config.chat_policy_enabled = True
    config.chat_policy_whitelist = None
    config.chat_policy_blacklist = "weather"
    config.chat_policy_refusal_message = "Not here."
    await db.flush()
    user = await _make_user(db)
    persona = await make_persona(db, model_id=persona_m.id, backup_model_id=backup_m.id)
    await connect(db, user.id, persona.id)
    conversation = await conversation_selecting(db, user.id, persona.id)

    primary_calls: list[str] = []
    backup_calls: list[str] = []
    guard_models = {
        persona_m.id: _verdict_model("persona", ["busy", "busy"], primary_calls),
        backup_m.id: _verdict_model("persona-backup", ["block"], backup_calls),
    }

    async def _guard_resolve(model_id, _db):
        return guard_models[model_id]

    answered: list[str] = []

    def _answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        answered.append("persona run")
        return ModelResponse(parts=[TextPart("It is sunny.")])

    async def _run_resolve(model_id, _db):
        assert model_id != supervisor_m.id, "one persona selected: no Supervisor call"
        return FunctionModel(_answer)

    with (
        patch("backend.agents.chat_policy.resolve_model", side_effect=_guard_resolve),
        patch("backend.agents.supervisor.resolve_model", side_effect=_run_resolve),
        patch("backend.agents.groups.base.resolve_model", side_effect=_run_resolve),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        result = await Supervisor().run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="what's the weather",
            db=db,
            conversation_id=conversation.id,
        )

    assert result.policy_blocked is True
    assert result.response == "Not here."
    assert (len(primary_calls), len(backup_calls)) == (2, 1)
    assert answered == []


def _fake_admin_tool(name: str, *, mutating: bool, ran: list[str]):
    from pydantic import BaseModel

    from backend.admin_agent.tools.registry import AdminTool

    class _NoArgs(BaseModel):
        pass

    async def handler(args, *, actor):
        ran.append(name)
        return {"ok": True}

    return AdminTool(
        name=name, mutating=mutating, handler=handler, input_model=_NoArgs, description=name
    )


def _admin_script(name: str, steps: list[str], tool_name: str, seen: list[str]) -> FunctionModel:
    from pydantic_ai.messages import ToolCallPart

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step = steps[len(seen)]
        seen.append(step)
        if step == "busy":
            raise ModelHTTPError(status_code=503, model_name=name, body="busy")
        if step == "call":
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={})])
        return ModelResponse(parts=[TextPart(step)])

    return FunctionModel(fn, model_name=name)


async def _admin_world(db, tool_name: str, mutating: bool, primary_steps: list[str]):
    admin = await _make_user(db)
    provider = await _make_provider(db)
    primary_row, backup_row = [await _make_model(db, provider.id) for _ in range(2)]
    await set_system_models(db, "admin_agent", primary_row.id, backup_row.id)
    ran: list[str] = []
    primary_seen: list[str] = []
    backup_seen: list[str] = []
    models = {
        primary_row.id: _admin_script("admin-primary", primary_steps, tool_name, primary_seen),
        backup_row.id: _admin_script("admin-backup", ["from the backup"], tool_name, backup_seen),
    }
    tool = _fake_admin_tool(tool_name, mutating=mutating, ran=ran)
    return admin, models, tool, ran, primary_seen, backup_seen


@pytest.mark.asyncio
async def test_the_admin_assistant_never_reruns_a_turn_after_a_write(db):
    """The no-retry principle: a mutating admin tool executed, then the model
    failed — no retry, no backup hop (each would re-run the prompt and could
    re-propose the write behind a fresh Approve card). The turn ends with
    the model's error; the write ran once, one Approve card was shown."""
    from backend.admin_agent.agent import AdminAgent

    admin, models, tool, ran, primary_seen, backup_seen = await _admin_world(
        db, "fake_write", True, ["call", "busy", "call", "from a re-run"]
    )
    approvals: list[str] = []

    async def _confirm(t, args):
        approvals.append(t.name)
        return True

    async def _resolve(model_id, _db):
        return models[model_id]

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve),
        patch("backend.admin_agent.agent.list_admin_tools", return_value=[tool]),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
        pytest.raises(ModelHTTPError),
    ):
        await AdminAgent().run(
            prompt="do it", actor=make_actor(admin), audit_event_id=None, confirm_cb=_confirm
        )
    assert ran == ["fake_write"]
    assert approvals == ["fake_write"]
    assert primary_seen == ["call", "busy"]
    assert backup_seen == []


@pytest.mark.asyncio
async def test_after_read_only_tools_the_admin_assistant_retries_and_walks_as_before(db):
    from backend.admin_agent.agent import AdminAgent

    admin, models, tool, ran, primary_seen, backup_seen = await _admin_world(
        db, "fake_read", False, ["call", "busy", "call", "busy"]
    )

    async def _resolve(model_id, _db):
        return models[model_id]

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve),
        patch("backend.admin_agent.agent.list_admin_tools", return_value=[tool]),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        response = await AdminAgent().run(
            prompt="look", actor=make_actor(admin), audit_event_id=None
        )
    assert response.text == "from the backup"
    assert primary_seen == ["call", "busy", "call", "busy"]  # its one retry
    assert backup_seen == ["from the backup"]
    assert ran == ["fake_read", "fake_read"]
