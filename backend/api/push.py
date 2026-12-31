"""``/api/push`` - the employee's own devices for phone and desktop notifications.

``GET /api/push/config`` says whether the workspace allows notifications and gives the public key
a browser subscribes with. A device is registered with ``POST /api/push/subscriptions`` (upsert by
its endpoint), read, changed and removed by the hash of its endpoint. Every route is the caller's
own: another employee's device is a 404. See ``backend/services/push_notifications.py``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response, status

from backend.auth.dual import get_current_user_dual
from backend.schemas.push import (
    PushConfigOut,
    PushSettingsOut,
    PushSettingsPatch,
    PushSubscribeRequest,
)
from backend.services import push_notifications
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError

router = APIRouter(tags=["push"])

_HASH = Path(pattern=r"^[0-9a-f]{64}$")


def _out(settings: push_notifications.PushSettings) -> PushSettingsOut:
    return PushSettingsOut(
        endpoint_hash=settings.endpoint_hash,
        notify_answers=settings.notify_answers,
        notify_waiting=settings.notify_waiting,
        notify_automations=settings.notify_automations,
        label=settings.label,
    )


@router.get("/api/push/config", response_model=PushConfigOut)
async def get_push_config(
    actor: Annotated[Actor, Depends(get_current_user_dual)],
) -> PushConfigOut:
    config = await push_notifications.get_config()
    return PushConfigOut(enabled=config.enabled, public_key=config.public_key)


@router.post("/api/push/subscriptions", response_model=PushSettingsOut)
async def subscribe(
    body: PushSubscribeRequest,
    actor: Annotated[Actor, Depends(get_current_user_dual)],
) -> PushSettingsOut:
    """Register this device (or refresh it): 422 for an endpoint that is not a public https URL,
    for keys that are not a push subscription's, and when the caller has the most devices."""
    try:
        return _out(
            await push_notifications.subscribe(
                actor.id,
                endpoint=body.endpoint,
                p256dh=body.p256dh,
                auth=body.auth,
                label=body.label,
            )
        )
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


@router.get("/api/push/subscriptions/{endpoint_hash}", response_model=PushSettingsOut)
async def get_subscription(
    endpoint_hash: Annotated[str, _HASH],
    actor: Annotated[Actor, Depends(get_current_user_dual)],
) -> PushSettingsOut:
    try:
        return _out(await push_notifications.get_settings(actor.id, endpoint_hash))
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.patch("/api/push/subscriptions/{endpoint_hash}", response_model=PushSettingsOut)
async def update_subscription(
    endpoint_hash: Annotated[str, _HASH],
    body: PushSettingsPatch,
    actor: Annotated[Actor, Depends(get_current_user_dual)],
) -> PushSettingsOut:
    try:
        return _out(
            await push_notifications.update_settings(
                actor.id,
                endpoint_hash,
                notify_answers=body.notify_answers,
                notify_waiting=body.notify_waiting,
                notify_automations=body.notify_automations,
            )
        )
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.delete("/api/push/subscriptions/{endpoint_hash}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subscription(
    endpoint_hash: Annotated[str, _HASH],
    actor: Annotated[Actor, Depends(get_current_user_dual)],
) -> Response:
    """Turn notifications off for this device (also what signing out does); 204 whether or not
    the device was registered."""
    await push_notifications.unsubscribe(actor.id, endpoint_hash)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
