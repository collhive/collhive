"""Security profiles — admin CRUD, assignment and warnings.

HTTP-agnostic, like every service here: raises only ``ServiceError``
subclasses and is called by both the REST adapters
(``backend/api/admin/security_profiles.py``, ``backend/api/admin/users.py``)
and the Admin Control tools (``backend/admin_agent/tools/
security_profiles.py`` / ``security_profiles_write.py``), so both entry
paths write identical rows and identical audit rows.

What a profile does at runtime lives in ``backend.rbac.enforce`` (the single
gate) and ``backend.rbac.profile_rules`` (the pure rules, including drift);
this module only stores profiles and reports on them. Warnings are computed
at read time from the current manifests — nothing about drift is stored:

  - on a profile (``get_security_profile``): every tool entry that does not
    resolve against its server's current manifest (``unresolvable_deny``,
    ``allow_not_in_manifest``);
  - on a user (``list_user_profile_warnings`` and the users list's
    ``profile_warnings`` count): an empty whitelist-mode server list, and
    each ``unresolvable_deny`` entry of the user's profile.

A profile restricts MCP servers and tools only, plus the chat policy
(maintainer, 2026-09-24, on migration 0109 dropped the skill list,
``restrict_skills`` and the skill-level user warnings).

Rules decided here:

- **Names** are unique ignoring case and surrounding whitespace (the
  ``personas.name`` rule); the SELECT pre-check is the primary gate,
  ``ix_security_profiles_name_lower_unique`` the race backstop, both
  surfacing as ``ConflictError`` (409).
- **Lists are written whole** (see ``backend.schemas.security_profiles``);
  a duplicate target in one request, or an unknown server, is a
  ``ValidationError`` (422). A tool name need not be in the manifest (the
  admin page's free-text escape) — that is exactly a drift warning.
- **Deleting a profile un-assigns its users** (``ON DELETE SET NULL``) — it
  never refuses; the audit row records how many users it had.
- **The dev-bypass seed user** is refused (409) while the
  bypass is off, like every other per-user admin operation.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    BuiltinTool,
    McpServerKind,
    ProfileEffect,
)
from backend.db.models.configuration import McpServer
from backend.db.models.identity import User
from backend.db.models.security_profiles import (
    SecurityProfile,
    SecurityProfileServer,
    SecurityProfileTool,
)
from backend.rbac.profile_rules import ProfileRules
from backend.schemas.security_profiles import (
    SecurityProfileCreate,
    SecurityProfileListItem,
    SecurityProfileResponse,
    SecurityProfileServerEntry,
    SecurityProfileServerEntryIn,
    SecurityProfileToolEntry,
    SecurityProfileToolEntryIn,
    SecurityProfileUpdate,
    SecurityProfileWarning,
    UserProfileWarning,
)
from backend.services import _rbac_enforce
from backend.services._automations_shared import integrity_error_constraint_name
from backend.services._dev_seed import (
    DEV_SSO_SUBJECT,
    dev_auth_bypass_enabled,
    is_dev_seed_user,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.effective_access import effective_profile_id
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NAME_UNIQUE_INDEX = "ix_security_profiles_name_lower_unique"

_DEV_SEED_USER_HIDDEN_MESSAGE = (
    "The dev-auth-bypass seed user is hidden while DEV_AUTH_BYPASS is off for this "
    "backend; its security profile can't be viewed or changed."
)
_CHAT_POLICY_FIELDS = (
    "chat_policy_override",
    "chat_policy_enabled",
    "chat_policy_whitelist",
    "chat_policy_blacklist",
    "chat_policy_refusal_message",
)


def _name_conflict(name: str) -> ConflictError:
    return ConflictError(
        f"A security profile named {name!r} already exists — profile names must be "
        "unique, regardless of letter case."
    )


async def _check_name_free(db: AsyncSession, name: str, *, exclude_id: UUID | None) -> None:
    stmt = select(SecurityProfile.name).where(
        func.lower(func.btrim(SecurityProfile.name)) == func.lower(func.btrim(name))
    )
    if exclude_id is not None:
        stmt = stmt.where(SecurityProfile.id != exclude_id)
    existing = (await db.execute(stmt)).scalars().first()
    if existing is not None:
        raise _name_conflict(existing)


def _clean_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValidationError("name must not be blank")
    return name


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


async def _validate_lists(
    db: AsyncSession,
    servers: list[SecurityProfileServerEntryIn] | None,
    tools: list[SecurityProfileToolEntryIn] | None,
) -> None:
    server_ids = {e.mcp_server_id for e in servers or []} | {e.mcp_server_id for e in tools or []}
    if servers is not None and len({e.mcp_server_id for e in servers}) != len(servers):
        raise ValidationError("A server may appear only once in a profile's server list.")
    if tools is not None and len({(e.mcp_server_id, e.mcp_tool) for e in tools}) != len(tools):
        raise ValidationError("A tool may appear only once in a profile's tool list.")
    if server_ids:
        found = set(
            (await db.execute(select(McpServer.id).where(McpServer.id.in_(server_ids))))
            .scalars()
            .all()
        )
        missing = server_ids - found
        if missing:
            raise ValidationError(f"Unknown MCP server id(s): {sorted(str(m) for m in missing)}")
    # A tool entry on the built-in tools server must name a real
    # built-in tool (the library is closed and defined in code, so unlike
    # another server's drifting manifest an unknown name can only be a typo).
    tool_server_ids = {e.mcp_server_id for e in tools or []}
    builtin_ids: set = set()
    if tool_server_ids:
        builtin_ids = set(
            (
                await db.execute(
                    select(McpServer.id).where(
                        McpServer.id.in_(tool_server_ids), McpServer.kind == McpServerKind.BUILTIN
                    )
                )
            )
            .scalars()
            .all()
        )
    known = {t.value for t in BuiltinTool}
    unknown = sorted({e.mcp_tool for e in tools or [] if e.mcp_server_id in builtin_ids} - known)
    if unknown:
        raise ValidationError(
            f"Not a built-in tool: {', '.join(unknown)} "
            f"(built-in tools: {', '.join(sorted(known))})"
        )


def _resolve_restrict(explicit: bool | None, current: bool, has_allow: bool, *, kind: str) -> bool:
    """The effective whitelist flag for one kind: an
    unset flag turns on by itself once the list has an allow entry (adding
    the first allow entry enables whitelist mode); explicitly turning it off
    while allow entries remain is refused — they would mean nothing."""
    if explicit is None:
        return current or has_allow
    if not explicit and has_allow:
        raise ValidationError(
            f"restrict_{kind} cannot be off while the {kind} list has allow entries — "
            "remove the allow entries first (with restrict off, allow entries mean nothing)."
        )
    return explicit


async def _replace_lists(
    db: AsyncSession,
    profile_id: UUID,
    servers: list[SecurityProfileServerEntryIn] | None,
    tools: list[SecurityProfileToolEntryIn] | None,
) -> None:
    if servers is not None:
        await db.execute(
            delete(SecurityProfileServer).where(SecurityProfileServer.profile_id == profile_id)
        )
        db.add_all(
            SecurityProfileServer(
                profile_id=profile_id, mcp_server_id=e.mcp_server_id, effect=e.effect
            )
            for e in servers
        )
    if tools is not None:
        await db.execute(
            delete(SecurityProfileTool).where(SecurityProfileTool.profile_id == profile_id)
        )
        db.add_all(
            SecurityProfileTool(
                profile_id=profile_id,
                mcp_server_id=e.mcp_server_id,
                mcp_tool=e.mcp_tool,
                effect=e.effect,
            )
            for e in tools
        )
    await db.flush()


async def _user_counts(db: AsyncSession, profile_ids: Iterable[UUID]) -> dict[UUID, int]:
    ids = set(profile_ids)
    if not ids:
        return {}
    conditions = [User.security_profile_id.in_(ids)]
    if not dev_auth_bypass_enabled():
        # The hidden seed user is not counted, as elsewhere.
        conditions.append(User.sso_subject.is_distinct_from(DEV_SSO_SUBJECT))
    rows = await db.execute(
        select(User.security_profile_id, func.count())
        .where(*conditions)
        .group_by(User.security_profile_id)
    )
    return {pid: int(n) for pid, n in rows.all()}


async def _server_names(db: AsyncSession, ids: Iterable[UUID]) -> dict[UUID, str]:
    ids = set(ids)
    if not ids:
        return {}
    rows = await db.execute(
        select(McpServer.id, McpServer.display_name).where(McpServer.id.in_(ids))
    )
    return {sid: name for sid, name in rows.all()}


def _profile_warnings(
    rules: ProfileRules, server_names: dict[UUID, str]
) -> list[SecurityProfileWarning]:
    return [
        SecurityProfileWarning(
            kind=w.kind,
            mcp_server_id=w.mcp_server_id,
            server_name=(
                server_names.get(w.mcp_server_id, str(w.mcp_server_id))
                if w.mcp_server_id is not None
                else None
            ),
            mcp_tool=w.mcp_tool,
            list_kind=w.list_kind,
        )
        for w in rules.warnings()
    ]


async def _response(db: AsyncSession, profile: SecurityProfile) -> SecurityProfileResponse:
    server_rows = (
        await db.execute(
            select(SecurityProfileServer, McpServer.display_name)
            .join(McpServer, McpServer.id == SecurityProfileServer.mcp_server_id)
            .where(SecurityProfileServer.profile_id == profile.id)
            .order_by(McpServer.display_name, McpServer.id)
        )
    ).all()
    tool_rows = (
        await db.execute(
            select(SecurityProfileTool, McpServer.display_name)
            .join(McpServer, McpServer.id == SecurityProfileTool.mcp_server_id)
            .where(SecurityProfileTool.profile_id == profile.id)
            .order_by(McpServer.display_name, SecurityProfileTool.mcp_tool)
        )
    ).all()
    rules = (await _rbac_enforce.load_rules_for_profiles(db, [profile.id]))[profile.id]
    server_names = {e.mcp_server_id: name for e, name in (*server_rows, *tool_rows)}
    user_count = (await _user_counts(db, [profile.id])).get(profile.id, 0)
    return SecurityProfileResponse(
        id=profile.id,
        name=profile.name,
        description=profile.description,
        restrict_servers=profile.restrict_servers,
        allow_dont_ask_again=profile.allow_dont_ask_again,
        allow_secret_questions=profile.allow_secret_questions,
        **{f: getattr(profile, f) for f in _CHAT_POLICY_FIELDS},
        servers=[
            SecurityProfileServerEntry(
                mcp_server_id=e.mcp_server_id, effect=e.effect, server_name=name
            )
            for e, name in server_rows
        ],
        tools=[
            SecurityProfileToolEntry(
                mcp_server_id=e.mcp_server_id,
                mcp_tool=e.mcp_tool,
                effect=e.effect,
                server_name=name,
                in_manifest=e.mcp_tool in rules.manifests.get(e.mcp_server_id, frozenset()),
            )
            for e, name in tool_rows
        ],
        warnings=_profile_warnings(rules, server_names),
        user_count=user_count,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
    )


async def _load(db: AsyncSession, profile_id: UUID) -> SecurityProfile:
    profile = (
        await db.execute(
            select(SecurityProfile)
            .where(SecurityProfile.id == profile_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if profile is None:
        raise NotFoundError("Security profile not found")
    return profile


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


async def list_security_profiles() -> list[SecurityProfileListItem]:
    """Every profile, by name, with entry/user/warning counts — a fixed
    number of statements plus one manifest read per server any tool entry
    names."""
    async with session() as db:
        profiles = list(
            (await db.execute(select(SecurityProfile).order_by(SecurityProfile.name)))
            .scalars()
            .all()
        )
        if not profiles:
            return []
        rules = await _rbac_enforce.load_rules_for_profiles(db, [p.id for p in profiles])
        users = await _user_counts(db, rules)
        out: list[SecurityProfileListItem] = []
        for p in profiles:
            r = rules[p.id]
            out.append(
                SecurityProfileListItem(
                    id=p.id,
                    name=p.name,
                    description=p.description,
                    chat_policy_override=p.chat_policy_override,
                    restrict_servers=p.restrict_servers,
                    server_entry_count=len(r.server_allow) + len(r.server_deny),
                    tool_entry_count=sum(len(t) for t in r.tool_allow.values()) + len(r.tool_deny),
                    user_count=users.get(p.id, 0),
                    warning_count=len(r.warnings()),
                )
            )
        return out


async def get_security_profile(profile_id: UUID) -> SecurityProfileResponse:
    """One profile with its lists, its user count and its drift warnings.
    Raises ``NotFoundError`` (404)."""
    async with session() as db:
        return await _response(db, await _load(db, profile_id))


async def create_security_profile(
    actor: Actor, body: SecurityProfileCreate
) -> SecurityProfileResponse:
    """Raises ``ConflictError`` (409) on a taken name, ``ValidationError``
    (422) on a blank name, a duplicate entry or an unknown server."""
    name = _clean_name(body.name)
    async with session() as db:
        await _check_name_free(db, name, exclude_id=None)
        await _validate_lists(db, body.servers, body.tools)
        restrict_servers = _resolve_restrict(
            body.restrict_servers,
            False,
            any(e.effect == ProfileEffect.ALLOW for e in body.servers),
            kind="servers",
        )
        profile = SecurityProfile(
            name=name,
            description=_clean_text(body.description),
            restrict_servers=restrict_servers,
            allow_dont_ask_again=body.allow_dont_ask_again,
            allow_secret_questions=body.allow_secret_questions,
            chat_policy_override=body.chat_policy_override,
            chat_policy_enabled=body.chat_policy_enabled,
            chat_policy_whitelist=_clean_text(body.chat_policy_whitelist),
            chat_policy_blacklist=_clean_text(body.chat_policy_blacklist),
            chat_policy_refusal_message=_clean_text(body.chat_policy_refusal_message),
        )
        try:
            async with db.begin_nested():
                db.add(profile)
                await db.flush()
                await _replace_lists(db, profile.id, body.servers, body.tools)
        except IntegrityError as e:
            if integrity_error_constraint_name(e) == NAME_UNIQUE_INDEX:
                raise _name_conflict(name) from e
            raise
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SECURITY_PROFILE_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(profile.id),
                **body.model_dump(mode="json"),
                "name": name,
                "restrict_servers": restrict_servers,
            },
            tables_written=[
                "security_profiles",
                "security_profile_servers",
                "security_profile_tools",
            ],
        )
        return await _response(db, await _load(db, profile.id))


async def update_security_profile(
    actor: Actor, profile_id: UUID, body: SecurityProfileUpdate
) -> SecurityProfileResponse:
    """Partial update; a list present replaces that list. Raises
    ``NotFoundError`` (404), ``ConflictError`` (409) on a taken name,
    ``ValidationError`` (422) as ``create_security_profile``."""
    changes = body.model_dump(exclude_unset=True, mode="json")
    async with session() as db:
        profile = await _load(db, profile_id)
        values: dict[str, object] = {}
        if "name" in changes:
            if body.name is None:
                raise ValidationError("name must not be blank")
            values["name"] = _clean_name(body.name)
            await _check_name_free(db, values["name"], exclude_id=profile_id)
        if "description" in changes:
            values["description"] = _clean_text(body.description)
        if "allow_dont_ask_again" in changes:
            if body.allow_dont_ask_again is None:
                raise ValidationError("allow_dont_ask_again must be true or false")
            values["allow_dont_ask_again"] = body.allow_dont_ask_again
        if "allow_secret_questions" in changes:
            if body.allow_secret_questions is None:
                raise ValidationError("allow_secret_questions must be true or false")
            values["allow_secret_questions"] = body.allow_secret_questions
        for field in _CHAT_POLICY_FIELDS:
            if field not in changes:
                continue
            value = getattr(body, field)
            if field in ("chat_policy_override", "chat_policy_enabled"):
                if value is None:
                    raise ValidationError(f"{field} must be true or false")
                values[field] = value
            else:
                values[field] = _clean_text(value)
        await _validate_lists(db, body.servers, body.tools)
        if body.servers is not None:
            has_allow = any(e.effect == ProfileEffect.ALLOW for e in body.servers)
        else:
            has_allow = (
                await db.execute(
                    select(SecurityProfileServer.id)
                    .where(
                        SecurityProfileServer.profile_id == profile_id,
                        SecurityProfileServer.effect == ProfileEffect.ALLOW,
                    )
                    .limit(1)
                )
            ).first() is not None
        values["restrict_servers"] = _resolve_restrict(
            body.restrict_servers if "restrict_servers" in changes else None,
            profile.restrict_servers,
            has_allow,
            kind="servers",
        )
        try:
            async with db.begin_nested():
                await db.execute(
                    update(SecurityProfile)
                    .where(SecurityProfile.id == profile_id)
                    .values(**values, updated_at=func.now())
                )
                await _replace_lists(db, profile_id, body.servers, body.tools)
        except IntegrityError as e:
            if integrity_error_constraint_name(e) == NAME_UNIQUE_INDEX:
                raise _name_conflict(str(values.get("name", profile.name))) from e
            raise
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SECURITY_PROFILE_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"id": str(profile_id), "changes": changes},
            tables_written=[
                "security_profiles",
                "security_profile_servers",
                "security_profile_tools",
            ],
        )
        return await _response(db, await _load(db, profile_id))


async def delete_security_profile(actor: Actor, profile_id: UUID) -> None:
    """Delete a profile; its users are left with no profile (SET NULL).
    Raises ``NotFoundError`` (404)."""
    async with session() as db:
        profile = await _load(db, profile_id)
        user_count = (await _user_counts(db, [profile_id])).get(profile_id, 0)
        name = profile.name
        # Un-assign explicitly (the FK's ON DELETE SET NULL would do it in the
        # database, but behind the session's identity map).
        await db.execute(
            update(User)
            .where(User.security_profile_id == profile_id)
            .values(security_profile_id=None, updated_at=func.now())
        )
        deleted = (
            await db.execute(
                delete(SecurityProfile)
                .where(SecurityProfile.id == profile_id)
                .returning(SecurityProfile.id)
            )
        ).scalar_one_or_none()
        if deleted is None:
            raise NotFoundError("Security profile not found")
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SECURITY_PROFILE_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(profile_id),
                "name": name,
                "users_unassigned": user_count,
            },
            tables_written=["security_profiles", "users"],
        )


# ---------------------------------------------------------------------------
# Assignment and user warnings
# ---------------------------------------------------------------------------


async def _load_user(db: AsyncSession, user_id: UUID) -> User:
    user = (
        await db.execute(
            select(User).where(User.id == user_id).execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User not found")
    if is_dev_seed_user(user) and not dev_auth_bypass_enabled():
        raise ConflictError(_DEV_SEED_USER_HIDDEN_MESSAGE)
    return user


async def set_user_security_profile(
    actor: Actor, user_id: UUID, profile_id: UUID | None
) -> UUID | None:
    """Assign *profile_id* to *user_id* (``None`` removes it). Returns the
    user's profile id afterwards. A no-op (same profile) writes no audit
    row. Raises ``NotFoundError`` (404) for an unknown user or profile,
    ``ConflictError`` (409) for the hidden dev-bypass seed user.

    Admins are assignable like anyone: a profile narrows the admin's own
    chat, tool calls and automations, never the admin portal."""
    async with session() as db:
        user = await _load_user(db, user_id)
        new_name: str | None = None
        if profile_id is not None:
            new_name = (await _load(db, profile_id)).name
        previous = user.security_profile_id
        if previous == profile_id:
            return previous
        await db.execute(
            update(User)
            .where(User.id == user_id)
            .values(security_profile_id=profile_id, updated_at=func.now())
        )
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_SECURITY_PROFILE_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": user.email,
                "previous_profile_id": str(previous) if previous else None,
                "security_profile_id": str(profile_id) if profile_id else None,
                "security_profile_name": new_name,
            },
            tables_written=["users"],
        )
        return profile_id


async def profile_warnings_by_user(
    db: AsyncSession, users: Iterable[tuple[UUID, UUID | None]]
) -> dict[UUID, list[UserProfileWarning]]:
    """``{user_id: [UserProfileWarning, ...]}`` for ``(user_id,
    security_profile_id)`` pairs, on the caller's session — the profiles'
    rules (see ``load_rules_for_profiles``), whatever the number of users.
    A user with no profile has no warnings."""
    pairs = [(uid, pid) for uid, pid in users if pid is not None]
    out: dict[UUID, list[UserProfileWarning]] = {uid: [] for uid, _pid in users}
    if not pairs:
        return out
    rules_by_profile = await _rbac_enforce.load_rules_for_profiles(db, {p for _u, p in pairs})

    # An empty whitelist-mode server list denies every server.
    for user_id, profile_id in pairs:
        rules = rules_by_profile.get(profile_id)
        if rules is None:
            continue
        for w in rules.warnings():
            if w.kind != "allow_list_empty":
                continue
            out[user_id].append(
                UserProfileWarning(
                    kind="allow_list_empty",
                    message=(
                        f"The security profile {rules.profile_name!r} allows only listed "
                        "servers, and its list is empty — no MCP server is reachable."
                    ),
                    list_kind=w.list_kind,
                )
            )

    unresolvable = {
        pid: [w for w in rules.warnings() if w.kind == "unresolvable_deny"]
        for pid, rules in rules_by_profile.items()
    }
    names = await _server_names(db, {w.mcp_server_id for ws in unresolvable.values() for w in ws})
    for user_id, profile_id in pairs:
        rules = rules_by_profile.get(profile_id)
        for w in unresolvable.get(profile_id, []):
            server_name = names.get(w.mcp_server_id, str(w.mcp_server_id))
            out[user_id].append(
                UserProfileWarning(
                    kind="unresolvable_deny",
                    message=(
                        f"The security profile {rules.profile_name!r} denies tool "
                        f"{w.mcp_tool!r} on {server_name!r}, which that server no longer "
                        "offers — the entry has no effect."
                    ),
                    mcp_server_id=w.mcp_server_id,
                    server_name=server_name,
                    mcp_tool=w.mcp_tool,
                )
            )
    return out


async def list_user_profile_warnings(user_id: UUID) -> list[UserProfileWarning]:
    """The warnings behind a user's ``profile_warnings`` count on the users
    list. Raises ``NotFoundError`` (404), ``ConflictError`` (409) for the
    hidden dev-bypass seed user."""
    async with session() as db:
        user = await _load_user(db, user_id)
        # The profile in force: the direct one, else the one a group gives.
        in_force = (await db.execute(select(effective_profile_id(user.id)))).scalar_one()
        return (await profile_warnings_by_user(db, [(user.id, in_force)]))[user.id]


async def profile_names(db: AsyncSession, ids: Iterable[UUID | None]) -> dict[UUID, str]:
    """``{profile_id: name}`` for the non-null ids — for the users list."""
    wanted = {i for i in ids if i is not None}
    if not wanted:
        return {}
    rows = await db.execute(
        select(SecurityProfile.id, SecurityProfile.name).where(SecurityProfile.id.in_(wanted))
    )
    return {pid: name for pid, name in rows.all()}


async def allows_secret_questions(user_id: UUID) -> bool:
    """Whether the model may ask *user_id* for a secret (``ask_user`` with ``secret``): their
    effective profile's ``allow_secret_questions`` (their own profile, else their
    highest-precedence group's). No profile: allowed."""
    async with session() as db:
        profile_id = (await db.execute(select(effective_profile_id(user_id)))).scalar_one()
        if profile_id is None:
            return True
        allowed = (
            await db.execute(
                select(SecurityProfile.allow_secret_questions).where(
                    SecurityProfile.id == profile_id
                )
            )
        ).scalar_one_or_none()
        return True if allowed is None else bool(allowed)
