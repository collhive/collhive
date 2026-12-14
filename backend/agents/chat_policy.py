"""Chat-policy enforcement for the Supervisor.

Resolves the effective chat policy for a user, runs the guard LLM call (when a
policy is active), and returns a verdict.  The guard is an infra gate enforced
in code — it is NOT a system-prompt instruction.

Resolution semantics (from the design sign-off; the profile layer is the security profile, the
per-role
tier was removed
with roles):
  - the global master switch (``system_config.chat_policy_enabled``) off
    →  no policy for anyone
  - the user's SECURITY PROFILE overrides (``chat_policy_override``)
    →  use the profile's chat policy exclusively
  - else  →  fall back to ``system_config`` global defaults
  Profile > workspace default; ``enabled=false`` on an overriding profile
  exempts its users.

Precedence (blacklist / whitelist):
  - Both lists blank / not enabled  →  unrestricted (skip guard)
  - whitelist-only                  →  allow ONLY topics on the whitelist
  - blacklist-only                  →  allow ALL topics EXCEPT those on the blacklist
  - both                            →  message must match whitelist AND NOT match blacklist
                                       (blacklist wins when both match)

Fail-open: any error from the guard call → log a WARN and proceed as allowed.
The one exception is the save-time screen of a personal skill's text
``screen_with_policy`` is called there with
``fail_open=False`` and raises ``PolicyGuardUnavailableError`` instead —
nothing is lost by retrying a save.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel
from pydantic_ai import Agent, ToolOutput

from backend.agents.backups import (
    ResolvedModels,
    resolve_persona_skill_models,
    resolve_system_models,
)
from backend.agents.llm import Backup, run_agent_with_retry_fallback
from backend.constants import CHAT_POLICY_DEFAULT_REFUSAL, ROUTING_TEMPERATURE
from backend.db.constants import SystemModelSetting
from backend.providers.registry import ModelNotFoundError, ModelUnavailableError, resolve_model
from backend.providers.thinking_budget import thinking_off_overrides
from backend.services import _chat_policy

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import Skill
    from backend.db.models.personas import Persona

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Effective-policy value object
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class EffectivePolicy:
    """Resolved chat policy for a single user / request.

    ``enabled`` mirrors the source row's enabled flag (False = bypass guard).
    ``whitelist`` / ``blacklist`` are the raw text descriptions (None = not set).
    ``refusal_message`` is the final message to surface to the user on block.
    """

    enabled: bool
    whitelist: str | None
    blacklist: str | None
    refusal_message: str


def _has_lists(policy: EffectivePolicy) -> bool:
    """Return True when at least one of whitelist/blacklist carries content."""
    return bool((policy.whitelist or "").strip()) or bool((policy.blacklist or "").strip())


# ---------------------------------------------------------------------------
# Policy resolution
# ---------------------------------------------------------------------------


async def resolve_effective_policy(user_id: UUID, db: AsyncSession) -> EffectivePolicy | None:
    """Load the effective chat policy for *user_id*.

    Returns ``None`` when the policy is disabled or has no actionable lists
    (i.e. the guard should be skipped entirely).  Returns an ``EffectivePolicy``
    only when enforcement is needed.
    """
    # --- load system_config (singleton id=1) ------------------------------------
    config = await _chat_policy.get_system_config(db)
    if config is None:
        return None

    # --- check global master switch first ----------------------------------------
    if not config.chat_policy_enabled:
        return None

    # --- the user's security profile wins over the default -------
    profile = await _chat_policy.get_user_security_profile(db, user_id)

    if profile is not None and profile.chat_policy_override:
        if not profile.chat_policy_enabled:
            # The profile explicitly exempts its users.
            return None
        effective = EffectivePolicy(
            enabled=True,
            whitelist=profile.chat_policy_whitelist,
            blacklist=profile.chat_policy_blacklist,
            refusal_message=(
                profile.chat_policy_refusal_message
                or config.chat_policy_refusal_message
                or CHAT_POLICY_DEFAULT_REFUSAL
            ),
        )
    else:
        # No overriding profile — use the workspace defaults.
        effective = EffectivePolicy(
            enabled=True,
            whitelist=config.chat_policy_whitelist,
            blacklist=config.chat_policy_blacklist,
            refusal_message=(config.chat_policy_refusal_message or CHAT_POLICY_DEFAULT_REFUSAL),
        )

    # Skip if there are no actionable lists (both blank → unrestricted).
    if not _has_lists(effective):
        return None

    return effective


# ---------------------------------------------------------------------------
# Verdict model (structured output for the guard LLM call)
# ---------------------------------------------------------------------------


class _PolicyVerdict(BaseModel):
    """Structured output from the guard LLM classification call.

    ``allowed`` — True if the message is permitted by the policy; False if it
    should be blocked.  ``reason`` is a short human-readable explanation (used
    for the trace event payload; never shown to the end-user directly).
    """

    allowed: bool
    reason: str


# ---------------------------------------------------------------------------
# Guard system prompt builder
# ---------------------------------------------------------------------------


def _build_guard_system_prompt(policy: EffectivePolicy) -> str:
    """Build the guard system prompt encoding the whitelist/blacklist precedence."""
    lines: list[str] = [
        "You are a chat-policy guard. Your only task is to classify whether the "
        "user's message is permitted by the following policy, and return a structured "
        "verdict.  You must NEVER generate a conversational response.",
        "",
    ]

    whitelist = (policy.whitelist or "").strip()
    blacklist = (policy.blacklist or "").strip()

    if whitelist and blacklist:
        lines += [
            "POLICY — WHITELIST + BLACKLIST (blacklist wins when both apply):",
            f"  Allowed topics (whitelist): {whitelist}",
            f"  Forbidden topics (blacklist): {blacklist}",
            "",
            "RULE: Set allowed=true ONLY IF the message matches the whitelist AND "
            "does NOT match the blacklist.  If the message matches the blacklist, "
            "set allowed=false even if it also matches the whitelist.",
        ]
    elif whitelist:
        lines += [
            "POLICY — WHITELIST ONLY (allow only listed topics):",
            f"  Allowed topics: {whitelist}",
            "",
            "RULE: Set allowed=true ONLY IF the message is clearly about one of the "
            "allowed topics above.  Set allowed=false for anything outside this list.",
        ]
    elif blacklist:
        lines += [
            "POLICY — BLACKLIST ONLY (deny listed topics; allow everything else):",
            f"  Forbidden topics: {blacklist}",
            "",
            "RULE: Set allowed=false ONLY IF the message is clearly about one of the "
            "forbidden topics above.  Set allowed=true for anything else.",
        ]

    lines += [
        "",
        "IMPORTANT:",
        "  - Classify the user's intent based on the current message only (no history).",
        "  - When in doubt, lean toward allowed=true (do not over-block).",
        '  - Provide a concise reason (one sentence) in the "reason" field.',
        "  - Return ONLY the structured verdict — no other text.",
    ]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Guard LLM call
# ---------------------------------------------------------------------------


async def run_policy_guard(
    message: str,
    policy: EffectivePolicy,
    guard_model: Any,
    *,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    usage_out: list[dict] | None = None,
    actor: str = "supervisor",
    backups: Sequence[Backup] = (),
) -> _PolicyVerdict:
    """Run the guard LLM call — on *guard_model*, then its *backups* (``resolve_guard``) when it
    fails.

    Returns a ``_PolicyVerdict``.  The caller is responsible for wrapping this
    in a try/except for fail-open behaviour.

    Uses the same strict structured-output + retry path as ``_route``
    (``run_agent_with_retry_fallback`` via ``ToolOutput``).
    Thinking is disabled (``thinking: False``) to keep guard latency low;
    temperature = ROUTING_TEMPERATURE (0.0) for determinism.

    ``actor`` (default ``"supervisor"``, the pre-existing behaviour for every
    in-turn chat caller) is forwarded to the trace writer so a caller outside
    a real Supervisor turn — e.g. an ai_step automation dispatch — can
    attribute its guard trace rows correctly (``actor="automation"``) instead
    of misleadingly reading ``actor="supervisor"`` for a run in which no
    Supervisor routing ever happened. Mirrors ``Supervisor._synthesise``'s
    identical ``actor`` parameter.

    ``audit_event_id``/``seq`` are ``None`` outside a turn (the save-time
    screen of a personal skill): no trace rows are written.
    """
    system_prompt = _build_guard_system_prompt(policy)

    agent: Agent[None, _PolicyVerdict] = Agent(
        guard_model,
        output_type=ToolOutput(_PolicyVerdict, name="policy_verdict", strict=True),
        instructions=system_prompt,
        retries=2,
        model_settings={
            "temperature": ROUTING_TEMPERATURE,
            "thinking": False,
            # A thinking budget's provider key would win over `thinking: False`
            # these cancel it, for the primary and every backup (the
            # fallback walk re-runs this agent on them). Empty with no budget.
            **thinking_off_overrides(
                guard_model, *(b.model for b in backups if b.model is not None)
            ),
        },
    )

    result = await run_agent_with_retry_fallback(
        agent,
        message,
        backups=backups,
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
        agent_purpose="policy_guard",
        usage_out=usage_out,
    )
    return result.output


# ---------------------------------------------------------------------------
# Screening one piece of text
# ---------------------------------------------------------------------------


class PolicyGuardUnavailableError(Exception):
    """The guard could not run — no guard model could be resolved, or the
    guard call itself failed (model error, timeout). Raised by
    ``screen_with_policy`` only for a fail-CLOSED caller."""


@dataclasses.dataclass(frozen=True)
class PolicyBlock:
    """A blocking verdict: the policy's ``refusal_message`` (what the
    employee is shown) and the guard's ``reason`` (trace payload only)."""

    refusal_message: str
    reason: str


async def resolve_guard(
    db: AsyncSession,
    persona_model: Any | None,
    *,
    persona: Persona | None = None,
    skill: Skill | None = None,
    persona_backups: Sequence[Backup] | None = None,
    resolve: Callable[[UUID, AsyncSession], Awaitable[Any]] | None = None,
) -> tuple[Any | None, list[Backup]]:
    """The chat-policy guard's model and its backups (decision 2026-10-05; one list per setting).

    Model order: the ``guard`` list (its first usable model, the rest of
    the list as backups); else **the turn's persona model** — *persona_model*
    when the caller already holds it resolved (with *persona_backups*), else
    the first usable model of *persona*'s run list (the invoked *skill*'s
    list when it has one, else the persona's); else the
    ``supervisor`` list, only when no persona model exists for the call
    (``(None, [])`` when nothing resolves). So a turn that has a persona
    model — every single-persona chat turn, an invoked skill — never calls
    the premium model for the guard. A list that is empty or whose models
    are all unusable is logged and skipped; a later candidate is tried only
    when every earlier one is missing or unusable.

    Backups are the REST of whichever list supplied the model, walked by the
    fallback wrappers.

    *resolve* is the caller's own ``resolve_model`` when it has one (an
    automation step's), so a test patching it where the caller imports it
    patches the guard too; default this module's."""
    build = resolve if resolve is not None else resolve_model

    async def _try(label: str, load: Awaitable[ResolvedModels | None]) -> ResolvedModels | None:
        try:
            return await load
        except (ModelNotFoundError, ModelUnavailableError) as exc:
            logger.warning(
                "Chat-policy guard: %s model list unusable — trying the next: %s", label, exc
            )
            return None

    guard = await _try("guard", resolve_system_models(db, SystemModelSetting.GUARD, resolve=build))
    if guard is not None:
        return guard.model, guard.backups

    if persona_model is not None:
        return persona_model, list(persona_backups or [])
    if persona is not None:
        persona_run = await _try(
            "persona", resolve_persona_skill_models(db, persona, skill, resolve=build)
        )
        if persona_run is not None:
            return persona_run.model, persona_run.backups
    supervisor = await _try(
        "supervisor", resolve_system_models(db, SystemModelSetting.SUPERVISOR, resolve=build)
    )
    if supervisor is None:
        return None, []
    return supervisor.model, supervisor.backups


async def resolve_guard_model(
    db: AsyncSession,
    persona_model: Any | None,
    *,
    persona: Persona | None = None,
    skill: Skill | None = None,
) -> Any | None:
    """The guard's model alone — ``resolve_guard``'s first half."""
    model, _backups = await resolve_guard(db, persona_model, persona=persona, skill=skill)
    return model


async def screen_with_policy(
    text: str,
    *,
    user_id: UUID,
    db: AsyncSession,
    fail_open: bool,
    fallback_model: Any | None,
    fallback_backups: Sequence[Backup] | None = None,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    usage_out: list[dict] | None,
    actor: str,
) -> PolicyBlock | None:
    """Screen *text* with *user_id*'s chat policy — the one place the
     policy semantics for a personal skill's employee-written text live
    the per-turn screen of a tool-less personal skill's note
     (``PersonaSubagent._screen_employee_note``, fail-OPEN) and the save-time
     screen of its name + description (``backend.services.personal_skills``,
     fail-CLOSED) both call this.

     - No effective policy (workspace switch off, the user's profile exempts
       them, or both lists blank) → ``None`` at zero cost.
     - Guard model (``resolve_guard_model``) — the chat turn's order
       (``Supervisor.run``): the ``guard`` list; when unset or
       unresolvable, *fallback_model* (the turn's persona model); only when the caller has none
       (``None``), the supervisor
       model. Only when none resolves is the guard "unable to run".
     - Allowed → ``None``; blocked → ``PolicyBlock``.
     - The guard cannot run (no model at all, or the guard call raises):
       *fail_open* → logged WARNING, ``None`` (proceed as allowed);
       otherwise → ``PolicyGuardUnavailableError``.

     *fail_open* and *fallback_model* are required, never defaulted: which
     way a guard failure falls is a security choice each caller makes
     explicitly. Writes no trace row itself — the caller records a block its
     own way (a ``policy_blocked`` trace in a turn, a refused save outside
     one)."""
    policy = await resolve_effective_policy(user_id, db)
    if policy is None:
        return None
    guard_model, guard_backups = await resolve_guard(
        db, fallback_model, persona_backups=fallback_backups
    )
    try:
        if guard_model is None:
            raise PolicyGuardUnavailableError("No guard model could be resolved")
        verdict = await run_policy_guard(
            text,
            policy,
            guard_model,
            audit_event_id=audit_event_id,
            seq=seq,
            usage_out=usage_out,
            actor=actor,
            backups=guard_backups,
        )
    except Exception as exc:
        if not fail_open:
            logger.warning(
                "Chat-policy guard could not run for user %s — refusing (fail-closed)",
                user_id,
                exc_info=True,
            )
            if isinstance(exc, PolicyGuardUnavailableError):
                raise
            raise PolicyGuardUnavailableError(str(exc)) from exc
        logger.warning(
            "Chat-policy guard failed for user %s (actor=%s) — proceeding as allowed (fail-open)",
            user_id,
            actor,
            exc_info=True,
        )
        return None
    if verdict.allowed:
        return None
    return PolicyBlock(refusal_message=policy.refusal_message, reason=verdict.reason)
