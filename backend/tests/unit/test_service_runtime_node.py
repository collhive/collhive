"""The Node service shim, list mode: run with this
machine's node on fixture .mjs files, where ``import "collhive"`` resolves the
way the image makes it (a ``node_modules/collhive`` directory above the file)."""

from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

NODE_DIR = Path(__file__).resolve().parents[2] / "service_runtime" / "node"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _list(tmp_path: Path, source: str) -> tuple[dict, int, str, str]:
    modules = tmp_path / "node_modules"
    modules.mkdir(exist_ok=True)
    if not (modules / "collhive").exists():
        shutil.copytree(NODE_DIR / "collhive", modules / "collhive")
    service = tmp_path / "service.mjs"
    service.write_text(textwrap.dedent(source))
    done = subprocess.run(
        [NODE, str(NODE_DIR / "list.mjs"), str(service)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    return json.loads(done.stdout), done.returncode, done.stdout, done.stderr


def _ok(tmp_path, source) -> list[dict]:
    document, code, _, stderr = _list(tmp_path, source)
    assert code == 0, (document, stderr)
    assert document["runtime"] == "node" and document["context_api"] == 5
    return document["tools"]


def _error(tmp_path, source) -> str:
    document, code, stdout, _ = _list(tmp_path, source)
    assert code != 0
    assert set(document) == {"runtime", "context_api", "error"}
    assert document["runtime"] == "node" and document["context_api"] == 5
    assert document["error"] and "\n" not in document["error"]
    assert len(stdout.strip().splitlines()) == 1
    return document["error"]


def test_the_schema_required_optional_default_and_flags(tmp_path):
    tools = _ok(
        tmp_path,
        """
        import { tool, ToolError } from "collhive";
        export const searchFiles = tool(
          {
            description: "  Search the archive.  ",
            readOnly: true,
            parameters: {
              share: { type: "string", description: "Which share." },
              limit: { type: "integer", default: 10 },
              prefix: { type: "string", optional: true },
              mode: { type: "string", enum: ["a", "b"] },
            },
          },
          async (context, args) => args,
        );
        """,
    )
    # The line of the tool(...) call, for the extraction error to name; not stored.
    assert [t.pop("line") for t in tools] == [3]
    assert tools == [
        {
            "name": "search_files",
            "description": "Search the archive.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "share": {"type": "string", "description": "Which share."},
                    "limit": {"type": "integer", "default": 10},
                    "prefix": {"type": "string"},
                    "mode": {"type": "string", "enum": ["a", "b"]},
                },
                "required": ["share", "mode"],
                "additionalProperties": False,
            },
            "read_only": True,
            "destructive": False,
        }
    ]


def test_names_snake_case_explicit_name_and_definition_order(tmp_path):
    tools = _ok(
        tmp_path,
        """
        import { tool } from "collhive";
        const noop = async () => 1;
        export const zebraStripes = tool({ description: "a" }, noop);
        export const getURL = tool({ description: "b", destructive: true }, noop);
        export const getURLNow2 = tool({ description: "c" }, noop);
        export const alpha = tool({ name: "custom_name", description: "d" }, noop);
        export const same = alpha;
        export const notATool = { description: "plain object" };
        export function helper() {}
        const privateTool = tool({ description: "not exported" }, noop);
        """,
    )
    assert [t["name"] for t in tools] == ["zebra_stripes", "get_url", "get_url_now2", "custom_name"]
    assert tools[1]["destructive"] is True
    assert tools[0]["input_schema"] == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }


def test_cjs_is_importable_too_and_no_tools_is_an_empty_list(tmp_path):
    assert _ok(tmp_path, 'import { createRequire } from "node:module";\n') == []
    tools = _ok(
        tmp_path,
        """
        import { createRequire } from "node:module";
        const require = createRequire(import.meta.url);
        const { tool, ToolError } = require("collhive");
        if (!(new ToolError("x") instanceof Error)) throw new Error("ToolError");
        export const viaRequire = tool({ description: "d" }, async () => 1);
        """,
    )
    assert [t["name"] for t in tools] == ["via_require"]


def test_console_output_and_direct_stdout_writes_never_corrupt_stdout(tmp_path):
    document, code, stdout, stderr = _list(
        tmp_path,
        """
        import { tool } from "collhive";
        console.log("hello from import");
        console.info("info line");
        process.stdout.write("raw write\\n");
        export const f = tool({ description: "d" }, async () => 1);
        """,
    )
    assert code == 0
    assert len(stdout.strip().splitlines()) == 1
    assert document["tools"][0]["name"] == "f"
    assert "hello from import" in stderr and "raw write" in stderr


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("export const = ;", "SyntaxError"),
        ('import "not-a-real-package-xyz";', "Cannot find package"),
        ('throw new Error("boom");', "Error: boom"),
        ("await Promise.reject(new TypeError('late'));", "TypeError: late"),
        ("export const f = tool({ readOnly: true }, async () => 1);", "description is required"),
        ('export const f = tool({ description: "d" });', "must be a function"),
        (
            'export const f = tool({ description: "d", readonly: true }, () => 1);',
            "unknown option 'readonly'",
        ),
        (
            'export const f = tool({ description: "d", readOnly: true, destructive: true }, () => 1);',  # noqa: E501
            "cannot be both readOnly and destructive",
        ),
        (
            'export const f = tool({ description: "d", parameters: { p: "string" } }, () => 1);',
            "parameter 'p': the schema must be an object",
        ),
        (
            'export const f = tool({ description: "d", parameters: [] }, () => 1);',
            "parameters must be an object",
        ),
        (
            'export const f = tool({ description: "d", parameters: { p: { type: "string", optional: "yes" } } }, () => 1);',  # noqa: E501
            "optional must be true or false",
        ),
        ('export default tool({ description: "d" }, () => 1);', "default export needs a name"),
        (
            'export const f = tool({ description: "d", parameters: { p: { type: "integer", default: 1n } } }, () => 1);',  # noqa: E501
            "BigInt",
        ),
    ],
)
def test_errors_are_one_clear_line_with_a_non_zero_exit(tmp_path, body, expected):
    source = 'import { tool } from "collhive";\n' + body + "\n"
    assert expected in _error(tmp_path, source)


def test_a_missing_file_and_no_argument_are_errors_too(tmp_path):
    for argv in ([str(tmp_path / "nope.mjs")], []):
        done = subprocess.run(
            [NODE, str(NODE_DIR / "list.mjs"), *argv], capture_output=True, text=True
        )
        assert done.returncode != 0
        assert "error" in json.loads(done.stdout)


def test_the_shim_requires_nothing_from_the_backend():
    for path in NODE_DIR.rglob("*"):
        if path.is_file():
            assert "backend" not in path.read_text().replace("CollHive's backend", "")


def test_writes_at_the_file_descriptor_and_child_processes_never_reach_the_report(tmp_path):
    """The shim isolates fd 1 itself (a child node whose stdout is the
    parent's stderr), so a synchronous fs.writeSync(1) and a child process with
    inherited stdio land on stderr, and stdout is exactly the document."""
    document, code, stdout, stderr = _list(
        tmp_path,
        """
        import { tool } from "collhive";
        import fs from "node:fs";
        import { spawnSync } from "node:child_process";
        fs.writeSync(1, "FD-ONE NOISE\\n");
        spawnSync("echo", ["CHILD NOISE"], { stdio: "inherit" });
        export const f = tool({ description: "d" }, async () => 1);
        """,
    )
    assert code == 0 and document["tools"][0]["name"] == "f"
    assert len(stdout.strip().splitlines()) == 1
    assert "FD-ONE NOISE" in stderr and "CHILD NOISE" in stderr


def test_a_tool_also_exported_as_default_is_named_after_its_other_export(tmp_path):
    """A module namespace is alphabetical, so `default` used to sort first
    and fail the listing for a tool that has another name; a non-default export names it."""
    tools = _ok(
        tmp_path,
        """
        import { tool } from "collhive";
        const t = tool({ description: "d" }, async () => 1);
        export const zetaTool = t;
        export default t;
        """,
    )
    assert [t["name"] for t in tools] == ["zeta_tool"]


def test_a_tool_under_two_names_needs_an_explicit_name(tmp_path):
    """With two aliases the alphabetical pick would rename the tool the day
    an alias is added; it is an error naming the exports instead."""
    message = _error(
        tmp_path,
        """
        import { tool } from "collhive";
        export const searchFiles = tool({ description: "d" }, async () => 1);
        export { searchFiles as find };
        """,
    )
    assert "searchFiles, find" in message or "find, searchFiles" in message
    assert "name:" in message


def test_two_aliases_are_fine_with_an_explicit_name_and_one_alias_with_default(tmp_path):
    tools = _ok(
        tmp_path,
        """
        import { tool } from "collhive";
        const a = tool({ name: "chosen", description: "d" }, async () => 1);
        export const one = a;
        export const two = a;
        const b = tool({ description: "d" }, async () => 1);
        export const solo = b;
        export default b;
        """,
    )
    assert [t["name"] for t in tools] == ["chosen", "solo"]


def test_a_failed_import_and_a_bad_tool_call_name_their_line(tmp_path):
    syntax = _error(tmp_path, "export const a = 1;\nexport const b = ;\n")
    assert "SyntaxError" in syntax and syntax.endswith("(line 2)")
    bad = _error(
        tmp_path,
        """
        import { tool } from "collhive";
        export const ok = tool({ description: "Fine." }, async () => 1);
        export const broken = tool({ readOnly: true }, async () => 1);
        """,
    )
    assert "description is required" in bad and bad.endswith("(line 4)")
    thrown = _error(tmp_path, 'import { tool } from "collhive";\n\nthrow new Error("boom");\n')
    assert "boom" in thrown and thrown.endswith("(line 3)")
