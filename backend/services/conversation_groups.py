"""The sidebar's persona-partitioned conversation view (decision
2026-10-20): ``GET /api/conversations/groups``, its paged read, and the group
delete.

Every conversation of the caller lands in exactly ONE group:

  * ``p:<persona>`` — the personas it selected that the caller can still
    reach (connected + enabled, ``get_connected_personas``) are exactly that
    one;
  * ``c:<personas>`` — exactly that set of two or more (a "combined" group,
    named in the caller's persona-picker order: ``A & B``, ``A, B & C``);
  * ``other`` — it selected nothing (a legacy conversation) or none of its
    personas is reachable any more. Opening one offers the persona re-pick; after
    it the conversation moves to its persona's group.

An automation's run-log (monitoring) conversation has no selection of its own:
it is listed under ``run_log_persona_ids`` (below). Groups are derived on read
from the caller's own rows — no new column, so nothing to backfill or keep in
step when a persona is connected, disabled or re-picked.

Classification works on slim rows (id, pinned, last activity, selected persona
ids) for all of the caller's conversations in three statements; only a page's
worth of rows is then loaded in full (titles decrypted, chips, automation
joins) via ``conversations.summaries_query``. Pages use a keyset cursor over
the sort key (pinned first, newest first, id), so a conversation arriving or
leaving between two pages never skips or repeats a row.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRunDelivery,
)
from backend.db.models.conversations import Conversation, ConversationPersona
from backend.rbac.enforce import get_connected_personas
from backend.schemas.conversations import (
    ConversationGroup,
    ConversationGroupPage,
    ConversationSummary,
    DeleteGroupResult,
)
from backend.services._persona_scope import blueprint_run_personas, persona_reach
from backend.services._session import session
from backend.services.conversations import delete_conversations_by_id, summaries_query
from backend.services.errors import ConflictError, ValidationError

OTHER_GROUP_KEY = "other"
OTHER_GROUP_NAME = "Other conversations"

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


@dataclass(frozen=True)
class _Entry:
    id: UUID
    pinned: bool
    last_message_at: datetime
    is_run_log: bool
    # An automation RESULT thread (a run delivered into it); a
    # run log is never one. The persona card lists these under Automations.
    is_delivery: bool = False
    # A run log listed in a single-persona group. Its automation is
    # on that persona's card (the group is the persona ``run_log_persona_ids``
    # resolved: reachable, so the automation is attached/owned and listed), and
    # the card shows it as the automation's "Run log" row, not in Recent
    # conversations. A run log in "Other" (its automation dormant) is not one.
    run_log_listed: bool = False

    @property
    def sort_key(self) -> tuple[int, int, str]:
        """Pinned first, then newest first, then id — ascending order."""
        micros = (self.last_message_at - _EPOCH) // _MICROSECOND
        return (0 if self.pinned else 1, -micros, str(self.id))


@dataclass
class _Group:
    key: str
    kind: str
    name: str
    persona_ids: list[UUID]
    entries: list[_Entry]


async def run_log_persona_ids(
    db: AsyncSession, user_id: UUID, blueprint_by_conversation: dict[UUID, UUID]
) -> dict[UUID, UUID]:
    """``{run-log conversation id: persona id}`` — the persona each automation
    run log is listed under. An admin blueprint's run log goes to the persona
    its owner reaches the blueprint through (first in picker order, the one
    its steps run as — ``blueprint_run_persona``); an employee's OWN
    automation's goes to its own ``automations.persona_id`` while
    the owner can reach that persona (connected + enabled) — a dormant one is
    absent and listed under "Other conversations"."""
    blueprint_ids = set(blueprint_by_conversation.values())
    personas = await blueprint_run_personas(db, blueprint_ids, user_id)
    own = dict(
        (
            await db.execute(
                select(Automation.id, Automation.persona_id).where(
                    Automation.id.in_(blueprint_ids),
                    Automation.user_id == user_id,
                    Automation.persona_id.is_not(None),
                )
            )
        ).all()
    )
    reach = await persona_reach(db, user_id, set(own.values()))
    for blueprint_id, persona_id in own.items():
        if persona_id in reach and reach[persona_id][1]:
            personas[blueprint_id] = (persona_id, reach[persona_id][0])
    return {
        conversation_id: personas[blueprint_id][0]
        for conversation_id, blueprint_id in blueprint_by_conversation.items()
        if blueprint_id in personas
    }


def combined_name(names: list[str]) -> str:
    """``A & B``; three or more: ``A, B & C``."""
    if len(names) <= 2:
        return " & ".join(names)
    return f"{', '.join(names[:-1])} & {names[-1]}"


def persona_key(persona_id: UUID) -> str:
    return f"p:{persona_id}"


def combined_key(persona_ids: set[UUID]) -> str:
    return "c:" + ",".join(sorted(str(p) for p in persona_ids))


async def _build_groups(db: AsyncSession, user_id: UUID) -> list[_Group]:
    """Every non-empty group of the caller's conversations: single-persona
    groups in picker order, then combined groups by most recent activity,
    then ``other``. Each group's entries are sorted (pinned, newest)."""
    personas = await get_connected_personas(user_id, db)
    picker_index = {p.id: i for i, p in enumerate(personas)}
    name_of = {p.id: p.name for p in personas}

    conv_rows = (
        await db.execute(
            select(Conversation.id, Conversation.pinned, Conversation.last_message_at).where(
                Conversation.user_id == user_id
            )
        )
    ).all()
    run_logs = {
        conversation_id: blueprint_id
        for conversation_id, blueprint_id in (
            await db.execute(
                select(AutomationInstance.conversation_id, AutomationInstance.blueprint_id)
                .join(Conversation, Conversation.id == AutomationInstance.conversation_id)
                .where(Conversation.user_id == user_id)
            )
        ).all()
    }
    deliveries = set(
        (
            await db.execute(
                select(AutomationRunDelivery.conversation_id)
                .join(Conversation, Conversation.id == AutomationRunDelivery.conversation_id)
                .where(Conversation.user_id == user_id)
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    selected: dict[UUID, set[UUID]] = {}
    for conversation_id, persona_id in (
        await db.execute(
            select(ConversationPersona.conversation_id, ConversationPersona.persona_id)
            .join(Conversation, Conversation.id == ConversationPersona.conversation_id)
            .where(Conversation.user_id == user_id)
        )
    ).all():
        selected.setdefault(conversation_id, set()).add(persona_id)
    run_log_personas = await run_log_persona_ids(db, user_id, run_logs)

    by_key: dict[str, _Group] = {}

    def add(key: str, kind: str, name: str, persona_ids: list[UUID], entry: _Entry) -> None:
        group = by_key.get(key)
        if group is None:
            group = by_key[key] = _Group(key, kind, name, persona_ids, [])
        group.entries.append(entry)

    for conversation_id, pinned, last_message_at in conv_rows:
        entry = _Entry(
            conversation_id,
            bool(pinned),
            last_message_at,
            conversation_id in run_logs,
            conversation_id in deliveries and conversation_id not in run_logs,
        )
        if entry.is_run_log:
            pid = run_log_personas.get(conversation_id)
            reachable = [pid] if pid is not None else []
        else:
            reachable = sorted(
                (p for p in selected.get(conversation_id, ()) if p in picker_index),
                key=lambda p: picker_index[p],
            )
        if not reachable:
            add(OTHER_GROUP_KEY, "other", OTHER_GROUP_NAME, [], entry)
        elif len(reachable) == 1:
            if entry.is_run_log:
                entry = replace(entry, run_log_listed=True)
            add(persona_key(reachable[0]), "persona", name_of[reachable[0]], reachable, entry)
        else:
            add(
                combined_key(set(reachable)),
                "combined",
                combined_name([name_of[p] for p in reachable]),
                reachable,
                entry,
            )

    for group in by_key.values():
        group.entries.sort(key=lambda e: e.sort_key)

    def order(group: _Group) -> tuple[int, int, float]:
        if group.kind == "persona":
            return (0, picker_index[group.persona_ids[0]], 0.0)
        if group.kind == "combined":
            newest = max(e.last_message_at for e in group.entries)
            return (1, 0, -newest.timestamp())
        return (2, 0, 0.0)

    return sorted(by_key.values(), key=order)


def _encode_cursor(entry: _Entry) -> str:
    raw = json.dumps(list(entry.sort_key)).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _reject_constant(name: str) -> float:
    raise ValueError(f"non-finite number {name}")


def _decode_cursor(cursor: str) -> tuple[int, int, str]:
    try:
        pinned, micros, entry_id = json.loads(
            base64.urlsafe_b64decode(cursor.encode()), parse_constant=_reject_constant
        )
        return (int(pinned), int(micros), str(entry_id))
    except (ValueError, TypeError, OverflowError):
        raise ValidationError("Invalid cursor") from None


def _page(
    entries: list[_Entry], cursor: str | None, limit: int, *, persona_group: bool = False
) -> tuple[list[_Entry], str | None]:
    """A page of the (sorted) entries and the cursor of its last one while more
    follow. After *cursor*: the entries after it. The FIRST page (no cursor)
    is every pinned entry plus the newest unpinned ones - pins ride along
    instead of taking slots, so the loaded rows always include the newest
    unpinned conversations (the persona card's row dot reads them).
    The order is unchanged: pinned first.

    In a single-persona group (*persona_group*) a page holds
    *limit* unpinned conversations that are not automation result threads: the
    card lists those under Automations, so counting them toward the page would
    let a flood of deliveries leave Recent conversations nearly empty. Delivery
    threads interleaved before the page's last such conversation ride along
    (their dots still feed the card's aggregate): the newest *limit* of them;
    the rest are skipped, not made the page's end, so an hourly automation
    never pushes the plain chats off the first page. When fewer than *limit*
    plain conversations remain, up to *limit* delivery threads after them also
    come with the page, and the cursor carries on over the deliveries still
    left. The cursor always continues from the page's last returned row;
    skipped deliveries lie before it and are listed under Automations, so
    paging never repeats a row. Every other group pages exactly as before
    (deliveries are ordinary rows there).

    A run log listed under Automations (``run_log_listed``) is not
    paged at all: there is at most one per automation, the card needs each one's
    activity dot, so the FIRST page carries every one of them (merged into sort
    order, outside the page size and the rider cap) and later pages carry none -
    no duplicate, no gap."""
    run_logs: list[_Entry] = []
    if persona_group:
        run_logs = [e for e in entries if e.run_log_listed]
        entries = [e for e in entries if not e.run_log_listed]
    if cursor is not None:
        after = _decode_cursor(cursor)
        entries = [e for e in entries if e.sort_key > after]
        run_logs = []
    page, next_cursor = _page_entries(entries, limit, persona_group=persona_group)
    if run_logs:
        page = sorted([*page, *run_logs], key=lambda e: e.sort_key)
    return page, next_cursor


def _page_entries(
    entries: list[_Entry], limit: int, *, persona_group: bool
) -> tuple[list[_Entry], str | None]:
    """``_page``'s paging over entries already narrowed to what follows the cursor."""
    if not persona_group:
        size = 0
        counted = 0
        for entry in entries:
            size += 1
            if not entry.pinned:
                counted += 1
                if counted == limit:
                    break
        page = entries[:size]
        return page, (_encode_cursor(page[-1]) if len(entries) > size else None)

    # Where the plain rows end: the limit-th unpinned plain one, else the last
    # (pinned rows come first and are always part of the page).
    end = -1
    counted = 0
    for i, entry in enumerate(entries):
        if entry.pinned:
            end = i
        elif not entry.is_delivery:
            end = i
            counted += 1
            if counted == limit:
                break
    page: list[_Entry] = []
    riders = 0
    for entry in entries[: end + 1]:
        if entry.is_delivery and not entry.pinned:
            riders += 1
            if riders > limit:
                continue
        page.append(entry)
    last = end
    if counted < limit:
        # Only deliveries are left past the last plain row: up to `limit` of them.
        tail = entries[end + 1 : end + 1 + limit]
        page.extend(tail)
        last = end + len(tail)
    return page, (_encode_cursor(page[-1]) if page and len(entries) > last + 1 else None)


async def _summaries(
    db: AsyncSession, user_id: UUID, entries: list[_Entry]
) -> list[ConversationSummary]:
    if not entries:
        return []
    by_id = {s.id: s for s in await summaries_query(db, user_id, ids=[e.id for e in entries])}
    return [by_id[e.id] for e in entries if e.id in by_id]


def _deletable(entries: list[_Entry], *, persona_group: bool = False) -> list[_Entry]:
    """What a group delete removes: neither pinned nor an automation run log -
    and, in a single-persona group, not an automation result thread either: the
    persona card lists those under Automations, not in its Recent conversations,
    so its delete-all must not remove what that list does not show."""
    return [
        e
        for e in entries
        if not e.pinned and not e.is_run_log and not (persona_group and e.is_delivery)
    ]


async def list_conversation_groups(user_id: UUID, *, limit: int) -> list[ConversationGroup]:
    """Every group with its first page. The pages' rows are loaded with ONE
    ``summaries_query`` for all groups (the statement count does not grow with
    the number of groups) and split back per group."""
    async with session() as db:
        groups = await _build_groups(db, user_id)
        pages = [
            _page(group.entries, None, limit, persona_group=group.kind == "persona")
            for group in groups
        ]
        by_id = {
            summary.id: summary
            for summary in await _summaries(db, user_id, [e for page, _ in pages for e in page])
        }
        return [
            ConversationGroup(
                key=group.key,
                kind=group.kind,  # type: ignore[arg-type]
                name=group.name,
                persona_ids=group.persona_ids,
                total=len(group.entries),
                deletable_count=len(
                    _deletable(group.entries, persona_group=group.kind == "persona")
                ),
                delivery_count=sum(1 for e in group.entries if e.is_delivery),
                run_log_count=sum(1 for e in group.entries if e.run_log_listed),
                conversations=[by_id[e.id] for e in page if e.id in by_id],
                next_cursor=next_cursor,
            )
            for group, (page, next_cursor) in zip(groups, pages, strict=True)
        ]


def _validate_key(key: str) -> None:
    if key == OTHER_GROUP_KEY:
        return
    prefix, _, rest = key.partition(":")
    try:
        ids = [UUID(part) for part in rest.split(",")] if rest else []
    except ValueError:
        ids = []
    if (prefix == "p" and len(ids) == 1) or (prefix == "c" and len(ids) >= 2):
        return
    raise ValidationError("Invalid conversation group key")


async def _entries_of(db: AsyncSession, user_id: UUID, key: str) -> list[_Entry]:
    _validate_key(key)
    for group in await _build_groups(db, user_id):
        if group.key == key:
            return group.entries
    return []


async def get_conversation_group_page(
    user_id: UUID, key: str, *, cursor: str | None, limit: int
) -> ConversationGroupPage:
    """A page of one group — empty (not an error) for a well-formed key the
    caller has no conversations under, including a persona they cannot reach."""
    async with session() as db:
        entries = await _entries_of(db, user_id, key)
        page, next_cursor = _page(entries, cursor, limit, persona_group=key.startswith("p:"))
        return ConversationGroupPage(
            conversations=await _summaries(db, user_id, page), next_cursor=next_cursor
        )


async def delete_conversation_group(
    user_id: UUID, key: str, *, expected_count: int | None = None
) -> DeleteGroupResult:
    """Delete every conversation in the group except pinned ones, automation
    run logs and (in a persona group) automation result threads, with
    ``delete_all_conversations``'s cleanup. The set is re-derived server-side,
    so it is the group as it is now. With *expected_count* (what the confirm
    showed) a different current count
    raises ``ConflictError`` and nothing is deleted; the exclusions are also
    enforced by the delete statement itself."""
    async with session() as db:
        entries = await _entries_of(db, user_id, key)
    deletable = _deletable(entries, persona_group=key.startswith("p:"))
    if expected_count is not None and expected_count != len(deletable):
        raise ConflictError(
            f"The group changed: {len(deletable)} conversations would be deleted now, "
            f"not {expected_count}."
        )
    ids = await delete_conversations_by_id(
        user_id, [e.id for e in deletable], keep_pinned_and_run_logs=True
    )
    return DeleteGroupResult(deleted_count=len(ids), deleted_ids=ids)
