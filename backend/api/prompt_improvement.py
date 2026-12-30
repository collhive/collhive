"""``POST /api/prompt-improvement`` - "Improve my prompt" in the employee chat's composer.

One model call on the draft in the body; the result comes back whole and nothing is stored (see
``backend/services/prompt_improvement.py``). The Studio Assistant's twin is
``POST /api/admin/agent/prompt-improvement``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from backend.auth.dual import get_current_user_dual
from backend.schemas.prompt_improvement import PromptImprovementOut, PromptImprovementRequest
from backend.services import prompt_improvement
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError

router = APIRouter(tags=["prompt-improvement"])


def raise_for(exc: Exception) -> None:
    """The HTTP shape of a service refusal, shared with the admin endpoint."""
    if isinstance(exc, NotFoundError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if isinstance(exc, ConflictError):
        raise HTTPException(status.HTTP_409_CONFLICT, exc.detail or str(exc)) from exc
    if isinstance(exc, prompt_improvement.PromptImprovementFailedError):
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            {"code": "prompt_improvement_failed", "message": str(exc)},
        ) from exc
    raise exc


@router.post("/api/prompt-improvement", response_model=PromptImprovementOut)
async def improve_prompt(
    body: PromptImprovementRequest,
    actor: Actor = Depends(get_current_user_dual),
) -> PromptImprovementOut:
    """Improve the caller's draft: `{changes, rewrite}`, or `{blocked, message}` when the chat
    policy refuses the draft (200, no improvement call made).

    404 for a conversation that is not the caller's or a persona they do not reach. 409 with
    `detail.code` `prompt_improvement_off` (no model list set), `improvement_running` (one at a
    time per user), `prompt_too_long` or `skill_not_invocable`. 502 when the model gave nothing
    usable."""
    try:
        return await prompt_improvement.improve_for_employee(actor, body)
    except (
        NotFoundError,
        ConflictError,
        prompt_improvement.PromptImprovementFailedError,
    ) as exc:
        raise_for(exc)
        raise  # pragma: no cover - raise_for always raises
