"""Services: draft, publish, secrets, logs and Try it.

The database, the services layer, the dispatch and the orchestrator are real; the
sandbox runner is the in-memory ``ServiceRunner`` (no Docker). The real-daemon
counterpart of the call path is ``test_service_dispatch_docker.py``.
"""

from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.llm import debug_mode_ctx
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    ServiceContainerEndReason,
    TraceEventType,
)
from backend.db.models.services import ServiceRevision, ServiceSecret
from backend.schemas.tool_services import ServicePatch, ServiceTryRequest
from backend.services import me as me_service
from backend.services import service_containers as containers
from backend.services import service_revisions, service_secrets, service_try
from backend.services import tool_services as svc
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import _trace_stream_cb, drain_pending_writes
from backend.tests.fixtures.service_calls import (
    SEARCH_TOOL,
    ServiceRunner,
    drive,
    failure_response,
    finish_revision,
    make_service_world,
    ok_response,
    use_service_runner,
)
from backend.tests.integration.test_service_calls import _rows


class _Audit:
    """Records the admin-action rows (the real writer is a fire-and-forget task
    on its own connection, which cannot see this test's uncommitted users)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def of(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(**c["confirmed_payload"], _tables=c["tables_written"])
            for c in self.calls
            if c["action_type"] == action_type
        ]


ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


@pytest.fixture(autouse=True)
def audit():
    recorder = _Audit()
    with (
        patch("backend.services.tool_services.write_admin_action", recorder),
        patch("backend.services.service_secrets.write_admin_action", recorder),
        patch("backend.services.service_try.write_admin_action", recorder),
        patch("backend.services.service_revisions.write_admin_action", recorder),
    ):
        yield recorder


async def _save_draft(db, world, suffix: str, *, tools=None, publish=False):
    """Save new code (a draft) and give it the succeeded revision extraction would."""
    source = world.revision.source + suffix
    await svc.update_service(world.admin, world.service.id, ServicePatch(source=source))
    return await finish_revision(
        db,
        world.service.id,
        source=source,
        image_hash=world.service.image_hash,
        tools=tools or [SEARCH_TOOL],
        minutes=10 + len(suffix),
        publish=publish,
    )


# --- draft, then Publish ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_employees_keep_calling_the_published_version_until_the_new_one_is_published(
    db, runner
):
    world = await make_service_world(db, runner)  # v1, published
    assert await drive(world, db, {"q": "one"}) == {"tool": "search", "args": {"q": "one"}}
    first_sandbox = runner.sandbox_ids[0]

    draft = await _save_draft(db, world, "# v2\n")
    # A save moved nothing for employees: the same container, the first version's code.
    await drive(world, db, {"q": "two"})
    assert runner.sandbox_ids == [first_sandbox] and len(runner.created) == 1
    assert {data for _sb, _path, data in runner.writes} == {world.revision.source.encode()}
    assert (await svc.get_service(world.service.id)).published_revision.id == world.revision.id

    # Publish moves every NEW call to the new version: a container of its own, its code.
    published = await svc.publish_revision(world.admin, world.service.id, draft.id)
    assert published.published_revision.id == draft.id
    await drive(world, db, {"q": "three"})
    assert len(runner.created) == 2
    second_sandbox = [s for s in runner.sandbox_ids if s != first_sandbox][0]
    assert (second_sandbox, "/work/service.py", draft.source.encode()) in runner.writes
    # The first container is left to idle out, not deleted: a call in flight finishes there.
    assert runner.removed == []

    # Rollback is publishing the older version: new calls go back to its (still warm) container.
    await svc.publish_revision(world.admin, world.service.id, world.revision.id)
    await drive(world, db, {"q": "four"})
    assert len(runner.created) == 2
    assert runner.requests[-1][0] == first_sandbox


@pytest.mark.asyncio
async def test_a_service_nobody_published_cannot_be_called_by_an_employee(db, runner):
    world = await make_service_world(db, runner)
    await db.execute(text("UPDATE services SET published_revision_id = NULL, published_at = NULL"))
    from pydantic_ai import ModelRetry

    from backend.environments.service_dispatch import prepare_service_call

    with pytest.raises(ModelRetry, match="no published version"):
        await prepare_service_call(world.service.id, "search", {"q": "x"})
    assert runner.created == []


@pytest.mark.asyncio
async def test_publish_is_audited_with_the_hash_the_tools_and_a_diff_and_a_rollback_says_so(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    new_tool = {**SEARCH_TOOL, "name": "find"}
    draft = await _save_draft(db, world, "# v2\n", tools=[SEARCH_TOOL, new_tool])

    await svc.publish_revision(world.admin, world.service.id, draft.id)
    (forward,) = audit.of(AdminActionType.SERVICE_PUBLISHED)
    assert forward.revision_id == str(draft.id) and forward.source_hash == draft.source_hash
    assert forward.previous_revision_id == str(world.revision.id)
    assert (forward.rollback, forward.first_publish) == (False, False)
    assert forward.tools_added == ["find"] and forward.tools_removed == []
    assert "+# v2" in forward.source_diff and forward.source_diff_truncated is False
    assert str(world.admin.id) not in json.dumps(forward.source_diff)

    await svc.publish_revision(world.admin, world.service.id, world.revision.id)
    back = audit.of(AdminActionType.SERVICE_PUBLISHED)[-1]
    assert back.rollback is True and back.tools_removed == ["find"]
    assert "-# v2" in back.source_diff


@pytest.mark.asyncio
async def test_a_save_is_audited_with_the_code_hash_and_a_diff_against_the_previous_code(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    old_hash = service_revisions.source_hash(world.revision.source)
    await svc.update_service(
        world.admin, world.service.id, ServicePatch(source=world.revision.source + "# edit\n")
    )
    (row,) = audit.of(AdminActionType.SERVICE_UPDATED)
    assert row.source_hash == service_revisions.source_hash(world.revision.source + "# edit\n")
    assert row.previous_source_hash == old_hash
    assert "+# edit" in row.source_diff
    assert row.revision_number == world.revision.number + 1
    # A change that is not code carries no diff.
    await svc.update_service(world.admin, world.service.id, ServicePatch(call_timeout_seconds=30))
    last = audit.of(AdminActionType.SERVICE_UPDATED)[-1]
    assert not hasattr(last, "source_diff") and not hasattr(last, "previous_source_hash")


@pytest.mark.asyncio
async def test_a_daemons_edit_is_audited_with_both_lists_and_the_same_revision_hash(
    db, runner, audit
):
    """``source_hash`` of an audit row is the revision's hash (code and daemons) after the save,
    whether the save changed the code, the daemons or both; the daemons come with their
    previous list, and no code diff is written for a save that left the code alone."""
    web = {"name": "web", "command": ["run.sh"]}
    idx = {"name": "idx", "command": ["idx.sh"]}
    world = await make_service_world(db, runner)
    source = world.revision.source
    old_hash = service_revisions.source_hash(source)

    # A create with daemons names the same folded hash.
    born = await make_service_world(db, runner, daemons=[web])
    (created,) = [
        r for r in audit.of(AdminActionType.SERVICE_CREATED) if r.service_id == str(born.service.id)
    ]
    assert created.source_hash == (await svc.get_service(born.service.id)).source_hash

    audit.calls.clear()
    await svc.update_service(world.admin, world.service.id, ServicePatch(daemons=[web]))
    (row,) = audit.of(AdminActionType.SERVICE_UPDATED)
    assert row.previous_daemons is None
    assert [d["name"] for d in row.daemons] == ["web"]
    stored = (await svc.get_service(world.service.id)).daemons
    after_web = service_revisions.source_hash(
        source, [d.model_dump(mode="json", exclude_none=True) for d in stored]
    )
    assert row.previous_source_hash == old_hash and row.source_hash == after_web != old_hash
    assert not hasattr(row, "source_diff")

    # Both at once: the hash covers the new code and the new daemons.
    await svc.update_service(
        world.admin,
        world.service.id,
        ServicePatch(source=source + "# edit\n", daemons=[web, idx]),
    )
    last = audit.of(AdminActionType.SERVICE_UPDATED)[-1]
    assert [d["name"] for d in last.previous_daemons] == ["web"]
    assert [d["name"] for d in last.daemons] == ["web", "idx"]
    assert last.previous_source_hash == after_web
    assert last.source_hash == (await svc.get_service(world.service.id)).source_hash
    assert "+# edit" in last.source_diff

    # The same daemons again change nothing and write no daemons fields.
    await svc.update_service(world.admin, world.service.id, ServicePatch(daemons=[web, idx]))
    again = audit.of(AdminActionType.SERVICE_UPDATED)[-1]
    assert not hasattr(again, "previous_daemons") and not hasattr(again, "previous_source_hash")


@pytest.mark.asyncio
async def test_publish_refuses_a_version_that_did_not_succeed_and_the_one_already_published(
    db, runner
):
    world = await make_service_world(db, runner)
    queued = (
        await svc.update_service(
            world.admin, world.service.id, ServicePatch(source=world.revision.source + "# q\n")
        )
    ).latest_revision
    with pytest.raises(ValidationError) as refused:
        await svc.publish_revision(world.admin, world.service.id, queued.id)
    assert refused.value.detail["code"] == "revision_not_succeeded"
    assert refused.value.detail["field"] == "revision_id"
    with pytest.raises(ConflictError, match="already published"):
        await svc.publish_revision(world.admin, world.service.id, world.revision.id)
    with pytest.raises(NotFoundError):
        await svc.publish_revision(world.admin, world.service.id, uuid.uuid4())
    other = await make_service_world(db, runner)
    with pytest.raises(NotFoundError):  # a version of another service
        await svc.publish_revision(world.admin, world.service.id, other.revision.id)


@pytest.mark.asyncio
async def test_each_published_version_says_who_published_it_and_when(db, runner):
    world = await make_service_world(db, runner)
    newer = await _save_draft(db, world, "# v2\n")
    await svc.publish_revision(world.admin, world.service.id, newer.id)
    rows = {r.id: r for r in await svc.list_revisions(world.service.id)}
    mine = rows[newer.id]
    assert (
        mine.published_by == world.admin.id and mine.published_by_name == world.admin.display_name
    )
    assert mine.published_automatically is False and mine.published_at is not None
    assert rows[world.revision.id].published_by is None  # never published by hand here
    # The detail read carries the same.
    detail = await svc.get_revision(world.service.id, newer.id)
    assert detail.published_by_name == world.admin.display_name


@pytest.mark.asyncio
async def test_a_version_has_a_number_and_a_diff_from_the_one_before(db, runner):
    world = await make_service_world(db, runner)
    draft = await _save_draft(db, world, "# v2\n")
    first = await svc.get_revision(world.service.id, world.revision.id)
    second = await svc.get_revision(world.service.id, draft.id)
    assert first.number == world.revision.number and first.published is True
    assert first.diff_from_previous is None  # nothing earlier with different code
    assert second.number > first.number and second.published is False
    assert second.previous_number == first.number
    assert "+# v2" in second.diff_from_previous and second.diff_truncated is False
    assert [r.number for r in await svc.list_revisions(world.service.id)] == sorted(
        (r.number for r in await svc.list_revisions(world.service.id)), reverse=True
    )


@pytest.mark.asyncio
async def test_the_published_version_is_never_pruned(db, runner):
    """The published (oldest) version is neither the draft nor among the newest
    kept: only the keep rule saves it - removing `published` from it turns this red."""
    from backend.constants import SERVICE_REVISIONS_KEPT

    world = await make_service_world(db, runner)
    draft = await _save_draft(db, world, "# the draft\n")  # the draft is NOT the published one
    for n in range(SERVICE_REVISIONS_KEPT + 3):
        await finish_revision(
            db,
            world.service.id,
            source=f"# n{n}\n",
            image_hash=world.service.image_hash,
            tools=[SEARCH_TOOL],
            minutes=100 + n,
        )
    service = await db.get(svc.Service, world.service.id)
    await service_revisions.prune_revisions(db, service)
    ids = {r.id for r in await service_revisions.list_revision_rows(db, world.service.id)}
    assert world.revision.id in ids, "the published (oldest) version survived retention"
    assert draft.id in ids
    assert len(ids) < SERVICE_REVISIONS_KEPT + 6, "and the rest was pruned"


@pytest.mark.asyncio
async def test_prune_takes_the_service_lock_so_it_cannot_race_a_publish(db, runner):
    """A prune reads which version is published and deletes the rest: it first locks
    the service row, as publish does, so a rollback cannot slip between the read and
    the delete (the FK is NO ACTION: if it ever did, the delete fails loudly)."""
    from sqlalchemy import event

    world = await make_service_world(db, runner)
    service = await db.get(svc.Service, world.service.id)
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    engine = db.bind.sync_engine if hasattr(db.bind, "sync_engine") else db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        await service_revisions.prune_revisions(db, service)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    locks = [s for s in seen if "FROM services" in s and "FOR UPDATE" in s]
    assert locks, "prune did not lock the service row"
    # And the lock comes before the revisions are read.
    first_revision_read = next(i for i, s in enumerate(seen) if "FROM service_revisions" in s)
    assert seen.index(locks[0]) < first_revision_read


@pytest.mark.asyncio
async def test_a_secret_is_write_only_encrypted_and_audited_by_name_only(db, runner, audit):
    world = await make_service_world(db, runner)
    value = "sk-live-correct-horse-9876"
    status = await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", value)
    assert status.name == "API_KEY"

    overview = await service_secrets.list_secrets(world.service.id)
    assert [(s.name) for s in overview.secrets] == ["API_KEY"]
    assert value not in repr(overview) and value not in json.dumps(overview.__dict__, default=str)

    # Encrypted at rest: the column holds ciphertext, never the plaintext.
    stored = (await db.execute(select(ServiceSecret.value))).scalar_one()
    assert isinstance(stored, bytes) and value.encode() not in stored
    decrypted = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(value, :k) FROM service_secrets"),
            {"k": __import__("backend.constants", fromlist=["x"]).DEFAULT_PGCRYPTO_KEY},
        )
    ).scalar_one()
    assert decrypted == value

    # Audited by name only - and never the value, anywhere in the row.
    (row,) = audit.of(AdminActionType.SERVICE_SECRET_SET)
    assert (row.name, row.service_id) == ("API_KEY", str(world.service.id))
    assert value not in json.dumps([c for c in audit.calls], default=str)

    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", value + "2")
    assert audit.of(AdminActionType.SERVICE_SECRET_SET)[-1].replaced is True
    await service_secrets.clear_secret(world.admin, world.service.id, "API_KEY")
    (cleared,) = audit.of(AdminActionType.SERVICE_SECRET_CLEARED)
    assert cleared.name == "API_KEY" and "sk-live" not in json.dumps(audit.calls, default=str)
    assert (await service_secrets.list_secrets(world.service.id)).secrets == []
    with pytest.raises(NotFoundError):
        await service_secrets.clear_secret(world.admin, world.service.id, "API_KEY")


@pytest.mark.asyncio
async def test_secret_names_values_and_the_count_are_validated(db, runner):
    from backend.constants import SERVICE_SECRET_VALUE_MAX_BYTES, SERVICE_SECRETS_MAX

    world = await make_service_world(db, runner)
    for bad in ("api_key", "1KEY", "A-B", "", "A" * 65):
        with pytest.raises(ValidationError) as refused:
            await service_secrets.set_secret(world.admin, world.service.id, bad, "value-1234")
        assert refused.value.detail["code"] == "secret_name_invalid"
    for value, code in (
        ("", "secret_value_required"),
        ("a\x00b", "secret_value_invalid"),
        ("x" * (SERVICE_SECRET_VALUE_MAX_BYTES + 1), "secret_value_too_large"),
    ):
        with pytest.raises(ValidationError) as refused:
            await service_secrets.set_secret(world.admin, world.service.id, "OK_NAME", value)
        assert refused.value.detail["code"] == code
    for n in range(SERVICE_SECRETS_MAX):
        await service_secrets.set_secret(world.admin, world.service.id, f"S{n}", "value-1234")
    with pytest.raises(ValidationError) as refused:
        await service_secrets.set_secret(world.admin, world.service.id, "ONE_MORE", "value-1234")
    assert refused.value.detail["code"] == "too_many_secrets"
    # Replacing one at the cap is fine.
    await service_secrets.set_secret(world.admin, world.service.id, "S0", "another-1234")
    with pytest.raises(NotFoundError):
        await service_secrets.set_secret(world.admin, uuid.uuid4(), "OK_NAME", "value-1234")


def test_referenced_secret_names_are_read_from_the_source():
    py = (
        'k = context.secrets["API_KEY"]\n'
        "u = context.secrets.get('DB_URL', None)\n"
        "x = secrets [ 'SPACED' ]\n"
        'name = "dynamic"; context.secrets[name]\n'
        '# context.secrets["IN_COMMENT"] is still seen: a static scan, not a parser\n'
    )
    assert service_secrets.referenced_names(py, "python") == [
        "API_KEY",
        "DB_URL",
        "IN_COMMENT",
        "SPACED",
    ]
    js = (
        'const a = context.secrets.API_KEY; const b = context.secrets["OTHER"]; context.secrets.get'
    )
    assert service_secrets.referenced_names(js, "node") == ["API_KEY", "OTHER"]
    # `.NAME` is a Node-only form: in Python it is not a mapping lookup.
    assert service_secrets.referenced_names("context.secrets.API_KEY", "python") == []


@pytest.mark.asyncio
async def test_missing_secrets_are_the_referenced_names_with_no_value(db, runner):
    source = (
        "from collhive import tool\n@tool\ndef f(context):\n"
        '    """F."""\n    return context.secrets["API_KEY"] + context.secrets["TOKEN"]\n'
    )
    world = await make_service_world(db, runner, source=source)
    assert (await svc.get_service(world.service.id)).missing_secrets == ["API_KEY", "TOKEN"]
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "value-1234")
    overview = await service_secrets.list_secrets(world.service.id)
    assert overview.referenced == ["API_KEY", "TOKEN"] and overview.missing == ["TOKEN"]
    assert (await svc.get_service(world.service.id)).missing_secrets == ["TOKEN"]
    listed = next(s for s in await svc.list_services() if s.id == world.service.id)
    assert listed.missing_secrets == ["TOKEN"]


@pytest.mark.asyncio
async def test_secrets_reach_the_sandbox_on_stdin_only_and_apply_from_the_next_call(db, runner):
    world = await make_service_world(db, runner)
    value = "sk-live-correct-horse-9876"
    await drive(world, db, {"q": "before"})
    assert "secrets" not in runner.payloads()[0]["context"]
    containers_before = len(runner.created)
    revisions_before = (
        await db.execute(select(func.count()).select_from(ServiceRevision))
    ).scalar_one()

    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", value)
    await drive(world, db, {"q": "after"})
    # Effective on the next call, with no new version and no new container ...
    assert runner.payloads()[1]["context"]["secrets"] == {"API_KEY": value}
    assert len(runner.created) == containers_before
    assert (
        await db.execute(select(func.count()).select_from(ServiceRevision))
    ).scalar_one() == revisions_before
    # ... and only in the call's stdin payload: not in the sandbox's creation request
    # (its environment, labels, limits), a written file, or any other runner call.
    wire = json.dumps(
        {
            "created": [c.model_dump(mode="json") for c in runner.created],
            "writes": [(sb, path, data.decode()) for sb, path, data in runner.writes],
        },
        default=str,
    )
    assert value not in wire

    await service_secrets.clear_secret(world.admin, world.service.id, "API_KEY")
    await drive(world, db, {"q": "cleared"})
    assert "secrets" not in runner.payloads()[2]["context"]


@pytest.mark.asyncio
async def test_a_secret_value_is_scrubbed_from_what_the_model_and_the_rows_see(db, runner):
    from pydantic_ai import ModelRetry

    world = await make_service_world(db, runner)
    value = "sk-live-correct-horse-9876"
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", value)
    runner.call_handler = lambda request: failure_response(
        "tool_error", message=f"upstream said no to {value}"
    )
    audit_event_id = uuid.uuid4()
    with pytest.raises(ModelRetry) as raised:
        await drive(world, db, {"q": "x"}, audit_event_id=audit_event_id)
    assert value not in str(raised.value) and "[redacted]" in str(raised.value)
    assert value not in json.dumps([r.payload for r in await _rows(db, audit_event_id)])


# --- logs ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_log_reaches_the_debug_stream_of_a_debug_turn_and_is_never_stored(db, runner):
    world = await make_service_world(db, runner)
    runner.call_handler = lambda request: ok_response("done", logs=["opened the share", "found 2"])

    async def run(debug: bool):
        streamed: list = []

        async def cb(event_type, sequence, actor, payload, ts=None):
            streamed.append((event_type, payload))

        audit_event_id = uuid.uuid4()
        token = _trace_stream_cb.set(cb)
        debug_token = debug_mode_ctx.set(debug)
        try:
            await drive(world, db, {"q": "x"}, audit_event_id=audit_event_id)
            await drain_pending_writes()
            import asyncio

            await asyncio.sleep(0)
        finally:
            debug_mode_ctx.reset(debug_token)
            _trace_stream_cb.reset(token)
        (sent,) = [p for t, p in streamed if t == TraceEventType.SERVICE_CALL]
        (stored,) = [
            r.payload
            for r in await _rows(db, audit_event_id)
            if r.event_type == TraceEventType.SERVICE_CALL.value
        ]
        return sent, stored

    sent, stored = await run(debug=True)
    assert sent["debug"]["logs"] == ["opened the share", "found 2"]
    assert "opened the share" not in json.dumps(stored)  # never stored
    sent, stored = await run(debug=False)
    assert "debug" not in sent and "opened the share" not in json.dumps([sent, stored])


@pytest.mark.asyncio
async def test_errors_are_still_recorded_but_the_logs_beside_them_are_not(db, runner):
    world = await make_service_world(db, runner)
    runner.call_handler = lambda request: failure_response(
        "crash", type="KeyError", message="m", traceback="tb", logs=["breadcrumb"]
    )
    audit_event_id = uuid.uuid4()
    from pydantic_ai import ModelRetry

    with pytest.raises(ModelRetry):
        await drive(world, db, {"q": "x"}, audit_event_id=audit_event_id)
    (row,) = [r for r in await _rows(db, audit_event_id) if r.event_type == "service_call"]
    assert row.payload["admin"]["crash"] == {"type": "KeyError", "message": "m", "traceback": "tb"}
    assert "breadcrumb" not in json.dumps(row.payload)


# --- Try it ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_try_it_runs_the_draft_as_the_admin_and_returns_the_result_and_the_logs(
    db, runner, audit
):
    world = await make_service_world(db, runner)  # v1 published
    draft = await _save_draft(db, world, "# v2\n")
    runner.call_handler = lambda request: ok_response(
        {"hits": 2}, logs=["opened the share", "found 2"]
    )

    answer = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert answer.ok and answer.outcome == "ok" and answer.result == {"hits": 2}
    assert answer.logs == ["opened the share", "found 2"]
    assert answer.revision_id == draft.id  # the draft, not the published v1
    # It ran as the admin: context.user is the admin.
    (payload,) = runner.payloads()
    assert payload["context"]["user"]["id"] == str(world.admin.id)
    assert payload["context"]["user"]["email"] == world.admin.email
    assert payload["tool"] == "search" and payload["args"] == {"q": "x"}
    # The draft's code went to the draft's own container.
    assert (runner.sandbox_ids[0], "/work/service.py", draft.source.encode()) in runner.writes
    # Audited without the arguments or the result.
    (tried,) = audit.of(AdminActionType.SERVICE_TRIED)
    assert (tried.tool, tried.outcome, tried.revision_id) == ("search", "ok", str(draft.id))
    assert "hits" not in json.dumps(audit.calls, default=str) and '"x"' not in json.dumps(
        tried.__dict__, default=str
    )
    # No trace row or stored log: Try it is not in a turn.
    await drain_pending_writes()


@pytest.mark.asyncio
async def test_try_it_can_run_any_succeeded_version_and_not_one_that_failed(db, runner):
    world = await make_service_world(db, runner)
    await _save_draft(db, world, "# v2\n")
    older = await service_try.try_service(
        world.admin,
        world.service.id,
        ServiceTryRequest(tool="search", arguments={"q": "x"}, revision_id=world.revision.id),
    )
    assert (
        older.ok
        and older.revision_id == world.revision.id
        and older.revision_number == world.revision.number
    )

    queued = (
        await svc.update_service(
            world.admin, world.service.id, ServicePatch(source=world.revision.source + "# q\n")
        )
    ).latest_revision
    refused = await service_try.try_service(
        world.admin,
        world.service.id,
        ServiceTryRequest(tool="search", arguments={"q": "x"}, revision_id=queued.id),
    )
    assert refused.outcome == "not_runnable" and not refused.ok
    assert f"Version {queued.number} has not succeeded" in refused.error
    with pytest.raises(NotFoundError):
        await service_try.try_service(
            world.admin,
            world.service.id,
            ServiceTryRequest(tool="search", revision_id=uuid.uuid4()),
        )


@pytest.mark.asyncio
async def test_try_it_checks_the_arguments_against_the_versions_schema_and_the_tool_name(
    db, runner
):
    world = await make_service_world(db, runner)
    wrong = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"limit": "x"})
    )
    assert wrong.outcome == "refused" and "'q' is required" in wrong.error
    unknown = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="nope", arguments={})
    )
    assert unknown.outcome == "refused" and "has no tool 'nope'" in unknown.error
    assert runner.created == [], "a refused call never reaches the sandbox"
    from backend.constants import SERVICE_TRY_ARGUMENTS_MAX_BYTES

    with pytest.raises(ValidationError) as huge:
        await service_try.try_service(
            world.admin,
            world.service.id,
            ServiceTryRequest(
                tool="search", arguments={"q": "x" * SERVICE_TRY_ARGUMENTS_MAX_BYTES}
            ),
        )
    assert huge.value.detail["code"] == "arguments_too_large"


@pytest.mark.asyncio
async def test_try_it_uses_the_admins_own_credential_and_asks_for_it_when_missing(db, runner):
    world = await make_service_world(
        db, runner, auth_type="static_api_key", credential_scheme="basic"
    )
    # The admin has not connected: the same requirement an employee gets.
    needs = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert needs.outcome == "needs_credential" and not needs.ok
    assert needs.needs_credential.server_id == world.service.id
    assert needs.needs_credential.credential_scheme == "basic"
    assert runner.created == []

    # An employee's credential is not the admin's: storing one for the employee changes nothing.
    await me_service.set_static_credential(world.user.id, world.service.id, "emp:employee-pw-1")
    again = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert again.outcome == "needs_credential"

    await me_service.set_static_credential(world.admin.id, world.service.id, "adm:admin-pw-1234")
    ran = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert ran.ok
    (payload,) = runner.payloads()
    assert payload["context"]["credential"] == {"scheme": "basic", "value": "adm:admin-pw-1234"}
    assert "employee-pw" not in json.dumps(payload)
    # The credential is in no part of the answer.
    assert "admin-pw-1234" not in ran.model_dump_json()


@pytest.mark.asyncio
async def test_try_it_without_an_oauth_token_asks_to_connect(db, runner):
    from backend.tests.integration.test_service_calls import _OAUTH

    world = await make_service_world(db, runner, **_OAUTH)
    needs = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert needs.outcome == "needs_oauth" and needs.needs_oauth and not needs.ok
    assert runner.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "outcome", "needle"),
    [
        (failure_response("tool_error", message="No such share"), "tool_error", "No such share"),
        (
            failure_response("crash", type="KeyError", message="'k'", traceback="TB-HERE"),
            "crash",
            "KeyError",
        ),
        (failure_response("credential_rejected", message="401"), "credential_rejected", "refused"),
    ],
)
async def test_try_it_shows_a_failure_as_an_outcome_with_the_crash_details_to_the_admin(
    db, runner, response, outcome, needle
):
    world = await make_service_world(db, runner)
    runner.call_handler = lambda request: response
    answer = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert answer.outcome == outcome and not answer.ok and answer.result is None
    assert needle in answer.error
    if outcome == "crash":
        assert answer.crash.traceback == "TB-HERE" and answer.crash.message == "'k'"


@pytest.mark.asyncio
async def test_try_it_works_on_a_service_that_is_switched_off_or_not_published(db, runner):
    world = await make_service_world(db, runner)
    await db.execute(text("UPDATE services SET published_revision_id = NULL, published_at = NULL"))
    await svc.update_service(world.admin, world.service.id, ServicePatch(enabled=False))
    answer = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert answer.ok, "the admin tries a draft before anything is published or enabled"


@pytest.mark.asyncio
async def test_try_it_with_no_succeeded_version_says_what_to_wait_for(db, runner):
    from backend.schemas.tool_services import ServiceCreate

    admin = (await make_service_world(db, runner)).admin
    created = await svc.create_service(
        admin, ServiceCreate(display_name="Fresh", runtime="python", source="# nothing yet\n")
    )
    answer = await service_try.try_service(
        admin, created.id, ServiceTryRequest(tool="search", arguments={})
    )
    assert answer.outcome == "not_runnable" and "nothing to run" in answer.error
    with pytest.raises(NotFoundError):
        await service_try.try_service(admin, uuid.uuid4(), ServiceTryRequest(tool="search"))


@pytest.mark.asyncio
async def test_try_it_uses_the_secrets_and_scrubs_them_from_its_answer(db, runner):
    world = await make_service_world(db, runner)
    value = "sk-live-correct-horse-9876"
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", value)
    runner.call_handler = lambda request: failure_response(
        "tool_error", message=f"bad key {value}", logs=[f"using {value}"]
    )
    answer = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert runner.payloads()[0]["context"]["secrets"] == {"API_KEY": value}
    assert value not in answer.model_dump_json()
    assert "[redacted]" in answer.error


# --- containers ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_stops_a_warm_container_and_the_next_call_starts_a_fresh_one(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    await drive(world, db, {"q": "x"})
    (listed,) = await svc.list_live_containers()
    assert listed.published_revision is True and listed.revision_number == world.revision.number

    stopped = await svc.stop_container(world.admin, listed.id)
    assert stopped.stopped is True and stopped.service_id == world.service.id
    row = await containers.get_container(listed.id)
    assert row.status == "ended" and row.ended_reason == ServiceContainerEndReason.ADMIN_STOPPED
    assert runner.removed == [row.sandbox_id]
    (audited,) = audit.of(AdminActionType.SERVICE_CONTAINER_STOPPED)
    assert audited.container_id == str(listed.id)
    assert await svc.list_live_containers() == []

    again = await svc.stop_container(world.admin, listed.id)  # already ended
    assert again.stopped is False and len(audit.of(AdminActionType.SERVICE_CONTAINER_STOPPED)) == 1
    with pytest.raises(NotFoundError):
        await svc.stop_container(world.admin, uuid.uuid4())

    await drive(world, db, {"q": "y"})
    assert len(runner.created) == 2


# --- an image-only rebuild publishes itself when nothing the employee sees changes --------------


@pytest.fixture
def shim_bump(monkeypatch):
    """Call it to ship a new shim version: every service image hash changes,
    nothing else does."""
    from backend.constants import SERVICE_RUNTIME_VERSION

    def bump() -> None:
        for module in ("backend.db.models.services", "backend.services.service_revisions"):
            monkeypatch.setattr(f"{module}.SERVICE_RUNTIME_VERSION", SERVICE_RUNTIME_VERSION + 100)

    return bump


async def _process_queue(limit: int = 10) -> list:
    """What the orchestrator does with the queued revisions: claim each and extract
    the same tools (the fake runner lists SEARCH_TOOL)."""
    done = []
    for _ in range(limit):
        claimed = await service_revisions.claim_next_revision()
        if claimed is None:
            break
        await service_revisions.finish_revision(claimed.id, tools=[SEARCH_TOOL], error=None)
        done.append(claimed)
    return done


@pytest.mark.asyncio
async def test_an_image_rebuild_of_the_published_version_keeps_its_daemons(
    db, runner, audit, shim_bump
):
    """The rebuild copies the published revision, daemons included (the draft may differ)."""
    web = {"name": "web", "command": ["run.sh"]}
    world = await make_service_world(db, runner, daemons=[web])
    await svc.update_service(world.admin, world.service.id, ServicePatch(daemons=None))
    shim_bump()
    await service_revisions.reconcile_revisions()
    await _process_queue()
    current = await svc.get_service(world.service.id)
    assert current.published_revision.id != world.revision.id
    info = await containers.load_call_info(world.service.id)
    assert [d.name for d in info.daemons] == ["web"]


@pytest.mark.asyncio
async def test_a_shim_bump_rebuilds_the_published_version_and_publishes_it_by_itself(
    db, runner, audit, shim_bump
):
    world = await make_service_world(db, runner)
    audit.calls.clear()
    old_image = world.revision.image_hash

    shim_bump()
    queued = await service_revisions.reconcile_revisions()
    done = await _process_queue()
    assert queued and done

    current = await svc.get_service(world.service.id)
    assert current.published_revision.id != world.revision.id
    assert current.published_revision.image_hash != old_image
    assert current.published_revision.source_hash == world.revision.source_hash
    assert current.published_by is None
    (published,) = audit.of(AdminActionType.SERVICE_PUBLISHED)
    assert published.automatic is True and published.reason == "image_update"
    assert published.previous_revision_id == str(world.revision.id)
    assert published.tools_added == [] and published.tools_removed == []
    # The Versions list says so: published by CollHive, automatically.
    by_id = {r.id: r for r in await svc.list_revisions(world.service.id)}
    auto = by_id[current.published_revision.id]
    assert auto.published_automatically is True and auto.published_by is None
    assert auto.published_at is not None
    # A system row: no admin behind it.
    (call,) = [c for c in audit.calls if c["action_type"] == AdminActionType.SERVICE_PUBLISHED]
    assert call["admin_user_id"] is None
    # The employee's next call runs the new version's container (its image built).
    from backend import orchestrator

    while await orchestrator.run_once(lambda *_: runner):
        pass
    await drive(world, db, {"q": "x"})
    (live,) = await svc.list_live_containers(world.service.id)
    assert live.published_revision is True


@pytest.mark.asyncio
async def test_a_deleted_or_unknown_publisher_never_blocks_the_automatic_publish(
    db, runner, audit, shim_bump
):
    world = await make_service_world(db, runner)
    await db.execute(text("UPDATE service_revisions SET requested_by = NULL"))
    await db.execute(text("UPDATE services SET published_by = NULL"))
    shim_bump()
    await service_revisions.reconcile_revisions()
    await _process_queue()
    assert (await svc.get_service(world.service.id)).published_revision.id != world.revision.id


@pytest.mark.asyncio
async def test_draft_packages_plus_a_shim_bump_stay_a_draft_while_the_published_version_is_rebuilt(
    db, runner, audit, shim_bump
):
    """v1 published, the admin saves a pip package (a draft),
    then the shim changes. Only the rebuild of the PUBLISHED definition (its own
    packages) may publish itself; the draft with `requests` never does."""
    world = await make_service_world(db, runner)
    await svc.update_service(
        world.admin, world.service.id, ServicePatch(pip_packages=["requests==2.32.3"])
    )
    audit.calls.clear()

    shim_bump()
    await service_revisions.reconcile_revisions()
    done = await _process_queue()

    current = await svc.get_service(world.service.id)
    published = current.published_revision
    assert published.id != world.revision.id, "the published version got the new shim"
    assert published.source_hash == world.revision.source_hash
    # It was rebuilt from the published version's OWN frozen packages: none.
    from backend.db.models.environments import EnvironmentBuild

    build = (
        await db.execute(
            select(EnvironmentBuild).where(
                EnvironmentBuild.environment_id == world.service.id,
                EnvironmentBuild.image_hash == published.image_hash,
            )
        )
    ).scalar_one()
    assert list(build.pip_packages or []) == []
    # The draft (with requests) was extracted too and is not published.
    draft_rows = [c for c in done if c.pip_packages]
    assert draft_rows and all(c.id != published.id for c in draft_rows)
    assert current.pip_packages == ["requests==2.32.3"] and current.has_unpublished_changes
    assert len(audit.of(AdminActionType.SERVICE_PUBLISHED)) == 1


@pytest.mark.asyncio
async def test_a_pending_code_draft_does_not_stop_the_published_version_getting_the_new_shim(
    db, runner, audit, shim_bump
):
    world = await make_service_world(db, runner)
    await svc.update_service(
        world.admin, world.service.id, ServicePatch(source=world.revision.source + "# draft\n")
    )
    shim_bump()
    await service_revisions.reconcile_revisions()
    await _process_queue()
    current = await svc.get_service(world.service.id)
    assert current.published_revision.source_hash == world.revision.source_hash
    assert current.published_revision.id != world.revision.id
    assert current.has_unpublished_changes, "the code draft is still a draft"


async def _rebuild_row(db, world, *, source=None, rebuild_of="published", image="c" * 64):
    """A running revision claimed for a rebuild of the published version."""
    from datetime import UTC, datetime

    from backend.db.models.services import ServiceRevision

    code = source if source is not None else world.revision.source
    now = datetime.now(UTC)
    row = ServiceRevision(
        service_id=world.service.id,
        source=code,
        source_hash=service_revisions.source_hash(code),
        image_hash=image,
        runtime="python",
        status="running",
        rebuild_of=world.revision.id if rebuild_of == "published" else rebuild_of,
        started_at=now,
        heartbeat_at=now,
    )
    db.add(row)
    await db.flush()
    return row


@pytest.mark.asyncio
async def test_different_tools_different_code_or_not_a_rebuild_never_publish_by_themselves(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    audit.calls.clear()
    changed = {**SEARCH_TOOL, "description": "Search, differently."}
    differing = await _rebuild_row(db, world)
    await service_revisions.finish_revision(differing.id, tools=[changed], error=None)
    for tweak in ({"read_only": False}, {"destructive": True, "read_only": False}):
        other = await _rebuild_row(db, world, image="d" * 64)
        await service_revisions.finish_revision(
            other.id, tools=[{**SEARCH_TOOL, **tweak}], error=None
        )
    new_code = await _rebuild_row(
        db, world, source=world.revision.source + "# edit\n", image="e" * 64
    )
    await service_revisions.finish_revision(new_code.id, tools=[SEARCH_TOOL], error=None)
    plain = await _rebuild_row(db, world, rebuild_of=None, image="f" * 64)  # an ordinary draft
    await service_revisions.finish_revision(plain.id, tools=[SEARCH_TOOL], error=None)
    failed = await _rebuild_row(db, world, image="1" * 64)
    await service_revisions.finish_revision(failed.id, tools=None, error="boom")
    assert (await svc.get_service(world.service.id)).published_revision.id == world.revision.id
    assert audit.of(AdminActionType.SERVICE_PUBLISHED) == []


# --- a secret pasted into the code -----------------------------------------------------------

LEAKED = "sk-live-correct-horse-9876"


async def _world_with_pasted_secret(db, runner):
    world = await make_service_world(db, runner)
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", LEAKED)
    return world


@pytest.mark.asyncio
async def test_a_stored_secret_value_in_code_is_replaced_before_the_assistant_or_the_audit_sees_it(
    db, runner, audit
):
    from backend.admin_agent.tools.registry import get_admin_tool
    from backend.admin_agent.tools.services import (
        GetServiceInput,
        GetServiceVersionInput,
        get_service,
        get_service_version,
    )

    world = await _world_with_pasted_secret(db, runner)
    code = world.revision.source + f'KEY = "{LEAKED}"\n'
    await svc.update_service(world.admin, world.service.id, ServicePatch(source=code))
    draft = await finish_revision(
        db,
        world.service.id,
        source=code,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL],
        minutes=50,
    )
    await svc.publish_revision(world.admin, world.service.id, draft.id)

    # The Assistant's read tools: the value is replaced by the secret's name ...
    actor = world.admin
    got = await get_service(GetServiceInput(service_id=world.service.id), actor=actor)
    assert LEAKED not in got.model_dump_json() and "[secret API_KEY]" in got.source
    version = await get_service_version(
        GetServiceVersionInput(service_id=world.service.id, revision_id=draft.id), actor=actor
    )
    assert LEAKED not in version.model_dump_json()
    assert "[secret API_KEY]" in version.source and "[secret API_KEY]" in version.diff_from_previous
    assert get_admin_tool("get_service") is not None
    # ... the audit rows of the save and the publish carry the redacted diff ...
    assert LEAKED not in json.dumps(audit.calls, default=str)
    assert "[secret API_KEY]" in audit.of(AdminActionType.SERVICE_UPDATED)[-1].source_diff
    assert "[secret API_KEY]" in audit.of(AdminActionType.SERVICE_PUBLISHED)[-1].source_diff
    # ... while the admin's own page and API still get the real source (they edit it).
    assert LEAKED in (await svc.get_service(world.service.id)).source


@pytest.mark.asyncio
async def test_short_secret_values_are_not_replaced(db, runner):
    from backend.admin_agent.tools.services import GetServiceInput, get_service

    world = await make_service_world(db, runner)
    await service_secrets.set_secret(world.admin, world.service.id, "PIN", "ab1")
    await svc.update_service(
        world.admin, world.service.id, ServicePatch(source="x = 'ab1'  # a short value\n")
    )
    got = await get_service(GetServiceInput(service_id=world.service.id), actor=world.admin)
    assert "ab1" in got.source and "[secret PIN]" not in got.source


@pytest.mark.asyncio
async def test_saving_code_with_a_credential_in_it_warns_without_blocking(db, runner):
    world = await _world_with_pasted_secret(db, runner)
    code = "\n".join(
        [
            "from collhive import tool",
            f'KEY = "{LEAKED}"',  # a stored secret's value (line 2)
            'password = "Tr0ub4dor&3-horse-battery-staple"',  # a long literal credential (3)
            'api_key: str = "abcd1234efgh5678ijkl9012"',  # (4)
            'token = context.secrets["API_KEY"]',  # not a literal: fine
            'password = ""',  # empty: fine
            'name = "just a normal string that is long enough to be text"',  # not a key name
        ]
    )
    saved = await svc.update_service(world.admin, world.service.id, ServicePatch(source=code))
    assert saved.source == code, "the save is not blocked"
    by_line = {w.line: w for w in saved.source_warnings}
    assert set(by_line) == {2, 3, 4}
    assert by_line[2].kind == "stored_secret" and "API_KEY" in by_line[2].message
    assert by_line[3].kind == "credential_literal" and by_line[4].kind == "credential_literal"
    for w in saved.source_warnings:
        assert LEAKED not in w.message and "Tr0ub4dor" not in w.message
    clean = await svc.update_service(
        world.admin, world.service.id, ServicePatch(source='token = context.secrets["API_KEY"]\n')
    )
    assert clean.source_warnings == []
    assert (await svc.get_service(world.service.id)).source_warnings == []


@pytest.mark.asyncio
async def test_what_a_successful_call_printed_to_stderr_is_not_stored(db, runner):
    """print() and stderr output is the author's debugging: it is kept only for a
    call that failed (where it explains why), never for one that succeeded."""
    from backend.sandbox_runner.schemas import CallResponse
    from backend.tests.fixtures.service_calls import document

    ok = CallResponse(
        outcome="completed",
        exit_code=0,
        stdout=document(ok=True, result="done", logs=[]) + "\n",
        stderr="printed the customer record SECRET-STDERR-41",
        duration_seconds=0.01,
    )
    runner.call_handler = lambda request: ok
    world = await make_service_world(db, runner)
    audit_event_id = uuid.uuid4()
    await drive(world, db, {"q": "x"}, audit_event_id=audit_event_id)
    (row,) = [r for r in await _rows(db, audit_event_id) if r.event_type == "service_call"]
    assert row.payload["outcome"] == "ok"
    assert "SECRET-STDERR" not in json.dumps(row.payload)
    assert "admin" not in row.payload or "stderr_tail" not in row.payload["admin"]
    # A failed call keeps it.
    failed = CallResponse(
        outcome="completed",
        exit_code=1,
        stdout=document(
            ok=False, kind="crash", type="KeyError", message="m", traceback="t", logs=[]
        )
        + "\n",
        stderr="why it died",
        duration_seconds=0.01,
    )
    runner.call_handler = lambda request: failed
    from pydantic_ai import ModelRetry

    bad_id = uuid.uuid4()
    with pytest.raises(ModelRetry):
        await drive(world, db, {"q": "y"}, audit_event_id=bad_id)
    (bad,) = [r for r in await _rows(db, bad_id) if r.event_type == "service_call"]
    assert bad.payload["admin"]["stderr_tail"] == "why it died"


@pytest.mark.asyncio
async def test_the_published_versions_image_is_protected_from_the_unused_image_prune(db, runner):
    """Employees run the published version's image, which may be older than the
    current definition's (a draft with other packages, a newer shim): the runner's
    7-day prune must keep it as well as the current one."""
    from backend.environments.image import image_tag
    from backend.services import environment_builds as builds

    world = await make_service_world(db, runner)
    older = "c" * 64
    await db.execute(
        text("UPDATE service_revisions SET image_hash = :h WHERE id = :i"),
        {"h": older, "i": world.revision.id},
    )
    tags = await builds.protected_image_tags()
    assert image_tag(str(world.service.id), older) in tags, "the published image"
    # Without a published version only the usual fallback rule applies.
    await db.execute(text("UPDATE services SET published_revision_id = NULL, published_at = NULL"))
    assert image_tag(str(world.service.id), older) not in await builds.protected_image_tags()


# --- the published version's image outlives a draft's build --------------------------------------


@pytest.mark.asyncio
async def test_a_drafts_successful_build_does_not_remove_the_published_versions_image(db, runner):
    """v1 is published; the admin saves a pip package (a
    draft, a new image). When the draft's build succeeds, the orchestrator removes
    the environment's EARLIER images - the published one must not be among them, or
    the next employee call waits for an on-demand rebuild (and can time out)."""
    from backend import orchestrator
    from backend.environments.image import image_tag
    from backend.services import environment_builds as builds

    world = await make_service_world(db, runner)
    published_image = world.revision.image_hash
    removed: list[str] = []

    async def record_removal(tag: str) -> None:
        removed.append(tag)

    runner.remove_image = record_removal
    await svc.update_service(
        world.admin, world.service.id, ServicePatch(pip_packages=["requests==2.32.3"])
    )
    while await orchestrator.run_once(lambda *_: runner):
        pass  # the draft's image build succeeds; earlier images are then removed

    current = await svc.get_service(world.service.id)
    assert current.image_hash != published_image
    tag = image_tag(str(world.service.id), published_image)
    assert tag not in removed, "the published version's image was removed"
    assert await builds.images_to_remove(world.service.id, current.image_hash, None) == []
    # Its build row is not stamped removed, and an employee call still runs.
    row = (
        await db.execute(
            text(
                "SELECT image_removed_at FROM environment_builds "
                "WHERE environment_id = :e AND image_hash = :h"
            ),
            {"e": world.service.id, "h": published_image},
        )
    ).scalar_one()
    assert row is None
    await drive(world, db, {"q": "x"})


@pytest.mark.asyncio
async def test_the_published_versions_build_row_survives_the_prune_even_when_old(db, runner):
    """`image_definition()` and the reconcile's rebuild read the published image's
    build row: pruning it (many newer builds) would leave employees' calls with
    "the revision's image or code is gone"."""
    from backend.constants import ENVIRONMENT_BUILDS_KEPT
    from backend.services import environment_builds as builds
    from backend.services import service_containers

    world = await make_service_world(db, runner)
    published_image = world.revision.image_hash
    # A draft moves the CURRENT definition on, so the published image is found only
    # through its own build row.
    await svc.update_service(
        world.admin, world.service.id, ServicePatch(pip_packages=["requests==2.32.3"])
    )
    # Its image was pruned off the host long ago (stamped), then many newer builds.
    await db.execute(
        text(
            "UPDATE environment_builds SET image_removed_at = now() - interval '30 days', "
            "created_at = now() - interval '30 days', finished_at = now() - interval '30 days' "
            "WHERE environment_id = :e AND image_hash = :h"
        ),
        {"e": world.service.id, "h": published_image},
    )
    for n in range(ENVIRONMENT_BUILDS_KEPT + 3):
        await db.execute(
            text(
                "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
                "packages, "
                "status, finished_at, image_removed_at, service_runtime_version) "
                "VALUES (gen_random_uuid(), :e, :h, 'debian:trixie-slim', '{}', 'failed', "
                "now(), NULL, 2)"
            ),
            {"e": world.service.id, "h": f"{n:064x}"},
        )
    await builds._prune(db, world.service.id)
    assert await service_containers.image_definition(world.service.id, published_image) is not None


@pytest.mark.asyncio
async def test_an_open_rebuild_of_the_published_version_keeps_its_own_image(db, runner):
    from backend.services import environment_builds as builds

    world = await make_service_world(db, runner)
    await _rebuild_row(db, world, image="c" * 64)  # a running rebuild of the published version
    await db.execute(
        text(
            "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
            "packages, "
            "status, finished_at, service_runtime_version) "
            "VALUES (gen_random_uuid(), :e, :h, 'debian:trixie-slim', '{}', 'succeeded', now(), 2)"
        ),
        {"e": world.service.id, "h": "c" * 64},
    )
    current = (await svc.get_service(world.service.id)).image_hash
    kept = {i.tag for i in await builds.images_to_remove(world.service.id, current, None)}
    assert not any(tag.endswith(":" + "c" * 64) for tag in kept)


@pytest.mark.asyncio
async def test_the_reconcile_says_so_when_it_cannot_rebuild_the_published_version(
    db, runner, shim_bump, caplog
):
    import logging

    world = await make_service_world(db, runner)
    await db.execute(
        text("DELETE FROM environment_builds WHERE environment_id = :e"), {"e": world.service.id}
    )
    shim_bump()
    with caplog.at_level(logging.WARNING):
        await service_revisions.reconcile_revisions()
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        str(world.service.id) in r.getMessage() and world.service.display_name in r.getMessage()
        for r in warned
    )


# --- the claim, the lock order ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rebuild_is_refused_at_the_claim_once_it_is_no_longer_the_published_ones(
    db, runner, shim_bump
):
    world = await make_service_world(db, runner)
    shim_bump()
    (queued,) = [i for i in await service_revisions.reconcile_revisions()]
    # An admin publishes another version before the orchestrator gets to it.
    newer = await _save_draft(db, world, "# newer\\n")
    await svc.publish_revision(world.admin, world.service.id, newer.id)
    claimed = await service_revisions.claim_next_revision()  # the new draft's, if any
    assert claimed is None or claimed.id != queued
    row = (
        await db.execute(
            text("SELECT status, error FROM service_revisions WHERE id = :i"), {"i": queued}
        )
    ).one()
    assert row.status == "failed" and "Superseded" in row.error


@pytest.mark.asyncio
async def test_finish_revision_locks_the_service_row_before_it_updates_the_revision(db, runner):
    """Saves lock the service row first; finish_revision used to update the revision
    row and only then take the service lock (in the prune): the opposite order, so a
    save and a finish could deadlock. Lock the service first."""
    from sqlalchemy import event

    world = await make_service_world(db, runner)
    row = await _rebuild_row(db, world, rebuild_of=None, image="d" * 64)
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        await service_revisions.finish_revision(row.id, tools=[SEARCH_TOOL], error=None)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    lock = next(i for i, s in enumerate(seen) if "FROM services" in s and "FOR UPDATE" in s)
    update = next(i for i, s in enumerate(seen) if s.startswith("UPDATE service_revisions"))
    assert lock < update
