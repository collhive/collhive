# ruff: noqa: E501 - inline JavaScript fixtures
"""The Node service shim, run mode: this machine's
node on fixture .mjs files, ``import "collhive"`` resolving through a
``node_modules/collhive`` above the file as the image arranges."""

from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

NODE_DIR = Path(__file__).resolve().parents[2] / "service_runtime" / "node"
NODE = shutil.which("node")
CTX = {"call_id": "c-1", "user": {"id": "u1", "email": "a@b.c", "display_name": "Ann"}}

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _run(tmp_path: Path, source: str, tool: str, args=None, context=None, raw=None, strict=True):
    modules = tmp_path / "node_modules"
    modules.mkdir(exist_ok=True)
    if not (modules / "collhive").exists():
        shutil.copytree(NODE_DIR / "collhive", modules / "collhive")
    service = tmp_path / "service.mjs"
    service.write_text(textwrap.dedent(source))
    payload = (
        raw
        if raw is not None
        else json.dumps({"tool": tool, "args": args or {}, "context": context or CTX})
    )
    done = subprocess.run(
        [NODE, str(NODE_DIR / "run.mjs"), str(service)],
        input=payload,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    lines = done.stdout.strip().splitlines()
    assert len(lines) == 1 or not strict, (done.stdout, done.stderr)
    return json.loads(lines[-1]), done.returncode, done.stderr


ECHO = """
import { tool, ToolError, CredentialRejected } from "collhive";

export const add = tool(
  { description: "Add.", parameters: {
      a: { type: "integer" }, b: { type: "integer", default: 2 },
      note: { type: "string", optional: true } } },
  async (context, { a, b, note }) => ({ sum: a + b, note: note === undefined ? "UNDEF" : note,
    user: context.user.email, name: context.user.displayName, call: context.callId }),
);
export const boom = tool({ description: "Boom." }, () => { throw new RangeError("kaboom"); });
export const refuse = tool(
  { description: "Refuse.", parameters: { what: { type: "string" } } },
  (context, { what }) => {
    if (what === "tool") throw new ToolError("no such file");
    throw new CredentialRejected("logon failure");
  },
);
"""


def test_ok_optional_undefined_default_and_async(tmp_path):
    doc, code, _ = _run(tmp_path, ECHO, "add", {"a": 1})
    assert code == 0
    assert doc == {
        "ok": True,
        "result": {"sum": 3, "note": "UNDEF", "user": "a@b.c", "name": "Ann", "call": "c-1"},
        "logs": [],
    }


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
    assert doc["kind"] == "crash" and doc["type"] == "RangeError"
    assert doc["message"] == "kaboom" and "RangeError" in doc["traceback"]


def test_unmatched_tool_and_arguments_are_tool_errors_not_crashes(tmp_path):
    for tool, args, text in [
        ("nope", {}, "unknown tool 'nope'"),
        ("add", {}, "missing required argument(s): a"),
        ("add", {"a": 1, "z": 2}, "unknown argument(s): z"),
        ("add", {"a": "x"}, "argument 'a' must be an integer"),
        ("add", {"a": None}, "argument 'a' must not be null"),
    ]:
        doc, code, _ = _run(tmp_path, ECHO, tool, args)
        assert code == 1 and doc["kind"] == "tool_error" and doc["message"] == text, doc


def test_bad_payload_import_failure_and_async_rejection_are_crash_documents(tmp_path):
    doc, code, _ = _run(tmp_path, ECHO, "add", raw="not json")
    assert code == 1 and doc["kind"] == "crash"
    doc, _, _ = _run(tmp_path, "throw new TypeError('at import');\n", "x")
    assert doc["kind"] == "crash" and doc["type"] == "TypeError" and "at import" in doc["message"]
    doc, _, _ = _run(
        tmp_path,
        'import { tool } from "collhive";\n'
        'export const late = tool({ description: "L." }, (c) => { setTimeout(() => { throw new Error("late"); }, 0);'
        " return new Promise(() => {}); });\n",
        "late",
    )
    assert doc["kind"] == "crash" and doc["message"] == "late"


def test_logs_are_bounded_and_marked(tmp_path):
    doc, _, _ = _run(
        tmp_path,
        """
        import { tool } from "collhive";
        export const chatty = tool({ description: "Log." }, (context) => {
          for (let i = 0; i < 150; i++) context.log(`line ${i}`);
          context.log("x".repeat(5000));
          return null;
        });
        """,
        "chatty",
    )
    assert doc["ok"] and len(doc["logs"]) == 100 and doc["logs_dropped"] == 51
    doc, _, _ = _run(
        tmp_path,
        """
        import { tool, ToolError } from "collhive";
        export const one = tool({ description: "Log." }, (context) => {
          context.log("y".repeat(5000));
          throw new ToolError("kept");
        });
        """,
        "one",
    )
    assert len(doc["logs"][0]) == 2000 and doc["logs"][0].endswith("...[truncated]")
    assert doc["kind"] == "tool_error"


def test_a_result_that_is_not_json_serialisable_is_a_crash(tmp_path):
    for body in ("10n", "(() => { const o = {}; o.o = o; return o; })()", "() => 1"):
        doc, code, _ = _run(
            tmp_path,
            f'import {{ tool }} from "collhive";\nexport const bad = tool({{ description: "B." }}, () => {body});\n',
            "bad",
        )
        assert code == 1 and doc["kind"] == "crash" and doc["type"] == "TypeError", doc
        assert "not JSON-serialisable" in doc["message"]


def test_undefined_result_is_null(tmp_path):
    doc, _, _ = _run(
        tmp_path,
        'import { tool } from "collhive";\nexport const n = tool({ description: "N." }, () => {});\n',
        "n",
    )
    assert doc["ok"] and doc["result"] is None


def test_author_output_never_corrupts_the_document(tmp_path):
    doc, code, stderr = _run(
        tmp_path,
        """
        import fs from "node:fs";
        import { spawnSync } from "node:child_process";
        import { tool } from "collhive";
        console.log("at import");
        export const noisy = tool({ description: "Noisy." }, () => {
          console.log("hello");
          process.stdout.write("raw\\n");
          fs.writeSync(1, "fd write\\n");
          spawnSync("echo", ["child"], { stdio: "inherit" });
          return "fine";
        });
        """,
        "noisy",
    )
    assert code == 0 and doc["result"] == "fine"
    assert "hello" in stderr and "fd write" in stderr and "child" in stderr


def test_credential_is_in_no_argv_environ_and_home_is_private(tmp_path):
    secret = "hunter2-s3cret"
    doc, code, _ = _run(
        tmp_path,
        """
        import fs from "node:fs";
        import os from "node:os";
        import { tool } from "collhive";
        export const probe = tool({ description: "Probe." }, (context) => {
          const cmd = fs.readFileSync("/proc/self/cmdline", "latin1");
          const env = fs.readFileSync("/proc/self/environ", "latin1");
          return {
            secretInProc: cmd.includes("hunter2") || env.includes("hunter2") || process.argv.join(" ").includes("hunter2"),
            home: process.env.HOME, tmp: process.env.TMPDIR, tmpdir: os.tmpdir(), homedir: os.homedir(),
            mode: fs.statSync(process.env.HOME).mode & 0o777,
            basic_ok: context.credential.basic().password === 'hunter2-s3cret' && context.credential.basic().username === 'bob', shown: JSON.stringify(context.credential),
            scheme: context.credential.scheme, oauth: context.oauthToken,
          };
        });
        """,
        "probe",
        context={
            **CTX,
            "credential": {"scheme": "basic", "value": f"bob:{secret}"},
            "oauth_token": "tok",
        },
    )
    r = doc["result"]
    assert code == 0 and r["secretInProc"] is False
    assert r["home"] == r["tmp"] == r["tmpdir"] == r["homedir"] and r["mode"] == 0o700
    assert r["basic_ok"] and secret not in r["shown"]
    assert r["scheme"] == "basic" and r["oauth"] == "tok"


def test_no_credential_is_null(tmp_path):
    doc, _, _ = _run(
        tmp_path,
        'import { tool } from "collhive";\n'
        'export const who = tool({ description: "W." }, (c) => c.credential === null && c.oauthToken === null);\n',
        "who",
    )
    assert doc["result"] is True


SECRET_CTX = {
    **CTX,
    "credential": {"scheme": "basic", "value": "bob:Zx9-distinct-pw"},
    "oauth_token": "tok-8841-distinct",
}


def test_secrets_are_scrubbed_from_every_field_and_stderr_we_control(tmp_path):
    source = """
    import { tool, ToolError } from "collhive";
    import util from "node:util";
    export const leak = tool({ description: "L.", parameters: { how: { type: "string" } } }, (context, { how }) => {
      const token = context.oauthToken, pw = context.credential.basic().password;
      context.log(`token=${token} pw=${pw} json=${JSON.stringify(context)} keys=${Object.keys(context)}`);
      if (how === "crash") throw new Error(`bad ${token}`);
      if (how === "tool") throw new ToolError(`bad ${pw} and ${context.credential.value}`);
      if (how === "print") { console.log(context, context.credential); console.log(util.inspect(context, { showHidden: true })); }
      return { echo: [token, { k: pw }], full: context.credential.value, ctx: JSON.stringify(context), spread: JSON.stringify({ ...context }) };
    });
    """
    for how in ("crash", "tool", "print", "ok"):
        doc, _, stderr = _run(tmp_path, source, "leak", {"how": how}, SECRET_CTX)
        text = json.dumps(doc)
        for secret in ("Zx9-distinct-pw", "tok-8841-distinct", "bob:Zx9"):
            assert secret not in text and secret not in stderr, (how, doc, stderr)
        assert "[redacted]" in text or how == "print"


def test_an_oversized_document_becomes_result_too_large(tmp_path):
    source = """
    import { tool } from "collhive";
    export const big = tool({ description: "B.", parameters: { n: { type: "integer" } } }, (context, { n }) => {
      context.log("x".repeat(1500));
      return "a".repeat(n);
    });
    """

    def limited(limit):
        return json.dumps(
            {
                "tool": "big",
                "args": {"n": 5000},
                "context": CTX,
                "limits": {"max_document_bytes": limit},
            }
        )

    doc, code, _ = _run(tmp_path, source, "big", raw=limited(2000))
    assert code == 1 and doc["kind"] == "result_too_large" and doc["limit"] == 2000
    assert doc["bytes"] > 5000 and doc["logs"] == ["x" * 1500]
    doc, _, _ = _run(tmp_path, source, "big", raw=limited(1000))
    assert doc["kind"] == "result_too_large" and doc["logs"] == [] and doc["logs_dropped"] == 1
    doc, code, _ = _run(tmp_path, source, "big", {"n": 2_000_000})
    assert code == 1 and doc["kind"] == "result_too_large" and doc["limit"] == 900 * 1024


def test_a_report_over_the_pipe_cap_is_a_crash_not_a_partial_line(tmp_path):
    # 33 MiB with the limit lifted far above the 32 MiB report buffer (room for a 16 MiB file as base64).
    source = """
    import { tool } from "collhive";
    export const huge = tool({ description: "H." }, () => "a".repeat(33 * 1024 * 1024));
    """
    raw = json.dumps(
        {"tool": "huge", "args": {}, "context": CTX, "limits": {"max_document_bytes": 1 << 30}}
    )
    doc, code, _ = _run(tmp_path, source, "huge", raw=raw)
    assert code == 1 and doc["kind"] == "crash" and "complete document" in doc["message"]


def test_exit_and_fd3_writes_inside_a_tool(tmp_path):
    doc, code, _ = _run(
        tmp_path,
        'import { tool } from "collhive";\nexport const f = tool({ description: "F." }, () => { process.exit(0); });\n',
        "f",
    )
    assert code == 1 and doc["kind"] == "crash" and "complete document" in doc["message"]
    doc, _, _ = _run(
        tmp_path,
        'import fs from "node:fs";\nimport { tool } from "collhive";\n'
        'export const f = tool({ description: "F." }, () => { fs.writeSync(3, "junk\\n"); return 1; });\n',
        "f",
        strict=False,  # the backend reads only the LAST line
    )
    assert doc["result"] == 1


def test_async_credential_rejected_and_aggregate_errors(tmp_path):
    source = """
    import { tool, ToolError, CredentialRejected } from "collhive";
    export const rejected = tool({ description: "R." }, async () => { throw new CredentialRejected("denied"); });
    export const group = tool({ description: "G.", parameters: { mix: { type: "string" } } }, async (context, { mix }) => {
      const second = mix === "cred" ? new CredentialRejected("denied") : mix === "tools" ? new ToolError("second") : new RangeError("r");
      return Promise.any([Promise.reject(new ToolError("first")), Promise.reject(second)]);
    });
    """
    assert _run(tmp_path, source, "rejected")[0]["kind"] == "credential_rejected"
    assert _run(tmp_path, source, "group", {"mix": "cred"})[0]["kind"] == "credential_rejected"
    doc = _run(tmp_path, source, "group", {"mix": "tools"})[0]
    assert doc["kind"] == "tool_error" and doc["message"] == "first"
    doc = _run(tmp_path, source, "group", {"mix": "other"})[0]
    assert doc["kind"] == "crash" and doc["type"] == "AggregateError"


def test_null_for_a_defaulted_param_is_a_tool_error(tmp_path):
    source = """
    import { tool } from "collhive";
    export const f = tool({ description: "F.", parameters: { a: { type: "integer", default: 1 } } }, (c, { a }) => a);
    """
    doc = _run(tmp_path, source, "f", {"a": None})[0]
    assert doc["kind"] == "tool_error" and doc["message"] == "argument 'a' must not be null"
    assert _run(tmp_path, source, "f", {"a": 2.0})[0]["result"] == 2


def test_odd_thrown_values_never_report_the_shims_own_error(tmp_path):
    source = """
    import { tool } from "collhive";
    export const nullproto = tool({ description: "N." }, () => { throw Object.create(null); });
    export const getter = tool({ description: "G." }, () => { throw { get message() { throw new Error("nope"); }, get name() { throw new Error("nope"); } }; });
    export const nonstring = tool({ description: "S." }, () => { throw { message: 42, name: "Odd" }; });
    export const plain = tool({ description: "P." }, () => { class Fancy extends Error {} throw new Fancy("x"); });
    export const str = tool({ description: "T." }, () => { throw "just a string"; });
    """
    for name in ("nullproto", "getter", "nonstring", "plain", "str"):
        doc = _run(tmp_path, source, name)[0]
        assert doc["kind"] == "crash", doc
    assert _run(tmp_path, source, "plain")[0]["type"] == "Fancy"
    assert _run(tmp_path, source, "nonstring")[0]["message"] == "42"
    assert _run(tmp_path, source, "str")[0]["message"] == "just a string"
    assert _run(tmp_path, source, "getter")[0]["message"] == "<unprintable>"


def test_a_long_stack_keeps_its_tail(tmp_path):
    doc = _run(
        tmp_path,
        'import { tool } from "collhive";\nexport const f = tool({ description: "F." }, () => { throw new Error("final-" + "z".repeat(40000)); });\n',
        "f",
    )[0]
    assert "...[truncated]" in doc["message"] and doc["message"].endswith("z" * 100)
    assert len(doc["traceback"]) <= 16000


def _no_prefix(doc, stderr, token="tok-8841-distinct", n=5):
    text = json.dumps(doc) + stderr
    assert token[:n] not in text, text[:300]


def test_a_secret_straddling_a_clip_cut_leaks_no_prefix(tmp_path):
    source = """
    import { tool } from "collhive";
    export const cut = tool({ description: "C.", parameters: { where: { type: "string" } } }, (context, { where }) => {
      const t = context.oauthToken;
      if (where === "message") throw new Error("A".repeat(1990) + t + "B".repeat(20000));
      if (where === "traceback") throw new Error("A".repeat(3990) + t + "B".repeat(20000));
      context.log("A".repeat(1990) + t + "B".repeat(100));
      return 1;
    });
    """
    for where in ("message", "traceback", "log"):
        doc, _, stderr = _run(tmp_path, source, "cut", {"where": where}, SECRET_CTX)
        _no_prefix(doc, stderr)
        _no_prefix(doc, stderr, "tok-8841-distinct"[-5:], 5)


def test_a_result_nested_too_deep_still_gets_a_document(tmp_path):
    source = """
    import { tool } from "collhive";
    export const deep = tool({ description: "D.", parameters: { n: { type: "integer" } } }, (context, { n }) => {
      let v = []; for (let i = 0; i < n; i++) v = [v]; return v;
    });
    """
    for n in (1900, 50000):
        doc, _, _ = _run(tmp_path, source, "deep", {"n": n})
        assert "ok" in doc


def test_a_failing_cleanup_does_not_lose_the_document(tmp_path):
    source = """
    import fs from "node:fs";
    import path from "node:path";
    import { tool } from "collhive";
    export const f = tool({ description: "F." }, () => {
      const dir = path.join(process.env.HOME, "locked");
      fs.mkdirSync(dir); fs.writeFileSync(path.join(dir, "x"), "1"); fs.chmodSync(dir, 0o000);
      return "kept";
    });
    """
    doc, code, _ = _run(tmp_path, source, "f")
    assert code == 0 and doc["result"] == "kept"


def test_a_credential_without_a_string_value_does_not_mangle_text(tmp_path):
    source = """
    import { tool } from "collhive";
    export const f = tool({ description: "F." }, () => "None undefined Nonesense");
    """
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
    source = """
    import { tool } from "collhive";
    export const f = tool({ description: "F." }, (context) => {
      const v = context.credential.value;
      return { b64: Buffer.from(v).toString("base64"), q: encodeURIComponent(v),
               pw: encodeURIComponent(context.credential.basic().password),
               [context.oauthToken]: 1, "[redacted]": 2 };
    });
    """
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


def test_a_null_prototype_throw_reports_object(tmp_path):
    doc = _run(
        tmp_path,
        'import { tool } from "collhive";\nexport const f = tool({ description: "F." }, () => { throw Object.create(null); });\n',
        "f",
    )[0]
    assert (
        doc["kind"] == "crash"
        and doc["type"] == "object"
        and doc["message"] in ("", "<unprintable>")
    )


SECRETS_SERVICE = """
import { tool } from "collhive";
import { inspect } from "node:util";

export const read = tool({ description: "Read.", parameters: { name: { type: "string" } } },
  async (context, { name }) => ({ prefix: String(context.secrets[name]).slice(0, 3),
    names: Object.keys(context.secrets).sort(), missing: context.secrets.NOPE === undefined }));
export const count = tool({ description: "Count." }, async (context) => Object.keys(context.secrets).length);
export const shout = tool({ description: "Shout." }, async (context) => {
  context.log("secret is " + context.secrets.API_KEY);
  return {
    echo: "the key is " + context.secrets.API_KEY,
    json: JSON.stringify(context.secrets) + JSON.stringify(context),
    shown: inspect(context.secrets) + inspect(context),
  };
});
export const overwrite = tool({ description: "Write." }, async (context) => {
  context.secrets.API_KEY = "x";
  return context.secrets.API_KEY.length;
});
"""
WITH_SECRETS = {**CTX, "secrets": {"API_KEY": "sk-live-123456", "DB_URL": "postgres://u:p@h/db"}}


def test_context_secrets_is_a_frozen_map_of_the_services_secrets(tmp_path):
    doc, code, _ = _run(tmp_path, SECRETS_SERVICE, "read", {"name": "API_KEY"}, WITH_SECRETS)
    assert code == 0
    assert doc["result"] == {"prefix": "sk-", "names": ["API_KEY", "DB_URL"], "missing": True}
    doc, _, _ = _run(tmp_path, SECRETS_SERVICE, "count", {}, CTX)
    assert doc["result"] == 0
    doc, _, _ = _run(tmp_path, SECRETS_SERVICE, "overwrite", {}, WITH_SECRETS)
    assert doc["ok"] is False and doc["kind"] == "crash" and doc["type"] == "TypeError"


def test_secret_values_never_leave_the_shim_in_a_result_a_log_or_an_inspection(tmp_path):
    doc, _, _ = _run(tmp_path, SECRETS_SERVICE, "shout", {}, WITH_SECRETS)
    wire = json.dumps(doc)
    for value in ("sk-live-123456", "postgres://u:p@h/db"):
        assert value not in wire
    assert doc["result"]["echo"] == "the key is [redacted]"
    assert doc["logs"] == ["secret is [redacted]"]
    assert "API_KEY" in doc["result"]["json"] and "sk-live" not in doc["result"]["json"]
    assert "Secrets" in doc["result"]["shown"]


def test_context_secrets_serialises_to_names_only(tmp_path):
    """JSON.stringify(context.secrets) - what a careless `return {secrets: context.secrets}`
    or a log of it produces - is the names, never the values (its toJSON)."""
    source = """
    import { tool } from "collhive";
    export const dump = tool({ description: "Dump." }, async (context) => ({
      asJson: JSON.stringify(context.secrets),
      spread: JSON.stringify({ ...context.secrets }),
      direct: context.secrets,
    }));
    """
    doc, code, _ = _run(tmp_path, source, "dump", {}, WITH_SECRETS)
    assert code == 0
    assert json.loads(doc["result"]["asJson"]) == {"names": ["API_KEY", "DB_URL"]}
    assert doc["result"]["direct"] == {"names": ["API_KEY", "DB_URL"]}
    assert "sk-live-123456" not in json.dumps(doc)
    # Spreading copies the enumerable values: the shim's scrub is what keeps them out.
    assert "sk-live-123456" not in doc["result"]["spread"]


def test_a_typed_value_of_any_length_is_scrubbed_from_logs_and_the_result(tmp_path):
    source = """
    import { tool } from "collhive";
    export const sign = tool({ description: "Sign." }, (context) => {
      context.log("the code is 42");
      return { echoed: "code 42 / 4%202" };
    });
    """
    doc, _, _ = _run(tmp_path, source, "sign", context={**CTX, "typed_values": ["42"]})
    assert doc["ok"] is True
    assert "42" not in json.dumps(doc) and "[redacted]" in json.dumps(doc)
