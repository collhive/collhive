"""SQLAlchemy ORM models for admin groups (migration 0191).

  groups         - a named set of users an admin assigns access to: persona connections, a
                   security profile, DEBUG, Show usage and the admin role. Named by its display
                   name only (unique case-insensitively, no slug).
  group_members  - which users belong to which groups.
  group_personas - which personas a group connects its members to.

Effective access is computed live from a user's direct assignments plus every group they are
in (``backend/services/effective_access.py``); nothing here is ever copied onto the user row.
``profile_precedence`` is the admin-set order of the groups' security profiles (lower number =
higher precedence); its unique constraint is deferrable so a reorder can swap values in one
transaction. Both join tables CASCADE from either parent, like ``user_personas``.
"""

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from backend.db.base import Base
from backend.db.constants import NOW, DetailLevel, sql_in


class Group(Base):
    __tablename__ = "groups"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = sa.Column(sa.Text, nullable=False)
    # NULL = the group carries no profile. Deleting a profile clears it (SET NULL).
    security_profile_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("security_profiles.id", ondelete="SET NULL"),
        nullable=True,
    )
    profile_precedence = sa.Column(sa.Integer, nullable=False)
    debug_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Show usage (migration 0200): three independent boxes.
    usage_show_model = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    usage_show_tokens = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    usage_show_cost = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Answer detail level (migration 0213, ``DetailLevel``); NULL = not set.
    detail_level = sa.Column(sa.Text, nullable=True)
    members_are_admins = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.UniqueConstraint(
            "profile_precedence",
            name="uq_groups_profile_precedence",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.Index("uq_groups_name_lower", sa.text("lower(name)"), unique=True),
        sa.Index("ix_groups_security_profile_id", "security_profile_id"),
        sa.CheckConstraint(
            f"detail_level IS NULL OR {sql_in('detail_level', DetailLevel)}",
            name="ck_groups_detail_level",
        ),
    )


class GroupMember(Base):
    __tablename__ = "group_members"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    group_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("groups.id", ondelete="CASCADE"), nullable=False
    )
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.UniqueConstraint("group_id", "user_id", name="uq_group_members_group_user"),
        sa.Index("ix_group_members_user_id", "user_id"),
    )


class GroupPersona(Base):
    __tablename__ = "group_personas"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    group_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("groups.id", ondelete="CASCADE"), nullable=False
    )
    persona_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("personas.id", ondelete="CASCADE"), nullable=False
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.UniqueConstraint("group_id", "persona_id", name="uq_group_personas_group_persona"),
        sa.Index("ix_group_personas_persona_id", "persona_id"),
    )
