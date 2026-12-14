"""The pure parts of execution-environment sessions:
the owner value, what the model is told (the prompt block and the
built-ins' descriptions), path confinement, the argument checks, the exec
result's shape, and the start timeout's env var. No database."""

from __future__ import annotations

import uuid

import pytest
from pydantic_ai import ModelRetry

from backend import constants
from backend.environments import dispatch
from backend.environments.context import SessionOwner
from backend.environments.manifest import environment_manifest
from backend.sandbox_runner.schemas import ExecResponse


def test_a_session_owner_is_exactly_one_of_conversation_or_run():
    conv, run = uuid.uuid4(), uuid.uuid4()
    assert SessionOwner(conversation_id=conv).label() == f"conversation:{conv}"
    assert SessionOwner(automation_run_id=run).label() == f"automation_run:{run}"
    with pytest.raises(ValueError):
        SessionOwner()
    with pytest.raises(ValueError):
        SessionOwner(conversation_id=conv, automation_run_id=run)


def test_the_prompt_block_names_each_environment_then_the_shared_rules():
    assert dispatch.environments_prompt([]) == ""
    block = dispatch.environments_prompt([("Blender", 3600), ("Python", 900), ("Odd", 61)])
    assert block == (
        "Execution environments you can use (sandboxes):\n"
        "- «Blender»: its session starts on the first call to any of its tools (or "
        "session_start) and keeps its files in /work across turns until session_end, or until "
        "it has been idle for 1 hour; then it ends and its files are gone.\n"
        "- «Python»: its session starts on the first call to any of its tools (or "
        "session_start) and keeps its files in /work across turns until session_end, or until "
        "it has been idle for 15 minutes; then it ends and its files are gone.\n"
        "- «Odd»: its session starts on the first call to any of its tools (or "
        "session_start) and keeps its files in /work across turns until session_end, or until "
        "it has been idle for 61 seconds; then it ends and its files are gone.\n"
        + dispatch.ENVIRONMENT_RULES
        + "\n"
        + dispatch.FILES_RULE_CHAT
    )
    # An automation run's block says "the run's output" instead.
    run_block = dispatch.environments_prompt([("Python", 900)], automation=True)
    assert run_block.endswith(dispatch.FILES_RULE_AUTOMATION)
    assert "delivered with the run's output" in run_block
    assert "import_attachment" not in run_block
    chat = dispatch.FILES_RULE_CHAT
    assert "/work/in" in chat and "import_attachment" in chat and "/work/out" in chat
    rules = dispatch.ENVIRONMENT_RULES
    # the sandbox-wide force-stop, of what the commands started
    assert "every process your commands started in that sandbox is stopped" in rules
    assert "not run again" in rules and "vary it" in rules  # the repeat-call guard
    assert "holds no credentials" in rules


def test_the_builtins_say_the_session_starts_on_its_own():
    manifest = environment_manifest(display_name="Py", exec_tool_enabled=True, tools=[])
    by_name = {t["name"]: t["description"] for t in manifest["tools"]}
    assert "before any other tool" not in by_name["session_start"]
    assert (
        "the first call to any tool of this environment starts the session"
        in (by_name["session_start"])
    )
    assert "idle timeout and maximum lifetime" in by_name["session_start"]
    assert "new, empty session" in by_name["session_end"]
    assert "every other process your commands started in the sandbox" in by_name["exec"]
    assert "truncated" in by_name["read_file"]


@pytest.mark.parametrize(
    "path", ["../x", "/etc/passwd", "/work", "/work/../etc", "a/../../b", "", "   ", "a\x00"]
)
def test_confine_path_refuses_anything_outside_work(path):
    with pytest.raises(ModelRetry):
        dispatch.confine_path(path)


def test_confine_path_refuses_a_non_string_and_an_overlong_path():
    with pytest.raises(ModelRetry):
        dispatch.confine_path(None)
    with pytest.raises(ModelRetry):
        dispatch.confine_path("a" * (constants.ENVIRONMENT_FILE_PATH_MAX_CHARS + 1))


def test_argument_checks_follow_the_schema():
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 2, "maxLength": 4},
            "n": {"type": "number", "minimum": 0.5, "maximum": 9},
            "mode": {"type": "string", "enum": ["a", "b"]},
        },
    }
    dispatch._check_arguments(schema, {"name": "ab", "n": 0.5, "mode": "a"})
    dispatch._check_arguments(schema, {"name": None})  # omitted
    for bad, says in [
        ({"name": "a"}, "at least 2 characters"),
        ({"name": "abcde"}, "at most 4 characters"),
        ({"n": 0.1}, "at least 0.5"),
        ({"n": 10}, "at most 9"),
        ({"mode": "c"}, "one of"),
        ({"other": 1}, "Unknown argument 'other'"),
    ]:
        with pytest.raises(ModelRetry, match=says):
            dispatch._check_arguments(schema, bad)


def test_pattern_is_not_enforced_so_a_pathological_one_cannot_hang_a_call():
    """Decision: ``pattern`` is ECMA-262 and admin-written;
    running it in Python against model text is a ReDoS. It is not enforced
    at run time (it is never compiled either); the schema the model sees
    keeps it."""
    import time

    schema = {
        "type": "object",
        "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}},
    }
    started = time.monotonic()
    dispatch._check_arguments(schema, {"s": "a" * 40 + "!"})  # catastrophic for re
    dispatch._check_arguments(schema, {"s": "anything at all"})
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize(
    ("outcome", "timed_out", "truncated", "note"),
    [
        ("completed", False, False, None),
        ("timeout", True, False, "past its timeout"),
        ("output_limit", False, True, "more output than allowed"),
    ],
)
def test_the_exec_result_shape(outcome, timed_out, truncated, note):
    result = dispatch._exec_result(
        ExecResponse(outcome=outcome, exit_code=0, stdout="o", stderr="e")
    )
    assert {k: result[k] for k in ("exit_code", "stdout", "stderr")} == {
        "exit_code": 0,
        "stdout": "o",
        "stderr": "e",
    }
    assert (result["timed_out"], result["truncated"]) == (timed_out, truncated)
    assert (note is None) == ("note" not in result)
    if note is not None:
        assert note in result["note"]


def test_the_start_timeout_env_var_is_validated(monkeypatch):
    name = constants.ENV_ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS
    monkeypatch.delenv(name, raising=False)
    assert constants._parse_environment_session_start_timeout() == 120.0
    monkeypatch.setenv(name, " ")
    assert constants._parse_environment_session_start_timeout() == 120.0
    monkeypatch.setenv(name, "45.5")
    assert constants._parse_environment_session_start_timeout() == 45.5
    for bad in ("0", "3601", "-1"):
        monkeypatch.setenv(name, bad)
        with pytest.raises(ValueError, match=name):
            constants._parse_environment_session_start_timeout()
    monkeypatch.setenv(name, "soon")
    with pytest.raises(ValueError, match=name):
        constants._parse_environment_session_start_timeout()


def test_clip_keeps_the_start_and_the_end_with_a_marker_within_the_cap():
    from backend.constants import ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS as cap
    from backend.environments.dispatch import _clip

    assert _clip(
        "short\x00",
    ) == ("short\ufffd", False)
    text = "S" * 50 + "m" * (3 * cap) + "E" * 50
    clipped, cut = _clip(text)
    assert cut is True and len(clipped) <= cap and cap - len(clipped) < 8
    assert clipped.startswith("S" * 50) and clipped.endswith("E" * 50)
    assert "KB cut from the middle" in clipped
    # the head holds about two thirds of what is kept
    assert clipped.index("\n…[") > cap // 2
