"""The Python service shim, list mode: run as a
subprocess with this machine's python3 on fixture service files."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SHIM = Path(__file__).resolve().parents[2] / "service_runtime" / "python"


def _list(tmp_path: Path, source: str) -> tuple[dict, int, str, str]:
    service = tmp_path / "service.py"
    service.write_text(textwrap.dedent(source))
    env = {**os.environ, "PYTHONPATH": str(SHIM)}
    done = subprocess.run(
        [sys.executable, "-m", "collhive._list", str(service)],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=60,
    )
    return json.loads(done.stdout), done.returncode, done.stdout, done.stderr


def _ok(tmp_path, source) -> list[dict]:
    document, code, _, stderr = _list(tmp_path, source)
    assert code == 0, (document, stderr)
    assert document["runtime"] == "python" and document["context_api"] == 1
    return document["tools"]


def _error(tmp_path, source) -> str:
    document, code, stdout, _ = _list(tmp_path, source)
    assert code != 0
    assert set(document) == {"runtime", "context_api", "error"}
    assert document["runtime"] == "python" and document["context_api"] == 1
    assert "\n" not in document["error"] and document["error"]
    assert len(stdout.strip().splitlines()) == 1
    return document["error"]


def test_every_supported_type_default_and_description(tmp_path):
    tools = _ok(
        tmp_path,
        '''
        from typing import Literal, Optional
        from collhive import tool

        @tool(read_only=True)
        def search(context, q: str, n: int = 3, ratio: float = 0.5, flag: bool = False,
                   mode: Literal["a", "b"] = "a", level: Literal[1, 2, 3] = 2,
                   maybe: str | None = None, other: Optional[int] = None):
            """Search the archive.

            It goes on for a second line.

            Args:
                q: What to look for.
                n: How many,
                    at most.
                mode (str): The mode.

            Returns:
                Hits.
            """
        ''',
    )
    # Each tool carries the line its definition starts on (decorator line), for the
    # extraction error to name; it is not part of the stored tool.
    assert [t.pop("line") for t in tools] == [5]
    assert tools == [
        {
            "name": "search",
            "description": "Search the archive.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "What to look for."},
                    "n": {"type": "integer", "default": 3, "description": "How many, at most."},
                    "ratio": {"type": "number", "default": 0.5},
                    "flag": {"type": "boolean", "default": False},
                    "mode": {
                        "type": "string",
                        "enum": ["a", "b"],
                        "default": "a",
                        "description": "The mode.",
                    },
                    "level": {"type": "integer", "enum": [1, 2, 3], "default": 2},
                    "maybe": {"type": "string"},
                    "other": {"type": "integer"},
                },
                "required": ["q"],
                "additionalProperties": False,
            },
            "read_only": True,
            "destructive": False,
        }
    ]


def test_a_parameter_with_no_default_and_no_none_is_required_and_optional_without_default_is_not(
    tmp_path,
):
    (tool,) = _ok(
        tmp_path,
        '''
        from typing import Literal
        from collhive import tool

        @tool
        def f(context, a: str, b: Literal["x"], c: int | None, d: bool = True):
            """Do it."""
        ''',
    )
    assert tool["input_schema"]["required"] == ["a", "b"]
    assert list(tool["input_schema"]["properties"]) == ["a", "b", "c", "d"]


def test_both_decorator_forms_flags_order_and_private_functions(tmp_path):
    tools = _ok(
        tmp_path,
        '''
        from collhive import tool

        def helper(context, x: int):
            """Not a tool."""

        @tool
        def zeta(context):
            """Last alphabetically, first defined."""

        @tool()
        def alpha(context):
            """Second."""

        @tool(destructive=True)
        def middle(context):
            """Third."""

        @tool(read_only=True)
        async def fourth(context):
            """Fourth, async."""

        @tool
        def _hidden(context):
            """Decorated but underscored: still extracted, the backend's name rule decides."""
        ''',
    )
    assert [t["name"] for t in tools] == ["zeta", "alpha", "middle", "fourth", "_hidden"]
    assert [(t["read_only"], t["destructive"]) for t in tools] == [
        (False, False),
        (False, False),
        (False, True),
        (True, False),
        (False, False),
    ]
    assert all("helper" != t["name"] for t in tools)


def test_future_annotations_work(tmp_path):
    (tool,) = _ok(
        tmp_path,
        '''
        from __future__ import annotations
        from typing import Literal
        from collhive import tool

        @tool
        def f(context, a: int, b: Literal["u", "v"] | None = None):
            """Doc."""
        ''',
    )
    assert tool["input_schema"]["properties"]["b"] == {"type": "string", "enum": ["u", "v"]}


def test_a_docstring_on_one_line_and_a_leading_args_paragraph(tmp_path):
    (tool,) = _ok(
        tmp_path,
        '''
        from collhive import tool

        @tool
        def f(context, a: int):
            """One line only."""
        ''',
    )
    assert tool["description"] == "One line only."
    assert "description" not in tool["input_schema"]["properties"]["a"]


def test_no_tools_is_an_empty_list_not_an_error(tmp_path):
    assert _ok(tmp_path, "x = 1\n") == []


def test_author_prints_never_corrupt_stdout(tmp_path):
    document, code, stdout, stderr = _list(
        tmp_path,
        '''
        import os, subprocess, sys
        from collhive import tool
        print("hello from import")
        sys.stdout.write("raw write\\n")
        os.write(1, b"fd write\\n")
        subprocess.run(["echo", "child output"])

        @tool
        def f(context):
            """Doc."""
        ''',
    )
    assert code == 0
    assert len(stdout.strip().splitlines()) == 1
    assert document["tools"][0]["name"] == "f"
    assert "hello from import" in stderr and "child output" in stderr


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("def broken(:\n", "SyntaxError"),
        ("import not_a_real_module_xyz\n", "ModuleNotFoundError"),
        ("raise RuntimeError('boom')\n", "RuntimeError: boom (line 1)"),
        ("import sys\nsys.exit(3)\n", "SystemExit"),
        (
            "from collhive import tool\n@tool\ndef f(context):\n    pass\n",
            "tool 'f': it needs a docstring",
        ),
        (
            "from collhive import tool\n@tool\ndef f(x: int):\n    '''D'''\n",
            "tool 'f', parameter 'x': the first parameter must be named 'context'",
        ),
        (
            "from collhive import tool\n@tool\ndef f():\n    '''D'''\n",
            "tool 'f': the first parameter must be named 'context'",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, *args: int):\n    '''D'''\n",
            "tool 'f', parameter '*args': *args is not supported",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, **kw: int):\n    '''D'''\n",
            "tool 'f', parameter '**kw': **kwargs is not supported",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, *, k: int):\n    '''D'''\n",
            "tool 'f', parameter 'k': keyword-only",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, p: int, /):\n    '''D'''\n",
            "tool 'f', parameter 'p': positional-only",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, p):\n    '''D'''\n",
            "tool 'f', parameter 'p': it has no type annotation",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, p: list[int]):\n    '''D'''\n",
            "tool 'f', parameter 'p': the annotation list[int] is not supported",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, p: dict):\n    '''D'''\n",
            "tool 'f', parameter 'p': the annotation <class 'dict'>",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, p: int | str):\n    '''D'''\n",
            "tool 'f', parameter 'p': the annotation int | str is not supported",
        ),
        (
            "from typing import Literal\nfrom collhive import tool\n@tool\n"
            "def f(context, p: Literal['a', 1]):\n    '''D'''\n",
            "tool 'f', parameter 'p': Literal[...] must list values of one type",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, p: int = 'x'):\n    '''D'''\n",
            "tool 'f', parameter 'p': the default 'x' is not a valid integer",
        ),
        (
            "from collhive import tool\n@tool\ndef f(context, p: int = True):\n    '''D'''\n",
            "tool 'f', parameter 'p': the default True is not a valid integer",
        ),
        (
            "from typing import Literal\nfrom collhive import tool\n@tool\n"
            "def f(context, p: Literal['a'] = 'b'):\n    '''D'''\n",
            "tool 'f', parameter 'p': the default 'b' is not one of the Literal values",
        ),
        (
            "from __future__ import annotations\nfrom collhive import tool\n@tool\ndef f(context, p: Missing):\n    '''D'''\n",  # noqa: E501
            "tool 'f': an annotation cannot be resolved",
        ),
        (
            "from collhive import tool\n@tool(read_only=True, destructive=True)\n"
            "def f(context):\n    '''D'''\n",
            "cannot be both read_only and destructive",
        ),
    ],
)
def test_errors_are_one_clear_line_with_a_non_zero_exit(tmp_path, source, expected):
    assert expected in _error(tmp_path, source)


def test_a_missing_file_and_no_argument_are_errors_too(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(SHIM)}
    for argv in ([str(tmp_path / "nope.py")], []):
        done = subprocess.run(
            [sys.executable, "-m", "collhive._list", *argv], capture_output=True, text=True, env=env
        )
        assert done.returncode != 0
        assert "error" in json.loads(done.stdout)


def test_tool_error_is_an_exception_and_the_decorated_function_still_calls(tmp_path):
    sys.path.insert(0, str(SHIM))
    try:
        from collhive import ToolError, tool

        @tool
        def f(context, a: int):
            """Doc."""
            return a + 1

        assert f(None, 1) == 2
        assert issubclass(ToolError, Exception) and str(ToolError("nope")) == "nope"
        with pytest.raises(ValueError):
            tool(read_only=True, destructive=True)
        with pytest.raises(TypeError):
            tool(123)  # type: ignore[arg-type]
    finally:
        sys.path.remove(str(SHIM))
        for name in [m for m in sys.modules if m == "collhive" or m.startswith("collhive.")]:
            del sys.modules[name]


def test_the_shim_imports_nothing_from_the_backend():
    for path in SHIM.rglob("*.py"):
        assert "backend" not in path.read_text().replace("CollHive's backend", "")


def test_a_tool_the_shim_cannot_describe_names_its_line(tmp_path):
    error = _error(
        tmp_path,
        """
        from collhive import tool

        @tool
        def fine(context, q: str):
            '''Fine.'''

        @tool
        def broken(context, q: list[str]):
            '''Broken.'''
        """,
    )
    assert "broken" in error and "parameter 'q'" in error
    assert error.endswith("(line 8)")


def test_a_syntax_error_and_a_runtime_error_at_import_name_their_line(tmp_path):
    syntax = _error(tmp_path, "x = 1\ny = (\n")
    assert syntax.startswith("SyntaxError (line 2)")
    error = _error(tmp_path, "from collhive import tool\n\nraise ValueError('boom')\n")
    assert error.endswith("(line 3)") and "boom" in error
