"""Shared helpers and fixtures of the migration contract tests.

Moved out of ``test_migrations.py`` unchanged when that file was split into
``test_migrations_part*.py`` so ``--dist loadfile`` spreads its time over the workers.
"""

import uuid

import sqlalchemy

EXPECTED_TABLES = {
    "users",
    "skills",
    "mcp_servers",
    "oauth_tokens",
    "llm_provider_credentials",
    "llm_providers",
    "llm_models",
    "audit_tool_calls",
    "audit_tool_call_steps",
    "audit_trace_events",
    "audit_admin_actions",
    "audit_admin_action_resolutions",
    "tenant_config",
    "system_config",
    # Automations
    "automation_blocks",
    "automations",
    "automation_steps",
    # Automation graph model
    "automation_paths",
    "automation_edges",
    # Declared-tool schema
    "skill_tools",
    # Persona schema
    "personas",
    "persona_skills",
    # Conversation persona selection
    "conversation_personas",
    # Blueprint/instance schema
    "automation_instances",
    "automation_instance_steps",
    "automation_runs",
    "automation_run_deliveries",
    "persona_automations",
    # Per-employee tool view of a per-user MCP server
    "user_mcp_tool_views",
    # Named model chains
    "model_chains",
    "model_chain_members",
    # Model lists (renamed)
    "persona_model_entries",
    "skill_model_entries",
    "system_model_entries",
}


def _insert_user(conn, *, id, email, display_name, sso_subject) -> None:
    """Insert one ``users`` row at whatever revision the schema is on:
     before migration 0107 a user needs a ``roles`` row to point at
     (``users.role_id``); from 0107 on it carries ``users.role`` instead
    ."""
    has_role_id = conn.execute(
        sqlalchemy.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'users' AND column_name = 'role_id'"
        )
    ).first()
    if has_role_id:
        role_id = uuid.uuid4()
        conn.execute(
            sqlalchemy.text("INSERT INTO roles (id, name) VALUES (:id, :name)"),
            {"id": str(role_id), "name": f"role-{role_id}"},
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO users (id, email, display_name, sso_subject, role_id) "
                "VALUES (:id, :email, :display_name, :sso_subject, :role_id)"
            ),
            {
                "id": str(id),
                "email": email,
                "display_name": display_name,
                "sso_subject": sso_subject,
                "role_id": str(role_id),
            },
        )
    else:
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO users (id, email, display_name, sso_subject, role) "
                "VALUES (:id, :email, :display_name, :sso_subject, 'user')"
            ),
            {
                "id": str(id),
                "email": email,
                "display_name": display_name,
                "sso_subject": sso_subject,
            },
        )


# ---------------------------------------------------------------------------
# audit_tool_call_steps
# ---------------------------------------------------------------------------


def _insert_role_user_and_audit_call(conn) -> uuid.UUID:
    """Insert a role, a user, and a parent audit_tool_calls row; return the audit row id."""
    user_id = uuid.uuid4()
    audit_id = uuid.uuid4()

    _insert_user(
        conn,
        id=str(user_id),
        email=f"user-{user_id}@example.com",
        display_name="Test",
        sso_subject=f"sub-{user_id}",
    )
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO audit_tool_calls (id, user_id, user_role, status) "
            "VALUES (:id, :u, 'employee', 'success')"
        ),
        {"id": str(audit_id), "u": str(user_id)},
    )
    return audit_id


def _insert_step(conn, audit_id: uuid.UUID, position: int, status: str = "success") -> uuid.UUID:
    step_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO audit_tool_call_steps "
            "(id, audit_tool_call_id, position, skill_name, skill_group, mcp_server, "
            "mcp_tool, status, response_summary, latency_ms) "
            "VALUES (:id, :a, :pos, 'get-balance', 'financial', 'finance-mcp', "
            "'get_balance', :status, 'ok', 12)"
        ),
        {"id": str(step_id), "a": str(audit_id), "pos": position, "status": status},
    )
    return step_id


# ---------------------------------------------------------------------------
# automation_blocks — kind-aware subtype CHECK (migration 0065, extended by
# migration 0066 to allow trigger/webhook —
# re-scoped by migration 0069 to promote delivery to a first-class kind —
# extended again by migration 0072 to allow
# delivery/webhook, outbound delivery — and again by
# migration 0076 to allow condition/expression + for_each/for_each
# (the graph-model primitives)
# ---------------------------------------------------------------------------


def _insert_automation_block(conn, *, kind: str, subtype: str) -> None:
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
            "VALUES (gen_random_uuid(), :kind, :subtype, 'test block')"
        ),
        {"kind": kind, "subtype": subtype},
    )


# ---------------------------------------------------------------------------
# automation_trigger_webhooks — token + hmac auth shape CHECK (migration 0068,
# HMAC slice)
# ---------------------------------------------------------------------------


def _own_automation_persona_id(conn) -> str | None:
    """A fresh persona to put an employee-own ``automations`` row on (issue
    ``automations.persona_id`` is NOT NULL whenever ``user_id`` is,
    from migration 0140 on) — ``None`` on a schema that predates the column."""
    if not _has_column(conn, "automations", "persona_id"):
        return None
    persona_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text("INSERT INTO personas (id, name) VALUES (:id, :n)"),
        {"id": str(persona_id), "n": f"own-automation-persona-{persona_id}"},
    )
    return str(persona_id)


def _insert_automation_row(conn, *, automation_id, user_id, display_name: str) -> None:
    """``INSERT INTO automations`` for a head-schema test: adds the persona
    an owned row needs."""
    persona_id = _own_automation_persona_id(conn) if user_id is not None else None
    if _has_column(conn, "automations", "persona_id"):
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automations (id, user_id, persona_id, display_name) "
                "VALUES (:id, :u, :p, :d)"
            ),
            {
                "id": str(automation_id),
                "u": str(user_id) if user_id else None,
                "p": persona_id,
                "d": display_name,
            },
        )
        return
    conn.execute(
        sqlalchemy.text("INSERT INTO automations (id, user_id, display_name) VALUES (:id, :u, :d)"),
        {"id": str(automation_id), "u": str(user_id) if user_id else None, "d": display_name},
    )


def _insert_role_user_and_automation(conn) -> uuid.UUID:
    """Insert a role, a user, and an owning automations row; return the automation id."""
    user_id = uuid.uuid4()
    automation_id = uuid.uuid4()

    _insert_user(
        conn,
        id=str(user_id),
        email=f"user-{user_id}@example.com",
        display_name="Test",
        sso_subject=f"sub-{user_id}",
    )
    _insert_automation_row(
        conn, automation_id=automation_id, user_id=user_id, display_name="test automation"
    )
    return automation_id


# ---------------------------------------------------------------------------
# Migration 0079 — backfill automation_edges for existing automations
# (1, see the comment above).
# ---------------------------------------------------------------------------


def _insert_automation_block_full(conn, block_id: uuid.UUID, *, kind: str, subtype: str) -> None:
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
            "VALUES (:id, :kind, :subtype, 'test block')"
        ),
        {"id": str(block_id), "kind": kind, "subtype": subtype},
    )


def _insert_automation_step_full(
    conn, automation_id: uuid.UUID, block_id: uuid.UUID, *, role: str, position: int
) -> uuid.UUID:
    step_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_steps (id, automation_id, block_id, role, position) "
            "VALUES (:id, :a, :b, :role, :pos)"
        ),
        {
            "id": str(step_id),
            "a": str(automation_id),
            "b": str(block_id),
            "role": role,
            "pos": position,
        },
    )
    return step_id


# ---------------------------------------------------------------------------
# Migration 0081 — skill_tools declared-tool schema (
# additive only). See the migration module docstring for the full design
# rationale; these tests cover: table/column shape, the UNIQUE constraint's
# per-skill (not global) scope, both FK on-delete postures (skill_tools.
# mcp_server_id RESTRICT mirroring skills.mcp_server_id; skill_tools.skill_id
# CASCADE; skills.owner_user_id CASCADE), and the backfill (incl. the
# messy-data cases) + reversibility.
# ---------------------------------------------------------------------------


def _has_table(conn, table: str) -> bool:
    return (
        conn.execute(sqlalchemy.text("SELECT to_regclass(:t)"), {"t": f"public.{table}"}).scalar()
        is not None
    )


def _has_column(conn, table: str, column: str) -> bool:
    return (
        conn.execute(
            sqlalchemy.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).first()
        is not None
    )


def _insert_role_and_user(conn) -> uuid.UUID:
    """Insert a role and a user; return the user id."""
    user_id = uuid.uuid4()
    _insert_user(
        conn,
        id=str(user_id),
        email=f"user-{user_id}@example.com",
        display_name="Test",
        sso_subject=f"sub-{user_id}",
    )
    return user_id


def _insert_provider_and_model(conn) -> uuid.UUID:
    """Insert an llm_provider + llm_model at whatever revision the schema is
    on (from migration 0113, a provider carries a NOT NULL
    ``kind``); return the model id."""
    provider_id = uuid.uuid4()
    model_id = uuid.uuid4()
    has_kind = conn.execute(
        sqlalchemy.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'llm_providers' AND column_name = 'kind'"
        )
    ).first()
    columns, values = ("id, name, base_url", ":id, :name, :base_url")
    if has_kind:
        columns, values = (f"{columns}, kind", f"{values}, 'openai_compatible'")
    conn.execute(
        sqlalchemy.text(f"INSERT INTO llm_providers ({columns}) VALUES ({values})"),
        {
            "id": str(provider_id),
            "name": f"provider-{provider_id}",
            "base_url": "https://api.example.com",
        },
    )
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
            "VALUES (:id, :provider_id, :model_identifier, :display_name)"
        ),
        {
            "id": str(model_id),
            "provider_id": str(provider_id),
            "model_identifier": "m",
            "display_name": "Model",
        },
    )
    return model_id


def _insert_skill_group(
    conn,
    model_id: uuid.UUID,
    *,
    name: str | None = None,
    backup_model_id: uuid.UUID | None = None,
    persona_name: str | None = None,
    persona_description: str | None = None,
    persona_icon_url: str | None = None,
) -> uuid.UUID:
    """Insert a ``skill_groups`` row at a revision that still has the table
    (before 0108). From 0108 on there are no groups: nothing is
    inserted and a throwaway id is returned, which ``_insert_skill_head``/
    ``_insert_persona`` ignore at that schema — so a test exercising a
    later, group-independent shape runs unchanged at HEAD."""
    group_id = uuid.uuid4()
    if not _has_table(conn, "skill_groups"):
        return group_id
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO skill_groups "
            "(id, name, display_name, subagent_model_id, subagent_backup_model_id, "
            "persona_name, persona_description, persona_icon_url, enabled) "
            "VALUES (:id, :name, :display_name, :subagent_model_id, :subagent_backup_model_id, "
            ":persona_name, :persona_description, :persona_icon_url, :enabled)"
        ),
        {
            "id": str(group_id),
            "name": name or f"group-{group_id}",
            "display_name": "Group",
            "subagent_model_id": str(model_id),
            "subagent_backup_model_id": str(backup_model_id) if backup_model_id else None,
            "persona_name": persona_name,
            "persona_description": persona_description,
            "persona_icon_url": persona_icon_url,
            "enabled": True,
        },
    )
    return group_id


def _mcp_servers_has_name(conn) -> bool:
    """False from migration 0142 on, when ``mcp_servers.name`` was dropped."""
    return (
        conn.execute(
            sqlalchemy.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'mcp_servers' AND column_name = 'name'"
            )
        ).first()
        is not None
    )


def _insert_mcp_server(conn) -> uuid.UUID:
    server_id = uuid.uuid4()
    named = _mcp_servers_has_name(conn)
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO mcp_servers (id, "
            + ("name, " if named else "")
            + "display_name, base_url, enabled) "
            + "VALUES (:id, "
            + (":name, " if named else "")
            + ":display_name, :base_url, :enabled)"
        ),
        {
            "id": str(server_id),
            "name": f"server-{server_id}",
            "display_name": f"Server {server_id}",
            "base_url": "https://example.com/mcp",
            "enabled": True,
        },
    )
    return server_id


def _insert_skill(
    conn,
    *,
    group_id: uuid.UUID,
    mcp_server_id: uuid.UUID,
    mcp_tool: str = "get_balance",
    name: str | None = None,
) -> uuid.UUID:
    """Insert a skill at the LEGACY (pre-0083) schema, where ``skills`` still
    carries its own ``mcp_server_id``/``mcp_tool``. Only valid for tests that
    stop ``command.upgrade`` before 0083 (e.g. the 0081 backfill tests) — a
    test running against HEAD must use ``_insert_skill_head`` +
    ``_insert_skill_tool`` instead, since 0083 drops these columns."""
    skill_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO skills "
            "(id, name, display_name, group_id, mcp_server_id, mcp_tool, enabled) "
            "VALUES (:id, :name, :display_name, :group_id, :mcp_server_id, :mcp_tool, :enabled)"
        ),
        {
            "id": str(skill_id),
            "name": name or f"skill-{skill_id}",
            "display_name": "Skill",
            "group_id": str(group_id),
            "mcp_server_id": str(mcp_server_id),
            "mcp_tool": mcp_tool,
            "enabled": True,
        },
    )
    return skill_id


def _insert_skill_head(conn, *, group_id: uuid.UUID, name: str | None = None) -> uuid.UUID:
    """Insert a bare ``skills`` row at HEAD schema (``skills``
    no longer carries any tool binding of its own; declare tools via
    ``skill_tools``, see ``_insert_skill_tool``). *group_id* is written only
    while ``skills.group_id`` exists (before 0108)."""
    skill_id = uuid.uuid4()
    if not _has_column(conn, "skills", "group_id"):
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO skills (id, name, display_name, enabled) "
                "VALUES (:id, :name, :display_name, true)"
            ),
            {"id": str(skill_id), "name": name or f"skill-{skill_id}", "display_name": "Skill"},
        )
        return skill_id
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO skills (id, name, display_name, group_id, enabled) "
            "VALUES (:id, :name, :display_name, :group_id, :enabled)"
        ),
        {
            "id": str(skill_id),
            "name": name or f"skill-{skill_id}",
            "display_name": "Skill",
            "group_id": str(group_id),
            "enabled": True,
        },
    )
    return skill_id


def _insert_skill_tool(
    conn,
    *,
    skill_id: uuid.UUID,
    mcp_server_id: uuid.UUID,
    mcp_tool: str,
    mutating: bool | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    row_id = id or uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool, mutating) "
            "VALUES (:id, :skill_id, :mcp_server_id, :mcp_tool, :mutating)"
        ),
        {
            "id": str(row_id),
            "skill_id": str(skill_id),
            "mcp_server_id": str(mcp_server_id),
            "mcp_tool": mcp_tool,
            "mutating": mutating,
        },
    )
    return row_id


def _insert_full_skill_stack(
    conn, *, mcp_tool: str = "get_balance"
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Create provider+model+group+server+skill+its one declared tool
    (``skill_tools`` is the ONLY source of a skill's tools at
    HEAD); return (skill_id, group_id, server_id)."""
    model_id = _insert_provider_and_model(conn)
    group_id = _insert_skill_group(conn, model_id)
    server_id = _insert_mcp_server(conn)
    skill_id = _insert_skill_head(conn, group_id=group_id)
    _insert_skill_tool(conn, skill_id=skill_id, mcp_server_id=server_id, mcp_tool=mcp_tool)
    return skill_id, group_id, server_id


# ---------------------------------------------------------------------------
# Migration 0084 — ai_step Source modes: library_skill | free_prompt
#
# ---------------------------------------------------------------------------


def _insert_automation_block_with_source(
    conn,
    *,
    kind: str = "action",
    subtype: str = "ai_step",
    source: str | None,
    source_skill_id: uuid.UUID | None,
) -> uuid.UUID:
    block_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_blocks "
            "(id, kind, subtype, display_name, source, source_skill_id) "
            "VALUES (:id, :kind, :subtype, 'test block', :source, :source_skill_id)"
        ),
        {
            "id": str(block_id),
            "kind": kind,
            "subtype": subtype,
            "source": source,
            "source_skill_id": str(source_skill_id) if source_skill_id else None,
        },
    )
    return block_id


# ---------------------------------------------------------------------------
# Migration 0085 — personas + persona_skills (additive
# only, no routing/RBAC change). See the migration module docstring for the
# full design rationale; these tests cover: table/column shape, the two
# backfills (personas one-per-group incl. the persona_name-fallback case,
# persona_skills one-per-skill pointing at the right persona), idempotency,
# the many-to-many capability (a second persona_skills row for one skill is
# storable; a duplicate attachment is rejected), the UNIQUE on
# personas.skill_group_id, and reversibility.
# ---------------------------------------------------------------------------


def _insert_persona(
    conn,
    *,
    skill_group_id: uuid.UUID,
    name: str = "Persona",
    model_id: uuid.UUID | None = None,
    backup_model_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """*skill_group_id* is written only while ``personas.skill_group_id``
    exists (before 0108); *backup_model_id* only while
    ``personas.backup_model_id`` exists (before 0124); *model_id*
    as the ``personas.model_id`` column before 0166, else as entry 1 of
    ``persona_model_entries``."""
    persona_id = uuid.uuid4()
    if not _has_column(conn, "personas", "model_id"):
        # From 0166 on the model is entry 1 of the persona's
        # list (``persona_model_entries``), not a column.
        assert backup_model_id is None, "no personas.backup_model_id from 0124 on"
        conn.execute(
            sqlalchemy.text("INSERT INTO personas (id, name) VALUES (:id, :name)"),
            {"id": str(persona_id), "name": name},
        )
        if model_id:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO persona_model_entries (persona_id, position, model_id) "
                    "VALUES (:id, 0, :model_id)"
                ),
                {"id": str(persona_id), "model_id": str(model_id)},
            )
        return persona_id
    if not _has_column(conn, "personas", "backup_model_id"):
        assert backup_model_id is None, "no personas.backup_model_id from 0124 on"
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO personas (id, name, model_id) VALUES (:id, :name, :model_id)"
            ),
            {"id": str(persona_id), "name": name, "model_id": str(model_id) if model_id else None},
        )
        return persona_id
    if not _has_column(conn, "personas", "skill_group_id"):
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO personas (id, name, model_id, backup_model_id) "
                "VALUES (:id, :name, :model_id, :backup_model_id)"
            ),
            {
                "id": str(persona_id),
                "name": name,
                "model_id": str(model_id) if model_id else None,
                "backup_model_id": str(backup_model_id) if backup_model_id else None,
            },
        )
        return persona_id
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO personas (id, skill_group_id, name, model_id, backup_model_id) "
            "VALUES (:id, :skill_group_id, :name, :model_id, :backup_model_id)"
        ),
        {
            "id": str(persona_id),
            "skill_group_id": str(skill_group_id),
            "name": name,
            "model_id": str(model_id) if model_id else None,
            "backup_model_id": str(backup_model_id) if backup_model_id else None,
        },
    )
    return persona_id


def _insert_persona_skill(conn, *, persona_id: uuid.UUID, skill_id: uuid.UUID) -> uuid.UUID:
    row_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO persona_skills (id, persona_id, skill_id) "
            "VALUES (:id, :persona_id, :skill_id)"
        ),
        {"id": str(row_id), "persona_id": str(persona_id), "skill_id": str(skill_id)},
    )
    return row_id


# ---------------------------------------------------------------------------
# Migration 0087 — re-run the persona backfill (adopt orphan groups) +
# extend the audit action CHECK with persona_granted/persona_revoked
#
#
# Migration 0089 — conversation_personas.
# Covers: table/column shape, UNIQUE(conversation_id, persona_id), both
# CASCADE deletes (conversation and persona), and reversibility.
# (Renumbered from 0088 -> 0089, see that migration's own
# module docstring for why.)
# ---------------------------------------------------------------------------


def _insert_conversation(conn, *, user_id: uuid.UUID) -> uuid.UUID:
    conversation_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
        {"id": str(conversation_id), "u": str(user_id)},
    )
    return conversation_id


def _insert_conversation_persona(
    conn, *, conversation_id: uuid.UUID, persona_id: uuid.UUID, position: int = 0
) -> uuid.UUID:
    row_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO conversation_personas (id, conversation_id, persona_id, position) "
            "VALUES (:id, :conversation_id, :persona_id, :position)"
        ),
        {
            "id": str(row_id),
            "conversation_id": str(conversation_id),
            "persona_id": str(persona_id),
            "position": position,
        },
    )
    return row_id


def _count_persona_skill(engine, persona_id: uuid.UUID, skill_id: uuid.UUID) -> int:
    with engine.begin() as conn:
        return conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM persona_skills WHERE persona_id = :pid AND skill_id = :sid"
            ),
            {"pid": str(persona_id), "sid": str(skill_id)},
        ).scalar_one()


# ---------------------------------------------------------------------------
# Migration 0090 — blueprint/instance schema + backfill, additive only.
# Covers: automations.user_id nullable +
# published; automation_instances/automation_instance_steps/automation_runs/
# automation_run_deliveries/persona_automations table shape + nullability;
# every UNIQUE; RESTRICT on automation_instances.blueprint_id; CASCADE on
# instance->instance_steps, instance->runs, run->deliveries,
# persona->persona_automations, automation->persona_automations; backfill
# correctness + idempotency; up->down->up; ORM<->migration parity is
# exercised implicitly (every insert below round-trips through the exact
# column set the ORM models declare in backend/db/models/automations.py and
# backend/db/models/personas.py).
# ---------------------------------------------------------------------------


def _insert_blueprint(
    conn, *, user_id: uuid.UUID | None, display_name: str = "test blueprint"
) -> uuid.UUID:
    """Insert an ``automations`` row (a blueprint) — ``user_id``
    may be NULL (an admin blueprint)."""
    automation_id = uuid.uuid4()
    _insert_automation_row(
        conn, automation_id=automation_id, user_id=user_id, display_name=display_name
    )
    return automation_id


def _insert_automation_instance(
    conn,
    *,
    blueprint_id: uuid.UUID,
    user_id: uuid.UUID,
    enabled: bool = True,
    status: str = "active",
    last_run_at=None,
    last_error: str | None = None,
    conversation_id: uuid.UUID | None = None,
) -> uuid.UUID:
    instance_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_instances "
            "(id, blueprint_id, user_id, enabled, status, last_run_at, last_error, "
            "conversation_id) "
            "VALUES (:id, :b, :u, :enabled, :status, :last_run_at, :last_error, :conv)"
        ),
        {
            "id": str(instance_id),
            "b": str(blueprint_id),
            "u": str(user_id),
            "enabled": enabled,
            "status": status,
            "last_run_at": last_run_at,
            "last_error": last_error,
            "conv": str(conversation_id) if conversation_id else None,
        },
    )
    return instance_id


def _insert_automation_instance_step(
    conn,
    *,
    instance_id: uuid.UUID,
    step_id: uuid.UUID,
    params: str = "{}",
    next_run_at=None,
    delivery_conversation_id: uuid.UUID | None = None,
) -> uuid.UUID:
    instance_step_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_instance_steps "
            "(id, instance_id, step_id, params, next_run_at, delivery_conversation_id) "
            "VALUES (:id, :i, :s, CAST(:params AS jsonb), :next_run_at, :dcid)"
        ),
        {
            "id": str(instance_step_id),
            "i": str(instance_id),
            "s": str(step_id),
            "params": params,
            "next_run_at": next_run_at,
            "dcid": str(delivery_conversation_id) if delivery_conversation_id else None,
        },
    )
    return instance_step_id


def _insert_automation_run(
    conn,
    *,
    instance_id: uuid.UUID,
    trigger: str = "scheduled",
    status: str = "running",
) -> uuid.UUID:
    run_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_runs (id, instance_id, trigger, status) "
            "VALUES (:id, :i, :t, :s)"
        ),
        {"id": str(run_id), "i": str(instance_id), "t": trigger, "s": status},
    )
    return run_id


def _insert_automation_run_delivery(
    conn, *, run_id: uuid.UUID, step_id: uuid.UUID, conversation_id: uuid.UUID
) -> uuid.UUID:
    delivery_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_run_deliveries (id, run_id, step_id, conversation_id) "
            "VALUES (:id, :r, :s, :c)"
        ),
        {
            "id": str(delivery_id),
            "r": str(run_id),
            "s": str(step_id),
            "c": str(conversation_id),
        },
    )
    return delivery_id


def _insert_persona_automation(
    conn, *, persona_id: uuid.UUID, automation_id: uuid.UUID
) -> uuid.UUID:
    row_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO persona_automations (id, persona_id, automation_id) VALUES (:id, :p, :a)"
        ),
        {"id": str(row_id), "p": str(persona_id), "a": str(automation_id)},
    )
    return row_id


# ===========================================================================
# 0092 — messages.automation_run_id becomes a real FK to automation_runs.id
#
# ===========================================================================


def _insert_automation_instance_full(
    conn, *, blueprint_id: uuid.UUID, user_id: uuid.UUID
) -> uuid.UUID:
    instance_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_instances (id, blueprint_id, user_id) VALUES (:id, :b, :u)"
        ),
        {"id": str(instance_id), "b": str(blueprint_id), "u": str(user_id)},
    )
    return instance_id


def _insert_automation_run_full(
    conn, *, instance_id: uuid.UUID, status: str = "success", trigger: str = "scheduled"
) -> uuid.UUID:
    run_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_runs (id, instance_id, trigger, status) "
            "VALUES (:id, :i, :t, :s)"
        ),
        {"id": str(run_id), "i": str(instance_id), "t": trigger, "s": status},
    )
    return run_id


def _insert_message_full(
    conn, *, conversation_id: uuid.UUID, sequence: int, automation_run_id: uuid.UUID | None
) -> uuid.UUID:
    message_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO messages (id, conversation_id, sequence, role, content, "
            "automation_run_id) VALUES (:id, :c, :seq, 'assistant', :content, :run)"
        ),
        {
            "id": str(message_id),
            "c": str(conversation_id),
            "seq": sequence,
            "content": b"\x00",
            "run": str(automation_run_id) if automation_run_id is not None else None,
        },
    )
    return message_id


# ===========================================================================
# 0095 — Webhook sidecars re-keyed to (instance_id, step_id); admin_actions
# CHECK extended
# ===========================================================================


def _insert_trigger_webhook_row(
    conn,
    *,
    automation_id: uuid.UUID,
    step_id: uuid.UUID | None,
    instance_id: uuid.UUID | None,
    webhook_id: str | None = None,
) -> uuid.UUID:
    row_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO automation_trigger_webhooks "
            "(id, webhook_id, automation_id, step_id, instance_id, secret_hash, auth_type) "
            "VALUES (:id, :wid, :a, :s, :i, 'hash', 'token')"
        ),
        {
            "id": str(row_id),
            "wid": webhook_id or f"whk-{row_id}",
            "a": str(automation_id),
            "s": str(step_id) if step_id else None,
            "i": str(instance_id) if instance_id else None,
        },
    )
    return row_id


# ===========================================================================
# 0096 — audit_oauth_events: denormalise mcp_server_name, mcp_server_id
# becomes nullable with ON DELETE SET NULL
# ===========================================================================


def _insert_oauth_server(conn, *, name: str) -> uuid.UUID:
    server_id = uuid.uuid4()
    named = _mcp_servers_has_name(conn)
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO mcp_servers (id, "
            + ("name, " if named else "")
            + "display_name, base_url, enabled) "
            + "VALUES (:id, "
            + (":name, " if named else "")
            + ":display_name, :base_url, :enabled)"
        ),
        {
            "id": str(server_id),
            "name": name,
            "display_name": name,
            "base_url": "https://example.com",
            "enabled": True,
        },
    )
    return server_id


def _insert_audit_oauth_event_pre_0096(
    conn, *, user_id: uuid.UUID, mcp_server_id: uuid.UUID
) -> uuid.UUID:
    """Insert a row in the OLD shape (no ``mcp_server_name`` column yet) —
    only valid at revision 0095."""
    event_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO audit_oauth_events (id, user_id, mcp_server_id, event_type) "
            "VALUES (:id, :u, :s, 'consent_initial')"
        ),
        {"id": str(event_id), "u": str(user_id), "s": str(mcp_server_id)},
    )
    return event_id


def _insert_audit_oauth_event_post_0096(
    conn, *, user_id: uuid.UUID, mcp_server_id: uuid.UUID, mcp_server_name: str
) -> uuid.UUID:
    """Insert a row in the NEW shape — only valid at revision 0096+."""
    event_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO audit_oauth_events "
            "(id, user_id, mcp_server_id, mcp_server_name, event_type) "
            "VALUES (:id, :u, :s, :name, 'consent_initial')"
        ),
        {
            "id": str(event_id),
            "u": str(user_id),
            "s": str(mcp_server_id),
            "name": mcp_server_name,
        },
    )
    return event_id


def _mcp_servers_check_names(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_check_constraints("mcp_servers")}


# ---------------------------------------------------------------------------
# 0114 — persona_servers: personas attach MCP servers and tools
# ---------------------------------------------------------------------------


def _persona_server_rows(engine) -> dict[tuple[uuid.UUID, uuid.UUID], list[str] | None]:
    with engine.begin() as conn:
        rows = conn.execute(
            sqlalchemy.text("SELECT persona_id, mcp_server_id, tool_names FROM persona_servers")
        ).all()
    return {(p, s): names for p, s, names in rows}


# ---------------------------------------------------------------------------
# 0118 — drop automations.persona_tools: every AI step runs as its persona
# ---------------------------------------------------------------------------


def _load_0118():
    """Migration 0118's module — its seeded-text constants."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2]
        / "db/migrations/versions/0118_drop_automations_persona_tools.py"
    )
    spec = importlib.util.spec_from_file_location("m0118", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 0131 — per-model retry policy settings
# ---------------------------------------------------------------------------

_RETRY_COLUMNS = (
    "max_retries",
    "honor_retry_after",
    "retry_after_max_seconds",
    "retry_wait_strategy",
    "retry_fixed_wait_seconds",
)
