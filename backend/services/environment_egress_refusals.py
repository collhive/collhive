"""The hosts a workspace's site allowlist refused: the backend half.

The egress proxy counts, per workspace (``report_key`` = the environment's id), the host names its
rule refused and writes the cumulative totals to a file its runner serves at
``GET /egress/refusals`` (``backend/egress_proxy/refusal_report.py``). The housekeeping loop calls
``poll_all`` every ``ENVIRONMENT_EGRESS_REFUSALS_POLL_SECONDS``: it reads every runner's report
and adds the INCREASES into ``environment_egress_refusals`` (one row per workspace and host).

A proxy restart resets its counters, so each row keeps, per runner, the last total seen and the
``first_seen`` the proxy reported with it (``proxy_totals``): a total that dropped, or a
``first_seen`` that changed (a host the proxy dropped at its cap and saw again), is a fresh count
and is added whole, never as a negative or a repeat. At most
``ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS`` hosts are kept per workspace (the oldest ``last_seen``
goes) and a host not seen for ``ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS`` days is deleted
(``purge_old``). Only host names that pass the workspace entry grammar are stored; nothing else
the report holds is read.

``blocked_sites`` is what Studio's "Blocked sites" card and the Studio Assistant read; adding a
host to the list is an ordinary update of the workspace (``update_execution_environment``), so it
is audited like any other change.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select

from backend.constants import (
    ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS,
    ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS,
)
from backend.db.models.environments import EnvironmentEgressRefusal, ExecutionEnvironment
from backend.egress_proxy.sandbox_rules import RuleError, allowlist_rule, parse_public_entry
from backend.sandbox_runner.client import SandboxRunnerError
from backend.sandbox_runner.schemas import EgressRefusals
from backend.schemas.execution_environments import BlockedSiteResponse, BlockedSitesResponse
from backend.services import sandbox_runners
from backend.services._session import session
from backend.services.errors import NotFoundError

logger = logging.getLogger(__name__)

_IMPLICIT = "implicit"


def _moment(seconds: int) -> datetime:
    return datetime.fromtimestamp(max(seconds, 0), UTC)


def _merge(
    row: EnvironmentEgressRefusal | None,
    *,
    environment_id: UUID,
    host: str,
    runner: str,
    total: int,
    first_seen: int,
    last_seen: int,
) -> EnvironmentEgressRefusal | None:
    """The row after one proxy reading (a new one when *row* is None), or None when the
    reading adds nothing (the same total again)."""
    seen = row.proxy_totals.get(runner) if row is not None else None
    if (
        isinstance(seen, list)
        and len(seen) == 2
        and seen[1] == first_seen
        and isinstance(seen[0], int)
        and total >= seen[0]
    ):
        delta = total - seen[0]  # the same count carrying on
    else:
        delta = total  # first reading, a restart, or a host the proxy forgot and saw again
    if row is None:
        return EnvironmentEgressRefusal(
            mcp_server_id=environment_id,
            host=host,
            count=max(delta, 1),
            first_seen=_moment(first_seen),
            last_seen=_moment(last_seen),
            proxy_totals={runner: [total, first_seen]},
        )
    if delta <= 0:
        return None
    row.count = row.count + delta
    row.first_seen = min(row.first_seen, _moment(first_seen))
    row.last_seen = max(row.last_seen, _moment(last_seen))
    row.proxy_totals = {**row.proxy_totals, runner: [total, first_seen]}
    return row


async def apply_report(runner_key: str, report: EgressRefusals) -> int:
    """Add one runner's report into the table; returns how many rows changed. A key that is not
    a workspace, or a host outside the entry grammar, is ignored."""
    changed = 0
    async with session() as db:
        known = set(
            (
                await db.execute(
                    select(ExecutionEnvironment.id).where(
                        ExecutionEnvironment.id.in_(_uuids(report.refusals))
                    )
                )
            )
            .scalars()
            .all()
        )
        for key, hosts in report.refusals.items():
            try:
                environment_id = UUID(key)
            except ValueError:
                continue
            if environment_id not in known:
                continue
            rows = {
                r.host: r
                for r in (
                    await db.execute(
                        select(EnvironmentEgressRefusal).where(
                            EnvironmentEgressRefusal.mcp_server_id == environment_id
                        )
                    )
                )
                .scalars()
                .all()
            }
            for host, entry in hosts.items():
                try:
                    name = str(parse_public_entry(host))
                except RuleError:
                    continue
                if name.startswith("*") or name != host:
                    continue
                merged = _merge(
                    rows.get(name),
                    environment_id=environment_id,
                    host=name,
                    runner=runner_key,
                    total=entry.count,
                    first_seen=entry.first_seen,
                    last_seen=entry.last_seen,
                )
                if merged is None:
                    continue
                if name not in rows:
                    db.add(merged)
                    rows[name] = merged
                changed += 1
            await db.flush()
            await _trim(db, environment_id)
        await db.commit()
    return changed


def _uuids(refusals: dict[str, Any]) -> list[UUID]:
    found: list[UUID] = []
    for key in refusals:
        try:
            found.append(UUID(key))
        except ValueError:
            continue
    return found


async def _trim(db: Any, environment_id: UUID) -> None:
    """Keep the newest ``ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS`` hosts of a workspace."""
    keep = (
        select(EnvironmentEgressRefusal.host)
        .where(EnvironmentEgressRefusal.mcp_server_id == environment_id)
        .order_by(EnvironmentEgressRefusal.last_seen.desc(), EnvironmentEgressRefusal.host)
        .limit(ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS)
    )
    await db.execute(
        delete(EnvironmentEgressRefusal).where(
            EnvironmentEgressRefusal.mcp_server_id == environment_id,
            EnvironmentEgressRefusal.host.not_in(keep),
        )
    )


async def purge_old(*, now: datetime | None = None) -> int:
    """Delete the hosts not seen for ``ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS`` days."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS)
    async with session() as db:
        result = await db.execute(
            delete(EnvironmentEgressRefusal).where(EnvironmentEgressRefusal.last_seen < cutoff)
        )
        await db.commit()
        return int(result.rowcount or 0)


async def _any_list() -> bool:
    async with session() as db:
        return bool(
            (
                await db.execute(
                    select(ExecutionEnvironment.id)
                    .where(ExecutionEnvironment.network_allowlist.is_not(None))
                    .limit(1)
                )
            ).first()
        )


async def poll_runner(runner_id: UUID | None) -> int:
    """Read one runner's report and add it. A runner that cannot be reached, or predates the
    route, is skipped (its totals stay as they were)."""
    try:
        client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
        report = await client.egress_refusals()
    except SandboxRunnerError as exc:
        logger.debug("egress refusals: runner %s not read (%s)", runner_id, exc)
        return 0
    return await apply_report(str(runner_id) if runner_id is not None else _IMPLICIT, report)


async def poll_all() -> int:
    """One pass over every runner (the housekeeping loop's): nothing is read while no workspace
    has a site list (old rows are purged regardless). One failing runner never stops the others.
    Returns the rows changed."""
    # Old rows go whether or not a list is still set (a workspace that dropped its list keeps
    # its rows until they age out).
    await purge_old()
    if not await _any_list():
        return 0
    changed = 0
    for runner_id in await sandbox_runners.sweep_runner_ids():
        try:
            changed += await poll_runner(runner_id)
        except Exception:
            logger.exception("egress refusals: reading runner %s failed", runner_id)
    return changed


async def blocked_sites(environment_id: UUID, *, limit: int | None = None) -> BlockedSitesResponse:
    """The refused hosts of a workspace, newest first. ``allowed_now`` marks a host its list
    covers today (the admin added it since). ``NotFoundError`` for an id that is not a
    workspace."""
    async with session() as db:
        environment = await db.get(ExecutionEnvironment, environment_id)
        if environment is None:
            raise NotFoundError("Execution environment not found")
        covers = None
        if environment.network_allowlist:
            try:
                covers = allowlist_rule(environment.network_allowlist, public_only=True)
            except RuleError:
                covers = None
        query = (
            select(EnvironmentEgressRefusal)
            .where(EnvironmentEgressRefusal.mcp_server_id == environment_id)
            .order_by(EnvironmentEgressRefusal.last_seen.desc(), EnvironmentEgressRefusal.host)
        )
        if limit is not None:
            query = query.limit(limit)
        rows = (await db.execute(query)).scalars().all()
        return BlockedSitesResponse(
            list_set=environment.network_allowlist is not None,
            sites=[
                BlockedSiteResponse(
                    host=r.host,
                    count=r.count,
                    first_seen=r.first_seen,
                    last_seen=r.last_seen,
                    allowed_now=covers is not None and covers.access(r.host, 443) is not None,
                )
                for r in rows
            ],
        )


__all__ = ["apply_report", "blocked_sites", "poll_all", "poll_runner", "purge_old"]
