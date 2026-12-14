"""Retry / Continue of a failed automation run, the pure parts:
the failure -> chat error code mapping, the graph fingerprint, the run record."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from backend.agents.exceptions import ProfileDeniedError, RBACDeniedError, SkillUnavailableError
from backend.agents.llm import AnswerRegenerationFailedError, LLMTransientError
from backend.automations.graph_runner import (
    AutomationGraphMalformedError,
    AutomationGraphUnsupportedError,
    AutomationLoopListRefError,
    ConditionEvaluationError,
)
from backend.automations.rerun import FailedStep, RerunRefusedError, RunRecord, StepRecord
from backend.automations.run_failure import run_error_code
from backend.automations.runner import _UnattendedRunNeedsAttention
from backend.constants import ERROR_CODE_RETRYABLE, FAILURE_KIND_OUTPUT_LIMIT, error_retryable
from backend.oauth.consent import OAuthConsentRequired
from backend.services._automations_run_state import graph_fingerprint
from backend.services.mcp_credentials import CredentialRequired


class _AllFailed(Exception):
    """A wholly failed loop: carries its iterations' causes."""

    def __init__(self, causes):
        self.causes = tuple(causes)


@pytest.mark.parametrize(
    ("exc", "code", "retryable"),
    [
        (LLMTransientError("m", 500, 2), "llm_transient", True),
        (
            LLMTransientError("m", None, 2, error_kind=FAILURE_KIND_OUTPUT_LIMIT),
            "model_output_limit",
            True,
        ),
        (
            LLMTransientError("m", None, 2, error_kind="output_retries"),
            "model_output_retries",
            True,
        ),
        (AnswerRegenerationFailedError("x"), "answer_interrupted", True),
        (RuntimeError("boom"), "internal_error", True),
        (RBACDeniedError("no"), "rbac_denied", False),
        (ProfileDeniedError("no", profile_name="p"), "profile_denied", False),
        # Nothing a second try can fix is retryable.
        (_UnattendedRunNeedsAttention(reason="policy_blocked"), "policy_blocked", False),
        (
            _UnattendedRunNeedsAttention(reason="clarification", clarification_request="which?"),
            "clarification_needed",
            False,
        ),
        (SkillUnavailableError("off", reason="skill_disabled"), "skill_unavailable", False),
        (CredentialRequired(uuid.uuid4(), "Inventory", "bearer"), "credential_required", False),
        (AutomationGraphUnsupportedError("nested"), "automation_config_error", False),
        (AutomationGraphMalformedError("cycle"), "automation_config_error", False),
        (AutomationLoopListRefError(uuid.uuid4(), "str"), "automation_config_error", False),
        (ConditionEvaluationError("bad op"), "automation_config_error", False),
        (OAuthConsentRequired(uuid.uuid4(), "Server"), "oauth_consent_error", False),
        (RerunRefusedError("rerun_graph_edited", "edited"), "rerun_graph_edited", False),
        (RerunRefusedError("rerun_persona_changed", "p"), "rerun_persona_changed", False),
    ],
)
def test_a_run_failure_maps_onto_a_chat_error_code(exc, code, retryable):
    assert run_error_code(exc) == code
    assert error_retryable(code) is retryable


def test_a_wholly_failed_loop_takes_its_first_causes_code():
    assert run_error_code(_AllFailed([LLMTransientError("m", 500, 2)])) == "llm_transient"


def test_every_code_a_run_can_end_with_is_retryable_or_deliberately_not():
    # Retry/Continue are decided by ERROR_CODE_RETRYABLE alone: the retryable
    # run codes are listed, the automation-only ones are not (never retryable).
    produced = {
        "llm_transient",
        "model_output_limit",
        "model_output_retries",
        "answer_interrupted",
        "internal_error",
        "rbac_denied",
        "profile_denied",
        "undeclared_tool",
        "oauth_consent_error",
        "oauth_transient_error",
        "content_filtered",
        "model_refused",
        "context_too_long",
    }
    assert produced <= set(ERROR_CODE_RETRYABLE)
    assert ERROR_CODE_RETRYABLE["model_output_limit"] is True
    assert error_retryable("autonomy_denied") is False


def _graph(params=None, block_config=None):
    block = SimpleNamespace(
        kind="action",
        subtype="ai_step",
        config=block_config or {"prompt_template": "x"},
        caps={},
        max_autonomy="read_only",
        source="free_prompt",
        source_skill_id=None,
    )
    step_id = uuid.UUID(int=1)
    step = SimpleNamespace(
        id=step_id,
        role="action",
        block_id=uuid.UUID(int=2),
        position=1,
        params=params or {"a": 1},
        container_step_id=None,
        output_key="a",
        personal_skill_id=None,
        personal_skill_deleted=False,
        block=block,
    )
    edge = SimpleNamespace(from_step_id=uuid.UUID(int=9), to_step_id=step_id, outcome_key=None)
    overlay = {step_id: SimpleNamespace(params={"x": 1}, next_run_at="t0")}
    return [step], [edge], [], overlay


def test_the_fingerprint_is_stable_and_ignores_runtime_state():
    steps, edges, paths, overlay = _graph()
    first = graph_fingerprint(steps, edges, paths, overlay)
    overlay[uuid.UUID(int=1)].next_run_at = "t1"  # the scheduler's cursor moved
    assert graph_fingerprint(steps, edges, paths, overlay) == first


@pytest.mark.parametrize(
    "change",
    ["step_params", "block_config", "overlay_params", "edge"],
)
def test_any_edit_of_the_graph_changes_the_fingerprint(change):
    steps, edges, paths, overlay = _graph()
    before = graph_fingerprint(steps, edges, paths, overlay)
    if change == "step_params":
        steps[0].params = {"a": 2}
    elif change == "block_config":
        steps[0].block.config = {"prompt_template": "y"}
    elif change == "overlay_params":
        overlay[uuid.UUID(int=1)].params = {"x": 2}
    else:
        edges.append(
            SimpleNamespace(
                from_step_id=uuid.UUID(int=1), to_step_id=uuid.UUID(int=5), outcome_key=None
            )
        )
    assert graph_fingerprint(steps, edges, paths, overlay) != before


def test_the_record_keeps_outputs_writes_and_only_the_runs_own_failed_step():
    record = RunRecord()
    record.record_output(uuid.UUID(int=1), "out")
    record.record_output(uuid.UUID(int=2), {"k": [1, None]})
    assert record.outputs == {str(uuid.UUID(int=1)): "out", str(uuid.UUID(int=2)): {"k": [1, None]}}
    record.record_output(uuid.UUID(int=3), object())  # not JSON: Continue is off
    assert record.outputs_ok is False
    record.add_writes(["a (S)", "chat delivery"])
    record.add_writes(["a (S)"])
    assert record.writes == ["a (S)", "chat delivery"]

    absorbed, fatal = RuntimeError("absorbed in a loop"), RuntimeError("fatal")
    record.failed_step = FailedStep(uuid.uuid4(), absorbed, StepRecord())
    record.failure = fatal
    assert record.failed_step_of_run() is None
    record.failed_step = FailedStep(uuid.uuid4(), fatal, StepRecord())
    assert record.failed_step_of_run() is not None


def test_a_refused_service_credential_has_its_own_run_error_code():
    """Not retryable (the owner replaces the credential, then resumes)."""
    from backend.automations.run_failure import run_error_code
    from backend.constants import error_retryable
    from backend.environments.service_dispatch import ServiceCredentialRejectedError
    from backend.services.mcp_credentials import CredentialRefused

    for exc in (
        CredentialRefused("Files", "search", 401),
        ServiceCredentialRejectedError("refused", service_name="Files"),
    ):
        assert run_error_code(exc) == "credential_refused"
    assert error_retryable("credential_refused") is False
