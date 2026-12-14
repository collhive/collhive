# ruff: noqa: E501 - inline fixture sources
"""The file bridge in the Python service shim: ``context.read_file``,
``context.send_file`` and ``collhive.Attachment``, in run mode and list mode."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

SHIM = Path(__file__).resolve().parents[2] / "service_runtime" / "python"
CTX = {"call_id": "c-1", "user": {"id": "u1", "email": "a@b.c", "display_name": "Ann"}}
TOKEN = "<attachment:0>"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _run(tmp_path: Path, source: str, tool: str, args=None, files=None, limits=None):
    service = tmp_path / "service.py"
    service.write_text(textwrap.dedent(source))
    payload: dict = {"tool": tool, "args": args or {}, "context": CTX}
    if files is not None:
        payload["files"] = files
    if limits is not None:
        payload["limits"] = limits
    done = subprocess.run(
        [sys.executable, "-m", "collhive._run", str(service)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SHIM)},
        cwd=tmp_path,
        timeout=60,
    )
    lines = done.stdout.strip().splitlines()
    assert len(lines) == 1, (done.stdout, done.stderr)
    return json.loads(lines[0]), done.returncode


def _list(tmp_path: Path, source: str) -> list[dict]:
    service = tmp_path / "service.py"
    service.write_text(textwrap.dedent(source))
    done = subprocess.run(
        [sys.executable, "-m", "collhive._list", str(service)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SHIM)},
        cwd=tmp_path,
        timeout=60,
    )
    document = json.loads(done.stdout)
    assert done.returncode == 0, document
    return document["tools"]


SOURCE = '''
from collhive import tool, ToolError

@tool(read_only=True)
def size_of(context, file: str):
    """Size."""
    return {"n": len(context.read_file(file)), "info": context.file_info(file)}

@tool
def copy(context, file: str):
    """Copy a file back."""
    data = context.read_file(file)
    context.send_file("copy.bin", data, "application/octet-stream")
    context.log("sent " + str(len(data)))
    return {"ok": True}

@tool
def make(context, text: str):
    """Make."""
    context.send_file("note.txt", text.encode())
    context.send_file("two.txt", bytearray(b"2"))
    return "made"

@tool
def bad_name(context):
    """Bad."""
    context.send_file("", b"x")

@tool
def str_data(context):
    """Bad."""
    context.send_file("a.txt", "text")

@tool
def fail_after_send(context):
    """Sends then fails."""
    context.send_file("a.txt", b"x")
    raise ToolError("nope")

@tool
def big(context, n: int):
    """Sends n bytes."""
    context.send_file("big.bin", b"x" * n)
'''


def test_read_file_returns_the_bytes_of_a_token_passed_in_this_call(tmp_path):
    files = {TOKEN: {"name": "a.txt", "content_type": "text/plain", "data": _b64(b"hello")}}
    doc, code = _run(tmp_path, SOURCE, "size_of", {"file": TOKEN}, files)
    assert code == 0
    assert doc["result"]["n"] == 5
    assert doc["result"]["info"] == {"name": "a.txt", "content_type": "text/plain", "size": 5}
    assert "files" not in doc


def test_read_file_of_an_unknown_ref_is_a_tool_error_naming_the_ref(tmp_path):
    held = {TOKEN: {"name": "a.txt", "data": _b64(b"hello")}}  # a file IS held, under another token
    doc, code = _run(tmp_path, SOURCE, "size_of", {"file": "<attachment:9>"}, held)
    assert code == 1 and doc["kind"] == "tool_error"
    assert "<attachment:9>" in doc["message"]
    doc, _ = _run(tmp_path, SOURCE, "size_of", {"file": "/etc/passwd"}, held)
    assert doc["kind"] == "tool_error" and "/etc/passwd" in doc["message"]


def test_send_file_puts_the_files_in_the_document_after_the_result(tmp_path):
    files = {TOKEN: {"name": "a.bin", "data": _b64(b"\x00\x01abc")}}
    doc, code = _run(tmp_path, SOURCE, "copy", {"file": TOKEN}, files)
    assert code == 0 and doc["ok"] is True
    assert doc["result"] == {"ok": True}
    assert doc["logs"] == ["sent 5"]  # the log line carries a count, never bytes
    (entry,) = doc["files"]
    assert entry["name"] == "copy.bin" and entry["content_type"] == "application/octet-stream"
    assert base64.b64decode(entry["data"]) == b"\x00\x01abc"


def test_send_file_accepts_bytes_and_bytearray_and_omits_an_unset_content_type(tmp_path):
    doc, _ = _run(tmp_path, SOURCE, "make", {"text": "héllo"})
    assert [f["name"] for f in doc["files"]] == ["note.txt", "two.txt"]
    assert "content_type" not in doc["files"][0]
    assert base64.b64decode(doc["files"][0]["data"]).decode() == "héllo"
    assert base64.b64decode(doc["files"][1]["data"]) == b"2"


def test_a_wrong_send_file_call_is_an_author_crash_not_a_tool_error(tmp_path):
    for tool in ("bad_name", "str_data"):
        doc, code = _run(tmp_path, SOURCE, tool)
        assert code == 1 and doc["kind"] == "crash" and doc["type"] == "TypeError"
        assert "files" not in doc
    doc, _ = _run(tmp_path, SOURCE, "str_data")
    assert "bytes" in doc["message"]


def test_a_failed_call_delivers_no_files(tmp_path):
    doc, code = _run(tmp_path, SOURCE, "fail_after_send")
    assert code == 1 and doc["kind"] == "tool_error"
    assert "files" not in doc


def test_the_limits_are_enforced_when_the_file_is_sent(tmp_path):
    limits = {"max_files": 1, "max_file_bytes": 10, "max_files_bytes": 12}
    doc, _ = _run(tmp_path, SOURCE, "big", {"n": 11}, limits=limits)
    assert doc["kind"] == "tool_error"
    assert "big.bin" in doc["message"] and "limit" in doc["message"]
    doc, _ = _run(tmp_path, SOURCE, "make", {"text": "x"}, limits=limits)
    assert doc["kind"] == "tool_error" and "at most 1 file" in doc["message"]
    doc, _ = _run(tmp_path, SOURCE, "big", {"n": 10}, limits=limits)
    assert doc["ok"] is True


def test_the_total_limit_counts_every_file_of_the_call(tmp_path):
    limits = {"max_files": 5, "max_file_bytes": 100, "max_files_bytes": 4}
    doc, _ = _run(tmp_path, SOURCE, "make", {"text": "abcd"}, limits=limits)
    assert doc["kind"] == "tool_error" and "two.txt" in doc["message"]


def test_file_bytes_are_not_part_of_the_result_size_limit(tmp_path):
    limits = {
        "max_document_bytes": 2000,
        "max_files": 5,
        "max_file_bytes": 10**6,
        "max_files_bytes": 10**6,
    }
    doc, code = _run(tmp_path, SOURCE, "big", {"n": 50_000}, limits=limits)
    assert code == 0 and doc["ok"] is True and len(doc["files"]) == 1


def test_a_result_too_large_document_carries_no_files(tmp_path):
    source = '''
    from collhive import tool

    @tool
    def both(context):
        """Both."""
        context.send_file("a.txt", b"x")
        return "y" * 5000
    '''
    doc, code = _run(tmp_path, source, "both", limits={"max_document_bytes": 1000})
    assert code == 1 and doc["kind"] == "result_too_large" and "files" not in doc


def test_the_credential_is_scrubbed_from_text_but_file_bytes_are_left_alone(tmp_path):
    source = '''
    from collhive import tool

    @tool
    def leak(context):
        """Leak."""
        context.send_file("t.txt", context.credential.value.encode())
        return context.credential.value
    '''
    service = tmp_path / "service.py"
    service.write_text(textwrap.dedent(source))
    payload = {
        "tool": "leak",
        "args": {},
        "context": {**CTX, "credential": {"scheme": "bearer", "value": "tok-secret-1234"}},
    }
    done = subprocess.run(
        [sys.executable, "-m", "collhive._run", str(service)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SHIM)},
        cwd=tmp_path,
        timeout=60,
    )
    doc = json.loads(done.stdout.strip().splitlines()[-1])
    assert doc["result"] == "[redacted]"
    assert base64.b64decode(doc["files"][0]["data"]) == b"tok-secret-1234"


def test_context_repr_and_vars_never_show_file_bytes(tmp_path):
    source = '''
    from collhive import tool

    @tool
    def show(context, file: str):
        """Show."""
        return {"repr": repr(context), "slots": [s for s in dir(context) if s.startswith("_") is False]}
    '''
    doc, _ = _run(
        tmp_path,
        source,
        "show",
        {"file": TOKEN},
        {TOKEN: {"name": "a", "data": _b64(b"SECRETBYTES")}},
    )
    assert "SECRETBYTES" not in json.dumps(doc) and _b64(b"SECRETBYTES") not in json.dumps(doc)


def test_attachment_annotation_lists_a_string_with_the_marker_and_a_hint(tmp_path):
    tools = _list(
        tmp_path,
        '''
        from collhive import tool, Attachment

        @tool
        def upload(context, file: Attachment, folder: str, other: Attachment | None = None):
            """Upload.

            Args:
                file: The file to upload.
                folder: Where to.
            """
        ''',
    )
    props = tools[0]["input_schema"]["properties"]
    assert props["file"]["type"] == "string" and props["file"]["x-collhive-attachment"] is True
    assert props["file"]["description"].startswith("The file to upload.")
    assert "<attachment:N>" in props["file"]["description"]
    assert "x-collhive-attachment" not in props["folder"]
    assert (
        props["other"]["x-collhive-attachment"] is True
        and "<attachment:N>" in props["other"]["description"]
    )
    assert tools[0]["input_schema"]["required"] == ["file", "folder"]


def test_an_attachment_parameter_runs_like_a_string(tmp_path):
    source = '''
    from collhive import tool, Attachment

    @tool
    def upload(context, file: Attachment, label: str | None = None):
        """Upload."""
        return {"file": file, "n": len(context.read_file(file))}
    '''
    doc, code = _run(
        tmp_path, source, "upload", {"file": TOKEN}, {TOKEN: {"name": "a", "data": _b64(b"abc")}}
    )
    assert code == 0 and doc["result"] == {"file": TOKEN, "n": 3}
