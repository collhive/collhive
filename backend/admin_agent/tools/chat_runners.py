"""Admin Control tool over the chat runners: a thin adapter
over ``backend.services.chat_runners`` - the same function the dashboard's REST
route calls. Read-only."""

from __future__ import annotations

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.chat_runners import ChatRunnersOverview
from backend.services.actor import Actor
from backend.services.chat_runners import get_runners_overview as _overview_service


class GetChatRunnersInput(BaseModel):
    pass


@admin_tool(
    name="get_chat_runners",
    mutating=False,
    input_model=GetChatRunnersInput,
    description=(
        "(Dashboard, Chat runners panel.) "
        "Show the chat runners and the queue of chat turns waiting for one: each runner "
        "(its label - host and process id -, slots in use out of its cap, when it last "
        "reported, whether it is alive), the total capacity and slots in use, how many "
        "turns are running and how many are queued, how long the oldest queued turn has "
        "waited, whether the queue is stalled, and the queued turns (ids and waits only - "
        "never any prompt or conversation content). With no runner alive, prompts wait "
        "until one starts. Read-only."
    ),
)
async def get_chat_runners(args: GetChatRunnersInput, *, actor: Actor) -> ChatRunnersOverview:
    return await _overview_service()
