"""Generate short LLM-based titles for conversations after the first turn.

Private db-taking helper — moved verbatim out of
``backend/conversations/title_generator.py``. Kept in the db-taking-helper
shape (never opens its own session) rather than converted to a
session-owning service: its ONLY caller, ``backend/api/chat.py``'s
``_generate_title_background``, already opens a purpose-built session for it
(``async with session() as bg_db: await generate_title(bg_db, ...)``) as a
fire-and-forget ``asyncio.create_task`` that must not block or share state
with the turn's own session — converting the signature to session-owning
would just move that ``async with`` one frame inward for no behavioural
change, while breaking every one of this module's 12 characterization tests'
calling convention (each calls ``generate_title(db, ...)`` directly against
its own committed session). Not moving it earns nothing here.
"""

import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from pydantic_ai import Agent
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agents.backups import resolve_system_models
from backend.agents.llm import release_session_during_retry_waits, run_agent_with_retry_fallback
from backend.constants import TITLE_MAX_TOKENS, TITLE_TEMPERATURE, TITLE_TRACE_SEQUENCE
from backend.db.constants import SystemModelSetting, TraceActor
from backend.db.models.conversations import Conversation, Message
from backend.providers.registry import ModelNotFoundError, ModelUnavailableError, resolve_model
from backend.providers.thinking_budget import sent_thinking_budget
from backend.services import model_settings
from backend.services._conversations_crypto import decrypt_message_content, encrypt_message_content

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "You generate concise 3-6 word conversation titles. "
    "Return ONLY the title — no quotes, no punctuation at the end, no 'Title:' prefix. "
    "Be specific to the conversation topic."
)


def _model_cap(model: object) -> int | None:
    """The ``max_tokens`` a built model carries from its row's
    ``max_output_tokens``, ``None`` when it has none."""
    settings = getattr(model, "settings", None)
    cap = settings.get("max_tokens") if isinstance(settings, dict) else None
    return cap if isinstance(cap, int) else None


def title_model_settings(primary: object, backups: list[object]) -> dict[str, float | int]:
    """The title agent's settings. Agent-level settings
    layer OVER a model's own, so an agent-level ``max_tokens`` would override
    an admin's ``max_output_tokens`` on every model of the list (a thinking
    model needs room to think before it writes the title). So the 64-token
    ``TITLE_MAX_TOKENS`` is sent only when NO model of the list has a cap of
    its own; otherwise it is omitted and each model's own cap applies (a model
    without one in a mixed list then uses the provider's default)."""
    settings: dict[str, float | int] = {"temperature": TITLE_TEMPERATURE}
    # A model that sends a thinking budget (an explicit one, or an
    # Anthropic level's) also needs the room, and a call-level `max_tokens`
    # below that budget is refused by the provider: it counts as a cap.
    if all(_model_cap(m) is None and sent_thinking_budget(m) is None for m in [primary, *backups]):
        settings["max_tokens"] = TITLE_MAX_TOKENS
    return settings


async def generate_title(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
    frame_sender: Callable[[dict], Awaitable[None]] | None = None,
    *,
    audit_event_id: UUID | None = None,
) -> None:
    """Generate and persist a title for the given conversation. Silent fail on any error.

    ``audit_event_id`` is the first turn's: the title call's
    ``llm_step_models`` row joins that turn's trace (``TITLE_TRACE_SEQUENCE``),
    so Detailed view names the model that wrote the title."""
    try:
        # The title generator is one model list — the first
        # usable model writes the title, the rest are its backups. Only the
        # cheap "is it set" check runs up front; the models are built after
        # the conversation checks below.
        owner = model_settings.SettingOwner.system(SystemModelSetting.TITLE_GENERATOR)
        if not await model_settings.load_list(db, owner):
            logger.debug("No title generator model configured; skipping title generation")
            return

        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return
        if conv.title is not None or conv.title_user_set:
            return  # already has a title (generated, seeded or renamed)

        msgs_result = await db.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.sequence)
            .limit(2)
        )
        msgs = list(msgs_result.scalars().all())
        if len(msgs) < 2 or msgs[0].role != "user" or msgs[1].role != "assistant":
            logger.debug("Unexpected message order for title generation; skipping")
            return

        user_text = await decrypt_message_content(db, msgs[0].content, user_id)
        assistant_text = await decrypt_message_content(db, msgs[1].content, user_id)

        resolved = await resolve_system_models(
            db, SystemModelSetting.TITLE_GENERATOR, resolve=resolve_model
        )
        if resolved is None:
            logger.debug("No title generator model configured; skipping title generation")
            return
        model, backups = resolved.model, resolved.backups

        agent: Agent[None, str] = Agent(
            model,
            output_type=str,
            instructions=_SYSTEM_PROMPT,
            model_settings=title_model_settings(model, [b.model for b in backups]),
        )
        prompt = (
            f"User asked: {user_text[:500]}\n\n"
            f"Assistant replied: {assistant_text[:500]}\n\n"
            "Generate a short title (3-6 words)."
        )
        # A retry wait commits this session first.
        with release_session_during_retry_waits(db):
            result = await run_agent_with_retry_fallback(
                agent,
                prompt,
                backups=backups,
                audit_event_id=audit_event_id,
                seq=[TITLE_TRACE_SEQUENCE] if audit_event_id is not None else None,
                actor=TraceActor.TITLE_GENERATOR,
                agent_purpose="title_generation",
            )
        raw_title = result.output.strip().strip('"').strip("'")[:80]

        if not raw_title:
            return

        # The write is conditional — an employee's rename may have
        # landed while the model call ran, and a manual name always wins.
        written = await db.execute(
            update(Conversation)
            .where(
                Conversation.id == conversation_id,
                Conversation.title.is_(None),
                Conversation.title_user_set.is_(False),
            )
            .values(title=await encrypt_message_content(db, raw_title, user_id))
        )
        await db.commit()
        if written.rowcount == 0:
            logger.info("Title for conversation %s skipped — already named", conversation_id)
            return
        logger.info("Generated title for conversation %s", conversation_id)
        # The owner's other tabs retitle their sidebars.
        from backend.turns import get_turn_runner
        from backend.turns.frames import title_updated_frame

        get_turn_runner().publish_user(user_id, title_updated_frame(conversation_id, raw_title))

        if frame_sender is not None:
            try:
                await frame_sender(
                    {
                        "type": "title_updated",
                        "conversation_id": str(conversation_id),
                        "title": raw_title,
                    }
                )
            except Exception:
                logger.debug("Failed to send title_updated frame (WS likely closed)", exc_info=True)

    except (ModelNotFoundError, ModelUnavailableError) as exc:
        logger.warning("Title generation skipped — model unavailable: %s", exc)
    except Exception:
        logger.warning(
            "Title generation failed for conversation %s", conversation_id, exc_info=True
        )
