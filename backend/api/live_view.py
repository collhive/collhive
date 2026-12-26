"""``POST /api/live-view/stream`` - the live view of a running tool call, relayed.

Served by any web process, with the caller's normal credentials (the employee web session, or an
admin's for Try it). The body carries the access handle the chat was given in its ``tool_live``
frame (or Try it's own): never a URL, so it reaches no access log. The answer is
``multipart/x-mixed-replace`` (an ``image/jpeg`` part per frame, a ``text/plain`` part per
status line) until the call ends. 410 `stream_ended` when the runner says the call is over (the
client stops asking); 404 for a handle that is not valid or not the caller's, or a call the
runner has not registered (yet: it is waited for, up to LIVE_VIEW_OPEN_WAIT_SECONDS); 429 when
the call, or this process, has all the viewers it takes. See ARCHITECTURE.md "The live view
relay".
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.api.conversations import CallerId
from backend.services import live_view as svc
from backend.services.errors import NotFoundError

router = APIRouter(prefix="/api/live-view", tags=["live-view"])


class LiveViewOpenRequest(BaseModel):
    handle: str = Field(min_length=1, max_length=2048)


@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={200: {"content": {svc.MULTIPART_TYPE: {}}, "description": "The live view."}},
)
async def stream_live_view(
    body: LiveViewOpenRequest, user_id: CallerId, request: Request
) -> StreamingResponse:
    try:
        opened, handle = await svc.open_view(
            body.handle, user_id, is_disconnected=request.is_disconnected
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except svc.StreamEndedError as exc:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={"code": svc.STREAM_ENDED_CODE, "message": "The live view has ended."},
        ) from exc
    except svc.ViewersFullError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": svc.STREAM_FULL_CODE, "message": "This live view has all its viewers."},
        ) from exc
    return StreamingResponse(
        svc.view_parts(opened, handle),
        media_type=svc.MULTIPART_TYPE,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
