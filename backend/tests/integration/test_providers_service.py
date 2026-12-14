"""Integration tests for the LLM Providers SERVICE layer.

Proves the extraction in ``backend/services/providers.py`` is directly
callable and HTTP-agnostic. Mirrors ``test_llm_models_service.py``'s
structure/fixture patterns exactly.

  1. list_providers() / get_provider() return rows; unknown id raises
     NotFoundError.
  2. create_provider() persists the provider AND a pgcrypto-encrypted
     ``llm_provider_credentials`` row (ciphertext round-trips under
     ``credential_key()`` and is not the plaintext) AND writes a
     CONFIG_FIX_APPLIED audit row. The raw key never appears in the audit
     payload.
  3. update_provider() persists a partial patch + audit row; unknown id
     raises NotFoundError.
  4. rotate_provider_key() re-encrypts under the new key and stamps
     ``rotated_at`` + audit row; the payload carries no key material.
  5. enable_provider()/disable_provider() flip ``enabled`` + audit row.
  6. delete_provider() removes provider + models + credential and writes a
     PROVIDER_DELETED audit row; a referenced provider raises ConflictError
     with a structured ProviderDeleteBlockers ``detail``.
  7. clear_model_cache() fires for every mutating function except
     create_provider — patched where imported
     (``backend.services.providers.clear_model_cache``), pinning the
     registry invalidation invariant at the service seam. (The end-to-end
     behavioural pin — resolve raises after a disable endpoint — stays in
     ``test_model_cache.py``.)
  8. Direct service tests for ``backend/services/credentials.py``:
     rekey_credentials() without PGCRYPTO_KEY_NEW raises
     ValidationError(status_code=400) and touches nothing;
     rotate_oauth_tokens() deletes all oauth_tokens + audit row. (The full
     rekey matrix stays in ``test_admin_credentials.py``, which now runs
     through this service via the REST adapter.)

The existing HTTP-level tests (test_admin_crud.py, test_providers_delete.py,
test_admin_credentials.py, test_model_cache.py) stay green, proving the REST
handlers still produce identical responses as thin wrappers over this layer.

Audit-row tests use a COMMITTED session (``session_factory``), not the
per-test rolled-back ``db`` fixture — ``write_admin_action`` is
fire-and-forget (``asyncio.create_task``) and opens its own DB session, so
the actor/provider it references via FK must already be committed and
visible to that other session. Mirrors ``test_llm_models_service.py``.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    ProviderKind,
)
from backend.db.models.configuration import McpServer, Skill
from backend.db.models.credentials import LlmProviderCredential, OauthToken
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.providers.canonical_models import lookup_canonical_models
from backend.providers.registry import default_base_url
from backend.schemas.providers import ProviderCreate, ProviderPatch, ProviderRotateKey
from backend.services.credential_crypto import credential_key, encrypt_value
from backend.services.credentials import rekey_credentials, rotate_oauth_tokens
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.providers import (
    create_provider,
    delete_provider,
    disable_provider,
    enable_provider,
    get_provider,
    list_provider_summaries,
    list_providers,
    rotate_provider_key,
    update_provider,
)
from backend.tests.fixtures.model_lists import set_skill_models
from backend.tests.fixtures.persona_access import (
    make_home_persona,
    make_persona,
    own_skill,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
# ---------------------------------------------------------------------------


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
# Session factory for committed reads/writes (audit-row tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _drain_admin_action_tasks(before):
    """Await the fire-and-forget write_admin_action task(s) spawned since *before*."""
    await asyncio.gather(*(asyncio.all_tasks() - before))


async def _make_committed_admin_actor(session_factory: async_sessionmaker):
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return make_actor(user, is_admin=None)


async def _make_provider(db: AsyncSession, **kwargs) -> LlmProvider:
    provider = LlmProvider(
        kind=kwargs.pop("kind", "openai_compatible"),
        name=kwargs.pop("name", f"provider-{uuid.uuid4()}"),
        base_url=kwargs.pop("base_url", "https://example.com"),
        **kwargs,
    )
    db.add(provider)
    await db.flush()
    return provider


async def _make_committed_provider(
    session_factory: async_sessionmaker,
    *,
    with_key: str | None = None,
    kind: str = "openai_compatible",
) -> LlmProvider:
    async with session_factory() as s:
        provider = LlmProvider(
            kind=kind,
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.flush()
        if with_key is not None:
            s.add(
                LlmProviderCredential(
                    provider_id=provider.id, api_key=await encrypt_value(s, with_key)
                )
            )
        await s.commit()
        await s.refresh(provider)
        return provider


async def _decrypt_stored_key(s: AsyncSession, provider_id: uuid.UUID) -> str | None:
    result = await s.execute(
        select(
            func.pgp_sym_decrypt(LlmProviderCredential.api_key, credential_key()).label("key")
        ).where(LlmProviderCredential.provider_id == provider_id)
    )
    row = result.one_or_none()
    return None if row is None else row.key


async def _get_audit_row(s: AsyncSession, actor_id, action_type) -> AdminAction | None:
    result = await s.execute(
        select(AdminAction).where(
            AdminAction.admin_user_id == actor_id,
            AdminAction.action_type == action_type.value,
        )
    )
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# 1. list_providers() / list_provider_summaries() / get_provider()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_providers_returns_all(db):
    provider_a = await _make_provider(db)
    provider_b = await _make_provider(db)

    results = await list_providers()
    ids = {r.id for r in results}
    assert provider_a.id in ids
    assert provider_b.id in ids

    summary_ids = {r.id for r in await list_provider_summaries()}
    assert provider_a.id in summary_ids
    assert provider_b.id in summary_ids


@pytest.mark.asyncio
async def test_get_provider_returns_row(db):
    provider = await _make_provider(db, org_id="org-42")

    result = await get_provider(provider.id)
    assert result.id == provider.id
    assert result.org_id == "org-42"
    assert result.base_url == "https://example.com"


@pytest.mark.asyncio
async def test_get_provider_unknown_id_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await get_provider(uuid.uuid4())


# ---------------------------------------------------------------------------
# 2. create_provider()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_provider_persists_row_encrypted_key_and_audit(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    name = f"svc-created-{uuid.uuid4()}"  # non-canonical → no auto-seeded models
    body = ProviderCreate(
        kind="openai_compatible",
        name=name,
        base_url="https://svc.example.com",
        api_key="sk-secret-123",
    )

    before = asyncio.all_tasks()
    result = await create_provider(actor, body)
    await _drain_admin_action_tasks(before)

    assert result.name == name
    assert result.enabled is True

    async with session_factory() as s:
        persisted = await s.get(LlmProvider, result.id)
        assert persisted is not None
        assert persisted.kind == "openai_compatible"

        # Credential row exists, is ciphertext (not the plaintext), and
        # round-trips under the current key.
        cred = await s.get(LlmProviderCredential, result.id)
        assert cred is not None
        assert cred.api_key != b"sk-secret-123"
        assert await _decrypt_stored_key(s, result.id) == "sk-secret-123"

        audit_row = await _get_audit_row(s, actor.id, AdminActionType.CONFIG_FIX_APPLIED)
        assert audit_row is not None, "expected a CONFIG_FIX_APPLIED audit row"
        assert audit_row.confirmed_payload["id"] == str(result.id)
        assert audit_row.confirmed_payload["auto_seeded_models"] == 0
        assert audit_row.confirmed_payload["kind"] == "openai_compatible"
        # The raw key must never reach the audit payload.
        assert "sk-secret-123" not in str(audit_row.confirmed_payload)
        assert audit_row.tables_written == ["llm_providers", "llm_provider_credentials"]


@pytest.mark.parametrize("base_url", [None, "", "  "])
@pytest.mark.asyncio
async def test_create_provider_blank_base_url_takes_the_kinds_sdk_default(
    session_factory, base_url
):
    """A kind with an SDK default stores it when no Base URL is
    sent; the kind, not the name, decides (a name with no vendor in it)."""
    actor = await _make_committed_admin_actor(session_factory)
    result = await create_provider(
        actor,
        ProviderCreate(
            kind="mistral", name=f"svc-default-{uuid.uuid4()}", base_url=base_url, api_key="k"
        ),
    )
    assert result.kind == "mistral"
    assert result.base_url == default_base_url(ProviderKind.MISTRAL)
    assert result.discovery_url_default == f"{result.base_url}/v1/models"


@pytest.mark.asyncio
async def test_create_provider_auto_seeds_canonical_models(session_factory):
    """A canonical KIND (openai) seeds its canonical models, whatever the
    provider is called (keyed on kind, not name).

    The expected count/identifiers are asserted from lookup_canonical_models
    itself rather than hardcoded, so this test tracks the canonical table.
    """
    canonical = lookup_canonical_models(ProviderKind.OPENAI)
    assert canonical, "precondition: openai must be a canonical kind"

    actor = await _make_committed_admin_actor(session_factory)
    body = ProviderCreate(
        kind="openai",
        name=f"svc-canonical-{uuid.uuid4()}",
        base_url="https://api.openai.com",
        api_key="sk-canonical-test",
    )

    before = asyncio.all_tasks()
    result = await create_provider(actor, body)
    await _drain_admin_action_tasks(before)

    try:
        async with session_factory() as s:
            seeded = (
                (await s.execute(select(LlmModel).where(LlmModel.provider_id == result.id)))
                .scalars()
                .all()
            )
            assert len(seeded) == len(canonical)
            assert {m.model_identifier for m in seeded} == {cm.model_identifier for cm in canonical}
            assert all(m.enabled for m in seeded)

            audit_row = await _get_audit_row(s, actor.id, AdminActionType.CONFIG_FIX_APPLIED)
            assert audit_row is not None
            assert audit_row.confirmed_payload["auto_seeded_models"] == len(canonical)
            assert audit_row.tables_written == [
                "llm_providers",
                "llm_provider_credentials",
                "llm_models",
            ]
    finally:
        # This row is COMMITTED — clean it up.
        before = asyncio.all_tasks()
        await delete_provider(actor, result.id)
        await _drain_admin_action_tasks(before)


@pytest.mark.parametrize(
    ("name", "kind", "expected_kind"),
    [
        # A provider NAMED "openai" on OpenRouter must
        # not get unprefixed OpenAI ids, which OpenRouter cannot build.
        ("openai", "openrouter", None),
        ("google", "openai_compatible", None),
        # And the converse: the label does not matter for a canonical kind.
        ("Anthropic (prod)", "anthropic", ProviderKind.ANTHROPIC),
        ("my gemini", "google", ProviderKind.GOOGLE),
    ],
)
@pytest.mark.asyncio
async def test_create_provider_seeds_by_kind_never_by_name(
    session_factory, name, kind, expected_kind
):
    expected = lookup_canonical_models(expected_kind) if expected_kind else []
    if expected_kind:
        assert expected, "precondition: a canonical kind"
    actor = await _make_committed_admin_actor(session_factory)
    result = await create_provider(
        actor,
        ProviderCreate(kind=kind, name=name, base_url="https://seed.example/v1", api_key="k"),
    )
    try:
        async with session_factory() as s:
            seeded = (
                (await s.execute(select(LlmModel).where(LlmModel.provider_id == result.id)))
                .scalars()
                .all()
            )
        assert {m.model_identifier for m in seeded} == {cm.model_identifier for cm in expected}
    finally:
        before = asyncio.all_tasks()
        await delete_provider(actor, result.id)
        await _drain_admin_action_tasks(before)


# ---------------------------------------------------------------------------
# 3. update_provider()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_provider_persists_patch_and_audit(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory)

    before = asyncio.all_tasks()
    result = await update_provider(actor, provider.id, ProviderPatch(org_id="patched-org"))
    await _drain_admin_action_tasks(before)

    assert result.org_id == "patched-org"

    async with session_factory() as s:
        persisted = await s.get(LlmProvider, provider.id)
        assert persisted.org_id == "patched-org"
        audit_row = await _get_audit_row(s, actor.id, AdminActionType.CONFIG_FIX_APPLIED)
        assert audit_row is not None
        assert audit_row.confirmed_payload == {"id": str(provider.id), "org_id": "patched-org"}


@pytest.mark.asyncio
async def test_update_provider_unknown_id_raises_not_found_error(db):
    actor = make_actor(
        User(
            id=uuid.uuid4(),
            email="x@test.local",
            display_name="X",
            sso_subject="sub-x",
            role="admin",
        )
    )
    with pytest.raises(NotFoundError):
        await update_provider(actor, uuid.uuid4(), ProviderPatch(org_id="nope"))


@pytest.mark.asyncio
async def test_update_provider_null_clears_nullable_fields(session_factory):
    """A field SENT as null is applied — org_id and
    model_discovery_url are stored NULL (exclude_none used to drop them)."""
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory)
    await update_provider(
        actor,
        provider.id,
        ProviderPatch(org_id="org-1", model_discovery_url="https://disc.example/models"),
    )

    before = asyncio.all_tasks()
    result = await update_provider(
        actor, provider.id, ProviderPatch(org_id=None, model_discovery_url=None)
    )
    await _drain_admin_action_tasks(before)

    assert result.org_id is None
    assert result.model_discovery_url is None
    async with session_factory() as s:
        persisted = await s.get(LlmProvider, provider.id)
        assert persisted.org_id is None
        assert persisted.model_discovery_url is None


@pytest.mark.asyncio
async def test_update_provider_blank_optional_text_is_stored_null(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory)
    await update_provider(actor, provider.id, ProviderPatch(org_id="org-1"))

    result = await update_provider(actor, provider.id, ProviderPatch(org_id="   "))
    assert result.org_id is None


@pytest.mark.asyncio
async def test_update_provider_unset_field_is_not_applied(session_factory):
    """A Name-only patch leaves org_id / model_discovery_url untouched — an
    UNSET field is never applied (no accidental clearing)."""
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory)
    await update_provider(
        actor,
        provider.id,
        ProviderPatch(org_id="org-keep", model_discovery_url="https://keep.example/models"),
    )
    new_name = f"renamed-{uuid.uuid4()}"

    result = await update_provider(actor, provider.id, ProviderPatch(name=f"  {new_name}  "))

    assert result.name == new_name  # trimmed, like the admin UI sends it
    assert result.org_id == "org-keep"
    assert result.model_discovery_url == "https://keep.example/models"
    async with session_factory() as s:
        persisted = await s.get(LlmProvider, provider.id)
        assert persisted.name == new_name
        assert persisted.org_id == "org-keep"
        assert persisted.base_url == "https://example.com"


@pytest.mark.parametrize("patch", [{"name": None}, {"name": ""}, {"name": "   "}])
@pytest.mark.asyncio
async def test_update_provider_refuses_blank_name(session_factory, patch):
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory)

    with pytest.raises(ValidationError) as exc_info:
        await update_provider(actor, provider.id, ProviderPatch(**patch, org_id="should-not-land"))
    assert str(exc_info.value) == "name must not be blank"
    assert exc_info.value.status_code == 422

    async with session_factory() as s:
        persisted = await s.get(LlmProvider, provider.id)
        assert persisted.name == provider.name
        assert persisted.org_id is None


@pytest.mark.parametrize("kind", ["openai_compatible", "ollama", "vllm", "litellm", "huggingface"])
@pytest.mark.parametrize("base_url", [None, "", "   "])
@pytest.mark.asyncio
async def test_update_provider_blank_base_url_on_a_kind_without_default_is_422(
    session_factory, kind, base_url
):
    """A kind whose SDK has no default Base URL refuses a blank
    one, naming the kind; nothing is written."""
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, kind=kind)

    with pytest.raises(ValidationError) as exc_info:
        await update_provider(
            actor, provider.id, ProviderPatch(base_url=base_url, org_id="should-not-land")
        )
    assert str(exc_info.value).startswith(f"base_url is required for kind {kind!r}: ")
    assert exc_info.value.status_code == 422

    async with session_factory() as s:
        persisted = await s.get(LlmProvider, provider.id)
        assert persisted.base_url == provider.base_url
        assert persisted.org_id is None


@pytest.mark.asyncio
async def test_update_provider_blank_base_url_takes_the_kinds_sdk_default(session_factory):
    """A blank Base URL on a kind with an SDK default stores
    that default."""
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, kind="anthropic")

    result = await update_provider(actor, provider.id, ProviderPatch(base_url="  "))

    assert result.base_url == default_base_url(ProviderKind.ANTHROPIC)
    assert result.base_url  # an SDK default exists for anthropic


@pytest.mark.asyncio
async def test_update_provider_kind_change_without_base_url_to_a_required_kind_keeps_url(
    session_factory,
):
    """Switching to a kind with no default keeps the stored, non-blank URL."""
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, kind="anthropic")

    result = await update_provider(actor, provider.id, ProviderPatch(kind="ollama"))

    assert result.kind == "ollama"
    assert result.base_url == provider.base_url


@pytest.mark.asyncio
async def test_update_provider_null_kind_is_422(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, kind="anthropic")

    with pytest.raises(ValidationError) as exc_info:
        await update_provider(actor, provider.id, ProviderPatch(kind=None))
    assert str(exc_info.value) == "kind must not be null"
    async with session_factory() as s:
        assert (await s.get(LlmProvider, provider.id)).kind == "anthropic"


@pytest.mark.asyncio
async def test_update_provider_duplicate_name_raises_conflict(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    taken = await _make_committed_provider(session_factory)
    provider = await _make_committed_provider(session_factory)

    with pytest.raises(ConflictError) as exc_info:
        await update_provider(
            actor, provider.id, ProviderPatch(name=taken.name, org_id="should-not-land")
        )
    assert str(exc_info.value) == f"A provider named {taken.name!r} already exists."

    async with session_factory() as s:
        persisted = await s.get(LlmProvider, provider.id)
        assert persisted.name == provider.name
        assert persisted.org_id is None


@pytest.mark.asyncio
async def test_create_provider_duplicate_name_raises_conflict(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    taken = await _make_committed_provider(session_factory)

    with pytest.raises(ConflictError) as exc_info:
        await create_provider(
            actor,
            ProviderCreate(
                kind="openai_compatible",
                name=taken.name,
                base_url="https://dup.example",
                api_key="k",
            ),
        )
    assert str(exc_info.value) == f"A provider named {taken.name!r} already exists."

    async with session_factory() as s:
        count = await s.scalar(
            select(func.count()).select_from(LlmProvider).where(LlmProvider.name == taken.name)
        )
        assert count == 1


async def _make_committed_named_provider(session_factory, name: str, **kwargs) -> LlmProvider:
    async with session_factory() as s:
        provider = LlmProvider(
            name=name, base_url="https://example.com", **{"kind": "openai_compatible", **kwargs}
        )
        s.add(provider)
        await s.commit()
        await s.refresh(provider)
        return provider


async def _delete_committed_provider(session_factory, provider_id) -> None:
    async with session_factory() as s:
        row = await s.get(LlmProvider, provider_id)
        if row is not None:
            await s.delete(row)
            await s.commit()


@pytest.mark.parametrize(
    ("old", "kind", "new"),
    [
        ("anthropic", "anthropic", "Anthropic (prod)"),
        ("Gemini", "google", "Gemini prod"),
        ("OpenAI", "openai_compatible", "anthropic"),
    ],
)
@pytest.mark.asyncio
async def test_update_provider_rename_never_changes_the_kind(session_factory, old, kind, new):
    """The name is a free label —
    any rename goes through and the kind, which picks the SDK, is untouched."""
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_named_provider(session_factory, old, kind=kind)
    try:
        result = await update_provider(actor, provider.id, ProviderPatch(name=new))
        assert (result.name, result.kind) == (new, kind)
        async with session_factory() as s:
            persisted = await s.get(LlmProvider, provider.id)
            assert (persisted.name, persisted.kind) == (new, kind)
    finally:
        await _delete_committed_provider(session_factory, provider.id)


@pytest.mark.asyncio
async def test_update_provider_kind_change_is_stored_audited_and_clears_the_cache(
    session_factory,
):
    """Changing the kind is allowed; the models are rebuilt with
    the new kind's SDK on their next call (the model cache is cleared)."""
    from backend.providers import registry

    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, kind="openai_compatible")
    sentinel = uuid.uuid4()
    registry._model_cache[sentinel] = (object(), 0.0)

    before = asyncio.all_tasks()
    result = await update_provider(actor, provider.id, ProviderPatch(kind="groq"))
    await _drain_admin_action_tasks(before)

    assert result.kind == "groq"
    assert sentinel not in registry._model_cache
    async with session_factory() as s:
        assert (await s.get(LlmProvider, provider.id)).kind == "groq"
        audit_row = await _get_audit_row(s, actor.id, AdminActionType.CONFIG_FIX_APPLIED)
        assert audit_row.confirmed_payload == {"id": str(provider.id), "kind": "groq"}


@pytest.mark.asyncio
async def test_create_provider_trims_text_fields(session_factory):
    """Create normalises like update — name/base_url/
    org_id trimmed, a blank org_id/model_discovery_url stored NULL."""
    actor = await _make_committed_admin_actor(session_factory)
    name = f"svc-trim-{uuid.uuid4()}"
    result = await create_provider(
        actor,
        ProviderCreate(
            kind="openai_compatible",
            name=f"  {name}  ",
            base_url=" https://trim.example/v1 ",
            org_id="  org-7 ",
            model_discovery_url="   ",
            api_key="k",
        ),
    )
    assert (result.name, result.base_url, result.org_id, result.model_discovery_url) == (
        name,
        "https://trim.example/v1",
        "org-7",
        None,
    )
    async with session_factory() as s:
        persisted = await s.get(LlmProvider, result.id)
        assert persisted.name == name
        assert persisted.base_url == "https://trim.example/v1"
        assert persisted.org_id == "org-7"
        assert persisted.model_discovery_url is None

    blank_org = await create_provider(
        actor,
        ProviderCreate(
            kind="openai_compatible",
            name=f"svc-blank-org-{uuid.uuid4()}",
            base_url="https://x.example",
            org_id=" ",
            api_key="k",
        ),
    )
    assert blank_org.org_id is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "   "}, "name must not be blank"),
        (
            {"base_url": ""},
            "base_url is required for kind 'openai_compatible': "
            "OpenAI-compatible (generic) has no default Base URL",
        ),
        (
            {"base_url": None, "kind": "ollama"},
            "base_url is required for kind 'ollama': Ollama has no default Base URL",
        ),
    ],
)
@pytest.mark.asyncio
async def test_create_provider_refuses_blank_required_field(session_factory, overrides, message):
    actor = await _make_committed_admin_actor(session_factory)
    marker = f"svc-blank-{uuid.uuid4()}"
    fields = {
        "name": marker,
        "kind": "openai_compatible",
        "base_url": "https://x.example",
        "api_key": "k",
        "org_id": marker,
    }
    with pytest.raises(ValidationError) as exc_info:
        await create_provider(actor, ProviderCreate(**{**fields, **overrides}))
    assert str(exc_info.value) == message
    async with session_factory() as s:
        count = await s.scalar(
            select(func.count()).select_from(LlmProvider).where(LlmProvider.org_id == marker)
        )
        assert count == 0


# ---------------------------------------------------------------------------
# 4. rotate_provider_key()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rotate_provider_key_reencrypts_and_audits(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, with_key="old-key")

    before = asyncio.all_tasks()
    await rotate_provider_key(actor, provider.id, ProviderRotateKey(api_key="new-key-456"))
    await _drain_admin_action_tasks(before)

    async with session_factory() as s:
        assert await _decrypt_stored_key(s, provider.id) == "new-key-456"
        cred = await s.get(LlmProviderCredential, provider.id)
        assert cred.rotated_at is not None
        audit_row = await _get_audit_row(s, actor.id, AdminActionType.CONFIG_FIX_APPLIED)
        assert audit_row is not None
        assert audit_row.confirmed_payload == {
            "provider_id": str(provider.id),
            "action": "rotate_key",
        }
        assert "new-key-456" not in str(audit_row.confirmed_payload)
        assert audit_row.tables_written == ["llm_provider_credentials"]


# ---------------------------------------------------------------------------
# 5. enable_provider() / disable_provider()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enable_disable_provider_flip_flag_and_audit(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory)

    before = asyncio.all_tasks()
    result = await disable_provider(actor, provider.id)
    await _drain_admin_action_tasks(before)
    assert result.enabled is False

    before = asyncio.all_tasks()
    result = await enable_provider(actor, provider.id)
    await _drain_admin_action_tasks(before)
    assert result.enabled is True

    async with session_factory() as s:
        persisted = await s.get(LlmProvider, provider.id)
        assert persisted.enabled is True
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == actor.id)))
            .scalars()
            .all()
        )
        payloads = [r.confirmed_payload for r in rows]
        assert {"provider_id": str(provider.id), "enabled": False} in payloads
        assert {"provider_id": str(provider.id), "enabled": True} in payloads


# ---------------------------------------------------------------------------
# 6. delete_provider()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_provider_removes_rows_and_audits(session_factory):
    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, with_key="doomed-key")
    async with session_factory() as s:
        s.add(
            LlmModel(
                provider_id=provider.id,
                model_identifier=f"model-{uuid.uuid4()}",
                display_name="Doomed Model",
            )
        )
        await s.commit()

    before = asyncio.all_tasks()
    await delete_provider(actor, provider.id)
    await _drain_admin_action_tasks(before)

    async with session_factory() as s:
        assert await s.get(LlmProvider, provider.id) is None
        assert await s.get(LlmProviderCredential, provider.id) is None
        models = (
            (await s.execute(select(LlmModel).where(LlmModel.provider_id == provider.id)))
            .scalars()
            .all()
        )
        assert models == []
        audit_row = await _get_audit_row(s, actor.id, AdminActionType.PROVIDER_DELETED)
        assert audit_row is not None
        assert audit_row.confirmed_payload["provider_id"] == str(provider.id)
        assert audit_row.confirmed_payload["name"] == provider.name
        assert audit_row.tables_written == [
            "llm_providers",
            "llm_models",
            "llm_provider_credentials",
        ]


@pytest.mark.asyncio
async def test_delete_provider_referenced_raises_conflict_with_blockers(db):
    actor = make_actor(
        User(
            id=uuid.uuid4(),
            email="y@test.local",
            display_name="Y",
            sso_subject="sub-y",
            role="admin",
        )
    )
    provider = await _make_provider(db)
    model = LlmModel(
        provider_id=provider.id,
        model_identifier=f"model-{uuid.uuid4()}",
        display_name="Referenced Model",
    )
    db.add(model)
    await db.flush()
    persona = await make_persona(db, model_id=model.id, name=f"Blocking {uuid.uuid4().hex[:6]}")

    with pytest.raises(ConflictError) as excinfo:
        await delete_provider(actor, provider.id)

    detail = excinfo.value.detail
    assert detail is not None
    # The persona running on the provider's model blocks.
    assert detail["persona_assignments"] == [
        {"id": str(persona.id), "name": persona.name, "via_chain": None}
    ]
    assert detail["audit_history"] is False
    # Nothing deleted.
    assert await db.get(LlmProvider, provider.id) is not None


@pytest.mark.asyncio
async def test_delete_provider_blocked_by_personal_skill_never_names_it(db):
    """A PERSONAL skill (``skills.owner_user_id``) whose model list
    holds one of the provider's models must never appear in the 409's
    ``skill_assignments`` — it is hidden from every admin surface by
    design. A shared skill on the SAME model
    still blocks and is still named."""
    actor = make_actor(
        User(
            id=uuid.uuid4(),
            email="z@test.local",
            display_name="Z",
            sso_subject="sub-z",
            role="admin",
        )
    )
    provider = await _make_provider(db)
    model = LlmModel(
        provider_id=provider.id,
        model_identifier=f"model-{uuid.uuid4()}",
        display_name="Referenced Model",
    )
    db.add(model)
    await db.flush()
    owner = User(
        email=f"owner-{uuid.uuid4()}@test.local",
        display_name="Owner",
        sso_subject=f"sub-owner-{uuid.uuid4()}",
        role="user",
    )
    db.add(owner)
    await db.flush()
    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}", display_name="Personal Skill"
    )
    db.add(personal)
    shared = Skill(name=f"shared-{uuid.uuid4()}", display_name="Shared Skill")
    db.add(shared)
    await db.flush()
    await set_skill_models(db, personal.id, model.id)
    await set_skill_models(db, shared.id, model.id)
    home = await make_home_persona(db, owner.id, model_id=model.id)
    await own_skill(db, personal, owner.id, home.id)

    with pytest.raises(ConflictError) as excinfo:
        await delete_provider(actor, provider.id)

    detail = excinfo.value.detail
    assert detail is not None
    names = [a["name"] for a in detail["skill_assignments"]]
    assert names == ["Shared Skill"]
    assert personal.display_name not in names
    assert personal.name not in str(excinfo.value)
    assert await db.get(LlmProvider, provider.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_provider_unknown_id_raises_not_found_error(db):
    actor = make_actor(
        User(
            id=uuid.uuid4(),
            email="z@test.local",
            display_name="Z",
            sso_subject="sub-z",
            role="admin",
        )
    )
    with pytest.raises(NotFoundError):
        await delete_provider(actor, uuid.uuid4())


# ---------------------------------------------------------------------------
# 7. clear_model_cache() invalidation — patched where imported
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutating_provider_services_clear_model_cache(session_factory, monkeypatch):
    """Every mutating provider service clears the cache; create does not.

    Patches ``backend.services.providers.clear_model_cache`` — the name as
    imported into the service module (patch-where-imported), which is where
    the service-layer migration moved the call sites.
    """
    calls: list[str] = []

    actor = await _make_committed_admin_actor(session_factory)
    provider = await _make_committed_provider(session_factory, with_key="cache-key")

    monkeypatch.setattr(
        "backend.services.providers.clear_model_cache", lambda: calls.append("cleared")
    )

    before = asyncio.all_tasks()

    await update_provider(actor, provider.id, ProviderPatch(org_id="cache-test"))
    assert len(calls) == 1
    await rotate_provider_key(actor, provider.id, ProviderRotateKey(api_key="k2"))
    assert len(calls) == 2
    await disable_provider(actor, provider.id)
    assert len(calls) == 3
    await enable_provider(actor, provider.id)
    assert len(calls) == 4
    await delete_provider(actor, provider.id)
    assert len(calls) == 5

    # create_provider deliberately does NOT clear (nothing cacheable yet).
    created = await create_provider(
        actor,
        ProviderCreate(
            kind="openai_compatible",
            name=f"svc-cache-{uuid.uuid4()}",
            base_url="https://c.example.com",
            api_key="k3",
        ),
    )
    assert len(calls) == 5

    await _drain_admin_action_tasks(before)

    # Cleanup the committed leftover provider.
    await delete_provider(actor, created.id)
    await _drain_admin_action_tasks(before)


# ---------------------------------------------------------------------------
# 8. backend/services/credentials.py — direct service calls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rekey_credentials_without_new_key_raises_validation_error(db, monkeypatch):
    actor = make_actor(
        User(
            id=uuid.uuid4(),
            email="rk@test.local",
            display_name="RK",
            sso_subject="sub-rk",
            role="admin",
        )
    )
    monkeypatch.delenv("PGCRYPTO_KEY_NEW", raising=False)
    with pytest.raises(ValidationError) as excinfo:
        await rekey_credentials(actor)
    assert excinfo.value.status_code == 400
    assert "PGCRYPTO_KEY_NEW" in str(excinfo.value)


@pytest.mark.asyncio
async def test_rotate_oauth_tokens_deletes_all_and_audits(session_factory):
    # ⚠️ GLOBAL WIPE: this test runs through session_factory (COMMITTED, not
    # rolled back) and rotate_oauth_tokens() deletes EVERY oauth_tokens row in
    # the shared test database — including rows committed by any test that ran
    # before it in the same session. Harmless today (no other test commits an
    # OauthToken it re-reads later), but if you add a test that commits an
    # OauthToken and it mysteriously vanishes, this is why. Seed everything
    # this test asserts on inside the test itself.
    actor = await _make_committed_admin_actor(session_factory)
    async with session_factory() as s:
        server = McpServer(
            display_name=f"Token Server {uuid.uuid4().hex[:8]}",
            base_url="https://mcp.example.com",
            kind="native_mcp",
        )
        s.add(server)
        await s.flush()
        s.add(
            OauthToken(
                user_id=actor.id,
                mcp_server_id=server.id,
                access_token=await encrypt_value(s, "tok"),
            )
        )
        await s.commit()

    before = asyncio.all_tasks()
    await rotate_oauth_tokens(actor)
    await _drain_admin_action_tasks(before)

    async with session_factory() as s:
        remaining = (await s.execute(select(OauthToken))).scalars().all()
        assert remaining == []
        audit_row = await _get_audit_row(s, actor.id, AdminActionType.CONFIG_FIX_APPLIED)
        assert audit_row is not None
        assert audit_row.confirmed_payload == {"action": "rotate_oauth_all"}
        assert audit_row.tables_written == ["oauth_tokens"]
