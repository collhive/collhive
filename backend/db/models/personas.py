"""SQLAlchemy ORM models for the Personas domain.

  personas            — the thing a user talks to and the routing
                        container: a model, a prompt and the skills and
                        automations it offers. Always authored by an admin
                        (private "My skills" personas were retired by
                        migration 0139: a personal skill lives
                        on the shared persona it was taught on —
                        ``skills.owner_persona_id``).
  persona_skills      — an ATTACHMENT join: a skill can be offered by N
                        personas. Governs routing and access.
  persona_servers     — the MCP servers (all tools, following the
                        manifest, or a chosen subset) a persona attaches
                        (migration 0114). What a
                        persona's own run registers.
  persona_automations — the automations half of the same, by reference.
  user_personas       — which users are connected to which personas: THE
                        access model.

Skill groups are gone (migration 0108): a
persona has no backing group, its own ``enabled`` flag, and its own model.
Access is "a persona the user is connected to offers the skill", filtered by
the user's security profile (``backend/rbac/enforce.py``).
"""

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import relationship

from backend.constants import (
    DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT,
    DEFAULT_TOOL_FAILURE_RETRY_LIMIT,
    TOOL_CALL_HARD_LIMIT_MAX,
    TOOL_FAILURE_RETRY_LIMIT_MAX,
)
from backend.db.base import Base
from backend.db.constants import NOW


class Persona(Base):
    """A persona: the thing a user talks to and the routing container.

    Every persona is authored by an admin and connected to users from the
    Users page. (The per-employee private persona and its
    ``owner_user_id`` column went in migration 0139.)
    """

    __tablename__ = "personas"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Name uniqueness is case- and whitespace-insensitive
    # (``ix_personas_name_lower_unique``, migration 0099). The expression
    # must match the migration verbatim (``lower(btrim(name))``) or
    # autogenerate reports drift.
    name = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    # The persona's own framing text — tone, self-introduction, house rules
    # (migration 0104). Opens the persona
    # subagent's system prompt, ahead of the skill's task-only
    # `instructions` and the fixed tool-use rules. `''` = not set: the
    # prompt falls back to the legacy framing sentence, byte-identical.
    prompt = sa.Column(sa.Text, nullable=False, server_default="", default="")
    icon_url = sa.Column(sa.Text, nullable=True)
    # The persona's model is its ordered list of models and chains,
    # ``persona_model_entries`` (migration 0166 — the former
    # ``model_id`` column is entry 1 of it).
    # A disabled persona drops out of every picker, routing choice set and
    # access check (migration 0108).
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.text("true"))
    # The persona's tool-call limits per answer (made optional by migration 0147). HARD — NULL = off
    # = truly
    # unlimited (a new persona's default), else 1..TOOL_CALL_HARD_LIMIT_MAX:
    # the loop stops there and the answer is summarised from what was
    # gathered; SOFT — NULL = never ask, otherwise the loop pauses once,
    # before the call beyond it, to ask the employee whether to continue
    # (1..MAX, and below the hard limit when one is set). A chat turn runs
    # under the LOWEST set hard and the lowest soft limit across the
    # conversation's selected personas
    # (`backend.agents.tool_limits.effective_tool_call_limits`).
    tool_call_hard_limit = sa.Column(sa.Integer, nullable=True)
    tool_call_soft_limit = sa.Column(sa.Integer, nullable=True)
    # The hard limit of an automation AI step run as this
    # persona — NULL = off = unlimited, else 1..MAX; default 50 for a new
    # persona. Automations never use the chat limits above.
    automation_tool_call_hard_limit = sa.Column(
        sa.Integer,
        nullable=True,
        # No Python-side `default`: an explicit None (off) must insert NULL,
        # and a default would silently turn it into 50.
        server_default=sa.text(str(DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT)),
    )
    # How many failed tool calls IN A ROW an
    # answer tolerates before it stops (a success resets the count) — 1..
    # TOOL_FAILURE_RETRY_LIMIT_MAX, NOT NULL, default 10. Applies whether or
    # not a hard limit is set; the answer stops at whichever comes first.
    tool_failure_retry_limit = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_TOOL_FAILURE_RETRY_LIMIT,
        server_default=sa.text(str(DEFAULT_TOOL_FAILURE_RETRY_LIMIT)),
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # `automation_tool_call_hard_limit` has a server default only (a Python
    # default would turn an explicit None into 50); eager_defaults makes the
    # INSERT return it, so the attribute is never left unloaded.
    __mapper_args__ = {"eager_defaults": True}

    __table_args__ = (
        sa.CheckConstraint(
            f"tool_failure_retry_limit BETWEEN 1 AND {TOOL_FAILURE_RETRY_LIMIT_MAX}",
            name="ck_personas_tool_failure_retry_limit",
        ),
        sa.CheckConstraint(
            "tool_call_hard_limit IS NULL OR "
            f"tool_call_hard_limit BETWEEN 1 AND {TOOL_CALL_HARD_LIMIT_MAX}",
            name="ck_personas_tool_call_hard_limit",
        ),
        sa.CheckConstraint(
            "tool_call_soft_limit IS NULL OR (tool_call_soft_limit >= 1 AND "
            f"tool_call_soft_limit <= {TOOL_CALL_HARD_LIMIT_MAX} AND "
            "(tool_call_hard_limit IS NULL OR tool_call_soft_limit < tool_call_hard_limit))",
            name="ck_personas_tool_call_soft_limit",
        ),
        sa.CheckConstraint(
            "automation_tool_call_hard_limit IS NULL OR "
            f"automation_tool_call_hard_limit BETWEEN 1 AND {TOOL_CALL_HARD_LIMIT_MAX}",
            name="ck_personas_automation_tool_call_hard_limit",
        ),
        sa.Index(
            "ix_personas_name_lower_unique",
            sa.text("lower(btrim(name))"),
            unique=True,
        ),
    )


class PersonaSkill(Base):
    """One skill attached to one persona.

    Attachment, not ownership — a skill keeps living in the shared library
    (``skills`` table) and can attach to more than one persona;
    ``UNIQUE(persona_id, skill_id)`` only rejects attaching the SAME skill
    to the SAME persona twice, it does not limit how many DIFFERENT
    personas one skill can attach to. Both FKs CASCADE: deleting a persona
    or a skill removes its attachment rows, mirroring ``skill_tools``'
    ``skill_id`` CASCADE precedent (migration 0081).
    """

    __tablename__ = "persona_skills"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
    )
    skill_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.UniqueConstraint("persona_id", "skill_id", name="uq_persona_skills_persona_skill"),
    )


class PersonaServer(Base):
    """One MCP server attached to one persona (migration 0114) — the persona's own tools.

    ``tool_names`` NULL = every tool the server's manifest publishes,
    following the manifest (a new upstream tool is attached without admin
    action); a list = exactly those names, strict against manifest drift (a
    name that leaves the manifest is simply not offered). Never an empty
    list (``ck_persona_servers_tool_names_not_empty``; the service answers
    422 — detach instead). Both FKs CASCADE. A disabled server may stay
    attached; it is excluded at read time
    (``backend.rbac.enforce.attached_tools_for_user``).

    A persona's own run registers these tools and
    ``check_tool_access`` grants a call on them — a live grant to every
    connected user, narrowed by the security profile.
    """

    __tablename__ = "persona_servers"

    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        primary_key=True,
    )
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tool_names = sa.Column(ARRAY(sa.Text), nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.CheckConstraint(
            "tool_names IS NULL OR cardinality(tool_names) > 0",
            name="ck_persona_servers_tool_names_not_empty",
        ),
        sa.Index("ix_persona_servers_mcp_server_id", "mcp_server_id"),
    )


class PersonaAutomation(Base):
    """One automation (blueprint) attached to one persona (migration 0090) — mirrors
    ``PersonaSkill`` exactly, an ATTACHMENT, not
    ownership: an automation stays owned by ``automations.user_id`` (or, for
    an admin blueprint, by nobody — ``user_id IS NULL``), and can attach to
    more than one persona. ``UNIQUE(persona_id, automation_id)`` only
    rejects attaching the SAME automation to the SAME persona twice.

    The design: "personas attach library skills *and automations*
    by reference." This table is the automations half of that — see
    ``PersonaSkill`` for the skills half.

    Both FKs CASCADE, mirroring ``PersonaSkill``'s own posture: deleting a
    persona or an automation removes the attachment row, never leaves an
    orphan.

    This table is read: ``PersonaResponse.automations`` (see
    ``backend/schemas/personas.py``) and ``PersonaListItem.automation_count``
    are now populated from this table via
    ``backend/services/personas.py::attach_automation_to_persona``/
    ``detach_automation_from_persona``. It also governs
    access: a user may list and enable a published admin blueprint only
    when a persona they are connected to offers it here
    (``backend/services/automation_blueprints.py``) — the automations twin
    of ``persona_skills``.
    """

    __tablename__ = "persona_automations"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
    )
    automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.UniqueConstraint(
            "persona_id", "automation_id", name="uq_persona_automations_persona_automation"
        ),
    )


class UserPersona(Base):
    """One user connected to one persona (migration 0104).

    ``UNIQUE(user_id, persona_id)`` — a user is connected to a persona at
    most once; its index also serves every "this user's connections"
    lookup, and ``ix_user_personas_persona_id`` serves the persona side
    (the admin list's connected-user count). Both FKs CASCADE: deleting a
    persona disconnects everyone (no refusal), deleting a user drops their
    connections — the ORM relationships below are many-to-one and
    ``viewonly``, so an ORM ``delete`` of either parent leaves the rows to
    the database's own CASCADE rather than trying to null the FK.

    a connection IS the access model: the
    user reaches what the persona offers (``persona_skills``,
    ``persona_automations``) — ``backend/rbac/enforce.py`` — and may select
    the persona for a conversation.
    """

    __tablename__ = "user_personas"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    user = relationship("User", viewonly=True)
    persona = relationship("Persona", viewonly=True)

    __table_args__ = (
        sa.UniqueConstraint("user_id", "persona_id", name="uq_user_personas_user_persona"),
        sa.Index("ix_user_personas_persona_id", "persona_id"),
    )
