"""The `error` frame's `retryable` classification.

`backend.api.schemas.chat.ERROR_CODE_RETRYABLE` is the one place a code is
decided retryable. Every code `backend/api/chat.py` sends must be listed
there, so a new error code cannot ship unclassified (it would silently read
as not retryable).
"""

import re
from pathlib import Path

from backend.api.schemas.chat import ERROR_CODE_RETRYABLE, error_retryable

_CHAT = Path(__file__).resolve().parents[2] / "api" / "chat.py"


def _codes_sent_by_chat() -> set[str]:
    source = _CHAT.read_text()
    # `_error_frame("code", …)`, `_queue_turn_error("code", …)`, and the
    # `code = "…"` assignments that feed `_error_frame(code, …)` /
    # `_error_frame(*refusal)` (the modality gate returns literal pairs).
    patterns = [
        r'_error_frame\(\s*"([a-z_]+)"',
        r'_queue_turn_error\(\s*"([a-z_]+)"',
        r'\bcode = "([a-z_]+)"',
        r'return \(?\s*"([a-z_]+)",',
    ]
    found: set[str] = set()
    for pattern in patterns:
        found |= set(re.findall(pattern, source))
    return found


def test_every_code_chat_sends_is_classified():
    sent = _codes_sent_by_chat()
    assert len(sent) >= 15, sent  # the scan itself still finds the codes
    assert sent - ERROR_CODE_RETRYABLE.keys() == set()


def test_retryable_codes():
    assert {code for code, retryable in ERROR_CODE_RETRYABLE.items() if retryable} == {
        "llm_transient",
        "routing_error",
        "fallback_no_attachment_support",
        "oauth_transient_error",
        "internal_error",
        "answer_interrupted",  # a regenerated answer that failed too
        "model_refused",  # ↻ Retry stays once the account is fixed
        "model_output_limit",  # the model ran out of output room
        "model_output_retries",  # the model's replies were never usable
        "stopped",  # the user pressed Stop - Retry (and Continue) stay
        "paused_resume_failed",  # issue: a paused turn could not be resumed
    }


def test_input_validation_and_access_codes_are_not_retryable():
    for code in (
        "empty_message",
        "invalid_input",
        "invalid_attachment",
        "persona_required",
        "rbac_denied",
        "profile_denied",
        "skill_not_invocable",
        "undeclared_tool",
        "retry_not_allowed",
        "context_too_long",  # the same conversation fails again
    ):
        assert error_retryable(code) is False, code


def test_an_unlisted_code_is_not_retryable():
    assert error_retryable("some_future_code") is False


def test_chat_builds_every_error_frame_through_the_helper():
    """No `{"type": "error", …}` dict literal in `chat.py` outside
    `_error_frame` — a hand-built frame would ship without `retryable`,
    `wrote_tools` and `user_message_id`."""
    import ast

    tree = ast.parse(_CHAT.read_text())
    helper = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == "_error_frame"
    )
    inside_helper = {id(n) for n in ast.walk(helper)}
    raw = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        and id(node) not in inside_helper
        and any(
            isinstance(k, ast.Constant)
            and k.value == "type"
            and isinstance(v, ast.Constant)
            and v.value == "error"
            for k, v in zip(node.keys, node.values, strict=True)
        )
    ]
    assert raw == [], f"raw error-frame dict literals at chat.py lines {raw}"
