# ruff: noqa: E501 - inline fixture sources
"""The Python service shim, run mode: subprocesses
with this machine's python3 on fixture service files."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

SHIM = Path(__file__).resolve().parents[2] / "service_runtime" / "python"
CTX = {"call_id": "c-1", "user": {"id": "u1", "email": "a@b.c", "display_name": "Ann"}}


def _run(tmp_path: Path, source: str, tool: str, args=None, context=None, raw=None):
    service = tmp_path / "service.py"
    service.write_text(textwrap.dedent(source))
    payload = (
        raw
        if raw is not None
        else json.dumps({"tool": tool, "args": args or {}, "context": context or CTX})
    )
    done = subprocess.run(
        [sys.executable, "-m", "collhive._run", str(service)],
        input=payload,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SHIM)},
        cwd=tmp_path,
        timeout=60,
    )
    lines = done.stdout.strip().splitlines()
    assert len(lines) == 1, (done.stdout, done.stderr)
    return json.loads(lines[0]), done.returncode, done.stderr


ECHO = '''
from collhive import tool, ToolError, CredentialRejected

@tool
def add(context, a: int, b: int = 2, note: str | None = None):
    """Add."""
    return {"sum": a + b, "note": note, "user": context.user.email, "call": context.call_id}

@tool
async def slow(context, x: int):
    """Async."""
    return x * 2

@tool
def boom(context):
    """Boom."""
    raise KeyError("boom-key")

@tool
def refuse(context, what: str):
    """Refuse."""
    if what == "tool":
        raise ToolError("no such file")
    raise CredentialRejected("logon failure")
'''


def test_ok_optional_none_default_and_async(tmp_path):
    doc, code, _ = _run(tmp_path, ECHO, "add", {"a": 1})
    assert code == 0
    assert doc == {
        "ok": True,
        "result": {"sum": 3, "note": None, "user": "a@b.c", "call": "c-1"},
        "logs": [],
    }
    doc, _, _ = _run(tmp_path, ECHO, "slow", {"x": 4})
    assert doc["result"] == 8


def test_tool_error_credential_rejected_and_crash(tmp_path):
    doc, code, _ = _run(tmp_path, ECHO, "refuse", {"what": "tool"})
    assert code == 1 and doc == {
        "ok": False,
        "kind": "tool_error",
        "message": "no such file",
        "logs": [],
    }
    doc, _, _ = _run(tmp_path, ECHO, "refuse", {"what": "cred"})
    assert doc["kind"] == "credential_rejected" and doc["message"] == "logon failure"
    doc, _, _ = _run(tmp_path, ECHO, "boom")
    assert doc["kind"] == "crash" and doc["type"] == "KeyError"
    assert "boom-key" in doc["message"] and "Traceback" in doc["traceback"]


def test_unmatched_tool_and_arguments_are_tool_errors_not_crashes(tmp_path):
    for tool, args, text in [
        ("nope", {}, "unknown tool 'nope'"),
        ("add", {}, "missing required argument(s): a"),
        ("add", {"a": 1, "z": 2}, "unknown argument(s): z"),
        ("add", {"a": "x"}, "argument 'a' must be an integer"),
        ("add", {"a": True}, "argument 'a' must be an integer"),
        ("add", {"a": None}, "argument 'a' must not be null"),
    ]:
        doc, code, _ = _run(tmp_path, ECHO, tool, args)
        assert code == 1 and doc["kind"] == "tool_error" and doc["message"] == text, doc


def test_bad_payload_and_import_failure_are_crash_documents(tmp_path):
    doc, code, _ = _run(tmp_path, ECHO, "add", raw="not json")
    assert code == 1 and doc["kind"] == "crash"
    doc, _, _ = _run(tmp_path, "raise RuntimeError('at import')\n", "x")
    assert (
        doc["kind"] == "crash" and doc["type"] == "RuntimeError" and "at import" in doc["message"]
    )


def test_logs_are_bounded_and_marked(tmp_path):
    doc, _, _ = _run(
        tmp_path,
        '''
        from collhive import tool
        @tool
        def chatty(context):
            """Log."""
            for i in range(150):
                context.log(f"line {i}")
            context.log("x" * 5000)
        ''',
        "chatty",
    )
    assert doc["ok"] and len(doc["logs"]) == 100 and doc["logs_dropped"] == 51
    assert doc["logs"][0] == "line 0"
    doc, _, _ = _run(
        tmp_path,
        '''
        from collhive import tool, ToolError
        @tool
        def one(context):
            """Log."""
            context.log("y" * 5000)
            raise ToolError("kept")
        ''',
        "one",
    )
    assert len(doc["logs"][0]) == 2000 and doc["logs"][0].endswith("...[truncated]")
    assert doc["kind"] == "tool_error"


def test_a_result_that_is_not_json_serialisable_is_a_crash_naming_the_type(tmp_path):
    for body in ("return {1, 2}", "return float('nan')"):
        doc, code, _ = _run(
            tmp_path,
            f'''
            from collhive import tool
            @tool
            def bad(context):
                """Bad."""
                {body}
            ''',
            "bad",
        )
        assert code == 1 and doc["kind"] == "crash" and doc["type"] == "TypeError"
        assert "not JSON-serialisable" in doc["message"]


def test_author_output_never_corrupts_the_document(tmp_path):
    doc, code, stderr = _run(
        tmp_path,
        '''
        import os, subprocess, sys
        from collhive import tool
        print("at import")
        @tool
        def noisy(context):
            """Noisy."""
            print("hello")
            sys.stdout.write("raw\\n")
            os.write(1, b"fd write\\n")
            subprocess.run(["echo", "child"])
            return "fine"
        ''',
        "noisy",
    )
    assert code == 0 and doc["result"] == "fine"
    assert "hello" in stderr and "fd write" in stderr and "child" in stderr


def test_credential_is_in_no_argv_environ_or_file_name_and_home_is_private(tmp_path):
    secret = "hunter2-s3cret"
    doc, code, _ = _run(
        tmp_path,
        '''
        import os, tempfile, stat
        from collhive import tool
        @tool
        def probe(context):
            """Probe."""
            cmd = open("/proc/self/cmdline", "rb").read().decode(errors="replace")
            env = open("/proc/self/environ", "rb").read().decode(errors="replace")
            home = os.environ["HOME"]
            return {
                "secret_in_proc": "hunter2" in cmd or "hunter2" in env,
                "home": home, "tmp": os.environ["TMPDIR"], "tempdir": tempfile.gettempdir(),
                "mode": stat.S_IMODE(os.stat(home).st_mode),
                "basic_ok": context.credential.basic() == ("bob", "hunter2-s3cret"),
                "repr": repr(context.credential), "scheme": context.credential.scheme,
                "oauth": context.oauth_token,
            }
        ''',
        "probe",
        context={
            **CTX,
            "credential": {"scheme": "basic", "value": f"bob:{secret}"},
            "oauth_token": "tok",
        },
    )
    r = doc["result"]
    assert code == 0 and r["secret_in_proc"] is False
    assert r["home"] == r["tmp"] == r["tempdir"] and r["mode"] == 0o700
    assert r["home"] != str(Path.home())
    assert r["basic_ok"] and secret not in r["repr"]
    assert r["scheme"] == "basic" and r["oauth"] == "tok"


def test_no_credential_means_none_and_basic_needs_a_basic_scheme(tmp_path):
    doc, _, _ = _run(
        tmp_path,
        '''
        from collhive import tool
        @tool
        def who(context):
            """Who."""
            return context.credential is None and context.oauth_token is None
        ''',
        "who",
    )
    assert doc["result"] is True
    doc, _, _ = _run(
        tmp_path,
        '''
        from collhive import tool
        @tool
        def b(context):
            """B."""
            return context.credential.basic()
        ''',
        "b",
        context={**CTX, "credential": {"scheme": "bearer", "value": "t"}},
    )
    assert doc["kind"] == "crash" and doc["type"] == "ValueError"


SECRET_CTX = {
    **CTX,
    "credential": {"scheme": "basic", "value": "bob:Zx9-distinct-pw"},
    "oauth_token": "tok-8841-distinct",
}


def test_secrets_are_scrubbed_from_every_field_and_stderr_we_control(tmp_path):
    source = '''
    from collhive import tool, ToolError
    @tool
    def leak(context, how: str):
        """Leak."""
        token, pw = context.oauth_token, context.credential.basic()[1]
        context.log(f"token={token} pw={pw} vars={vars(context) if hasattr(context, '__dict__') else 'none'}")
        if how == "crash":
            int(token)
        if how == "tool":
            raise ToolError(f"bad {pw} and {context.credential.value}")
        if how == "print":
            print(repr(context), context.credential)
        return {"echo": [token, {"k": pw}], "full": context.credential.value}
    '''
    for how in ("crash", "tool", "print", "ok"):
        doc, _, stderr = _run(tmp_path, source, "leak", {"how": how}, SECRET_CTX)
        text = json.dumps(doc)
        for secret in ("Zx9-distinct-pw", "tok-8841-distinct", "bob:Zx9"):
            assert secret not in text and secret not in stderr, (how, doc)
        assert "[redacted]" in text


def test_an_oversized_document_becomes_result_too_large(tmp_path):
    source = '''
    from collhive import tool
    @tool
    def big(context, n: int):
        """Big."""
        context.log("x" * 1500)
        return "a" * n
    '''
    doc, code, _ = _run(
        tmp_path,
        source,
        "big",
        raw=json.dumps(
            {
                "tool": "big",
                "args": {"n": 5000},
                "context": CTX,
                "limits": {"max_document_bytes": 2000},
            }
        ),
    )
    assert code == 1 and doc["kind"] == "result_too_large" and doc["limit"] == 2000
    assert doc["bytes"] > 5000 and doc["logs"] == ["x" * 1500]
    doc, _, _ = _run(
        tmp_path,
        source,
        "big",
        raw=json.dumps(
            {
                "tool": "big",
                "args": {"n": 5000},
                "context": CTX,
                "limits": {"max_document_bytes": 1000},
            }
        ),
    )
    assert doc["kind"] == "result_too_large" and doc["logs"] == [] and doc["logs_dropped"] == 1
    doc, code, _ = _run(tmp_path, source, "big", {"n": 2_000_000})
    assert code == 1 and doc["kind"] == "result_too_large" and doc["limit"] == 900 * 1024


def test_exit_inside_a_tool_is_a_crash(tmp_path):
    doc, code, _ = _run(
        tmp_path,
        'import sys\nfrom collhive import tool\n@tool\ndef f(context):\n    """F."""\n    sys.exit(3)\n',
        "f",
    )
    assert code == 1 and doc["kind"] == "crash" and doc["type"] == "SystemExit"


def test_async_credential_rejected_and_exception_groups(tmp_path):
    source = '''
    import asyncio
    from collhive import tool, ToolError, CredentialRejected

    @tool
    async def rejected(context):
        """R."""
        raise CredentialRejected("denied")

    @tool
    async def group(context, mix: str):
        """G."""
        async def a():
            raise ToolError("first")
        async def b():
            raise (CredentialRejected("denied") if mix == "cred" else ToolError("second") if mix == "tools" else KeyError("k"))
        async with asyncio.TaskGroup() as tg:
            tg.create_task(a())
            tg.create_task(b())
    '''
    assert _run(tmp_path, source, "rejected")[0]["kind"] == "credential_rejected"
    assert _run(tmp_path, source, "group", {"mix": "cred"})[0]["kind"] == "credential_rejected"
    doc = _run(tmp_path, source, "group", {"mix": "tools"})[0]
    assert doc["kind"] == "tool_error" and doc["message"] == "first"
    assert _run(tmp_path, source, "group", {"mix": "other"})[0]["kind"] == "crash"


def test_null_float_and_nan_arguments(tmp_path):
    source = '''
    from collhive import tool
    @tool
    def f(context, a: int = 1, b: int | None = None):
        """F."""
        return [a, b, type(a).__name__]
    '''
    assert _run(tmp_path, source, "f", {"a": None})[0]["message"] == "argument 'a' must not be null"
    assert _run(tmp_path, source, "f", {"b": None})[0]["result"] == [1, None, "int"]
    assert _run(tmp_path, source, "f", {"a": 2.0})[0]["result"] == [2, None, "int"]
    assert _run(tmp_path, source, "f", {"a": 2.5})[0]["kind"] == "tool_error"
    doc, code, _ = _run(tmp_path, source, "f", raw='{"tool":"f","args":{"a":NaN},"context":{}}')
    assert code == 1 and doc["kind"] == "crash"


def test_a_lingering_thread_and_a_forked_child_do_not_hold_or_duplicate(tmp_path):
    import time

    source = '''
    import os, threading, time
    from collhive import tool
    @tool
    def f(context, mode: str):
        """F."""
        if mode == "thread":
            threading.Thread(target=time.sleep, args=(30,)).start()
        else:
            if os.fork() == 0:
                return "child"
        return "parent"
    '''
    started = time.monotonic()
    doc, _, _ = _run(tmp_path, source, "f", {"mode": "thread"})
    assert doc["result"] == "parent" and time.monotonic() - started < 15
    doc, _, _ = _run(tmp_path, source, "f", {"mode": "fork"})  # one document line only
    assert doc["result"] == "parent"


def test_a_long_traceback_keeps_its_tail(tmp_path):
    doc, _, _ = _run(
        tmp_path,
        'from collhive import tool\n@tool\ndef f(context):\n    """F."""\n    raise ValueError("final-" + "z" * 40000)\n',
        "f",
    )
    assert "...[truncated]" in doc["message"] and doc["message"].endswith("z" * 100)
    assert len(doc["traceback"]) <= 16000 and doc["traceback"].rstrip().endswith("z" * 100)


def _no_prefix(doc, stderr, token="tok-8841-distinct", n=5):
    text = json.dumps(doc) + stderr
    assert token[:n] not in text, text[:300]


def test_a_secret_straddling_a_clip_cut_leaks_no_prefix(tmp_path):
    source = '''
    from collhive import tool
    @tool
    def cut(context, where: str):
        """Cut."""
        t = context.oauth_token
        if where == "message":
            raise ValueError("A" * 1990 + t + "B" * 20000)
        if where == "traceback":
            raise ValueError("A" * 3990 + t + "B" * 20000)
        context.log("A" * 1990 + t + "B" * 100)
        return 1
    '''
    for where in ("message", "traceback", "log"):
        doc, _, stderr = _run(tmp_path, source, "cut", {"where": where}, SECRET_CTX)
        _no_prefix(doc, stderr)
        _no_prefix(doc, stderr, "tok-8841-distinct"[-5:], 5)


def test_a_result_nested_too_deep_still_gets_a_document(tmp_path):
    source = '''
    from collhive import tool
    @tool
    def deep(context, n: int):
        """Deep."""
        v = []
        for _ in range(n):
            v = [v]
        return v
    '''
    for n in (1900, 50000):
        doc, _, _ = _run(tmp_path, source, "deep", {"n": n})
        assert doc["kind" if not doc["ok"] else "ok"] is not None


def test_a_credential_without_a_string_value_does_not_mangle_text(tmp_path):
    source = '''
    from collhive import tool
    @tool
    def f(context):
        """F."""
        return "None undefined Nonesense"
    '''
    for credential in (
        {"scheme": "basic"},
        {"scheme": "basic", "value": None},
        {"scheme": "bearer", "value": ""},
    ):
        doc, _, _ = _run(tmp_path, source, "f", context={**CTX, "credential": credential})
        assert doc["result"] == "None undefined Nonesense"


def test_encoded_forms_and_colliding_keys(tmp_path):
    import base64
    import urllib.parse

    value = "bob:p@ss w/rd+Zq9"
    source = '''
    import base64, urllib.parse
    from collhive import tool
    @tool
    def f(context):
        """F."""
        v = context.credential.value
        return {"b64": base64.b64encode(v.encode()).decode(), "q": urllib.parse.quote(v, safe=""),
                "pw": urllib.parse.quote(context.credential.basic()[1], safe=""),
                context.oauth_token: 1, "[redacted]": 2}
    '''
    doc, _, _ = _run(
        tmp_path,
        source,
        "f",
        context={
            **CTX,
            "credential": {"scheme": "basic", "value": value},
            "oauth_token": "tok-8841-distinct",
        },
    )
    text = json.dumps(doc)
    for leaked in (
        base64.b64encode(value.encode()).decode(),
        urllib.parse.quote(value, safe=""),
        urllib.parse.quote("p@ss w/rd+Zq9", safe=""),
        "tok-8841",
    ):
        assert leaked not in text
    assert doc["result"]["[redacted]"] == 1 and doc["result"]["[redacted]#2"] == 2


SECRETS_SERVICE = '''
from collhive import tool

@tool
def read(context, name: str):
    """Read a secret."""
    return {"value": context.secrets[name], "n": len(context.secrets), "names": sorted(context.secrets)}

@tool
def count(context):
    """How many."""
    return len(context.secrets)

@tool
def lookup(context, name: str):
    """Get with a default."""
    return context.secrets.get(name, "none")

@tool
def shout(context):
    """Print, log and reveal everything about the context."""
    context.log("secret is " + context.secrets["API_KEY"])
    print("stdout " + context.secrets["API_KEY"])
    return {
        "repr": repr(context.secrets) + repr(context) + str(vars(context) if hasattr(context, "__dict__") else ""),
        "echo": "the key is " + context.secrets["API_KEY"],
    }

@tool
def overwrite(context):
    """Try to change the secrets."""
    context.secrets["API_KEY"] = "x"
'''
WITH_SECRETS = {**CTX, "secrets": {"API_KEY": "sk-live-123456", "DB_URL": "postgres://u:p@h/db"}}


def test_context_secrets_is_a_read_only_mapping_of_the_services_secrets(tmp_path):
    doc, code, _ = _run(tmp_path, SECRETS_SERVICE, "read", {"name": "API_KEY"}, WITH_SECRETS)
    assert code == 0
    assert doc["result"] == {"value": "[redacted]", "n": 2, "names": ["API_KEY", "DB_URL"]}
    # The value reached the code (it is only redacted on the way out): a derived value shows it.
    doc, _, _ = _run(
        tmp_path,
        SECRETS_SERVICE.replace(
            '"value": context.secrets[name]', '"value": context.secrets[name][:3]'
        ),
        "read",
        {"name": "API_KEY"},
        WITH_SECRETS,
    )
    assert doc["result"]["value"] == "sk-"
    doc, _, _ = _run(tmp_path, SECRETS_SERVICE, "lookup", {"name": "NOPE"}, WITH_SECRETS)
    assert doc["result"] == "none"
    doc, _, _ = _run(tmp_path, SECRETS_SERVICE, "count", {}, CTX)  # a payload with no secrets
    assert doc["result"] == 0


def test_a_missing_secret_is_a_crash_naming_it_and_a_write_is_refused(tmp_path):
    doc, code, _ = _run(tmp_path, SECRETS_SERVICE, "read", {"name": "NOPE"}, WITH_SECRETS)
    assert code == 1 and doc["kind"] == "crash" and doc["type"] == "KeyError"
    assert "'NOPE'" in doc["message"] and "not set" in doc["message"]
    doc, _, _ = _run(tmp_path, SECRETS_SERVICE, "overwrite", {}, WITH_SECRETS)
    assert doc["kind"] == "crash" and doc["type"] == "TypeError"


def test_secret_values_never_leave_the_shim_in_a_result_a_log_a_repr_or_a_crash(tmp_path):
    doc, code, stderr = _run(tmp_path, SECRETS_SERVICE, "shout", {}, WITH_SECRETS)
    wire = json.dumps(doc)
    for value in ("sk-live-123456", "postgres://u:p@h/db"):
        assert value not in wire
    assert doc["result"]["echo"] == "the key is [redacted]"
    assert doc["logs"] == ["secret is [redacted]"]
    assert "Secrets(names=['API_KEY', 'DB_URL'])" in doc["result"]["repr"]
    # print() goes to stderr, which is not part of the document (and is the runner's to scrub).
    doc, _, _ = _run(tmp_path, SECRETS_SERVICE, "read", {"name": "NOPE"}, WITH_SECRETS)
    assert "sk-live-123456" not in json.dumps(doc)
