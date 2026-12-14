"""An automation's name as the employee sees it.

One module owns every rule about the name, so no read site and no write path carries its own
copy:

* **The effective name** is ``COALESCE(automation_instances.display_name,
  automations.display_name)``: the instance's own name when the employee gave one (an
  enabled admin blueprint; migration 0197), else the blueprint's. Every place that shows an
  automation to its owner (the Automations list, the sidebar's Running rows,
  the run-log and delivery threads, the breadcrumb) reads it through ``effective_name`` /
  ``EFFECTIVE_NAME`` and never ``automations.display_name`` directly.
* **Names are unique per employee**, ignoring case and surrounding whitespace, over the
  effective names of that employee's own automations plus their enabled instances. One DB
  index cannot span the two tables, so every create and rename takes the employee's
  ``pg_advisory_xact_lock`` (``lock_names``) and checks inside the same transaction
  (``refuse_clash``). A clash is a ``ConflictError`` (409) naming the clashing automation.
  Existing duplicates are left alone; only a new create or rename is refused, and renaming
  to the automation's own current name is fine. An admin's blueprint rename is never
  refused over an employee's names.
* **Existing conversations follow a rename** (``follow_rename``): the run-log, the
  "single"-mode delivery thread and every per-run delivery thread of the employee's
  instance, renamed in the caller's transaction, only where the employee did not name the
  conversation (``title_user_set`` false) AND its title still equals the old effective name.
* **An employee's rename is traced** (``write_renamed_trace``); an admin's keeps its
  ``audit_admin_actions`` row.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import TraceEventType
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationRunDelivery,
)
from backend.db.models.conversations import Conversation
from backend.services._conversations_crypto import derive_user_dek
from backend.services.errors import ConflictError
from backend.telemetry.writer import write_trace_event

logger = logging.getLogger(__name__)

# The SQL form of ``effective_name`` — valid in any query that joins both tables.
EFFECTIVE_NAME = func.coalesce(AutomationInstance.display_name, Automation.display_name)

_TRACE_ACTOR = "user"
# Suffix tries before the "Untitled automation 2, 3, ..." fallback gives up and uses a UUID
# fragment (only reachable with thousands of same-named automations).
_MAX_NUMBERED_NAMES = 1000


def clean_name(raw: str | None) -> str | None:
    """The trimmed name; ``None`` for ``None`` or a blank one."""
    if raw is None:
        return None
    trimmed = raw.strip()
    return trimmed or None


def name_key(name: str) -> str:
    """What two names are compared on: trimmed, case-folded."""
    return name.strip().casefold()


def effective_name(automation: Automation, instance: AutomationInstance | None) -> str:
    """The name the instance's owner sees: the instance's own, else the blueprint's."""
    if instance is not None and instance.display_name is not None:
        return instance.display_name
    return automation.display_name


async def lock_names(db: AsyncSession, user_id: UUID) -> None:
    """Serialise every create and rename of *user_id*'s automations until the transaction
    ends (``pg_advisory_xact_lock``), so two racing writers cannot both pass the clash
    check."""
    await db.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"automation-names:{user_id}"},
    )


async def effective_names(db: AsyncSession, user_id: UUID) -> list[tuple[UUID, str]]:
    """``(blueprint id, effective name)`` of every automation *user_id* has: their own and
    their enabled instances of an admin blueprint."""
    rows = await db.execute(
        select(AutomationInstance.blueprint_id, EFFECTIVE_NAME)
        .join(Automation, Automation.id == AutomationInstance.blueprint_id)
        .where(AutomationInstance.user_id == user_id)
    )
    return [(blueprint_id, name) for blueprint_id, name in rows.all()]


async def refuse_clash(
    db: AsyncSession, user_id: UUID, name: str, *, own_blueprint_id: UUID | None = None
) -> None:
    """Raise ``ConflictError`` when another automation of *user_id* already has *name* (case
    and surrounding whitespace ignored). *own_blueprint_id* is the automation being renamed,
    which never clashes with itself. Call after ``lock_names``."""
    key = name_key(name)
    for blueprint_id, existing in await effective_names(db, user_id):
        if blueprint_id != own_blueprint_id and name_key(existing) == key:
            raise ConflictError(
                f'You already have an automation named "{existing}". '
                "Pick a name that is not used by another of your automations."
            )


async def next_free_name(db: AsyncSession, user_id: UUID, base: str) -> str:
    """*base* when free, else ``"<base> 2"``, ``"<base> 3"``, ... — the first not used by
    another of the employee's automations. Call after ``lock_names``."""
    taken = {name_key(name) for _id, name in await effective_names(db, user_id)}
    if name_key(base) not in taken:
        return base
    for n in range(2, _MAX_NUMBERED_NAMES + 2):
        candidate = f"{base} {n}"
        if name_key(candidate) not in taken:
            return candidate
    return f"{base} {uuid.uuid4().hex[:8]}"


@dataclass(frozen=True)
class FollowedConversation:
    id: UUID
    owner_id: UUID
    title: str


async def _linked_conversation_ids(db: AsyncSession, instance_ids: list[UUID]) -> set[UUID]:
    """The conversations the automation created for these instances: the run-log, the
    "single"-mode delivery threads and every per-run delivery thread."""
    ids: set[UUID] = set()
    ids.update(
        (
            await db.execute(
                select(AutomationInstance.conversation_id).where(
                    AutomationInstance.id.in_(instance_ids),
                    AutomationInstance.conversation_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    ids.update(
        (
            await db.execute(
                select(AutomationInstanceStep.delivery_conversation_id).where(
                    AutomationInstanceStep.instance_id.in_(instance_ids),
                    AutomationInstanceStep.delivery_conversation_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    ids.update(
        (
            await db.execute(
                select(AutomationRunDelivery.conversation_id)
                .join(AutomationRun, AutomationRun.id == AutomationRunDelivery.run_id)
                .where(AutomationRun.instance_id.in_(instance_ids))
            )
        )
        .scalars()
        .all()
    )
    return ids


async def follow_rename(
    db: AsyncSession,
    *,
    instance_ids: list[UUID],
    old_name: str,
    new_name: str,
) -> list[FollowedConversation]:
    """Retitle the conversations linked to *instance_ids* from *old_name* to *new_name*,
    only where ``title_user_set`` is false and the title still equals *old_name* exactly.
    Runs in the caller's transaction (it writes, never commits). Returns what was renamed so
    the caller can tell the owner's open tabs after the commit."""
    if not instance_ids or old_name == new_name:
        return []
    conversation_ids = await _linked_conversation_ids(db, instance_ids)
    if not conversation_ids:
        return []
    rows = (
        await db.execute(
            select(Conversation.id, Conversation.user_id, Conversation.title)
            .where(
                Conversation.id.in_(conversation_ids),
                Conversation.title_user_set.is_(False),
                Conversation.title.is_not(None),
            )
            .order_by(Conversation.id)
        )
    ).all()
    if not rows:
        return []
    # One decrypt and one UPDATE for ALL owners, however many enablers there are (each row
    # carries its owner's key), so the statement count never grows with them.
    ids = [r.id for r in rows]
    owners = [r.user_id for r in rows]
    keys = [derive_user_dek(o) for o in owners]
    titles = await _decrypt_titles_keyed(db, [r.title for r in rows], keys)
    matching = [i for i, t in zip(range(len(rows)), titles, strict=True) if t == old_name]
    if not matching:
        return []
    await db.execute(
        sa.text(
            "UPDATE conversations SET title = pgp_sym_encrypt(:new, u.k) "
            "FROM unnest(CAST(:ids AS uuid[]), CAST(:ks AS text[])) AS u(id, k) "
            "WHERE conversations.id = u.id AND conversations.title_user_set IS false"
        ),
        {
            "new": new_name,
            "ids": [ids[i] for i in matching],
            "ks": [keys[i] for i in matching],
        },
    )
    return [FollowedConversation(ids[i], owners[i], new_name) for i in matching]


async def _decrypt_titles_keyed(
    db: AsyncSession, ciphertexts: list[bytes], keys: list[str]
) -> list[str | None]:
    """Each title decrypted with its own owner's key, in one statement under a savepoint;
    ``None`` for one that cannot be opened (one damaged value fails the statement, so the
    fallback then opens them one at a time)."""
    sql = sa.text(
        "SELECT pgp_sym_decrypt(t.c, t.k) FROM unnest(CAST(:cs AS bytea[]), "
        "CAST(:ks AS text[])) WITH ORDINALITY AS t(c, k, i) ORDER BY t.i"
    )
    try:
        async with db.begin_nested():
            got = (await db.execute(sql, {"cs": ciphertexts, "ks": keys})).scalars().all()
        if len(got) == len(ciphertexts):
            return list(got)
    except Exception:  # noqa: BLE001 - a damaged title; found one by one below
        pass
    out: list[str | None] = []
    for c, k in zip(ciphertexts, keys, strict=True):
        try:
            async with db.begin_nested():
                out.append(
                    (
                        await db.execute(
                            sa.text("SELECT pgp_sym_decrypt(:c, :k)"), {"c": c, "k": k}
                        )
                    ).scalar_one()
                )
        except Exception:  # noqa: BLE001
            out.append(None)
    return out


def announce_renamed_conversations(renamed: list[FollowedConversation]) -> None:
    """Tell each owner's open tabs their sidebar titles changed. Call after the commit."""
    if not renamed:
        return
    from backend.turns import get_turn_runner
    from backend.turns.frames import renamed_frame

    runner = get_turn_runner()
    for conv in renamed:
        runner.publish_user(conv.owner_id, renamed_frame(conv.id, conv.title))


def write_renamed_trace(
    *,
    kind: str,
    user_id: UUID,
    automation_id: UUID,
    instance_id: UUID | None,
    old_name: str,
    new_name: str,
    conversations_renamed: int,
) -> None:
    """The employee's rename as one ``automation_renamed`` trace row, parented on the
    automation's id (the ``tool_ask_revoked`` precedent: ``audit_trace_events`` has no FK to
    the parent and no ``audit_tool_calls`` row is written for a non-tool action). *kind* is
    ``own`` (their own automation) or ``instance`` (their name for an admin blueprint)."""
    write_trace_event(
        automation_id,
        0,
        TraceEventType.AUTOMATION_RENAMED,
        _TRACE_ACTOR,
        {
            "kind": kind,
            "user_id": str(user_id),
            "automation_id": str(automation_id),
            "instance_id": str(instance_id) if instance_id is not None else None,
            "old_name": old_name,
            "new_name": new_name,
            "conversations_renamed": conversations_renamed,
        },
    )
