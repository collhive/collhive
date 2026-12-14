"""Who may send sandbox-only files: only a
conversation whose selected personas attach an enabled execution
environment. The server decides (``conversation_files_allowed``); the clients
learn the same rule from ``accepts_sandbox_files`` on the conversation and
``attaches_environment`` on the persona (picker, conversation chips).

Committed worlds on real connections, reusing the persona-run world of
``test_environment_sessions_persona.py``.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text as sql_text

from backend.constants import ENVIRONMENT_ATTACHMENT_MAX_BYTES
from backend.db.models.configuration import McpServer
from backend.services import conversations as conversations_svc
from backend.services.chat_turn import conversation_files_allowed
from backend.services.employee_personas import list_accessible_personas
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    ensure_model_id,
    make_persona,
)
from backend.tests.fixtures.security_profiles import assign, make_profile
from backend.tests.integration.test_environment_sessions_persona import (  # noqa: F401
    _truncate_after,
    _world,
)


async def _select(w, persona_id) -> None:
    async with w.maker() as s:
        await s.execute(
            sql_text(
                "INSERT INTO conversation_personas (id, conversation_id, persona_id, position) "
                "VALUES (gen_random_uuid(), :c, :p, 0)"
            ),
            {"c": w.conversation_id, "p": persona_id},
        )
        await s.commit()


@pytest.mark.asyncio
async def test_a_conversation_accepts_sandbox_files_only_through_an_environment_persona():
    w = await _world()
    try:
        # No persona selected yet: nothing to attach an environment.
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=w.conversation_id, persona_ids=[]
        )
        await _select(w, w.persona.id)
        assert await conversation_files_allowed(
            w.user.id, conversation_id=w.conversation_id, persona_ids=[]
        )
        # The first turn's persona_ids count the same way (no conversation yet).
        assert await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[w.persona.id]
        )
        # A persona without an environment does not.
        async with w.maker() as s:
            plain = await make_persona(s, model_id=await ensure_model_id(s))
            await connect(s, w.user.id, plain.id)
            await s.commit()
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[plain.id]
        )
        # One environment persona among several is enough.
        assert await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[plain.id, w.persona.id]
        )
        # A persona the user is not connected to does not count (not usable by them).
        async with w.maker() as s:
            stranger = (
                await s.execute(
                    sql_text(
                        "INSERT INTO users (id, email, display_name, sso_subject, role) "
                        "VALUES (gen_random_uuid(), :e, 'S', :s, 'user') RETURNING id"
                    ),
                    {"e": f"{uuid.uuid4()}@t.local", "s": str(uuid.uuid4())},
                )
            ).scalar_one()
            await s.commit()
        assert not await conversation_files_allowed(
            stranger, conversation_id=None, persona_ids=[w.persona.id]
        )
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_disabled_environment_or_persona_no_longer_counts():
    w = await _world()
    try:
        await _select(w, w.persona.id)
        assert await conversation_files_allowed(
            w.user.id, conversation_id=w.conversation_id, persona_ids=[]
        )
        async with w.maker() as s:
            await s.execute(
                sql_text("UPDATE mcp_servers SET enabled = false WHERE id = :i"), {"i": w.env.id}
            )
            await s.commit()
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=w.conversation_id, persona_ids=[]
        )
        async with w.maker() as s:
            await s.execute(
                sql_text("UPDATE mcp_servers SET enabled = true WHERE id = :i"), {"i": w.env.id}
            )
            await s.execute(
                sql_text("UPDATE personas SET enabled = false WHERE id = :i"), {"i": w.persona.id}
            )
            await s.commit()
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=w.conversation_id, persona_ids=[]
        )
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_conversation_read_and_the_persona_list_tell_the_client():
    w = await _world()
    try:
        await _select(w, w.persona.id)
        detail = await conversations_svc.get_conversation_detail(w.user.id, w.conversation_id)
        assert detail.accepts_sandbox_files is True
        assert detail.sandbox_file_max_bytes == ENVIRONMENT_ATTACHMENT_MAX_BYTES == 32 * 1024 * 1024
        assert [(p.id, p.attaches_environment) for p in detail.personas] == [(w.persona.id, True)]

        personas = await list_accessible_personas(w.user.id)
        [mine] = [p for p in personas if p.id == w.persona.id]
        assert mine.attaches_environment is True
        assert mine.sandbox_file_max_bytes == ENVIRONMENT_ATTACHMENT_MAX_BYTES

        async with w.maker() as s:
            plain = await make_persona(s, model_id=await ensure_model_id(s), name="plain-one")
            await connect(s, w.user.id, plain.id)
            await s.commit()
        personas = await list_accessible_personas(w.user.id)
        assert {p.name: p.attaches_environment for p in personas if p.id != w.persona.id} == {
            "plain-one": False
        }
        # A persona that dropped out (disconnected) no longer makes the conversation accept files.
        async with w.maker() as s:
            await s.execute(
                sql_text("DELETE FROM user_personas WHERE persona_id = :p"), {"p": w.persona.id}
            )
            await s.commit()
        detail = await conversations_svc.get_conversation_detail(w.user.id, w.conversation_id)
        assert detail.accepts_sandbox_files is False
        assert [(p.available, p.attaches_environment) for p in detail.personas] == [(False, True)]
    finally:
        await w.engine.dispose()


async def _persona_attaching(w, server_id, tool_names, *, connect_user=True):
    async with w.maker() as s:
        persona = await make_persona(s, model_id=await ensure_model_id(s))
        if connect_user:
            await connect(s, w.user.id, persona.id)
        await attach_server(s, persona.id, server_id, tool_names)
        await s.commit()
    return persona


@pytest.mark.asyncio
async def test_a_persona_attaching_only_an_ordinary_server_does_not_count():
    """The gate is about execution environments: any other enabled server with
    tools must not open sandbox uploads (the kind filter)."""
    w = await _world()
    try:
        async with w.maker() as s:
            server = McpServer(
                display_name=f"Plain {uuid.uuid4().hex[:8]}",
                base_url="https://example.com/mcp",
                capability_manifest={"tools": [{"name": "t", "inputSchema": {"type": "object"}}]},
            )
            s.add(server)
            await s.commit()
        plain = await _persona_attaching(w, server.id, None)
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[plain.id]
        )
        with_env = await _persona_attaching(w, w.env.id, None)
        assert await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[with_env.id]
        )
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_an_explicit_tool_list_without_a_usable_tool_gives_no_sandbox_uploads():
    w = await _world()
    try:
        none_left = await _persona_attaching(w, w.env.id, ["not_a_tool_of_this_environment"])
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[none_left.id]
        )
        some = await _persona_attaching(w, w.env.id, ["read_file"])
        assert await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[some.id]
        )
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_security_profile_that_denies_the_environment_gives_no_sandbox_uploads():
    w = await _world()
    try:
        assert await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[w.persona.id]
        )
        async with w.maker() as s:
            profile = await make_profile(s, servers={w.env.id: "deny"})
            await assign(s, w.user.id, profile.id)
            await s.commit()
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[w.persona.id]
        )
        # ... and the clients are told so: the persona no longer "attaches" one for them.
        personas = await list_accessible_personas(w.user.id)
        assert [p.attaches_environment for p in personas if p.id == w.persona.id] == [False]
        # A profile denying only some tools leaves the environment usable.
        async with w.maker() as s:
            partial = await make_profile(s, tools={(w.env.id, "exec"): "deny"})
            await assign(s, w.user.id, partial.id)
            await s.commit()
        assert await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[w.persona.id]
        )
    finally:
        await w.engine.dispose()


# --- a service counts like an environment ---------------------


async def _service_persona(w):
    """A connected persona that attaches a published SERVICE and no environment."""
    from backend import orchestrator
    from backend.schemas.tool_services import ServiceCreate
    from backend.services import tool_services as svc
    from backend.tests.fixtures.service_calls import (
        SEARCH_TOOL,
        SOURCE,
        ServiceRunner,
        finish_revision,
    )
    from backend.tests.integration.conftest import make_actor
    from backend.tests.integration.test_user_personas_service import make_user

    runner = ServiceRunner()
    async with w.maker() as s:
        admin = await make_user(s, is_admin=True)
        await s.commit()
    created = await svc.create_service(
        make_actor(admin),
        ServiceCreate(
            display_name=f"Files {uuid.uuid4().hex[:6]}", runtime="python", source=SOURCE
        ),
    )
    await orchestrator.run_once(lambda *_: runner)
    async with w.maker() as s:
        await finish_revision(
            s,
            created.id,
            source=SOURCE,
            image_hash=created.image_hash,
            tools=[SEARCH_TOOL],
            minutes=1,
            publish=True,
        )
        persona = await make_persona(s, model_id=await ensure_model_id(s))
        await connect(s, w.user.id, persona.id)
        await attach_server(s, persona.id, created.id, None)
        await s.commit()
    return persona, created


@pytest.mark.asyncio
async def test_a_service_only_persona_accepts_sandbox_files_and_a_disabled_service_does_not():
    w = await _world()
    try:
        persona, service = await _service_persona(w)
        assert await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[persona.id]
        )
        async with w.maker() as s:
            await s.execute(
                sql_text("UPDATE mcp_servers SET enabled = false WHERE id = :i"), {"i": service.id}
            )
            await s.commit()
        assert not await conversation_files_allowed(
            w.user.id, conversation_id=None, persona_ids=[persona.id]
        )
        # The picker's "environment" meaning is unchanged: a service is not one.
        async with w.maker() as s:
            from backend.services.environment_sessions import personas_attaching_environment

            assert await personas_attaching_environment(s, w.user.id, [persona.id]) == set()
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_zip_upload_is_accepted_for_a_service_only_persona_and_refused_without_either(
    monkeypatch,
):
    import httpx2
    from httpx import ASGITransport, AsyncClient

    from backend.api.admin.deps import get_admin_user  # noqa: F401
    from backend.auth.jwt import get_current_user
    from backend.main import create_app
    from backend.tests.integration.conftest import make_actor

    w = await _world()
    try:
        persona, _service = await _service_persona(w)
        async with w.maker() as s:
            plain = await make_persona(s, model_id=await ensure_model_id(s))
            await connect(s, w.user.id, plain.id)
            await s.commit()
        app = create_app()

        async def override_user():
            return make_actor(w.user)

        app.dependency_overrides[get_current_user] = override_user
        zip_bytes = b"PK\x03\x04" + b"\x00" * 30

        async def upload(persona_id):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                return await client.post(
                    "/api/conversations/attachments",
                    params={"persona_ids": str(persona_id)},
                    files={"file": ("a.zip", zip_bytes, "application/zip")},
                )

        accepted = await upload(persona.id)
        assert accepted.status_code in (200, 201), accepted.text
        refused = await upload(plain.id)
        assert refused.status_code == 400 and "execution environment" in refused.json()["detail"]
        del httpx2
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_service_only_persona_sees_earlier_attachments_and_a_plain_one_does_not():
    from backend.api.chat import _build_attachment_refs
    from backend.db.models.conversations import Conversation
    from backend.environments.service_files import resolve_input_files
    from backend.services._conversations_persistence import (
        persist_message_attachments,
        persist_user_message,
    )

    w = await _world()
    try:
        persona, _service = await _service_persona(w)
        content = b"turn one upload"
        async with w.maker() as s:
            conv = Conversation(user_id=w.user.id)
            s.add(conv)
            await s.flush()
            first = await persist_user_message(s, conv, "here is a file")
            await persist_message_attachments(
                s, first, [(content, "text/plain", "one.txt")], w.user.id
            )
            second = await persist_user_message(s, conv, "now use it")
            await s.commit()
            conv_id, second_id = conv.id, second.id

        async def select(persona_id):
            async with w.maker() as s:
                await s.execute(
                    sql_text("DELETE FROM conversation_personas WHERE conversation_id = :c"),
                    {"c": conv_id},
                )
                await s.execute(
                    sql_text(
                        "INSERT INTO conversation_personas "
                        "(id, conversation_id, persona_id, position) "
                        "VALUES (gen_random_uuid(), :c, :p, 0)"
                    ),
                    {"c": conv_id, "p": persona_id},
                )
                await s.commit()

        await select(persona.id)
        refs = await _build_attachment_refs(w.user.id, conv_id, second_id, [])
        assert [(r.earlier_turn, r.filename) for r in refs] == [(True, "one.txt")]
        # Turn 2 reads it through the service: the token resolves to turn 1's bytes.
        files = await resolve_input_files(
            {"file": "<attachment:0>"}, refs, conversation_id=conv_id, user_id=w.user.id
        )
        assert [f.data for f in files] == [content]

        async with w.maker() as s:
            plain = await make_persona(s, model_id=await ensure_model_id(s))
            await connect(s, w.user.id, plain.id)
            await s.commit()
        await select(plain.id)
        assert await _build_attachment_refs(w.user.id, conv_id, second_id, []) == []
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_persona_list_says_which_personas_take_files_through_a_tool():
    """`attaches_file_tools` (environment or service) beside `attaches_environment`
    (environment only): a service-only persona is true for the first, false for the
    second, so a client accepts a zip on turn 1 like the server does on turn 2."""
    w = await _world()
    try:
        service_persona, _service = await _service_persona(w)
        async with w.maker() as s:
            plain = await make_persona(s, model_id=await ensure_model_id(s))
            await connect(s, w.user.id, plain.id)
            await s.commit()
        listed = {p.id: p for p in await list_accessible_personas(w.user.id)}
        assert (
            listed[w.persona.id].attaches_environment,
            listed[w.persona.id].attaches_file_tools,
        ) == (True, True)
        assert (
            listed[service_persona.id].attaches_environment,
            listed[service_persona.id].attaches_file_tools,
        ) == (False, True)
        assert (listed[plain.id].attaches_environment, listed[plain.id].attaches_file_tools) == (
            False,
            False,
        )
    finally:
        await w.engine.dispose()
