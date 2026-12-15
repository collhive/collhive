# ruff: noqa: E501 - inline fixture sources
"""The ``forget_user`` hook in both shims: how it is declared (one only, never a tool), that list
mode reports it, and that run mode dispatches ``{"hook": ..., "args": {"user_id": ...}}``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SERVICE_RUNTIME = Path(__file__).resolve().parents[2] / "service_runtime"
PY_SHIM = SERVICE_RUNTIME / "python"
NODE_DIR = SERVICE_RUNTIME / "node"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

STUB_CONTEXT = {"call_id": "c-1", "user": {"id": "u-gone"}, "secrets": {"API_KEY": "key-12345"}}


# --- Python -------------------------------------------------------------------------------


def _py(tmp_path: Path, module: str, source: str, payload: dict | None = None):
    service = tmp_path / "service.py"
    service.write_text(textwrap.dedent(source))
    done = subprocess.run(
        [sys.executable, "-m", module, str(service)],
        input=None if payload is None else json.dumps(payload),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(PY_SHIM)},
        cwd=tmp_path,
        timeout=60,
    )
    return json.loads(done.stdout.strip().splitlines()[-1]), done.returncode


PY_SERVICE = '''
import os
from collhive import tool, forget_user, ToolError

@tool
def ping(context):
    """Ping."""
    return "pong"

@forget_user
def forget(context, user_id: str) -> None:
    open(os.path.join(os.environ["TMPDIR"], "seen"), "w").write(user_id)
    context.log("forgot " + user_id)
    if user_id == "bad":
        raise ToolError("not now")
    if user_id == "crash":
        raise KeyError("boom")
'''


def test_python_list_reports_the_hook_and_does_not_list_it_as_a_tool(tmp_path):
    document, code = _py(tmp_path, "collhive._list", PY_SERVICE)
    assert code == 0, document
    assert document["hooks"] == ["forget_user"]
    assert [t["name"] for t in document["tools"]] == ["ping"]


def test_python_list_without_a_hook_reports_none(tmp_path):
    document, code = _py(
        tmp_path,
        "collhive._list",
        '''
        from collhive import tool

        @tool
        def ping(context):
            """Ping."""
        ''',
    )
    assert code == 0 and document["hooks"] == []


def test_python_a_second_hook_is_a_definition_error(tmp_path):
    document, code = _py(
        tmp_path,
        "collhive._list",
        PY_SERVICE
        + """
@forget_user
def forget_again(context, user_id: str) -> None:
    pass
""",
    )
    assert code == 1
    assert "at most one" in document["error"] and "forget_again" in document["error"]


def test_python_a_hook_with_the_wrong_signature_is_a_definition_error(tmp_path):
    document, code = _py(
        tmp_path,
        "collhive._list",
        PY_SERVICE.replace("def forget(context, user_id: str)", "def forget(context, who: str)"),
    )
    assert code == 1
    assert "(context, user_id: str)" in document["error"]


@pytest.mark.parametrize("order", ["tool_outside", "hook_outside"])
def test_python_a_function_cannot_be_both_a_tool_and_a_hook(tmp_path, order):
    outer, inner = ("tool", "forget_user") if order == "tool_outside" else ("forget_user", "tool")
    document, code = _py(
        tmp_path,
        "collhive._list",
        f'''
        from collhive import tool, forget_user

        @{outer}
        @{inner}
        def both(context, user_id: str):
            """Both."""
        ''',
    )
    assert code == 1 and "never a tool" in document["error"]


def test_python_run_calls_the_hook_with_the_user_id(tmp_path):
    document, code = _py(
        tmp_path,
        "collhive._run",
        PY_SERVICE,
        {"hook": "forget_user", "args": {"user_id": "u-gone"}, "context": STUB_CONTEXT},
    )
    assert code == 0, document
    assert document["ok"] is True and document["result"] is None
    assert document["logs"] == ["forgot u-gone"]


def test_python_run_a_hook_failure_is_a_failure_document(tmp_path):
    document, code = _py(
        tmp_path,
        "collhive._run",
        PY_SERVICE,
        {"hook": "forget_user", "args": {"user_id": "bad"}, "context": STUB_CONTEXT},
    )
    assert code == 1 and document["kind"] == "tool_error" and document["message"] == "not now"
    document, code = _py(
        tmp_path,
        "collhive._run",
        PY_SERVICE,
        {"hook": "forget_user", "args": {"user_id": "crash"}, "context": STUB_CONTEXT},
    )
    assert code == 1 and document["kind"] == "crash" and document["type"] == "KeyError"


def test_python_a_hook_is_not_callable_as_a_tool(tmp_path):
    for name in ("forget", "forget_user"):
        document, code = _py(
            tmp_path,
            "collhive._run",
            PY_SERVICE,
            {"tool": name, "args": {"user_id": "u"}, "context": STUB_CONTEXT},
        )
        assert code == 1 and document["kind"] == "tool_error"
        assert "unknown tool" in document["message"]


def test_python_run_without_a_declared_hook_or_with_both_names_is_refused(tmp_path):
    document, code = _py(
        tmp_path,
        "collhive._run",
        '''
        from collhive import tool

        @tool
        def ping(context):
            """Ping."""
        ''',
        {"hook": "forget_user", "args": {"user_id": "u"}, "context": STUB_CONTEXT},
    )
    assert code == 1 and "declares no" in document["message"]
    document, code = _py(
        tmp_path,
        "collhive._run",
        PY_SERVICE,
        {"tool": "ping", "hook": "forget_user", "args": {}, "context": STUB_CONTEXT},
    )
    assert code == 1 and document["kind"] == "crash"


def test_python_run_the_hook_needs_a_user_id(tmp_path):
    document, code = _py(
        tmp_path,
        "collhive._run",
        PY_SERVICE,
        {"hook": "forget_user", "args": {}, "context": STUB_CONTEXT},
    )
    assert code == 1 and "user_id" in document["message"]


# --- Node ---------------------------------------------------------------------------------


def _node(tmp_path: Path, script: str, source: str, payload: dict | None = None):
    modules = tmp_path / "node_modules"
    modules.mkdir(exist_ok=True)
    if not (modules / "collhive").exists():
        shutil.copytree(NODE_DIR / "collhive", modules / "collhive")
    service = tmp_path / "service.mjs"
    service.write_text(textwrap.dedent(source))
    done = subprocess.run(
        [NODE, str(NODE_DIR / script), str(service)],
        input=None if payload is None else json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    return json.loads(done.stdout.strip().splitlines()[-1]), done.returncode


NODE_SERVICE = """
import { tool, forgetUser, ToolError } from "collhive";

export const ping = tool({ description: "Ping." }, async () => "pong");

export const forget = forgetUser(async (context, userId) => {
  context.log("forgot " + userId);
  if (userId === "bad") throw new ToolError("not now");
});
"""


@needs_node
def test_node_list_reports_the_hook_and_does_not_list_it_as_a_tool(tmp_path):
    document, code = _node(tmp_path, "list.mjs", NODE_SERVICE)
    assert code == 0, document
    assert document["hooks"] == ["forget_user"]
    assert [t["name"] for t in document["tools"]] == ["ping"]


@needs_node
def test_node_list_without_a_hook_reports_none(tmp_path):
    document, code = _node(
        tmp_path,
        "list.mjs",
        """
        import { tool } from "collhive";
        export const ping = tool({ description: "Ping." }, async () => "pong");
        """,
    )
    assert code == 0 and document["hooks"] == []


@needs_node
def test_node_a_second_hook_is_a_definition_error(tmp_path):
    document, code = _node(
        tmp_path,
        "list.mjs",
        NODE_SERVICE + "\nexport const again = forgetUser(async () => {});\n",
    )
    assert code == 1 and "at most one forget_user hook" in document["error"]


@needs_node
def test_node_one_hook_exported_under_two_names_is_still_one(tmp_path):
    document, code = _node(tmp_path, "list.mjs", NODE_SERVICE + "\nexport const alias = forget;\n")
    assert code == 0 and document["hooks"] == ["forget_user"]


@needs_node
def test_node_run_calls_the_hook_and_a_failure_is_reported(tmp_path):
    document, code = _node(
        tmp_path,
        "run.mjs",
        NODE_SERVICE,
        {"hook": "forget_user", "args": {"user_id": "u-gone"}, "context": STUB_CONTEXT},
    )
    assert code == 0, document
    assert document["ok"] is True and document["result"] is None
    assert document["logs"] == ["forgot u-gone"]
    document, code = _node(
        tmp_path,
        "run.mjs",
        NODE_SERVICE,
        {"hook": "forget_user", "args": {"user_id": "bad"}, "context": STUB_CONTEXT},
    )
    assert code == 1 and document["kind"] == "tool_error" and document["message"] == "not now"


@needs_node
def test_node_a_hook_is_not_callable_as_a_tool(tmp_path):
    for name in ("forget", "forget_user"):
        document, code = _node(
            tmp_path,
            "run.mjs",
            NODE_SERVICE,
            {"tool": name, "args": {}, "context": STUB_CONTEXT},
        )
        assert code == 1 and "unknown tool" in document["message"]


# --- the unlock flag of a hook call's sandbox (client body) ---------------------------------


def test_the_unlock_flag_is_sent_only_when_set_so_an_older_runner_still_serves_the_service():
    from backend.sandbox_runner.client import _create_body
    from backend.sandbox_runner.schemas import CreateSandboxRequest, ServiceSandbox, ServiceStorage

    def body(unlock: bool) -> dict:
        storage = (
            ServiceStorage(service_id="a" * 36, size_mb=64, unlock=True)
            if unlock
            else ServiceStorage(service_id="a" * 36, size_mb=64)
        )
        return _create_body(
            CreateSandboxRequest(
                environment_id="a" * 36,
                definition_hash="deadbeefcafe0123",
                session_id="s1",
                idle_ttl=900,
                max_lifetime=3600,
                service=ServiceSandbox(max_concurrent_calls=2, storage=storage),
            )
        )

    assert body(False)["service"]["storage"] == {"service_id": "a" * 36, "size_mb": 64}
    assert body(True)["service"]["storage"] == {
        "service_id": "a" * 36,
        "size_mb": 64,
        "unlock": True,
    }
