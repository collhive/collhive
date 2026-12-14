"""The ``mutating`` classification of one dispatched (server, tool) (moved here
from ``backend.agents.groups.base`` so the chokepoint, the admin listing and the
automation builder decide "this tool is a write" the same way)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from backend.mcp_client.mutating import infer_mutating
from backend.rbac.enforce import check_skill_access
from backend.services import _group_subagent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import Skill


async def mutating_for_call(
    db: AsyncSession,
    skill: Skill | None,
    mcp_server_id: UUID,
    mcp_tool: str,
    user_id: UUID | None,
    *,
    personal: bool,
) -> bool | None:
    """Resolve the ``mutating`` classification for one dispatched (server, tool).

    The classification lives on the ``skill_tools`` JOIN
    ROW, not on the skill — see migration 0083's docstring for why (the
    flag is an explicit ADMIN OVERRIDE, and leaving it skill-scoped let a
    second skill declaring the SAME (server, tool) silently bypass another
    skill's override).

    Resolution, freshly queried (never cached — same rationale as
    re-checking RBAC/the declared-tool-set on every call rather than
    trusting a turn-start snapshot):

      - The declared row for this exact ``(mcp_server_id, mcp_tool)`` pair
        has a non-NULL ``mutating`` → that value wins outright (the
        override).
      - Otherwise (no override set on the row, or — defensively — the pair
        isn't found among *skill*'s declared rows at all) → computed LIVE
        via ``backend.mcp_client.mutating.infer_mutating`` (which reuses
        ``_mutating_from_annotations`` for native_mcp/local servers, and the
        HTTP-method mapping for wrapper servers).

    **Strictest across the granting declarations, for a
    PERSONAL skill only** (*personal*: the run's persona is a private one,
    where personal skills live): a personal skill's own
    declared row never carries
    an override (employees cannot set one — see
    ``backend.services.personal_skills``), so its own resolution is always
    the live inference above. That alone would let a personal
    re-declaration of a pair dodge a granting non-personal skill's own
    ``mutating=true`` OVERRIDE under the read-only ceiling — the
    per-declaration bypass, extended to personal skills, which this
    closes: when *skill* is personal and its own resolution is
    not already ``True``/``None`` (i.e. only when it resolves ``False``,
    read-only), every shared, reachable-by-*user_id* skill (offered by a
    shared persona the user is connected to) that ALSO
    declares this exact pair (``_group_subagent.declaring_shared_skills``)
    is consulted too
    (recursively, via this same function — terminates in one level, since
    those skills are never personal). Fail-safe: if ANY of them resolves
    other than explicit ``False``, the pair is ``True`` (mutating) —  only
    when every reachable granting declaration agrees it's read-only does the
    personal skill's own tool read as read-only. A personal skill with NO
    reachable granting declaration left (capability revoked) falls back to
    its own live resolution here; the per-call ``capability_revoked`` gate
    in ``_check_dispatch_guards`` (which runs after this in the ceiling
    check, and always before actual dispatch) is what denies that call
    outright — this function's job is only classification, never the deny
    itself.
    """
    if skill is None:
        # A tool the persona attaches — no skill
        # declaration, so no admin override to read; classified live.
        return await infer_mutating(db, mcp_server_id, mcp_tool)

    rows = await _group_subagent.declared_tools_for_skill(db, skill.id)
    row = next(
        (r for r in rows if r.mcp_server_id == mcp_server_id and r.mcp_tool == mcp_tool),
        None,
    )
    if row is not None and row.mutating is not None:
        return row.mutating

    own = await infer_mutating(db, mcp_server_id, mcp_tool)

    if not personal:
        return own

    if own is not False or user_id is None:
        # (No employee - the admin's "Writes" badge - means no personal skill either.)
        return own

    candidates = await _group_subagent.declaring_shared_skills(db, user_id, mcp_server_id, mcp_tool)
    for candidate in candidates:
        if not await check_skill_access(user_id, candidate.id, db):
            continue
        candidate_value = await mutating_for_call(
            db, candidate, mcp_server_id, mcp_tool, user_id, personal=False
        )
        if candidate_value is not False:
            return True
    return False
