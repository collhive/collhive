"""A run failure as one of the chat error codes:
``backend.constants.ERROR_CODE_RETRYABLE`` then decides whether Retry (and,
with the failed step's calls, Continue) is offered. Kept apart from
``backend.automations.rerun`` (light, imported by the services) because the
exception classes it reads are heavy."""

from __future__ import annotations

from pydantic_ai.exceptions import ContentFilterError

from backend.agents.exceptions import ProfileDeniedError, RBACDeniedError, SkillUnavailableError
from backend.agents.groups.base import AutonomyCeilingError, UndeclaredToolError
from backend.agents.llm import AnswerRegenerationFailedError, LLMTransientError
from backend.constants import FAILURE_KIND_OUTPUT_LIMIT, FAILURE_KIND_OUTPUT_RETRIES
from backend.identity.tokens import OAuthTransientError
from backend.oauth.consent import OAuthConsentRequired
from backend.providers.refusal import RefusalCategory, classify_model_refusal


def run_error_code(exc: BaseException | None) -> str:
    """The chat error code a run that died of *exc* maps to. A wholly failed
    loop (it carries its iterations' ``causes``) is its first cause's code.
    Codes not in ``ERROR_CODE_RETRYABLE`` (the automation-only ones) are not
    retryable, like any unlisted code."""
    if exc is None:
        return "internal_error"
    causes = getattr(exc, "causes", None)
    if causes:
        return run_error_code(causes[0])
    if isinstance(exc, LLMTransientError):
        if exc.error_kind == FAILURE_KIND_OUTPUT_LIMIT:
            return "model_output_limit"
        if exc.error_kind == FAILURE_KIND_OUTPUT_RETRIES:
            return "model_output_retries"
        return "llm_transient"
    if isinstance(exc, AnswerRegenerationFailedError):
        return "answer_interrupted"
    if isinstance(exc, OAuthTransientError):
        return "oauth_transient_error"
    if isinstance(exc, OAuthConsentRequired):
        return "oauth_consent_error"
    if isinstance(exc, ContentFilterError):
        return "content_filtered"
    # Failures a second try cannot fix: each has its own
    # non-retryable code, so none stores state or offers a button. Imported
    # here: these classes live in modules that import this one.
    from backend.automations.graph_runner import (
        AutomationGraphMalformedError,
        AutomationGraphUnsupportedError,
        AutomationLoopListRefError,
        ConditionEvaluationError,
    )
    from backend.automations.rerun import RerunRefusedError
    from backend.automations.runner import _UnattendedRunNeedsAttention
    from backend.environments.service_dispatch import ServiceCredentialRejectedError
    from backend.services.mcp_credentials import CredentialRefused, CredentialRequired

    if isinstance(exc, RerunRefusedError):
        return exc.code
    if isinstance(exc, _UnattendedRunNeedsAttention):
        return "policy_blocked" if exc.reason == "policy_blocked" else "clarification_needed"
    if isinstance(exc, SkillUnavailableError):
        return "skill_unavailable"
    if isinstance(exc, CredentialRequired):
        return "credential_required"
    if isinstance(exc, (CredentialRefused, ServiceCredentialRejectedError)):
        return "credential_refused"
    if isinstance(
        exc,
        (
            AutomationGraphUnsupportedError,
            AutomationGraphMalformedError,
            AutomationLoopListRefError,
            ConditionEvaluationError,
        ),
    ):
        return "automation_config_error"
    if isinstance(exc, ProfileDeniedError):
        return "profile_denied"
    if isinstance(exc, RBACDeniedError):
        return "rbac_denied"
    if isinstance(exc, UndeclaredToolError):
        return "undeclared_tool"
    if isinstance(exc, AutonomyCeilingError):
        return "autonomy_denied"
    refusal = classify_model_refusal(exc)
    if refusal is not None:
        if refusal.category is RefusalCategory.TOO_LONG:
            return "context_too_long"
        return "model_refused"
    return "internal_error"
