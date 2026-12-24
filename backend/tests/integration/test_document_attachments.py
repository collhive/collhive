"""Integration tests for document attachments.

Covers:
  - modality_for_media_type: image/* → IMAGE; document MIME → DOCUMENT; unknown → None.
  - capability gate: model lacking 'document' modality → rejects document attachment.
  - filename round-trip: persist_message_attachments stores filename; API returns it.
  - supervisor routing marker: document-only turn uses generic file marker.
"""

import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import (
    ALLOWED_DOCUMENT_MEDIA_TYPES,
    ALLOWED_IMAGE_MEDIA_TYPES,
    ATTACHMENT_ROUTING_MARKER,
    IMAGE_ATTACHMENT_ROUTING_MARKER,
)
from backend.conversations.attachments import (
    modality_for_media_type,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    Modality,
    StorageBackend,
)
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.services._conversations_crypto import decrypt_attachment_data
from backend.services._conversations_persistence import (
    persist_message_attachments,
    persist_user_message,
)
from backend.storage import get_blob_store_for_backend
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import patch_selection
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# Minimal PDF header bytes
_PDF_HEADER = b"%PDF-1.4\n"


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
# DB helpers
# ---------------------------------------------------------------------------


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


async def _make_conversation(db: AsyncSession, user_id: uuid.UUID) -> Conversation:
    conv = Conversation(user_id=user_id)
    db.add(conv)
    await db.flush()
    return conv


# ===========================================================================
# modality_for_media_type
# ===========================================================================


def test_modality_for_media_type_images():
    """All allowed image types → Modality.IMAGE."""
    for mt in ALLOWED_IMAGE_MEDIA_TYPES:
        assert modality_for_media_type(mt) == Modality.IMAGE, f"Expected IMAGE for {mt}"


def test_modality_for_media_type_documents():
    """All allowed document types → Modality.DOCUMENT."""
    for mt in ALLOWED_DOCUMENT_MEDIA_TYPES:
        assert modality_for_media_type(mt) == Modality.DOCUMENT, f"Expected DOCUMENT for {mt}"


def test_modality_for_media_type_unknown():
    """Unsupported types → None."""
    assert modality_for_media_type("video/mp4") is None
    assert modality_for_media_type("audio/mpeg") is None
    assert modality_for_media_type("application/octet-stream") is None


# ===========================================================================
# Persistence — filename round-trip
# ===========================================================================


@pytest.mark.asyncio
async def test_persist_document_with_filename(db):
    """Persisting a document with a filename stores the filename in the DB."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)
    msg = await persist_user_message(db, conv, "read this doc")

    raw_files: list[tuple[bytes, str, str | None]] = [(_PDF_HEADER, "application/pdf", "q4.pdf")]
    attachments = await persist_message_attachments(db, msg, raw_files, user.id)

    assert len(attachments) == 1
    att = attachments[0]
    assert att.media_type == "application/pdf"
    assert att.filename == "q4.pdf"
    assert att.byte_size == len(_PDF_HEADER)


@pytest.mark.asyncio
async def test_persist_image_without_filename(db):
    """Persisting an image (old 2-tuple style) stores NULL for filename."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)
    msg = await persist_user_message(db, conv, "image msg")

    raw_files = [(b"\x89PNG\r\n\x1a\n", "image/png")]
    attachments = await persist_message_attachments(db, msg, raw_files, user.id)

    assert len(attachments) == 1
    att = attachments[0]
    assert att.media_type == "image/png"
    assert att.filename is None


@pytest.mark.asyncio
async def test_persist_document_decryptable(db):
    """A persisted document can be decrypted back to the original bytes."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)
    msg = await persist_user_message(db, conv, "doc msg")

    raw_files = [(_PDF_HEADER, "application/pdf", "report.pdf")]
    attachments = await persist_message_attachments(db, msg, raw_files, user.id)

    att = attachments[0]
    #  A fresh write lands on the filesystem
    # backend by default — read the ciphertext back through the store
    # rather than assuming it's in `att.data` (NULL for a non-postgres
    # row; see the migration 0101 CHECK constraint).
    ciphertext = get_blob_store_for_backend(StorageBackend(att.storage_backend)).get(att.object_key)
    recovered = await decrypt_attachment_data(db, ciphertext, user.id)
    assert recovered == _PDF_HEADER


# ===========================================================================
# Capability gate — document modality check
# ===========================================================================


@pytest.mark.asyncio
async def test_capability_gate_blocks_document_when_model_lacks_document_modality(db):
    """Document attachment + model without 'document' modality → gate blocks.

    Directly mirrors the chat.py gate logic.
    """
    from backend.db.models.platform import SystemConfig
    from backend.db.models.providers import LlmModel, LlmProvider

    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:pid, pgp_sym_encrypt(:key, :master))"
        ),
        {"pid": provider.id, "key": "sk-test", "master": "dev-pgcrypto-key-change-in-prod"},
    )

    # Model with no modalities (no image, no document)
    model = LlmModel(
        provider_id=provider.id,
        model_identifier="no-modal-model",
        display_name="No Modal",
        modalities=[],
    )
    db.add(model)
    await db.flush()

    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1)
        db.add(config)
    await db.flush()
    await set_system_models(db, "supervisor", model.id)

    answering_model_row = await db.get(LlmModel, model.id)
    assert answering_model_row is not None

    supported = answering_model_row.modalities or []

    # Simulate the gate loop from chat.py
    blocked = False
    for mt in ["application/pdf"]:
        required = modality_for_media_type(mt)
        if required is not None and required not in supported:
            blocked = True

    assert blocked, "Gate should block: model has no document modality"


@pytest.mark.asyncio
async def test_capability_gate_allows_document_when_model_has_document_modality(db):
    """Document attachment + model with 'document' modality → gate does NOT block."""
    from backend.db.models.platform import SystemConfig
    from backend.db.models.providers import LlmModel, LlmProvider

    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:pid, pgp_sym_encrypt(:key, :master))"
        ),
        {"pid": provider.id, "key": "sk-test", "master": "dev-pgcrypto-key-change-in-prod"},
    )

    model = LlmModel(
        provider_id=provider.id,
        model_identifier="doc-model",
        display_name="Doc Model",
        modalities=["document"],
    )
    db.add(model)
    await db.flush()

    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1)
        db.add(config)
    await db.flush()
    await set_system_models(db, "supervisor", model.id)

    answering_model_row = await db.get(LlmModel, model.id)
    assert answering_model_row is not None

    supported = answering_model_row.modalities or []

    blocked = False
    for mt in ["application/pdf"]:
        required = modality_for_media_type(mt)
        if required is not None and required not in supported:
            blocked = True

    assert not blocked, "Gate should NOT block: model has document modality"


# ===========================================================================
# The attachment marker the persona's run reads (the pre- routing marker)
# ===========================================================================


@pytest.mark.asyncio
async def test_document_attachment_uses_generic_routing_marker():
    """Supervisor.run with a document attachment uses ATTACHMENT_ROUTING_MARKER (generic)."""
    from pydantic_ai.messages import BinaryContent

    from backend.agents.groups.base import SubagentRunResult
    from backend.agents.supervisor import Supervisor

    supervisor = Supervisor()

    fake_group = MagicMock()
    fake_group.id = uuid.uuid4()
    fake_group.name = "docs-group"
    fake_group.enabled = True
    fake_group.description = None
    fake_group.icon_url = None
    fake_group.owner_user_id = None
    # Read by the Supervisor's effective tool-call limits.
    fake_group.tool_call_hard_limit = 10
    fake_group.tool_call_soft_limit = None
    fake_group.tool_failure_retry_limit = 10

    captured: list[str] = []

    class _FakeSubagent:
        """The single selected persona's own run (no routing
        call) — records the message it is handed."""

        def __init__(self, persona_id, skill_id, detail_level=None):
            pass

        async def run(self, **kwargs):
            captured.append(kwargs["message"])
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=kwargs["sequence"],
                direct_answer="I read the document.",
            )

    config_mock = MagicMock()
    config_mock.supervisor_model_id = uuid.uuid4()
    config_mock.supervisor_backup_model_id = None

    db_mock = AsyncMock()
    db_mock.get = AsyncMock(return_value=config_mock)
    result_mock = MagicMock()
    result_mock.scalars.return_value.all.return_value = [fake_group]
    db_mock.execute = AsyncMock(return_value=result_mock)

    attachment = BinaryContent(data=_PDF_HEADER, media_type="application/pdf")

    with (
        patch("backend.agents.supervisor.resolve_model", new=AsyncMock(return_value=MagicMock())),
        patch("backend.agents.supervisor.PersonaSubagent", _FakeSubagent),
        patch("backend.agents.supervisor.write_trace_event"),
        patch(
            "backend.agents.supervisor.resolve_effective_policy", new=AsyncMock(return_value=None)
        ),
        patch_selection(fake_group),
    ):
        result = await supervisor.run(
            user_id=uuid.uuid4(),
            audit_event_id=uuid.uuid4(),
            sequence=0,
            conversation_id=uuid.uuid4(),
            message="read this pdf",
            db=db_mock,
            attachments=[attachment],
        )

    assert len(captured) == 1
    routing_msg = captured[0]

    # Generic file marker should be present (not the image-specific one)
    assert ATTACHMENT_ROUTING_MARKER.format(1) in routing_msg, (
        f"Expected generic file marker in routing message, got: {routing_msg!r}"
    )
    # The image-specific marker should NOT be present
    assert IMAGE_ATTACHMENT_ROUTING_MARKER.format(1) not in routing_msg, (
        f"Image marker should NOT be present for document-only turn, got: {routing_msg!r}"
    )

    assert result.response == "I read the document."


@pytest.mark.asyncio
async def test_image_only_attachment_still_uses_image_routing_marker():
    """Supervisor.run with image-only attachments still uses IMAGE_ATTACHMENT_ROUTING_MARKER."""
    from pydantic_ai.messages import BinaryContent

    from backend.agents.groups.base import SubagentRunResult
    from backend.agents.supervisor import Supervisor

    supervisor = Supervisor()

    fake_group = MagicMock()
    fake_group.id = uuid.uuid4()
    fake_group.name = "vision-group"
    fake_group.enabled = True
    fake_group.description = None
    fake_group.icon_url = None
    fake_group.owner_user_id = None
    # Read by the Supervisor's effective tool-call limits.
    fake_group.tool_call_hard_limit = 10
    fake_group.tool_call_soft_limit = None
    fake_group.tool_failure_retry_limit = 10

    captured: list[str] = []

    class _FakeSubagent:
        """The single selected persona's own run (no routing
        call) — records the message it is handed."""

        def __init__(self, persona_id, skill_id, detail_level=None):
            pass

        async def run(self, **kwargs):
            captured.append(kwargs["message"])
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=kwargs["sequence"],
                direct_answer="I see the image.",
            )

    config_mock = MagicMock()
    config_mock.supervisor_model_id = uuid.uuid4()
    config_mock.supervisor_backup_model_id = None

    db_mock = AsyncMock()
    db_mock.get = AsyncMock(return_value=config_mock)
    result_mock = MagicMock()
    result_mock.scalars.return_value.all.return_value = [fake_group]
    db_mock.execute = AsyncMock(return_value=result_mock)

    attachment = BinaryContent(data=b"\x89PNG\r\n\x1a\n", media_type="image/png")

    with (
        patch("backend.agents.supervisor.resolve_model", new=AsyncMock(return_value=MagicMock())),
        patch("backend.agents.supervisor.PersonaSubagent", _FakeSubagent),
        patch("backend.agents.supervisor.write_trace_event"),
        patch(
            "backend.agents.supervisor.resolve_effective_policy", new=AsyncMock(return_value=None)
        ),
        patch_selection(fake_group),
    ):
        await supervisor.run(
            user_id=uuid.uuid4(),
            audit_event_id=uuid.uuid4(),
            sequence=0,
            conversation_id=uuid.uuid4(),
            message="describe this image",
            db=db_mock,
            attachments=[attachment],
        )

    assert len(captured) == 1
    routing_msg = captured[0]

    # Image-specific marker should be present for image-only turns
    assert IMAGE_ATTACHMENT_ROUTING_MARKER.format(1) in routing_msg, (
        f"Expected image marker for image-only turn, got: {routing_msg!r}"
    )
