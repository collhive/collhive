"""A service imports its helper files: the Python shim (list and run mode) and the Node shim.

Run as subprocesses on fixture files laid out the way the runtime writes them (beside the entry
file)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "service_runtime"
SHIM = ROOT / "python"
NODE_DIR = ROOT / "node"
NODE = shutil.which("node")
CTX = {"call_id": "c-1", "user": {"id": "u1", "email": "a@b.c", "display_name": "Ann"}}

PY_SERVICE = '''
from collhive import tool
import helper_module
from pkg import util

@tool(read_only=True)
def shout(context, text: str):
    """Shout."""
    return {"out": helper_module.shout(text), "util": util.VALUE}
'''


def _write_python(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "helper_module.py").write_text("def shout(t):\n    return t.upper() + '!'\n")
    (tmp_path / "pkg" / "util.py").write_text("VALUE = 7\n")  # a namespace package: no __init__
    service = tmp_path / "service.py"
    service.write_text(textwrap.dedent(PY_SERVICE))
    return service


def _python(module: str, service: Path, *, cwd: Path | None = None, **kw):
    return subprocess.run(
        [sys.executable, "-m", module, str(service)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SHIM)},
        cwd=cwd or service.parent,
        timeout=60,
        **kw,
    )


def test_python_list_mode_imports_helpers(tmp_path):
    done = _python("collhive._list", _write_python(tmp_path))
    document = json.loads(done.stdout)
    assert done.returncode == 0, done.stderr
    assert document["context_api"] == 7
    assert [t["name"] for t in document["tools"]] == ["shout"]


def test_python_run_mode_imports_helpers(tmp_path):
    service = _write_python(tmp_path)
    payload = json.dumps({"tool": "shout", "args": {"text": "hi"}, "context": CTX})
    done = _python("collhive._run", service, input=payload)
    document = json.loads(done.stdout.strip().splitlines()[-1])
    assert document["ok"] is True, document
    assert document["result"] == {"out": "HI!", "util": 7}


def test_a_helper_never_shadows_the_standard_library_or_collhive(tmp_path):
    # The entry file's folder goes LAST on sys.path: a helper named like a standard module
    # (json) or like the shim loses to the real one.
    (tmp_path / "json.py").write_text("raise RuntimeError('shadowed json')\n")
    (tmp_path / "collhive.py").write_text("raise RuntimeError('shadowed collhive')\n")
    service = tmp_path / "service.py"
    service.write_text(
        textwrap.dedent(
            '''
            import json
            from collhive import tool

            @tool
            def ok(context):
                """Ok."""
                return json.dumps([1])
            '''
        )
    )
    # (Run from another folder, as the runtime does: the module's own folder is not on the path.)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    done = _python("collhive._list", service, cwd=elsewhere)
    assert done.returncode == 0, done.stderr
    assert [t["name"] for t in json.loads(done.stdout)["tools"]] == ["ok"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_node_imports_a_helper_relative_to_the_entry_file(tmp_path):
    modules = tmp_path / "node_modules"
    modules.mkdir()
    shutil.copytree(NODE_DIR / "collhive", modules / "collhive")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "helper.mjs").write_text("export const shout = (t) => t.toUpperCase();\n")
    service = tmp_path / "service.mjs"
    service.write_text(
        textwrap.dedent(
            """
            import { tool } from "collhive";
            import { shout } from "./lib/helper.mjs";

            export const loud = tool(
              { description: "Loud", readOnly: true, parameters: { text: { type: "string" } } },
              async (context, args) => shout(args.text),
            );
            """
        )
    )
    done = subprocess.run(
        [NODE, str(NODE_DIR / "list.mjs"), str(service)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    document = json.loads(done.stdout)
    assert done.returncode == 0, (document, done.stderr)
    assert document["context_api"] == 7
    assert [t["name"] for t in document["tools"]] == ["loud"]
