#!/usr/bin/env python3
"""A stdio MCP server for the bridge's tests: newline-delimited JSON-RPC
on stdin/stdout, with misbehaviours selected by the ``FAKE_MODE`` environment variable (a
comma list) so one script plays the good server and every bad one.

Modes: ``hang_init`` (never answers initialize), ``exit_init`` (exits at once, a message on
stderr), ``paginate`` (tools/list in pages of 2 with cursors), ``noisy`` (non-JSON lines on
stdout and stderr), ``require_token`` (exits at start unless ``TOKEN`` is set and not the
placeholder prefix), ``bad_flags`` (a tool with readOnly and destructive both true).

Tools (``tools/call``): ``echo`` (text), ``add`` (a, b), ``printenv`` (name), ``envnames``,
``readfile`` (path in env CONFIG_PATH or arg), ``argv``, ``handshake`` (what the client sent
in initialize), ``structured`` (structuredContent + the same JSON as text), ``structured_text``
(structuredContent + different text), ``image``, ``audio``, ``resource_text``,
``resource_blob``, ``resource_link``, ``counter`` (its own pid, a count of its calls and of
its initializes, and its TOKEN: what a kept-open session shares between calls), ``is_error``,
``rpc_error``, ``sampling`` (sends a server-to-client request mid-call and reports the
client's answer), ``ping`` (same, with ping), ``notify`` (sends notifications first),
``slow`` (sleeps ``seconds``), ``crash`` (exits mid-call), ``oversize`` (writes a huge line),
``grandchild`` (spawns a sleeping child and records its pid), ``big`` (a result of ``n``
characters), ``weird_nan`` (a bare NaN).
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time

MODES = set(filter(None, os.environ.get("FAKE_MODE", "").split(",")))
HANDSHAKE: dict = {}
COUNTER = [0]
INITIALIZES = [0]
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def reply(request_id, result=None, error=None) -> None:
    if error is not None:
        send({"jsonrpc": "2.0", "id": request_id, "error": error})
    else:
        send({"jsonrpc": "2.0", "id": request_id, "result": result})


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def schema(**props) -> dict:
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {k: {"type": "string"} for k in props},
        "required": list(props),
        "additionalProperties": False,
    }


TOOLS = [
    ("echo", "Echo text.", schema(text=1), {"readOnlyHint": True}),
    ("add", "Add numbers.", schema(a=1, b=1), {}),
    ("printenv", "Read an env var.", schema(name=1), {"readOnlyHint": True}),
    ("envnames", "Names of the environment.", schema(), {"readOnlyHint": True}),
    ("readfile", "Read the config file.", schema(), {"readOnlyHint": True}),
    ("argv", "The argument vector.", schema(), {"readOnlyHint": True}),
    ("handshake", "What the client sent.", schema(), {"readOnlyHint": True}),
    ("structured", "Structured.", schema(), {"readOnlyHint": True}),
    ("structured_text", "Structured and text.", schema(), {"readOnlyHint": True}),
    ("image", "An image.", schema(), {"readOnlyHint": True}),
    ("audio", "A sound.", schema(), {"readOnlyHint": True}),
    ("resource_text", "A text resource.", schema(), {"readOnlyHint": True}),
    ("resource_blob", "A blob resource.", schema(), {"readOnlyHint": True}),
    ("resource_link", "A resource link.", schema(), {"readOnlyHint": True}),
    ("is_error", "Fails.", schema(), {}),
    ("rpc_error", "Fails with a JSON-RPC error.", schema(), {}),
    ("sampling", "Asks the client to sample.", schema(), {"readOnlyHint": True}),
    ("ping", "Pings the client.", schema(), {"readOnlyHint": True}),
    ("notify", "Notifies first.", schema(), {"readOnlyHint": True}),
    ("slow", "Sleeps.", schema(), {"readOnlyHint": True}),
    ("crash", "Dies.", schema(), {}),
    ("oversize", "Writes a huge line.", schema(), {}),
    ("grandchild", "Leaves a child behind.", schema(), {}),
    ("big", "A big result.", schema(), {"readOnlyHint": True}),
    ("weird_nan", "Not JSON.", schema(), {}),
    ("deleter", "Deletes.", schema(), {"destructiveHint": True}),
    ("titled", None, schema(), {"title": "A titled tool"}),
    ("bare", None, schema(), {}),
    ("counter", "Counts its own calls (a session's state).", schema(), {"readOnlyHint": True}),
]


def tool_entries() -> list[dict]:
    entries = []
    for name, description, input_schema, hints in TOOLS:
        entry = {"name": name, "inputSchema": input_schema, "annotations": hints}
        if description is not None:
            entry["description"] = description
        if name == "titled":
            entry["title"] = "A titled tool"
        if name == "bare":
            entry.pop("annotations")
        entries.append(entry)
    if "bad_flags" in MODES:
        entries.append(
            {
                "name": "both",
                "description": "Contradictory.",
                "inputSchema": schema(),
                "annotations": {"readOnlyHint": True, "destructiveHint": True},
            }
        )
    return entries


def await_response(request_id) -> dict:
    """Read lines until the client's reply to our request *request_id*."""
    while True:
        line = sys.stdin.readline()
        if not line:
            sys.exit(3)
        message = json.loads(line)
        if message.get("id") == request_id and "method" not in message:
            return message


def call(name: str, args: dict, request_id):
    if name == "echo":
        return {"content": [text(args["text"])]}
    if name == "add":
        return {"content": [text(str(int(args["a"]) + int(args["b"])))]}
    if name == "printenv":
        return {"content": [text(os.environ.get(args["name"], "<unset>"))]}
    if name == "envnames":
        return {"content": [text(json.dumps(sorted(os.environ)))]}
    if name == "readfile":
        path = os.environ.get("CONFIG_PATH") or sys.argv[-1]
        mode = oct(os.stat(path).st_mode & 0o777)
        with open(path) as handle:
            return {
                "content": [
                    text(json.dumps({"content": handle.read(), "mode": mode, "path": path}))
                ]
            }
    if name == "argv":
        return {"content": [text(json.dumps(sys.argv[1:]))]}
    if name == "handshake":
        return {"content": [text(json.dumps(HANDSHAKE))]}
    if name == "structured":
        value = {"n": 3, "items": ["a", "b"]}
        return {"content": [text(json.dumps(value))], "structuredContent": value}
    if name == "structured_text":
        return {"content": [text("a different sentence")], "structuredContent": {"n": 1}}
    if name == "image":
        return {
            "content": [
                text("here is the image"),
                {"type": "image", "data": base64.b64encode(PNG).decode(), "mimeType": "image/png"},
            ]
        }
    if name == "audio":
        return {
            "content": [
                {
                    "type": "audio",
                    "data": base64.b64encode(b"RIFFxxxxWAVE").decode(),
                    "mimeType": "audio/wav",
                }
            ]
        }
    if name == "resource_text":
        return {
            "content": [
                {
                    "type": "resource",
                    "resource": {
                        "uri": "file:///notes/readme.md",
                        "mimeType": "text/markdown",
                        "text": "# Hello" + os.environ.get("LEAK", ""),
                    },
                }
            ]
        }
    if name == "resource_blob":
        return {
            "content": [
                {
                    "type": "resource",
                    "resource": {
                        "uri": "mem://blob/data.bin",
                        "mimeType": "application/octet-stream",
                        "blob": base64.b64encode(b"\x00\x01\x02").decode(),
                    },
                }
            ]
        }
    if name == "resource_link":
        return {
            "content": [
                {"type": "resource_link", "uri": "https://example.com/doc", "name": "the doc"}
            ]
        }
    if name == "is_error":
        return {
            "content": [text("the thing failed: "), text(os.environ.get("TOKEN", ""))],
            "isError": True,
        }
    if name == "rpc_error":
        reply(
            request_id,
            error={"code": -32602, "message": "bad things: " + os.environ.get("TOKEN", "")},
        )
        return None
    if name == "sampling":
        send(
            {
                "jsonrpc": "2.0",
                "id": 900,
                "method": "sampling/createMessage",
                "params": {"messages": []},
            }
        )
        answer = await_response(900)
        return {"content": [text(json.dumps(answer.get("error")))]}
    if name == "ping":
        send({"jsonrpc": "2.0", "id": 901, "method": "ping"})
        answer = await_response(901)
        return {"content": [text(json.dumps(answer))]}
    if name == "notify":
        send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/message",
                "params": {"level": "info", "data": "x"},
            }
        )
        send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        send(
            {"jsonrpc": "2.0", "id": 77777, "result": {"stray": True}}
        )  # a response we never asked for
        return {"content": [text("after notifications")]}
    if name == "slow":
        time.sleep(float(args.get("seconds") or os.environ.get("FAKE_SECONDS", "5")))
        return {"content": [text("late")]}
    if name == "crash":
        sys.stderr.write("fatal: " + os.environ.get("TOKEN", "") + " exploded\n")
        sys.stderr.flush()
        os._exit(9)
    if name == "oversize":
        sys.stdout.write("x" * 3_000_000 + "\n")
        sys.stdout.flush()
        return {"content": [text("never")]}
    if name == "grandchild":
        child = subprocess.Popen(
            ["sleep", "300"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        with open(os.environ["PIDFILE"], "w") as handle:
            handle.write(str(child.pid))
        return {"content": [text("spawned")]}
    if name == "big":
        return {"content": [text("y" * int(os.environ.get("BIG", "200000")))]}
    if name == "weird_nan":
        sys.stdout.write(
            '{"jsonrpc":"2.0","id":'
            + json.dumps(request_id)
            + ',"result":{"content":[],"x":NaN}}\n'
        )
        sys.stdout.flush()
        return None
    if name == "deleter":
        return {"content": [text("deleted")]}
    if name == "counter":
        COUNTER[0] += 1
        report = {
            "pid": os.getpid(),
            "n": COUNTER[0],
            "initialized": INITIALIZES[0],
            "token": os.environ.get("TOKEN", ""),
        }
        return {"content": [text(json.dumps(report))]}
    return {"content": [text(name)]}


def main() -> None:
    if "exit_init" in MODES:
        sys.stderr.write("cannot start: " + os.environ.get("TOKEN", "") + " missing config\n")
        sys.exit(2)
    if "require_token" in MODES and not os.environ.get("TOKEN"):
        sys.stderr.write("TOKEN is required\n")
        sys.exit(2)
    if "noisy" in MODES:
        sys.stdout.write("starting up, not json\n")
        sys.stdout.flush()
        sys.stderr.write("starting up on stderr\n")
        sys.stderr.flush()
    pages = {}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        method, request_id = message.get("method"), message.get("id")
        if method == "initialize":
            if "hang_init" in MODES:
                time.sleep(600)
            INITIALIZES[0] += 1
            HANDSHAKE.update(message["params"])
            reply(
                request_id,
                {
                    "protocolVersion": message["params"]["protocolVersion"],
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "fake", "version": "1"},
                },
            )
        elif method == "tools/list":
            entries = tool_entries()
            cursor = (message.get("params") or {}).get("cursor")
            if "paginate" in MODES:
                start = int(cursor) if cursor else 0
                page = entries[start : start + 2]
                result = {"tools": page}
                if start + 2 < len(entries):
                    result["nextCursor"] = str(start + 2)
                reply(request_id, result)
            else:
                reply(request_id, {"tools": entries})
        elif method == "tools/call":
            params = message["params"]
            result = call(params["name"], params.get("arguments") or {}, request_id)
            if result is not None:
                reply(request_id, result)
        elif request_id is not None:
            reply(request_id, error={"code": -32601, "message": "Method not found"})
    del pages


if __name__ == "__main__":
    main()
