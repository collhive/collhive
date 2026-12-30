"""Phone and desktop notifications - API shapes (``/api/push``).

The browser's subscription (endpoint and keys) only ever goes IN; nothing returned carries it. A
device is addressed by ``endpoint_hash`` (the SHA-256 of its endpoint, hex), which the chat derives
from the subscription its browser keeps.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from backend.constants import PUSH_ENDPOINT_MAX_CHARS, PUSH_KEY_MAX_CHARS, PUSH_LABEL_MAX_CHARS


class PushConfigOut(BaseModel):
    """What the chat needs to subscribe: whether the workspace allows notifications, and the
    install's public (VAPID) key."""

    enabled: bool
    public_key: str


class PushSubscribeRequest(BaseModel):
    """This browser's push subscription, as ``PushSubscription.toJSON()`` gives it (flattened),
    and a readable label for the device ("Safari on iPhone")."""

    endpoint: str = Field(min_length=1, max_length=PUSH_ENDPOINT_MAX_CHARS)
    p256dh: str = Field(min_length=1, max_length=PUSH_KEY_MAX_CHARS)
    auth: str = Field(min_length=1, max_length=PUSH_KEY_MAX_CHARS)
    label: str | None = Field(default=None, max_length=PUSH_LABEL_MAX_CHARS * 2)


class PushSettingsOut(BaseModel):
    """One device's choices. ``label`` is what the browser said it is; no endpoint, no keys."""

    endpoint_hash: str
    notify_answers: bool
    notify_waiting: bool
    notify_automations: bool
    label: str | None = None


class PushSettingsPatch(BaseModel):
    """The boxes to change; one left out (or null) stays as it is."""

    notify_answers: bool | None = None
    notify_waiting: bool | None = None
    notify_automations: bool | None = None
