"""Integration tests for the image-support — backend coverage.

Covers:
  encryption round-trip, persistence + cascade
  dispatch routing: routing=text only, answering=list[str|BinaryContent]
  capability gate (reject-before-persist), modalities admin CRUD
"""

import base64
import os
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    DEFAULT_PGCRYPTO_KEY,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    StorageBackend,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.conversations import Conversation, MessageAttachment
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.providers.registry import clear_model_cache
from backend.services._conversations_crypto import decrypt_attachment_data, encrypt_attachment_data
from backend.services._conversations_persistence import (
    persist_message_attachments,
    persist_user_message,
)
from backend.storage import get_blob_store_for_backend
from backend.tests.fixtures.persona_access import (
    conversation_selecting,
    grant_via_persona,
    make_persona,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY

# ---------------------------------------------------------------------------
# Minimal PNG header — binary-safe, non-UTF-8-prefix bytes
# ---------------------------------------------------------------------------
_PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 10 + b"\xff\xfe"


@pytest.fixture(autouse=True)
def _clear_model_cache():
    clear_model_cache()
    yield
    clear_model_cache()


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


# ---------------------------------------------------------------------------
# DB fixture helpers
# ---------------------------------------------------------------------------


async def _make_provider(db: AsyncSession, name: str | None = None) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=name or f"provider-{uuid.uuid4()}",
        base_url="https://api.example.com",
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:pid, pgp_sym_encrypt(:key, :master))"
        ),
        {"pid": provider.id, "key": "sk-test", "master": KEY},
    )
    return provider


async def _make_model(
    db: AsyncSession,
    provider_id: uuid.UUID,
    *,
    modalities: list[str] | None = None,
) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id,
        model_identifier="test-model",
        display_name="Test Model",
        modalities=modalities or [],
    )
    db.add(model)
    await db.flush()
    return model


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_group(db: AsyncSession, model_id: uuid.UUID, name: str | None = None) -> Persona:
    """A persona on *model_id* — skill groups are gone; the
    helper keeps its legacy name so the tests read unchanged: a "group"
    here is the persona the skills are offered by."""
    return await make_persona(db, model_id=model_id, name=name)


async def _make_mcp_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(db: AsyncSession, group_id: uuid.UUID, server_id: uuid.UUID) -> Skill:
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Test Skill",
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="test_tool"))
    await db.flush()
    # *group_id* is the offering persona's id (see ``_make_group``).
    await offer_skill(db, group_id, skill.id)
    return skill


async def _make_conversation(db: AsyncSession, user_id: uuid.UUID) -> Conversation:
    conv = Conversation(user_id=user_id)
    db.add(conv)
    await db.flush()
    return conv


def _make_app(user: User, db: AsyncSession):
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


# ===========================================================================
# ENCRYPTION ROUND-TRIP
# ===========================================================================


@pytest.mark.asyncio
async def test_attachment_encrypt_decrypt_round_trip(db):
    """encrypt_attachment_data then decrypt_attachment_data returns the original bytes."""
    user = await _make_role_user(db)

    original = _PNG_HEADER
    ciphertext = await encrypt_attachment_data(db, original, user.id)
    recovered = await decrypt_attachment_data(db, ciphertext, user.id)

    assert recovered == original


@pytest.mark.asyncio
async def test_attachment_encrypt_binary_safe(db):
    """Encryption is binary-safe — arbitrary non-UTF-8 bytes survive the round-trip."""
    user = await _make_role_user(db)

    # All 256 possible byte values, packed into a single buffer.
    original = bytes(range(256))
    ciphertext = await encrypt_attachment_data(db, original, user.id)
    recovered = await decrypt_attachment_data(db, ciphertext, user.id)

    assert recovered == original


@pytest.mark.asyncio
async def test_attachment_ciphertext_differs_from_plaintext(db):
    """Stored ciphertext must not equal the plaintext bytes (encryption is actually applied)."""
    user = await _make_role_user(db)

    original = _PNG_HEADER
    ciphertext = await encrypt_attachment_data(db, original, user.id)

    assert ciphertext != original


@pytest.mark.asyncio
async def test_attachment_different_user_dek_cannot_decrypt(db):
    """Ciphertext encrypted under user A's DEK cannot be decrypted by user B's DEK."""
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)

    ciphertext = await encrypt_attachment_data(db, _PNG_HEADER, user_a.id)

    # pgp_sym_decrypt_bytea raises on a wrong passphrase — SQLAlchemy wraps it as DBAPIError.
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError):
        await decrypt_attachment_data(db, ciphertext, user_b.id)


# ===========================================================================
# PERSISTENCE AND CASCADE
# ===========================================================================


@pytest.mark.asyncio
async def test_persist_message_attachments_writes_encrypted_rows(db):
    """persist_message_attachments writes message_attachments rows with encrypted data."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)

    # Persist the parent user message (persist_user_message commits)
    msg = await persist_user_message(db, conv, "hello with image")

    raw_images = [(_PNG_HEADER, "image/png")]
    attachments = await persist_message_attachments(db, msg, raw_images, user.id)

    assert len(attachments) == 1
    att = attachments[0]
    assert att.message_id == msg.id
    assert att.media_type == "image/png"
    assert att.byte_size == len(_PNG_HEADER)
    #  A fresh write lands on the filesystem
    # backend by default — `data` stays NULL (the row's ciphertext lives
    # under `object_key` instead; see the migration 0101 CHECK constraint)
    # and the ciphertext itself, read back through the store, must differ
    # from plaintext.
    assert att.storage_backend == StorageBackend.FILESYSTEM.value
    assert att.data is None
    assert att.object_key is not None
    ciphertext = get_blob_store_for_backend(StorageBackend.FILESYSTEM).get(att.object_key)
    assert ciphertext != _PNG_HEADER


@pytest.mark.asyncio
async def test_persist_message_attachments_decryptable(db):
    """Persisted attachment data can be decrypted back to the original bytes."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)
    msg = await persist_user_message(db, conv, "image message")

    raw_images = [(_PNG_HEADER, "image/webp")]
    attachments = await persist_message_attachments(db, msg, raw_images, user.id)

    att = attachments[0]
    ciphertext = get_blob_store_for_backend(StorageBackend(att.storage_backend)).get(att.object_key)
    recovered = await decrypt_attachment_data(db, ciphertext, user.id)
    assert recovered == _PNG_HEADER


@pytest.mark.asyncio
async def test_message_attachment_cascade_on_message_delete(db):
    """Deleting a message cascades to message_attachments (ON DELETE CASCADE)."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)
    msg = await persist_user_message(db, conv, "image message")

    attachments = await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)
    att_id = attachments[0].id

    # Verify the attachment exists.
    row = await db.get(MessageAttachment, att_id)
    assert row is not None

    # Delete the parent message — the FK cascade should remove the attachment.
    await db.execute(text("DELETE FROM messages WHERE id = :mid"), {"mid": msg.id})
    await db.flush()

    # Expire the session identity map so the next get() hits the DB.
    db.expire_all()
    row_after = await db.get(MessageAttachment, att_id)
    assert row_after is None


@pytest.mark.asyncio
async def test_message_attachment_cascade_on_conversation_delete(db):
    """Deleting a conversation cascades through messages to message_attachments."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)
    msg = await persist_user_message(db, conv, "image message")

    attachments = await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/jpeg")], user.id)
    att_id = attachments[0].id

    # Delete the conversation — both messages and attachments cascade.
    await db.execute(text("DELETE FROM conversations WHERE id = :cid"), {"cid": conv.id})
    await db.flush()

    db.expire_all()
    row = await db.get(MessageAttachment, att_id)
    assert row is None


# ===========================================================================
# DISPATCH: the persona's own run reads the image
# ===========================================================================


@pytest.mark.asyncio
async def test_single_persona_image_turn_reaches_the_persona_tool_loop(db):
    """One selected persona attaching a tool, its model reads images: no
    Supervisor call; the persona's tool loop — the turn's answering call
    — is sent the text (with the attachment marker) AND
    the bytes."""
    from pydantic_ai.messages import (
        BinaryContent,
        ModelMessage,
        ModelRequest,
        ModelResponse,
        TextPart,
        UserPromptPart,
    )
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from backend.agents.supervisor import Supervisor
    from backend.tests.fixtures.persona_access import attach_server

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id, modalities=["image"])
    persona = await _make_group(db, model.id, name=f"img-{uuid.uuid4().hex[:8]}")
    server = await _make_mcp_server(db)
    server.capability_manifest = {"tools": [{"name": "describe", "inputSchema": {}}]}
    await db.flush()
    await attach_server(db, persona.id, server.id, None)
    user = await _make_role_user(db)
    await grant_via_persona(db, user_id=user.id, persona_id=persona.id)
    conversation = await conversation_selecting(db, user.id, persona.id)

    seen: list[list[Any]] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for m in messages:
            if isinstance(m, ModelRequest):
                for part in m.parts:
                    if isinstance(part, UserPromptPart):
                        content = part.content
                        seen.append(content if isinstance(content, list) else [content])
        return ModelResponse(parts=[TextPart(content="a cat")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    def _no_supervisor(model_id, _db):
        raise AssertionError("no Supervisor call on the single-persona path")

    attachment = BinaryContent(data=_PNG_HEADER, media_type="image/png")
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_no_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
    ):
        result = await Supervisor().run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="Describe this image",
            db=db,
            conversation_id=conversation.id,
            attachments=[attachment],
        )

    assert result.response == "a cat"
    flat = [p for prompt in seen for p in prompt]
    assert any(isinstance(p, BinaryContent) and p.media_type == "image/png" for p in flat)
    texts = [p for p in flat if isinstance(p, str)]
    assert any("Describe this image" in t and "image(s)" in t for t in texts)


# ===========================================================================
# CAPABILITY GATE (route-level: drive _process_turn through the real gate)
# ===========================================================================
#
# These replaced two tests that re-implemented the gate logic inside the test
# body and asserted on their own local variables — they would have passed with
# chat.py's gate deleted. Now every case drives the REAL
# _process_turn with attachments, stubbing get_answering_modalities (the
# candidate personas' models) where chat.py imports it,
# and asserts on the frames the client would see. The tri-state contract
# pinned here:
#   None        -> the gate CANNOT apply (no candidate model): turn proceeds
#   []          -> the gate APPLIES and blocks (empty list is not None — this is
#                  the `is not None` vs truthiness distinction)
#   ['image']   -> image attachments pass; pdf blocks with the DOCUMENT error
#   ['image','document'] -> both pass


class _GateFakeWebSocket:
    """Records every frame sent by _process_turn."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


async def _run_gate_turn(db, modalities, attachments):
    """Drive one _process_turn with *attachments*, stubbing the modalities read.

    Patches get_answering_modalities and Supervisor WHERE CHAT IMPORTS THEM
    (backend.api.chat), so the gate branch in _process_turn runs for real.
    Uses a pre-titled conversation so no background title task is spawned.
    """
    from unittest.mock import patch

    from backend.agents.supervisor import SupervisorResult
    from backend.api import chat as chat_module
    from backend.services._conversations_persistence import create_conversation
    from backend.services.attachment_uploads import store_pending_upload

    user = await _make_role_user(db)
    # create_conversation encrypts the title (titles are per-user-encrypted
    # BYTEA); a titled conversation keeps the background title task out of
    # the turn.
    conv = await create_conversation(db, user.id, title="gate test")

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(return_value=SupervisorResult(response="ok", persona_name="g"))

    ws = _GateFakeWebSocket()
    with (
        patch(
            "backend.api.chat.get_answering_modalities",
            AsyncMock(return_value=modalities),
        ),
        patch("backend.api.chat.Supervisor", MagicMock(return_value=mock_sup)),
    ):
        await chat_module._process_turn(
            ws,
            user,
            db,
            {
                "message": "look at this",
                "conversation_id": str(conv.id),
                "attachment_ids": [
                    str(
                        (
                            await store_pending_upload(
                                user_id=user.id,
                                conversation_id=conv.id,
                                media_type=a["media_type"],
                                filename=a.get("filename"),
                                data=base64.b64decode(a["data"]),
                            )
                        ).attachment_id
                    )
                    for a in attachments
                ],
            },
        )
    return ws, user


def _png_attachment() -> dict:
    return {
        "media_type": "image/png",
        "data": base64.b64encode(_PNG_HEADER).decode(),
    }


def _pdf_attachment() -> dict:
    return {
        "media_type": "application/pdf",
        "data": base64.b64encode(b"%PDF-1.4 minimal").decode(),
    }


@pytest.mark.asyncio
async def test_capability_gate_cannot_apply_when_unconfigured(db):
    """modalities=None (no candidate model) → the gate is SKIPPED
    and the turn proceeds to a response frame."""
    ws, _user = await _run_gate_turn(db, None, [_png_attachment()])
    assert ws.frames_of_type("error") == []
    responses = ws.frames_of_type("response")
    assert responses and responses[0]["content"] == "ok"


@pytest.mark.asyncio
async def test_capability_gate_empty_modalities_blocks_image(db):
    """modalities=[] APPLIES the gate and blocks — an empty list is not None.

    This pins the `supported is not None` check in chat.py: a truthiness test
    would skip the gate for a model that declares NO modalities and let the
    attachment through.  No attachment rows may be persisted (the gate fires
    before any storage).
    """
    ws, user = await _run_gate_turn(db, [], [_png_attachment()])
    errors = ws.frames_of_type("error")
    assert len(errors) == 1
    assert errors[0]["code"] == "model_no_image_support"
    assert ws.frames_of_type("response") == []

    count = (
        await db.execute(
            text(
                "SELECT COUNT(*) FROM message_attachments ma "
                "JOIN messages m ON m.id = ma.message_id "
                "JOIN conversations c ON c.id = m.conversation_id "
                "WHERE c.user_id = :uid"
            ),
            {"uid": user.id},
        )
    ).scalar_one()
    assert count == 0


@pytest.mark.asyncio
async def test_capability_gate_allows_image_when_model_has_image_modality(db):
    """modalities=['image'] → an image attachment passes the gate → response."""
    ws, _user = await _run_gate_turn(db, ["image"], [_png_attachment()])
    assert ws.frames_of_type("error") == []
    responses = ws.frames_of_type("response")
    assert responses and responses[0]["content"] == "ok"


@pytest.mark.asyncio
async def test_capability_gate_blocks_document_without_document_modality(db):
    """modalities=['image'] + a pdf attachment → model_no_document_support."""
    ws, _user = await _run_gate_turn(db, ["image"], [_png_attachment(), _pdf_attachment()])
    errors = ws.frames_of_type("error")
    assert len(errors) == 1
    assert errors[0]["code"] == "model_no_document_support"
    assert ws.frames_of_type("response") == []


@pytest.mark.asyncio
async def test_capability_gate_allows_document_with_document_modality(db):
    """modalities=['image','document'] + a pdf attachment → response."""
    ws, _user = await _run_gate_turn(db, ["image", "document"], [_pdf_attachment()])
    assert ws.frames_of_type("error") == []
    responses = ws.frames_of_type("response")
    assert responses and responses[0]["content"] == "ok"


# ===========================================================================
# MODALITIES ADMIN CRUD + CHECK CONSTRAINT
# ===========================================================================


@pytest.mark.asyncio
async def test_create_model_with_image_modality(db):
    """POST /api/admin/providers/{id}/models with modalities=['image'] → 201 + round-trips."""
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin, db)), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={
                "model_identifier": "gpt-4o",
                "display_name": "GPT-4o",
                "modalities": ["image"],
            },
        )

    assert resp.status_code == 201
    body = resp.json()
    assert "image" in body["modalities"]


@pytest.mark.asyncio
async def test_patch_model_modalities_round_trips(db):
    """PATCH modalities=['image'] persists; PATCH modalities=[] clears."""
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id, modalities=[])

    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Set to ['image']
        resp = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"modalities": ["image"]},
        )
        assert resp.status_code == 200
        assert "image" in resp.json()["modalities"]

        # Clear back to []
        resp2 = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"modalities": []},
        )
        assert resp2.status_code == 200
        assert resp2.json()["modalities"] == []


@pytest.mark.asyncio
async def test_create_model_invalid_modality_rejected(db):
    """POST with an invalid modality value returns 422 Unprocessable Entity."""
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin, db)), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={
                "model_identifier": "bad-modal",
                "display_name": "Bad Modal",
                "modalities": ["video3d"],  # not a valid Modality value
            },
        )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_db_check_constraint_rejects_invalid_modality(db):
    """The <@ DB CHECK constraint rejects an out-of-set modality value at the DB layer."""
    from sqlalchemy.exc import DBAPIError

    await _make_role_user(db)
    provider = await _make_provider(db)

    with pytest.raises((DBAPIError, Exception)):
        await db.execute(
            text(
                "INSERT INTO llm_models "
                "(id, provider_id, model_identifier, display_name, enabled, modalities) "
                "VALUES (:id, :pid, 'x', 'X', true, ARRAY['notamodality']::text[])"
            ),
            {"id": uuid.uuid4(), "pid": provider.id},
        )
        await db.flush()
