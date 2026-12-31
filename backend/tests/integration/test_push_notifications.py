"""Phone and desktop notifications: the employee's devices (subscribe, read, change, remove), the
install's key pair, what each event sends and to whom, and what is never in a payload or a log.

The push services are a ``MockTransport`` the dispatch's client is swapped for; the device is a real
P-256 key pair, so a received body is decrypted the way a browser would.
"""

from __future__ import annotations

import json
import logging
import os
import struct
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.dual import get_current_user_dual
from backend.auth.jwt import get_current_user
from backend.constants import (
    PUSH_PRESENCE_FRESH_SECONDS,
    PUSH_PRESENCE_REAP_AFTER_SECONDS,
    PUSH_PRESENCE_WINDOWS_PER_USER_MAX,
    PUSH_SUBSCRIPTIONS_PER_USER_MAX,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
)
from backend.db.models.automations import AutomationRun
from backend.db.models.platform import SystemConfig
from backend.db.models.push import ChatPresence, PushSubscription, PushVapidKey
from backend.main import create_app
from backend.services import admin_users, webpush
from backend.services import push_notifications as push
from backend.services._conversations_persistence import create_conversation, persist_user_message
from backend.services.push_notifications import PushKind, hash_endpoint
from backend.services.webpush import b64url_decode, b64url_encode
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_automation_deliveries_api import _make_delivery
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
MESSAGE_CONTENT = "The merger with Acme closes on Friday, keep it quiet"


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


class Device:
    """A browser: a real subscription key pair, and the pushes its push service received."""

    def __init__(self, name: str = "fcm") -> None:
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.auth = os.urandom(16)
        self.endpoint = f"https://{name}.googleapis.com/fcm/send/{uuid.uuid4()}"
        self.received: list[dict] = []
        self.status = 201

    @property
    def hash(self) -> str:
        return hash_endpoint(self.endpoint)

    @property
    def body(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "p256dh": b64url_encode(self.public),
            "auth": b64url_encode(self.auth),
            "label": "Chrome on Android",
        }

    def open(self, request: httpx.Request) -> dict:
        data = request.content
        salt, id_length = data[:16], data[20]
        sender = data[21 : 21 + id_length]
        shared = self.private.exchange(
            ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender)
        )
        ikm = HKDF(
            hashes.SHA256(), 32, self.auth, b"WebPush: info\x00" + self.public + sender
        ).derive(shared)
        key = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\x00").derive(ikm)
        nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\x00").derive(ikm)
        assert struct.unpack(">I", data[16:20])[0] == 4096
        return json.loads(AESGCM(key).decrypt(nonce, data[21 + id_length :], None)[:-1])


class PushServices:
    """Every device's push service, as one transport."""

    def __init__(self) -> None:
        self.devices: dict[str, Device] = {}
        self.requests: list[httpx.Request] = []

    def add(self, device: Device) -> Device:
        self.devices[device.endpoint] = device
        return device

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        # The send connects to the checked address and keeps the name in Host.
        device = self.devices[f"https://{request.headers['host']}{request.url.raw_path.decode()}"]
        if device.status in (201, 202):
            device.received.append(device.open(request))
        return httpx.Response(device.status)

    def patch(self):
        stack = ExitStack()
        stack.enter_context(
            patch.object(
                push,
                "_new_client",
                lambda: httpx.AsyncClient(transport=httpx.MockTransport(self)),
            )
        )
        return stack


@pytest.fixture
def services():
    return PushServices()


async def _subscribe(user, device: Device, services: PushServices | None = None, **flags):
    if services is not None:
        services.add(device)
    settings = await push.subscribe(
        user.id,
        endpoint=device.endpoint,
        p256dh=b64url_encode(device.public),
        auth=b64url_encode(device.auth),
        label="Chrome on Android",
    )
    if flags:
        settings = await push.update_settings(user.id, device.hash, **flags)
    return settings


async def _conversation(db, user, title="Q3 forecast", message=MESSAGE_CONTENT):
    conv = await create_conversation(db, user.id, title=title)
    await persist_user_message(db, conv, message)
    return conv


def _app(user):
    app = create_app()

    async def _me():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user_dual] = _me
    app.dependency_overrides[get_current_user] = _me
    return app


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# --- the endpoints ----------------------------------------


@pytest.mark.asyncio
async def test_subscribe_read_update_and_unsubscribe_a_device(db):
    user = await make_user(db)
    device = Device()
    async with _client(_app(user)) as client:
        created = await client.post("/api/push/subscriptions", json=device.body)
        assert created.status_code == 200
        assert created.json() == {
            "endpoint_hash": device.hash,
            "notify_answers": True,
            "notify_waiting": True,
            "notify_automations": True,
            "label": "Chrome on Android",
        }
        # Nothing returned carries the subscription.
        assert device.endpoint not in created.text and device.body["auth"] not in created.text

        path = f"/api/push/subscriptions/{device.hash}"
        assert (await client.get(path)).json()["notify_waiting"] is True
        changed = await client.patch(path, json={"notify_waiting": False})
        assert changed.json()["notify_waiting"] is False
        assert changed.json()["notify_answers"] is True
        assert (await client.get(path)).json()["notify_waiting"] is False

        assert (await client.delete(path)).status_code == 204
        assert (await client.get(path)).status_code == 404
        # Idempotent: turning an already-off device off is not an error.
        assert (await client.delete(path)).status_code == 204


@pytest.mark.asyncio
async def test_a_device_is_the_callers_own_and_a_browser_signing_in_as_someone_else_moves(db):
    alice, bob = await make_user(db), await make_user(db)
    device = Device()
    await _subscribe(alice, device, notify_answers=False)
    path = f"/api/push/subscriptions/{device.hash}"
    async with _client(_app(bob)) as client:
        assert (await client.get(path)).status_code == 404
        assert (await client.patch(path, json={"notify_answers": True})).status_code == 404
        assert (await client.delete(path)).status_code == 204  # not theirs: nothing removed
    assert (await push.get_settings(alice.id, device.hash)).notify_answers is False

    # The same browser, now Bob: one row, Bob's, his choices start from all on.
    await _subscribe(bob, device)
    rows = (
        (
            await db.execute(
                select(PushSubscription).where(PushSubscription.endpoint_hash == device.hash)
            )
        )
        .scalars()
        .all()
    )
    assert [r.user_id for r in rows] == [bob.id]
    assert rows[0].notify_answers is True


@pytest.mark.asyncio
async def test_subscribing_again_keeps_the_choices_and_a_malformed_request_is_refused(db):
    user = await make_user(db)
    device = Device()
    await _subscribe(user, device, notify_automations=False)
    again = await _subscribe(user, device)
    assert again.notify_automations is False
    async with _client(_app(user)) as client:
        for change in (
            {"endpoint": "http://fcm.googleapis.com/x"},
            {"endpoint": "https://10.1.2.3/x"},
            {"endpoint": "https://localhost/x"},
            {"p256dh": b64url_encode(b"short")},
            {"auth": "!!!"},
        ):
            refused = await client.post("/api/push/subscriptions", json={**Device().body, **change})
            assert refused.status_code == 422, change
        assert (await client.get("/api/push/subscriptions/not-a-hash")).status_code == 422


@pytest.mark.asyncio
async def test_the_most_devices_per_employee_is_enforced(db):
    user = await make_user(db)
    first = Device()
    await _subscribe(user, first)
    for _ in range(PUSH_SUBSCRIPTIONS_PER_USER_MAX - 1):
        await _subscribe(user, Device())
    async with _client(_app(user)) as client:
        assert (await client.post("/api/push/subscriptions", json=Device().body)).status_code == 422
        # A device already registered may always refresh.
        assert (await client.post("/api/push/subscriptions", json=first.body)).status_code == 200


@pytest.mark.asyncio
async def test_the_subscription_is_encrypted_at_rest(db):
    user = await make_user(db)
    device = Device()
    await _subscribe(user, device)
    row = (await db.execute(select(PushSubscription))).scalars().one()
    for column in (row.endpoint, row.p256dh, row.auth):
        assert isinstance(column, bytes)
    assert device.endpoint.encode() not in row.endpoint
    assert b64url_encode(device.public).encode() not in row.p256dh
    assert row.endpoint_hash == hash_endpoint(device.endpoint)
    # ... and reads back through the platform key.
    plain = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(endpoint, :k) FROM push_subscriptions"),
            {"k": os.environ.get("PGCRYPTO_KEY", "dev-pgcrypto-key-change-in-prod")},
        )
    ).scalar_one()
    assert plain == device.endpoint


@pytest.mark.asyncio
async def test_the_key_pair_is_made_once_served_public_and_stored_encrypted(db):
    user = await make_user(db)
    async with _client(_app(user)) as client:
        first = (await client.get("/api/push/config")).json()
        second = (await client.get("/api/push/config")).json()
    assert first == second and first["enabled"] is True
    assert len(b64url_decode(first["public_key"])) == 65
    row = (await db.execute(select(PushVapidKey))).scalars().one()
    assert row.public_key == first["public_key"]
    assert isinstance(row.private_key, bytes) and len(row.private_key) > 44
    private = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(private_key, :k) FROM push_vapid_keys"),
            {"k": os.environ.get("PGCRYPTO_KEY", "dev-pgcrypto-key-change-in-prod")},
        )
    ).scalar_one()
    assert private not in json.dumps(first) and len(b64url_decode(private)) == 32


@pytest.mark.asyncio
async def test_me_carries_the_workspace_switch_and_the_config_follows_it(db):
    user = await make_user(db)
    async with _client(_app(user)) as client:
        assert (await client.get("/api/me")).json()["push_notifications_enabled"] is True
        await db.execute(update(SystemConfig).values(push_notifications_enabled=False))
        await db.flush()
        assert (await client.get("/api/me")).json()["push_notifications_enabled"] is False
        assert (await client.get("/api/push/config")).json()["enabled"] is False


# --- sending ----------------------------------------


@pytest.mark.asyncio
async def test_each_kind_goes_only_to_devices_with_its_box_ticked(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    everything_d, answers_d, waiting_d, automations_d = (services.add(Device()) for _ in range(4))
    await _subscribe(user, everything_d)
    await _subscribe(user, answers_d, notify_waiting=False, notify_automations=False)
    await _subscribe(user, waiting_d, notify_answers=False, notify_automations=False)
    await _subscribe(user, automations_d, notify_answers=False, notify_waiting=False)
    devices = [everything_d, answers_d, waiting_d, automations_d]
    with services.patch():
        for kind, expected in (
            (PushKind.ANSWER, [everything_d, answers_d]),
            (PushKind.FAILED, [everything_d, answers_d]),
            (PushKind.WAITING_APPROVAL, [everything_d, waiting_d]),
            (PushKind.WAITING_QUESTION, [everything_d, waiting_d]),
            (PushKind.WAITING_CONTINUE, [everything_d, waiting_d]),
            (PushKind.AUTOMATION_DELIVERED, [everything_d, automations_d]),
            (PushKind.AUTOMATION_FAILED, [everything_d, automations_d]),
        ):
            before = {d.endpoint: len(d.received) for d in devices}
            sent = await push._dispatch(user.id, kind, "Sales", conv.id)
            got = [d for d in devices if len(d.received) > before[d.endpoint]]
            assert got == expected, kind
            assert sent == len(expected)


@pytest.mark.asyncio
async def test_the_text_is_a_name_and_the_title_and_never_message_content(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user, title="Q3 forecast")
    device = await _subscribe(user, services.add(Device())) and next(
        iter(services.devices.values())
    )
    with services.patch():
        await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales")
        await push.notify_turn(user.id, conv.id, PushKind.WAITING_APPROVAL, "Sales")
        await push.notify_turn(user.id, conv.id, PushKind.WAITING_QUESTION, "Sales")
        await push.notify_turn(user.id, conv.id, PushKind.FAILED, None)
    answer, approval, question, failed = device.received
    assert (answer["title"], answer["body"]) == ("Sales: your answer is ready", "Q3 forecast")
    assert approval["title"] == "Sales is waiting for your approval"
    assert question["title"] == "Sales has a question for you"
    assert failed["title"] == "Your answer failed"
    for payload in device.received:
        assert payload["tag"] == str(conv.id)
        assert payload["data"] == {"url": f"/?conversation={conv.id}"}
        assert set(payload) == {"title", "body", "tag", "data"}
        assert "Acme" not in json.dumps(payload) and "merger" not in json.dumps(payload)


async def _windows(db, user_id=None):
    query = select(ChatPresence)
    if user_id is not None:
        query = query.where(ChatPresence.user_id == user_id)
    return (await db.execute(query)).scalars().all()


@pytest.mark.asyncio
async def test_a_visible_window_with_no_push_silences_every_device_of_the_employee(db, services):
    """Decision 2026-12-30: a conversation open on ANY window silences it on ALL devices - the
    window need not have notifications on."""
    user = await make_user(db)
    conv, other = await _conversation(db, user), await _conversation(db, user, title="Other")
    phone, tablet = services.add(Device()), services.add(Device())
    await _subscribe(user, phone)
    await _subscribe(user, tablet)
    # A desktop tab with no push subscription at all reports the conversation.
    await push.set_presence(user.id, None, conv.id)
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 0
        assert not phone.received and not tablet.received
        # Another conversation is not silenced.
        assert await push.notify_turn(user.id, other.id, PushKind.ANSWER, "Sales") == 2


@pytest.mark.asyncio
async def test_a_hidden_window_or_one_showing_nothing_does_not_silence(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    window = await push.set_presence(user.id, None, conv.id)
    await push.set_presence(user.id, window, None)  # the tab went to the background
    await push.set_presence(user.id, None, None)  # another with no conversation open
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 1


@pytest.mark.asyncio
async def test_closing_one_of_two_windows_keeps_the_other_ones_silence(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    first = await push.set_presence(user.id, None, conv.id)
    second = await push.set_presence(user.id, None, conv.id)
    assert first != second
    await push.clear_presence(user.id, first)
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 0
        await push.clear_presence(user.id, second)
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 1
    assert await _windows(db, user.id) == []


@pytest.mark.asyncio
async def test_a_report_that_stopped_no_longer_silences(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    await push.set_presence(user.id, None, conv.id)
    await db.execute(
        update(ChatPresence).values(
            seen_at=datetime.now(UTC) - timedelta(seconds=PUSH_PRESENCE_FRESH_SECONDS + 5)
        )
    )
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 1


@pytest.mark.asyncio
async def test_presence_never_crosses_employees_or_names_a_conversation_that_is_not_theirs(
    db, services
):
    alice, bob = await make_user(db), await make_user(db)
    conv = await _conversation(db, alice)
    device = services.add(Device())
    await _subscribe(alice, device)
    # Bob's window reports Alice's conversation id: refused (stored as showing nothing).
    await push.set_presence(bob.id, None, conv.id)
    assert [w.conversation_id for w in await _windows(db, bob.id)] == [None]
    # Bob's window on his own conversation does not silence Alice's devices either.
    bobs = await _conversation(db, bob)
    await push.set_presence(bob.id, None, bobs.id)
    with services.patch():
        assert await push.notify_turn(alice.id, conv.id, PushKind.ANSWER, "Sales") == 1
    # Another employee's window id cannot be updated.
    window = (await _windows(db, bob.id))[0].id
    assert await push.set_presence(alice.id, window, conv.id) != window


@pytest.mark.asyncio
async def test_the_windows_of_one_employee_are_bounded_and_the_dead_ones_reaped(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    ids = [
        await push.set_presence(user.id, None, None)
        for _ in range(PUSH_PRESENCE_WINDOWS_PER_USER_MAX)
    ]
    assert None not in ids
    # One more is not recorded, and so cannot silence anything (fail open).
    assert await push.set_presence(user.id, None, conv.id) is None
    assert len(await _windows(db, user.id)) == PUSH_PRESENCE_WINDOWS_PER_USER_MAX
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 1
    # Windows whose socket was cut without closing are reaped when a new one reports.
    await db.execute(
        update(ChatPresence).values(
            seen_at=datetime.now(UTC) - timedelta(seconds=PUSH_PRESENCE_REAP_AFTER_SECONDS + 5)
        )
    )
    fresh = await push.set_presence(user.id, None, conv.id)
    assert fresh is not None
    assert [w.id for w in await _windows(db, user.id)] == [fresh]


@pytest.mark.asyncio
async def test_a_delivery_conversation_that_is_open_silences_the_automation_push(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    await push.set_presence(user.id, None, conv.id)
    with services.patch():
        assert await push._dispatch(user.id, PushKind.AUTOMATION_DELIVERED, "Weekly", conv.id) == 0
        assert await push._dispatch(user.id, PushKind.AUTOMATION_DELIVERED, "Weekly", None) == 1


@pytest.mark.asyncio
async def test_the_workspace_switch_off_sends_nothing_and_keeps_the_devices(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    await db.execute(update(SystemConfig).values(push_notifications_enabled=False))
    await db.flush()
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 0
    assert not services.requests and not device.received
    assert (await push.get_settings(user.id, device.hash)).notify_answers is True
    await db.execute(update(SystemConfig).values(push_notifications_enabled=True))
    await db.flush()
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 410])
async def test_a_subscription_the_push_service_says_is_gone_is_deleted(db, services, status):
    user = await make_user(db)
    conv = await _conversation(db, user)
    gone, fine = services.add(Device()), services.add(Device())
    await _subscribe(user, gone)
    await _subscribe(user, fine)
    gone.status = status
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 1
    rows = (await db.execute(select(PushSubscription.endpoint_hash))).scalars().all()
    assert rows == [fine.hash]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 429, 500, 503])
async def test_another_error_keeps_the_subscription(db, services, status):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    device.status = status
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 0
    assert (await push.get_settings(user.id, device.hash)).endpoint_hash == device.hash


@pytest.mark.asyncio
async def test_an_unreachable_push_service_never_raises_into_the_caller(db):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = Device()
    await _subscribe(user, device)

    def broken(request):
        raise httpx.ConnectError("no route")

    with patch.object(
        push, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(broken))
    ):
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 0


@pytest.mark.asyncio
async def test_a_deactivated_account_gets_nothing_and_its_devices_go(db, services):
    admin, user = await make_user(db, is_admin=True), await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)
    await admin_users.deactivate_user(make_actor(admin), user.id)
    assert (await db.execute(select(PushSubscription))).scalars().all() == []
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 0
    assert not services.requests


@pytest.mark.asyncio
async def test_the_pushes_use_a_short_ttl_and_the_installs_vapid_key(db, services):
    user = await make_user(db)
    conv = await _conversation(db, user)
    await _subscribe(user, services.add(Device()))
    config = await push.get_config()
    with services.patch():
        await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales")
    (request,) = services.requests
    assert request.headers["TTL"] == "300"
    assert request.headers["Authorization"].endswith(f"k={config.public_key}")


# --- automations ----------------------------------------


@pytest.mark.asyncio
async def test_a_delivered_run_and_a_failed_run_notify_the_owner(db, services):
    user = await make_user(db)
    device = services.add(Device())
    await _subscribe(user, device)
    _automation, delivery, run = await _make_delivery(db, user, display_name="Weekly recap")
    with services.patch():
        assert await push.notify_automation_run(run.id, AutomationRunStatus.SUCCESS.value) == 1
        assert await push.notify_automation_run(run.id, AutomationRunStatus.ERROR.value) == 1
        assert await push.notify_automation_run(run.id, AutomationRunStatus.RBAC_DENIED.value) == 1
        # Neither delivered nor failed: nothing.
        assert await push.notify_automation_run(run.id, AutomationRunStatus.RUNNING.value) == 0
        assert (
            await push.notify_automation_run(run.id, AutomationRunStatus.PAUSED_RECONSENT.value)
            == 0
        )
    delivered, failed, _denied = device.received
    assert delivered["title"] == "Weekly recap delivered"
    assert failed["title"] == "Weekly recap failed"
    assert delivered["data"]["url"] == f"/?conversation={delivery.conversation_id}"
    assert delivered["tag"] == str(delivery.conversation_id)


@pytest.mark.asyncio
async def test_a_successful_run_that_delivered_nowhere_says_nothing_and_a_failure_opens_the_chat(
    db, services
):
    user = await make_user(db)
    device = services.add(Device())
    await _subscribe(user, device, notify_answers=False, notify_waiting=False)
    _automation, delivery, run = await _make_delivery(db, user, display_name="Nightly")
    await db.delete(delivery)
    await db.flush()
    with services.patch():
        assert await push.notify_automation_run(run.id, AutomationRunStatus.SUCCESS.value) == 0
        assert await push.notify_automation_run(run.id, AutomationRunStatus.ERROR.value) == 1
    (failed,) = device.received
    assert failed["title"] == "Nightly failed" and failed["data"]["url"] == "/"
    assert failed["tag"] == "collhive-automation_failed"
    # The automations box off: nothing.
    await push.update_settings(user.id, device.hash, notify_automations=False)
    with services.patch():
        assert await push.notify_automation_run(run.id, AutomationRunStatus.ERROR.value) == 0


@pytest.mark.push_hooks
@pytest.mark.asyncio
async def test_closing_a_run_asks_for_its_notification_after_the_commit(db):
    from backend.services._automations_engine import close_automation_run

    user = await make_user(db)
    _automation, _delivery, run = await _make_delivery(db, user)
    asked: list[tuple] = []

    async def fake(run_id, status):
        asked.append((run_id, status))
        return 0

    with patch.object(push, "notify_automation_run", fake):
        await close_automation_run(
            db,
            run.id,
            instance_id=run.instance_id,
            trigger="scheduled",
            status=AutomationRunStatus.SUCCESS.value,
            error=None,
            token_usage=None,
        )
        assert asked == []  # not before the commit
        await db.commit()
        import asyncio

        for _ in range(20):
            if asked:
                break
            await asyncio.sleep(0.01)
    assert asked == [(run.id, AutomationRunStatus.SUCCESS.value)]
    assert (await db.get(AutomationRun, run.id)).status == AutomationRunStatus.SUCCESS.value


# --- what is never logged ----------------------------------------


@pytest.mark.asyncio
async def test_no_endpoint_key_title_or_text_reaches_a_log_line(db, services, caplog):
    user = await make_user(db)
    conv = await _conversation(db, user, title="Secret roadmap")
    ok, failing, refusing = (services.add(Device()) for _ in range(3))
    for d in (ok, failing, refusing):
        await _subscribe(user, d)
    failing.status = 410
    refusing.status = 500
    secrets_ = []
    for d in (ok, failing, refusing):
        secrets_ += [
            d.endpoint,
            d.endpoint.rsplit("/", 1)[1],
            b64url_encode(d.auth),
            b64url_encode(d.public),
        ]
    secrets_ += ["Secret roadmap", "Sales", "your answer is ready", "Acme"]

    def broken(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    with caplog.at_level(logging.DEBUG):
        with services.patch():
            await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales")
        with patch.object(
            push, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(broken))
        ):
            await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales")
    logged = "\n".join(f"{r.getMessage()} {r.exc_text or ''} {r.args}" for r in caplog.records)
    push_lines = [r for r in caplog.records if r.name == push.__name__]
    assert push_lines, "an attempt is logged"
    for secret in secrets_:
        assert secret not in logged, secret
    assert any("outcome=sent" in r.getMessage() for r in push_lines)
    assert any("outcome=gone status=410" in r.getMessage() for r in push_lines)


@pytest.mark.asyncio
async def test_a_device_whose_endpoint_now_resolves_inward_is_deleted_without_a_request(
    db, services, monkeypatch
):
    user = await make_user(db)
    conv = await _conversation(db, user)
    inward, fine = services.add(Device()), services.add(Device("fcm2"))
    await _subscribe(user, inward)
    await _subscribe(user, fine)

    async def resolve(host: str) -> list[str]:
        if host.startswith("fcm2"):
            return ["93.184.216.34"]
        raise webpush.PushEndpointError("resolves to a private address")

    monkeypatch.setattr(webpush, "resolve_public_addresses", resolve)
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 1
    assert [r.headers["host"] for r in services.requests] == ["fcm2.googleapis.com"]
    rows = (await db.execute(select(PushSubscription.endpoint_hash))).scalars().all()
    assert rows == [fine.hash]


@pytest.mark.asyncio
async def test_a_name_lookup_that_fails_keeps_the_device(db, services, monkeypatch):
    user = await make_user(db)
    conv = await _conversation(db, user)
    device = services.add(Device())
    await _subscribe(user, device)

    async def resolve(host: str) -> list[str]:
        raise OSError("temporary failure in name resolution")

    monkeypatch.setattr(webpush, "resolve_public_addresses", resolve)
    with services.patch():
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 0
    assert (await push.get_settings(user.id, device.hash)).endpoint_hash == device.hash


@pytest.mark.asyncio
async def test_this_process_never_has_more_sends_in_flight_than_its_cap(db, monkeypatch):
    import asyncio

    monkeypatch.setattr(push, "PUSH_SEND_PROCESS_CONCURRENCY", 2)
    monkeypatch.setattr(push, "PUSH_SEND_CONCURRENCY", 8)
    push._process_slots.clear()
    user = await make_user(db)
    conv = await _conversation(db, user)
    services = PushServices()
    for _ in range(6):
        await _subscribe(user, services.add(Device()))
    running = peak = 0

    async def slow(request: httpx.Request) -> httpx.Response:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return services(request)

    with patch.object(
        push, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(slow))
    ):
        assert await push.notify_turn(user.id, conv.id, PushKind.ANSWER, "Sales") == 6
    assert peak == 2
