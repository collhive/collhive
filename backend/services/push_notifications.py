"""Phone and desktop notifications: the employee's devices and the sending (Web Push).

Decision 2026-12-30 (supersedes the dot-only decision of 2026-10-22): the installed chat can notify
the employee when a turn finished or failed, when it waits for them, and when an automation
delivered or failed. The sidebar dot is unchanged; this adds a notification on top of it.

* **Devices** (``push_subscriptions``): one row per browser install, addressed by the SHA-256 of
  its push endpoint (``endpoint_hash``), which the chat derives from the subscription its browser
  keeps - so the endpoint never travels in a URL and never needs to be decrypted to find a row.
  The endpoint and the two keys are encrypted with the platform key and never returned or logged.
  Three flags pick the kinds a device receives.
* **The install's key pair** (``push_vapid_keys``): generated on first use, the private half
  encrypted, only the public half ever served.
* **Sending** is always off the path of whatever happened: callers ``spawn`` a task (the turn
  runner and the automation run's commit hook do), and everything here swallows its own failures.
  A failure or a slow push service never delays or fails a turn.
* **What is said** is a name and the conversation's title - never message content. The title is
  decrypted here (it is encrypted per user in the database); the payload itself is encrypted to
  the device by ``backend.services.webpush``.
* **Who is skipped**: EVERY device of the employee while any open chat window of theirs
  (``chat_presence``, one row per socket, on any device, notifications on or not) is visible and
  shows the conversation and reported within ``PUSH_PRESENCE_FRESH_SECONDS`` (decision 2026-12-30:
  a conversation open anywhere silences it everywhere); a device whose flag for the kind is off;
  everything when the workspace switch (``system_config.push_notifications_enabled``) is off; an
  inactive user.
* **Logs** carry the kind, an outcome and a status code or an error type - never an endpoint, a
  key or any text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

import httpx
from sqlalchemy import case, delete, func, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from backend.constants import (
    PUSH_BODY_MAX_CHARS,
    PUSH_FALLBACK_PATH,
    PUSH_KEY_MAX_CHARS,
    PUSH_LABEL_MAX_CHARS,
    PUSH_PRESENCE_FRESH_SECONDS,
    PUSH_PRESENCE_REAP_AFTER_SECONDS,
    PUSH_PRESENCE_WINDOWS_PER_USER_MAX,
    PUSH_SEND_CONCURRENCY,
    PUSH_SEND_PROCESS_CONCURRENCY,
    PUSH_SEND_TIMEOUT_SECONDS,
    PUSH_SUBSCRIPTIONS_PER_USER_MAX,
    PUSH_TITLE_MAX_CHARS,
    PUSH_TTL_SECONDS,
    PUSH_VAPID_FALLBACK_SUBJECT,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.push import ChatPresence, PushSubscription, PushVapidKey
from backend.db.models.tenant import TenantConfig
from backend.services import webpush
from backend.services._conversations_crypto import try_decrypt_message_content
from backend.services._session import session
from backend.services.automation_names import EFFECTIVE_NAME
from backend.services.credential_crypto import decrypt_column, encrypt_value
from backend.services.errors import NotFoundError, ValidationError

logger = logging.getLogger(__name__)


class PushKind(StrEnum):
    """What happened, and so what a notification says."""

    ANSWER = "answer"
    FAILED = "failed"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_QUESTION = "waiting_question"
    WAITING_CONTINUE = "waiting_continue"
    AUTOMATION_DELIVERED = "automation_delivered"
    AUTOMATION_FAILED = "automation_failed"


#: The box of the Notifications panel each kind belongs to.
_FLAG_OF_KIND = {
    PushKind.ANSWER: "notify_answers",
    PushKind.FAILED: "notify_answers",
    PushKind.WAITING_APPROVAL: "notify_waiting",
    PushKind.WAITING_QUESTION: "notify_waiting",
    PushKind.WAITING_CONTINUE: "notify_waiting",
    PushKind.AUTOMATION_DELIVERED: "notify_automations",
    PushKind.AUTOMATION_FAILED: "notify_automations",
}

#: The turn pause reasons (``TurnWaitReason``) that notify, as the kind each one is.
_KIND_OF_PAUSE = {
    "tool_confirm": PushKind.WAITING_APPROVAL,
    "user_choice": PushKind.WAITING_QUESTION,
    "tool_limit": PushKind.WAITING_CONTINUE,
    "desktop": PushKind.WAITING_CONTINUE,
}


def kind_of_pause(reason: str | None) -> PushKind | None:
    """The notification a paused turn sends (``None`` for a reason that sends none)."""
    return _KIND_OF_PAUSE.get(reason or "")


# --- what a notification says ---------------------------------------------------------------------


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def compose(kind: PushKind, name: str | None, conversation_title: str | None) -> tuple[str, str]:
    """``(title, body)`` of a notification: a name and the conversation's title, never content.
    *name* is the persona's (a turn) or the automation's (a run)."""
    who = _cut(name, PUSH_TITLE_MAX_CHARS - 40) if name else None
    if kind is PushKind.ANSWER:
        title = f"{who}: your answer is ready" if who else "Your answer is ready"
    elif kind is PushKind.FAILED:
        title = f"{who}: your answer could not be completed" if who else "Your answer failed"
    elif kind is PushKind.WAITING_APPROVAL:
        title = f"{who} is waiting for your approval" if who else "Waiting for your approval"
    elif kind is PushKind.WAITING_QUESTION:
        title = f"{who} has a question for you" if who else "A question is waiting for you"
    elif kind is PushKind.WAITING_CONTINUE:
        title = f"{who} is waiting for you" if who else "Waiting for you"
    elif kind is PushKind.AUTOMATION_DELIVERED:
        title = f"{who} delivered" if who else "An automation delivered"
    else:
        title = f"{who} failed" if who else "An automation failed"
    body = _cut(conversation_title, PUSH_BODY_MAX_CHARS) if conversation_title else ""
    return title, body


def conversation_path(conversation_id: UUID | None) -> str:
    """Where tapping the notification goes: the chat, with that conversation open."""
    if conversation_id is None:
        return PUSH_FALLBACK_PATH
    return f"/?conversation={conversation_id}"


def build_payload(
    kind: PushKind, name: str | None, conversation_title: str | None, conversation_id: UUID | None
) -> bytes:
    """The JSON the service worker shows: ``title``, ``body``, ``tag`` (the conversation, so a
    repeat replaces the earlier one) and ``data.url``."""
    title, body = compose(kind, name, conversation_title)
    tag = str(conversation_id) if conversation_id is not None else f"collhive-{kind.value}"
    return json.dumps(
        {
            "title": title,
            "body": body,
            "tag": tag,
            "data": {"url": conversation_path(conversation_id)},
        },
        ensure_ascii=False,
    ).encode()


# --- the install's key pair ------------------------------------------------------------


async def _load_or_create_keys(db) -> tuple[str, str]:
    """``(public key, private key)``, generating and storing the pair on first use (two processes
    racing both insert with ON CONFLICT DO NOTHING and read the winner's)."""
    row = (
        await db.execute(
            select(PushVapidKey.public_key, decrypt_column(PushVapidKey.private_key)).limit(1)
        )
    ).first()
    if row is None:
        public, private = webpush.generate_vapid_keypair()
        encrypted = await encrypt_value(db, private)
        await db.execute(
            pg_insert(PushVapidKey)
            .values(id=1, public_key=public, private_key=encrypted)
            .on_conflict_do_nothing(index_elements=[PushVapidKey.id])
        )
        await db.commit()
        row = (
            await db.execute(
                select(PushVapidKey.public_key, decrypt_column(PushVapidKey.private_key)).limit(1)
            )
        ).one()
    return row[0], row[1]


async def workspace_enabled(db) -> bool:
    """The workspace switch (``system_config.push_notifications_enabled``, on when unset)."""
    value = (await db.execute(select(SystemConfig.push_notifications_enabled).limit(1))).scalar()
    return True if value is None else bool(value)


@dataclass(frozen=True)
class PushConfig:
    enabled: bool
    public_key: str


async def get_config() -> PushConfig:
    """The workspace switch and the public key the browser subscribes with (the pair is created
    on the first call)."""
    async with session() as db:
        enabled = await workspace_enabled(db)
        public, _ = await _load_or_create_keys(db)
        return PushConfig(enabled=enabled, public_key=public)


# --- the employee's devices -----------------------------------------------------------------------


def hash_endpoint(endpoint: str) -> str:
    """The device's id: the SHA-256 of its endpoint, hex (the chat derives the same)."""
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PushSettings:
    """What the Notifications panel shows for one device (never the subscription)."""

    endpoint_hash: str
    notify_answers: bool
    notify_waiting: bool
    notify_automations: bool
    label: str | None


def _settings_of(row) -> PushSettings:
    return PushSettings(
        endpoint_hash=row.endpoint_hash,
        notify_answers=row.notify_answers,
        notify_waiting=row.notify_waiting,
        notify_automations=row.notify_automations,
        label=row.label,
    )


def _check_key(name: str, value: str, length: int) -> None:
    try:
        raw = webpush.b64url_decode(value)
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(f"{name} is not valid base64url.") from exc
    if len(value) > PUSH_KEY_MAX_CHARS or len(raw) != length:
        raise ValidationError(f"{name} is not a valid push key.")


async def subscribe(
    user_id: UUID, *, endpoint: str, p256dh: str, auth: str, label: str | None
) -> PushSettings:
    """Register (or refresh) this device for *user_id*: upsert by the endpoint's hash, so a browser
    that signs in as another employee moves to them, and its choices start again from "all on"
    only when the row is new. Raises ``ValidationError`` (422) for an endpoint or keys that are
    not acceptable, and when the employee already has the most devices allowed."""
    try:
        webpush.validate_endpoint(endpoint, allow_local=webpush.allow_local_endpoints())
    except webpush.PushEndpointError as exc:
        raise ValidationError(str(exc)) from exc
    _check_key("p256dh", p256dh, 65)
    _check_key("auth", auth, 16)
    cleaned_label = _cut(label, PUSH_LABEL_MAX_CHARS) if label and label.strip() else None
    digest = hash_endpoint(endpoint)
    async with session() as db:
        existing = (
            await db.execute(
                select(PushSubscription.id, PushSubscription.user_id).where(
                    PushSubscription.endpoint_hash == digest
                )
            )
        ).first()
        if existing is None or existing.user_id != user_id:
            count = (
                await db.execute(
                    select(func.count())
                    .select_from(PushSubscription)
                    .where(PushSubscription.user_id == user_id)
                )
            ).scalar_one()
            if count >= PUSH_SUBSCRIPTIONS_PER_USER_MAX:
                raise ValidationError(
                    f"You can have at most {PUSH_SUBSCRIPTIONS_PER_USER_MAX} devices with "
                    "notifications on. Turn one off first."
                )
        encrypted_endpoint = await encrypt_value(db, endpoint)
        encrypted_p256dh = await encrypt_value(db, p256dh)
        encrypted_auth = await encrypt_value(db, auth)
        values = {
            "user_id": user_id,
            "endpoint": encrypted_endpoint,
            "p256dh": encrypted_p256dh,
            "auth": encrypted_auth,
            "label": cleaned_label,
        }
        # One statement, so two first subscribes of the same endpoint cannot both insert. The
        # choices stay when the device is the same employee's and start again from "all on" when
        # a browser changes hands.
        insert = pg_insert(PushSubscription).values(
            endpoint_hash=digest,
            **values,
        )
        table = PushSubscription.__table__
        same_owner = table.c.user_id == insert.excluded.user_id
        await db.execute(
            insert.on_conflict_do_update(
                index_elements=[table.c.endpoint_hash],
                set_={
                    **{key: insert.excluded[key] for key in values},
                    **{
                        flag: case((same_owner, table.c[flag]), else_=true())
                        for flag in ("notify_answers", "notify_waiting", "notify_automations")
                    },
                },
            )
        )
        await db.commit()
        row = (
            await db.execute(
                select(PushSubscription)
                .where(PushSubscription.endpoint_hash == digest)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return _settings_of(row)


async def get_settings(user_id: UUID, endpoint_hash: str) -> PushSettings:
    """The device's choices; ``NotFoundError`` when it is not registered for this employee."""
    async with session() as db:
        row = (
            await db.execute(
                select(PushSubscription).where(
                    PushSubscription.user_id == user_id,
                    PushSubscription.endpoint_hash == endpoint_hash,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError("This device has no notifications turned on.")
        return _settings_of(row)


async def update_settings(
    user_id: UUID,
    endpoint_hash: str,
    *,
    notify_answers: bool | None = None,
    notify_waiting: bool | None = None,
    notify_automations: bool | None = None,
) -> PushSettings:
    """Change the device's boxes (``None`` leaves one as it is)."""
    changes = {
        key: value
        for key, value in (
            ("notify_answers", notify_answers),
            ("notify_waiting", notify_waiting),
            ("notify_automations", notify_automations),
        )
        if value is not None
    }
    async with session() as db:
        row = (
            await db.execute(
                select(PushSubscription).where(
                    PushSubscription.user_id == user_id,
                    PushSubscription.endpoint_hash == endpoint_hash,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError("This device has no notifications turned on.")
        for key, value in changes.items():
            setattr(row, key, value)
        await db.commit()
        await db.refresh(row)
        return _settings_of(row)


async def unsubscribe(user_id: UUID, endpoint_hash: str) -> bool:
    """Forget this device (idempotent: False when it was not registered)."""
    async with session() as db:
        result = await db.execute(
            delete(PushSubscription).where(
                PushSubscription.user_id == user_id,
                PushSubscription.endpoint_hash == endpoint_hash,
            )
        )
        await db.commit()
        return (result.rowcount or 0) > 0


async def delete_for_user(db, user_id: UUID) -> None:
    """Every device of *user_id* (a deactivated account); the caller commits."""
    await db.execute(delete(PushSubscription).where(PushSubscription.user_id == user_id))


async def set_presence(
    user_id: UUID, window_id: UUID | None, conversation_id: UUID | None
) -> UUID | None:
    """An open chat window (one socket) reports the conversation it shows while visible
    (``None``: hidden, or no conversation open). Returns the window's id (made on the first
    report, to be passed again) or ``None`` when the window was not recorded (the employee has the
    most windows already: a notification then goes out - fail open). A conversation that is not
    the employee's is treated as none."""
    async with session() as db:
        if conversation_id is not None:
            owned = (
                await db.execute(
                    select(Conversation.id).where(
                        Conversation.id == conversation_id, Conversation.user_id == user_id
                    )
                )
            ).scalar_one_or_none()
            conversation_id = owned
        now = datetime.now(UTC)
        if window_id is not None:
            updated = await db.execute(
                update(ChatPresence)
                .where(ChatPresence.id == window_id, ChatPresence.user_id == user_id)
                .values(conversation_id=conversation_id, seen_at=now)
            )
            if updated.rowcount:
                await db.commit()
                return window_id
        # A new window: first reap what is certainly dead, then respect the employee's bound.
        await db.execute(
            delete(ChatPresence).where(
                ChatPresence.seen_at < now - timedelta(seconds=PUSH_PRESENCE_REAP_AFTER_SECONDS)
            )
        )
        count = (
            await db.execute(
                select(func.count())
                .select_from(ChatPresence)
                .where(ChatPresence.user_id == user_id)
            )
        ).scalar_one()
        if count >= PUSH_PRESENCE_WINDOWS_PER_USER_MAX:
            await db.commit()
            return None
        new_id = uuid4()
        db.add(
            ChatPresence(id=new_id, user_id=user_id, conversation_id=conversation_id, seen_at=now)
        )
        await db.commit()
        return new_id


async def clear_presence(user_id: UUID, window_id: UUID | None) -> None:
    """The socket closed: its window no longer shows anything (other windows are untouched)."""
    if window_id is None:
        return
    async with session() as db:
        await db.execute(
            delete(ChatPresence).where(
                ChatPresence.id == window_id, ChatPresence.user_id == user_id
            )
        )
        await db.commit()


async def _is_being_looked_at(db, user_id: UUID, conversation_id: UUID | None) -> bool:
    """Whether any open, visible chat window of the employee - on any device, with notifications
    on or not - shows the conversation and reported within ``PUSH_PRESENCE_FRESH_SECONDS``."""
    if conversation_id is None:
        return False
    fresh_after = datetime.now(UTC) - timedelta(seconds=PUSH_PRESENCE_FRESH_SECONDS)
    found = await db.execute(
        select(ChatPresence.id)
        .where(
            ChatPresence.user_id == user_id,
            ChatPresence.conversation_id == conversation_id,
            ChatPresence.seen_at > fresh_after,
        )
        .limit(1)
    )
    return found.first() is not None


# --- sending --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Device:
    id: UUID
    endpoint: str
    p256dh: str
    auth: str


async def _devices_for(
    db, user_id: UUID, kind: PushKind, conversation_id: UUID | None
) -> list[_Device]:
    """The employee's devices that want this kind; none while a window of theirs shows the
    conversation."""
    flag = getattr(PushSubscription, _FLAG_OF_KIND[kind])
    if await _is_being_looked_at(db, user_id, conversation_id):
        return []
    query = select(
        PushSubscription.id,
        decrypt_column(PushSubscription.endpoint),
        decrypt_column(PushSubscription.p256dh),
        decrypt_column(PushSubscription.auth),
    ).where(PushSubscription.user_id == user_id, flag.is_(True))
    rows = (await db.execute(query)).all()
    return [_Device(r[0], r[1], r[2], r[3]) for r in rows]


async def _conversation_title(db, user_id: UUID, conversation_id: UUID | None) -> str | None:
    if conversation_id is None:
        return None
    title = (
        await db.execute(
            select(Conversation.title).where(
                Conversation.id == conversation_id, Conversation.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if title is None:
        return None
    return await try_decrypt_message_content(db, title, user_id)


async def _vapid_identity(db) -> webpush.VapidIdentity:
    public, private = await _load_or_create_keys(db)
    public_url = (await db.execute(select(TenantConfig.public_url).limit(1))).scalar()
    return webpush.VapidIdentity(
        subject=public_url or PUSH_VAPID_FALLBACK_SUBJECT, public_key=public, private_key=private
    )


_process_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _process_slot() -> asyncio.Semaphore:
    """The process-wide cap on sends in flight (one per event loop: a semaphore binds to the loop
    that first waits on it)."""
    loop = asyncio.get_running_loop()
    slot = _process_slots.get(loop)
    if slot is None:
        slot = _process_slots[loop] = asyncio.Semaphore(PUSH_SEND_PROCESS_CONCURRENCY)
    return slot


def _new_client() -> httpx.AsyncClient:
    """The HTTP client of one dispatch (a seam: tests answer for the push services)."""
    return httpx.AsyncClient()


async def _send_one(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    device: _Device,
    payload: bytes,
    vapid: webpush.VapidIdentity,
    kind: PushKind,
) -> tuple[UUID, str, int | None]:
    """``(device id, outcome, status)``; an outcome is ``sent``, ``gone``, ``refused`` or
    ``error``. Never raises; nothing about the device or the payload is logged."""
    async with semaphore, _process_slot():
        try:
            status = await webpush.send(
                client,
                endpoint=device.endpoint,
                p256dh=device.p256dh,
                auth=device.auth,
                payload=payload,
                vapid=vapid,
                ttl_seconds=PUSH_TTL_SECONDS,
                timeout=PUSH_SEND_TIMEOUT_SECONDS,
            )
        except webpush.PushEndpointError:
            # The endpoint fails the guard now (or its name resolves inward): the device is
            # unusable, so its row goes like a subscription the push service reports gone.
            logger.warning("Push endpoint refused: kind=%s", kind.value)
            return device.id, "gone", None
        except Exception as exc:  # noqa: BLE001 - a push never fails what caused it
            logger.warning("Push send failed: kind=%s error=%s", kind.value, type(exc).__name__)
            return device.id, "error", None
    if status in (404, 410):
        outcome = "gone"
    elif 200 <= status < 300:
        outcome = "sent"
    else:
        outcome = "refused"
    logger.info("Push send: kind=%s outcome=%s status=%s", kind.value, outcome, status)
    return device.id, outcome, status


async def _dispatch(
    user_id: UUID,
    kind: PushKind,
    name: str | None,
    conversation_id: UUID | None,
) -> int:
    """Send *kind* to every device of the employee that should get it; returns how many pushes
    the services accepted. Everything that can go wrong is caught here."""
    try:
        async with session() as db:
            if not await workspace_enabled(db):
                return 0
            active = (
                await db.execute(select(User.active).where(User.id == user_id))
            ).scalar_one_or_none()
            if not active:
                return 0
            devices = await _devices_for(db, user_id, kind, conversation_id)
            if not devices:
                return 0
            title = await _conversation_title(db, user_id, conversation_id)
            vapid = await _vapid_identity(db)
        payload = build_payload(kind, name, title, conversation_id)
        semaphore = asyncio.Semaphore(PUSH_SEND_CONCURRENCY)
        async with _new_client() as client:
            results = await asyncio.gather(
                *(_send_one(client, semaphore, d, payload, vapid, kind) for d in devices)
            )
        gone = [device_id for device_id, outcome, _ in results if outcome == "gone"]
        sent = [device_id for device_id, outcome, _ in results if outcome == "sent"]
        async with session() as db:
            if gone:
                await db.execute(delete(PushSubscription).where(PushSubscription.id.in_(gone)))
            if sent:
                await db.execute(
                    update(PushSubscription)
                    .where(PushSubscription.id.in_(sent))
                    .values(last_used_at=datetime.now(UTC))
                )
            await db.commit()
        return len(sent)
    except Exception as exc:  # noqa: BLE001 - never raise into a turn or a run
        logger.warning("Push dispatch failed: kind=%s error=%s", kind.value, type(exc).__name__)
        return 0


async def notify_turn(
    user_id: UUID, conversation_id: UUID, kind: PushKind, persona_name: str | None
) -> int:
    """A chat turn finished, failed or paused for the employee."""
    return await _dispatch(user_id, kind, persona_name, conversation_id)


async def notify_automation_run(run_id: UUID, status: str) -> int:
    """An automation run ended: *delivered* when it succeeded and posted to a conversation,
    *failed* when it ended in an error. Sends nothing for a run with neither (a success that
    delivered nowhere, a run still going or waiting for the owner)."""
    from backend.db.constants import AutomationRunStatus

    failed = status in (
        AutomationRunStatus.ERROR.value,
        AutomationRunStatus.RBAC_DENIED.value,
        AutomationRunStatus.POLICY_BLOCKED.value,
        AutomationRunStatus.AUTONOMY_DENIED.value,
    )
    if not failed and status != AutomationRunStatus.SUCCESS.value:
        return 0
    try:
        from backend.db.models.automations import AutomationRunDelivery

        async with session() as db:
            owner = (
                await db.execute(
                    select(AutomationInstance.user_id, EFFECTIVE_NAME)
                    .select_from(AutomationRun)
                    .join(AutomationInstance, AutomationInstance.id == AutomationRun.instance_id)
                    .join(Automation, Automation.id == AutomationInstance.blueprint_id)
                    .where(AutomationRun.id == run_id)
                )
            ).first()
            if owner is None:
                return 0
            conversation_id = (
                await db.execute(
                    select(AutomationRunDelivery.conversation_id)
                    .where(AutomationRunDelivery.run_id == run_id)
                    .order_by(AutomationRunDelivery.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        if not failed and conversation_id is None:
            return 0
        kind = PushKind.AUTOMATION_FAILED if failed else PushKind.AUTOMATION_DELIVERED
        return await _dispatch(owner[0], kind, owner[1], conversation_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Push for an automation run failed: error=%s", type(exc).__name__)
        return 0
