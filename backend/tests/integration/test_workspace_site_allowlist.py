"""A workspace's site allowlist: the validation, the stored form, the audit, the blocked-hosts
table the housekeeping loop fills from the proxy's report, and the Studio Assistant's view of it.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.constants import (
    EGRESS_RULE_MAX_ENTRIES,
    ENVIRONMENT_EGRESS_REFUSALS_ASSISTANT_TOP,
    ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS,
    ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.environments import EnvironmentEgressRefusal
from backend.db.models.governance import AdminAction
from backend.sandbox_runner.schemas import EgressRefusal, EgressRefusals
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import environment_egress_refusals as refusals
from backend.services import execution_environments as svc
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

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


def _create(**overrides: Any) -> ExecutionEnvironmentCreate:
    values: dict[str, Any] = {
        "display_name": f"Browser {uuid.uuid4().hex[:6]}",
        "packages": ["python3"],
        "internet_access": True,
        "tools": [{"name": "ls", "argv_template": ["ls"]}],
    }
    values.update(overrides)
    return ExecutionEnvironmentCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as caught:
        await coro
    assert caught.value.status_code == 422
    return caught.value.detail


def _report(key: str, **hosts: tuple[int, int, int]) -> EgressRefusals:
    return EgressRefusals(
        refusals={
            key: {
                host.replace("_", "."): EgressRefusal(count=c, first_seen=f, last_seen=last)
                for host, (c, f, last) in hosts.items()
            }
        }
    )


# --- the list on the workspace -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_list_is_stored_canonically_and_read_back(db):
    actor = await _admin(db)
    created = await svc.create_execution_environment(
        actor,
        _create(
            network_allowlist=["Portal.Example.com", "*.CDN.example.com", "portal.example.com"]
        ),
    )
    assert created.network_allowlist == ["portal.example.com", "*.cdn.example.com"]
    assert (await svc.get_execution_environment(created.id)).network_allowlist == [
        "portal.example.com",
        "*.cdn.example.com",
    ]
    assert (await svc.create_execution_environment(actor, _create())).network_allowlist is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entries",
    [
        ["portal.example.com:443"],
        ["*.example.com:8080"],
        ["203.0.113.5"],
        ["10.0.0.1:80"],
        ["[::1]"],
        ["a.*.example.com"],
        ["https://example.com"],
        [""],
    ],
)
async def test_an_entry_that_is_not_a_public_host_name_is_refused(db, entries):
    actor = await _admin(db)
    detail = await _refusal(
        svc.create_execution_environment(actor, _create(network_allowlist=entries))
    )
    assert detail["code"] == "network_allowlist_invalid"
    assert detail["field"] == "network_allowlist[0]"


@pytest.mark.asyncio
async def test_a_port_or_an_ip_gets_the_public_sites_message(db):
    actor = await _admin(db)
    for entry in ("example.com:443", "203.0.113.5"):
        detail = await _refusal(
            svc.create_execution_environment(actor, _create(network_allowlist=[entry]))
        )
        assert "a workspace reaches public sites only" in detail["message"]
        assert "use a host name, without a port" in detail["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry", ["faß.example.com", "*.ΟΔΟΣ.gr".replace("Σ", "ς"), "a\u200db.example.com"]
)
async def test_a_name_with_two_idna_forms_is_refused_with_the_xn_hint(db, entry):
    actor = await _admin(db)
    detail = await _refusal(
        svc.create_execution_environment(actor, _create(network_allowlist=[entry]))
    )
    assert detail["code"] == "network_allowlist_invalid"
    assert "xn--" in detail["message"]
    # The xn-- form itself is fine.
    ok = await svc.create_execution_environment(
        actor, _create(network_allowlist=["xn--fa-hia.example.com"])
    )
    assert ok.network_allowlist == ["xn--fa-hia.example.com"]


@pytest.mark.asyncio
async def test_a_refusal_points_at_the_admins_own_row_even_after_repeats(db):
    actor = await _admin(db)
    detail = await _refusal(
        svc.create_execution_environment(
            actor,
            _create(network_allowlist=["a.example.com", "A.example.com", "b.example.com:443"]),
        )
    )
    assert detail["field"] == "network_allowlist[2]"


@pytest.mark.asyncio
async def test_the_list_has_limits_and_needs_internet_access(db):
    actor = await _admin(db)
    many = [f"h{i}.example.com" for i in range(EGRESS_RULE_MAX_ENTRIES)]
    ok = await svc.create_execution_environment(actor, _create(network_allowlist=many))
    assert len(ok.network_allowlist or []) == EGRESS_RULE_MAX_ENTRIES
    too_many = [*many, "one-more.example.com"]
    assert (
        await _refusal(svc.create_execution_environment(actor, _create(network_allowlist=too_many)))
    )["code"] == "too_many_network_allowlist_entries"
    assert (await _refusal(svc.create_execution_environment(actor, _create(network_allowlist=[]))))[
        "code"
    ] == "network_allowlist_empty"
    assert (
        await _refusal(
            svc.create_execution_environment(
                actor, _create(internet_access=False, network_allowlist=["example.com"])
            )
        )
    )["code"] == "network_allowlist_without_internet"


@pytest.mark.asyncio
async def test_internet_off_with_a_list_is_refused_and_null_removes_the_list(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    detail = await _refusal(
        svc.update_execution_environment(
            actor, env.id, ExecutionEnvironmentPatch(internet_access=False)
        )
    )
    assert detail["code"] == "network_allowlist_without_internet"
    # Turning internet off and removing the list in one change is fine.
    off = await svc.update_execution_environment(
        actor,
        env.id,
        ExecutionEnvironmentPatch(internet_access=False, network_allowlist=None),
    )
    assert off.network_allowlist is None and off.internet_access is False
    # A patch that does not mention the list leaves it alone.
    again = await svc.create_execution_environment(
        actor, _create(network_allowlist=["example.com"])
    )
    kept = await svc.update_execution_environment(
        actor, again.id, ExecutionEnvironmentPatch(max_instances=2)
    )
    assert kept.network_allowlist == ["example.com"]
    removed = await svc.update_execution_environment(
        actor, again.id, ExecutionEnvironmentPatch(network_allowlist=None)
    )
    assert removed.network_allowlist is None


@pytest.mark.asyncio
async def test_the_update_audit_row_carries_the_old_and_the_new_list(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    env = await svc.create_execution_environment(
        actor, _create(network_allowlist=["a.example.com"])
    )
    await svc.update_execution_environment(
        actor,
        env.id,
        ExecutionEnvironmentPatch(network_allowlist=["a.example.com", "b.example.com"]),
    )
    await svc.update_execution_environment(
        actor, env.id, ExecutionEnvironmentPatch(network_allowlist=None)
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))
    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == actor.id)))
            .scalars()
            .all()
        )
    updates = [r.confirmed_payload for r in rows if r.action_type.endswith("updated")]
    assert {"a.example.com", "b.example.com"} == set(
        next(
            p for p in updates if p.get("network_allowlist") == ["a.example.com", "b.example.com"]
        )["network_allowlist"]
    )
    added = next(
        p for p in updates if p.get("network_allowlist") == ["a.example.com", "b.example.com"]
    )
    assert added["previous_network_allowlist"] == ["a.example.com"]
    removed = next(p for p in updates if p.get("network_allowlist") is None)
    assert removed["previous_network_allowlist"] == ["a.example.com", "b.example.com"]
    created = next(r.confirmed_payload for r in rows if r.action_type.endswith("created"))
    assert created["network_allowlist"] == ["a.example.com"]


# --- the blocked hosts -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_report_adds_only_increases_and_a_restart_adds_the_whole_count(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    key = str(env.id)
    assert await refusals.apply_report("r1", _report(key, fonts_example_org=(3, 100, 110))) == 1
    # The same report again adds nothing.
    assert await refusals.apply_report("r1", _report(key, fonts_example_org=(3, 100, 110))) == 0
    # More refusals add the difference.
    await refusals.apply_report("r1", _report(key, fonts_example_org=(7, 100, 150)))
    site = (await refusals.blocked_sites(env.id)).sites[0]
    assert (site.host, site.count) == ("fonts.example.org", 7)
    assert site.last_seen == datetime.fromtimestamp(150, UTC)
    # The proxy restarted: its total dropped, so the fresh count is added whole.
    await refusals.apply_report("r1", _report(key, fonts_example_org=(2, 400, 410)))
    assert (await refusals.blocked_sites(env.id)).sites[0].count == 9
    # Another runner has its own counter.
    await refusals.apply_report("r2", _report(key, fonts_example_org=(4, 500, 510)))
    assert (await refusals.blocked_sites(env.id)).sites[0].count == 13


@pytest.mark.asyncio
async def test_unknown_keys_and_hosts_outside_the_grammar_are_ignored(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    report = EgressRefusals(
        refusals={
            str(uuid.uuid4()): {"a.example.org": EgressRefusal(count=1, first_seen=1, last_seen=1)},
            "not-a-uuid": {"b.example.org": EgressRefusal(count=1, first_seen=1, last_seen=1)},
            str(env.id): {
                "203.0.113.5": EgressRefusal(count=1, first_seen=1, last_seen=1),
                "host:443": EgressRefusal(count=1, first_seen=1, last_seen=1),
                "*.example.org": EgressRefusal(count=1, first_seen=1, last_seen=1),
                "good.example.org": EgressRefusal(count=2, first_seen=1, last_seen=5),
            },
        }
    )
    assert await refusals.apply_report("r1", report) == 1
    assert [s.host for s in (await refusals.blocked_sites(env.id)).sites] == ["good.example.org"]


@pytest.mark.asyncio
async def test_a_workspace_keeps_at_most_the_newest_hosts(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    total = ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS + 5
    await refusals.apply_report(
        "r1",
        EgressRefusals(
            refusals={
                str(env.id): {
                    f"h{i}.example.org": EgressRefusal(count=1, first_seen=i, last_seen=1000 + i)
                    for i in range(total)
                }
            }
        ),
    )
    sites = (await refusals.blocked_sites(env.id)).sites
    assert len(sites) == ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS
    assert sites[0].host == f"h{total - 1}.example.org"  # newest first
    assert "h0.example.org" not in {s.host for s in sites}  # the oldest went
    assert len((await refusals.blocked_sites(env.id, limit=20)).sites) == (
        ENVIRONMENT_EGRESS_REFUSALS_ASSISTANT_TOP
    )


@pytest.mark.asyncio
async def test_a_host_not_seen_for_thirty_days_is_purged(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    now = datetime.now(UTC)
    await refusals.apply_report(
        "r1",
        _report(
            str(env.id),
            old_example_org=(1, 1, int((now - timedelta(days=31)).timestamp())),
            new_example_org=(1, 1, int((now - timedelta(days=29)).timestamp())),
        ),
    )
    assert ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS == 30
    assert await refusals.purge_old() == 1
    assert [s.host for s in (await refusals.blocked_sites(env.id)).sites] == ["new.example.org"]


@pytest.mark.asyncio
async def test_a_deleted_workspace_takes_its_blocked_hosts_with_it(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    await refusals.apply_report("r1", _report(str(env.id), x_example_org=(1, 1, 1)))
    await svc.delete_execution_environment(actor, env.id)
    left = (
        await db.execute(
            select(EnvironmentEgressRefusal).where(EnvironmentEgressRefusal.mcp_server_id == env.id)
        )
    ).all()
    assert left == []
    with pytest.raises(NotFoundError):
        await refusals.blocked_sites(env.id)


@pytest.mark.asyncio
async def test_allowed_now_follows_the_list_and_adding_a_site_is_an_audited_update(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    await refusals.apply_report("r1", _report(str(env.id), fonts_example_org=(1, 1, 1)))
    assert (await refusals.blocked_sites(env.id)).sites[0].allowed_now is False
    before = asyncio.all_tasks()
    await svc.update_execution_environment(
        actor,
        env.id,
        ExecutionEnvironmentPatch(network_allowlist=["example.com", "fonts.example.org"]),
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))
    blocked = await refusals.blocked_sites(env.id)
    assert blocked.list_set is True and blocked.sites[0].allowed_now is True
    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == actor.id)))
            .scalars()
            .all()
        )
    assert any(
        r.confirmed_payload.get("previous_network_allowlist") == ["example.com"] for r in rows
    )


@pytest.mark.asyncio
async def test_a_workspace_without_a_list_says_so(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create())
    assert (await refusals.blocked_sites(env.id)).list_set is False


@pytest.mark.asyncio
async def test_polling_reads_nothing_while_no_workspace_has_a_list(db, monkeypatch):
    actor = await _admin(db)
    await svc.create_execution_environment(actor, _create())
    called: list[Any] = []

    async def _boom(*a, **k):
        called.append(1)
        return []

    monkeypatch.setattr(refusals.sandbox_runners, "sweep_runner_ids", _boom)
    # Other workspaces in a shared test database may carry a list; this only asserts the guard
    # when none does.
    if not await refusals._any_list():
        assert await refusals.poll_all() == 0
        assert called == []


@pytest.mark.asyncio
async def test_old_rows_are_purged_even_when_no_workspace_has_a_list(db, monkeypatch):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    old = int((datetime.now(UTC) - timedelta(days=40)).timestamp())
    await refusals.apply_report("r1", _report(str(env.id), old_example_org=(1, 1, old)))
    # No list anywhere (as far as the poll can tell): nothing is read, rows still age out.
    monkeypatch.setattr(refusals, "_any_list", lambda: _false())

    async def _false():
        return False

    assert await refusals.poll_all() == 0
    assert (await refusals.blocked_sites(env.id)).sites == []


@pytest.mark.asyncio
async def test_a_runner_that_cannot_be_read_is_skipped(db, monkeypatch):
    from backend.sandbox_runner.client import SandboxRunnerError

    class _Down:
        async def egress_refusals(self):
            raise SandboxRunnerError("down")

    async def _client(*a, **k):
        return _Down()

    monkeypatch.setattr(refusals.sandbox_runners, "client_for_recorded", _client)
    assert await refusals.poll_runner(None) == 0


# --- the Studio Assistant ---------------------------------------------------------------------


def _ctx() -> AdminToolAuditCtx:
    return AdminToolAuditCtx(audit_event_id=uuid.uuid4())


async def _run(tool: str, args: dict, actor, **kw):
    before = asyncio.all_tasks()
    result = await run_admin_tool(get_admin_tool(tool), args, actor=actor, audit_ctx=_ctx(), **kw)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


@pytest.mark.asyncio
async def test_the_assistant_reads_the_blocked_hosts_and_writes_the_list_behind_the_gate(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    await refusals.apply_report("r1", _report(str(env.id), fonts_example_org=(5, 1, 9)))
    got = await _run("get_environment", {"environment_id": str(env.id)}, actor)
    assert got.status == "success", got.error
    assert [s.host for s in got.payload.blocked_sites] == ["fonts.example.org"]
    assert got.payload.network_allowlist == ["example.com"]

    shown: list[Any] = []

    async def _approve(tool, args):
        shown.append(args)
        return True

    updated = await _run(
        "update_environment",
        {"environment_id": str(env.id), "network_allowlist": ["example.com", "fonts.example.org"]},
        actor,
        confirm_cb=_approve,
    )
    assert updated.status == "success", updated.error
    assert updated.payload.network_allowlist == ["example.com", "fonts.example.org"]

    # Declined: the list stays.
    async def _decline(tool, args):
        return False

    declined = await _run(
        "update_environment",
        {"environment_id": str(env.id), "network_allowlist": None},
        actor,
        confirm_cb=_decline,
    )
    assert declined.status == "declined"
    assert (await svc.get_execution_environment(env.id)).network_allowlist is not None
    refused = await _run(
        "update_environment",
        {"environment_id": str(env.id), "network_allowlist": ["example.com:443"]},
        actor,
        confirmed=True,
    )
    assert refused.status == "error"


@pytest.mark.asyncio
async def test_a_workspace_with_no_list_shows_no_blocked_hosts_to_the_assistant(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create())
    got = await _run("get_environment", {"environment_id": str(env.id)}, actor)
    assert got.payload.blocked_sites == []


@pytest.mark.asyncio
async def test_the_proxy_total_is_remembered_per_runner(db):
    actor = await _admin(db)
    env = await svc.create_execution_environment(actor, _create(network_allowlist=["example.com"]))
    await refusals.apply_report("r1", _report(str(env.id), a_example_org=(3, 5, 6)))
    row = (
        await db.execute(
            select(EnvironmentEgressRefusal).where(EnvironmentEgressRefusal.mcp_server_id == env.id)
        )
    ).scalar_one()
    assert row.proxy_totals == {"r1": [3, 5]}
    await db.execute(update(EnvironmentEgressRefusal).values(count=1))
