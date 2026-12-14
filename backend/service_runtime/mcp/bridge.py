"""CollHive's bridge to an existing stdio MCP server.

Run inside a stdio MCP service's sandbox, once per call, by CollHive's own Python::

    python3 -I /opt/collhive/runtime/mcp/bridge.py run  /work/launch.json   # a call
    python3 -I /opt/collhive/runtime/mcp/bridge.py list /work/launch.json   # tool extraction
    python3 -I /opt/collhive/runtime/mcp/bridge.py serve /work/launch.json  # a kept-open session

``launch.json`` is the service's launch spec as JSON (``LaunchSpec.to_launch_json``): the
installed package's bin, its fixed arguments and the env / config-file TEMPLATES. Nothing
secret is in it; the call's values arrive on stdin.

**run** reads ONE JSON payload on stdin, exactly the shims' (``{tool, args, context,
limits?, files?}``; the credential, OAuth token and the service's own secrets are in
``context``), plus an optional ``"mode": "list"`` that makes it list the server's tools with
the call's real values (an admin's "Read tools as me"). It renders the env and the config
file (written 0600 in a private ``TMPDIR`` that is also ``HOME``), starts the server with a
minimal environment, runs the MCP ``initialize`` handshake and ONE ``tools/call``, and
writes the SAME result document the shims write (``{ok: true, result, logs, files?}`` /
``{ok: false, kind: tool_error | crash | result_too_large, ...}``), scrubbed of every value it
rendered (and its base64 and URL-encoded forms) by the shim's own code, so the runner, the
dispatch, the trace and the audit are unchanged. There is no ``credential_rejected``: an
MCP server's authentication failure is its own error text, a ``tool_error``.

**list** takes no stdin: the templates are rendered with placeholder values, the server is
started and its ``tools/list`` (all pages) is printed as ``{runtime: "stdio_mcp",
context_api: 1, tools: [...]}`` - the shape the shims print - or ``{..., error}`` with exit
code 1 when the server will not start without a real credential.

**serve** is **run** kept open: the runner starts it once for a session
and sends it one request per line on stdin (the same payload document as run, on ONE line),
reading one document per line back on stdout (the same result document as run, on one line).
The server is started and initialized by the FIRST request, from its context (the credential
and secrets of the employee the session belongs to), and then answers many ``tools/call``
requests. A later request whose rendered values differ from the first's is refused (the
runner's key must never let that happen; this is the belt to its braces) and ends the
session. The session ends - after writing the failing request's document - when the server
exits, times out or breaks the protocol; a ``tool_error`` (an ``isError`` result, a JSON-RPC
error) leaves it open. End of stdin ends it and kills the server's process group.

The server's stdout is its protocol channel and never ours. The server runs in its own
process group, which is killed when the call ends. Imports nothing from ``backend``; it
reuses the Python shim (``collhive``) for the document, the scrubbing and the file limits.
"""

from __future__ import annotations

import base64
import binascii
import json
import mimetypes
import os
import re
import resource
import shutil
import sys
import tempfile
import time
import urllib.parse

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:  # python -I does not put the script's directory on the path
    sys.path.insert(0, _HERE)

import _mcp_client as mcp  # noqa: E402
import _render as render  # noqa: E402
from collhive import _run  # noqa: E402
from collhive._context import Context, LogBuffer, scrub_text, set_secrets  # noqa: E402
from collhive._tool import ToolError  # noqa: E402

MCP_PREFIX = "/opt/collhive/mcp"
LAUNCH_VERSION = 1
#: Start the server and finish the handshake within this (cold Node starts take seconds).
START_TIMEOUT_SECONDS = 30.0
#: ``tools/list`` after the handshake (the whole pagination loop).
LIST_TIMEOUT_SECONDS = 20.0
#: One ``tools/call``. The runner kills the call at the service's own timeout (at most
#: 600 s), which is the effective bound; this is the bridge's own backstop.
CALL_TIMEOUT_SECONDS = 650.0
#: One line from the server (a 16 MiB image is 21 MiB of base64 in one JSON line) and all
#: of its output in one call.
MAX_LINE_BYTES = 24 * 1024 * 1024
MAX_TOTAL_BYTES = 48 * 1024 * 1024
MAX_LIST_PAGES = 50
MAX_LISTED_TOOLS = 1000

RUNTIME = "stdio_mcp"
CONTEXT_API = 1
_PROGRAM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")
_FILENAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
_PASS_THROUGH_PREFIXES = ("PROXYCHAINS_",)
_PASS_THROUGH = ("LD_PRELOAD",)
_MAX_RESOURCE_NAME = 80

_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
}


#: How long the parts of this call took, and the peak memory of the server and of the bridge:
#: written into the result document as ``timings`` (admin diagnosis only; the backend keeps it
#: in the call's admin trace part).
TIMINGS: dict[str, int] = {}


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


class Failure(Exception):
    """A document to write (a failure of this call)."""

    def __init__(self, document: dict):
        super().__init__(document.get("message"))
        self.document = document


def tool_error(message: str) -> Failure:
    return Failure(
        {"ok": False, "kind": "tool_error", "message": _run._clip(message, _run.MAX_MESSAGE_CHARS)}
    )


def crash(type_name: str, message: str) -> Failure:
    return Failure(
        {
            "ok": False,
            "kind": "crash",
            "type": type_name,
            "message": _run._clip(message, _run.MAX_MESSAGE_CHARS),
            "traceback": "",
        }
    )


# --- the launch document ------------------------------------------------------------------


def load_launch(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            launch = json.load(handle, parse_constant=_run._reject_constant)
    except (OSError, ValueError) as exc:
        raise crash(
            "LaunchError", f"the launch spec could not be read ({type(exc).__name__})"
        ) from None
    if not isinstance(launch, dict) or launch.get("v") != LAUNCH_VERSION:
        raise crash("LaunchError", "the launch spec is not a version this bridge reads")
    program = launch.get("program")
    if not isinstance(program, str) or not _PROGRAM_RE.fullmatch(program):
        raise crash("LaunchError", "the launch spec's program is not a plain bin name")
    if not isinstance(launch.get("args"), list) or not all(
        isinstance(a, str) for a in launch["args"]
    ):
        raise crash("LaunchError", "the launch spec's arguments are not a list of texts")
    if not isinstance(launch.get("env"), dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in launch["env"].items()
    ):
        raise crash("LaunchError", "the launch spec's env is not a mapping of texts")
    return launch


def resolve_program(program: str) -> str:
    """``<prefix>/bin/<program>``: a bin the image build put there, nothing else. The name
    is a plain one (no slash), and the file must stay inside the prefix once symlinks (npm's
    bin links) are followed."""
    path = os.path.join(MCP_PREFIX, "bin", program)
    real = os.path.realpath(path)
    prefix = os.path.realpath(MCP_PREFIX)
    if (
        not real.startswith(prefix + os.sep)
        or not os.path.isfile(real)
        or not os.access(real, os.X_OK)
    ):
        try:
            available = sorted(os.listdir(os.path.join(MCP_PREFIX, "bin")))[:20]
        except OSError:
            available = []
        hint = f" Installed bins: {', '.join(available)}." if available else ""
        raise crash(
            "LaunchError",
            f"The program {program!r} is not a bin installed in this service's image.{hint}",
        )
    return path


# --- one server session -----------------------------------------------------------------------


class Session:
    """The private directory, the rendered env and config file, the server process and its
    handshake. ``with`` kills the server's process group and removes the directory."""

    def __init__(self, launch: dict, context: Context) -> None:
        self.launch = launch
        self.context = context
        self.private: str | None = None
        self.client: mcp.McpProcess | None = None
        self.started = time.monotonic()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc_info) -> None:
        if self.client is not None:
            self.client.close()
        if self.private is not None:
            shutil.rmtree(self.private, ignore_errors=True)

    def _config_file(self, values: dict[str, str]) -> str | None:
        config = self.launch.get("config_file")
        if not isinstance(config, dict):
            return None
        filename = config.get("filename", "config")
        if not isinstance(filename, str) or not _FILENAME_RE.fullmatch(filename):
            raise crash("LaunchError", "the launch spec's config file name is not a plain name")
        template = config.get("template")
        if not isinstance(template, str):
            raise crash("LaunchError", "the launch spec's config file has no template")
        text = render.render(template, values)
        assert self.private is not None
        path = os.path.join(self.private, filename)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def _environment(self, values: dict[str, str], config_path: str | None) -> dict[str, str]:
        assert self.private is not None
        env = {
            "PATH": f"{MCP_PREFIX}/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": self.private,
            "TMPDIR": self.private,
        }
        for key, value in os.environ.items():
            if key in _PASS_THROUGH or key.startswith(_PASS_THROUGH_PREFIXES):
                env[key] = value  # what the runner's proxychains set up for this call
        for name, template in self.launch["env"].items():
            env[name] = render.render(template, values, config_path)
        config = self.launch.get("config_file")
        if isinstance(config, dict) and isinstance(config.get("path_in"), dict):
            variable = config["path_in"].get("env")
            if isinstance(variable, str) and config_path is not None:
                env[variable] = config_path
        for name, value in env.items():
            if "\x00" in value or "\x00" in name or "=" in name:
                raise tool_error(f"the environment variable {name[:40]!r} cannot be set")
        return env

    def start(self, deadline: float) -> None:
        self.started = time.monotonic()
        values = render.values_from_context(self.context)
        self.private = tempfile.mkdtemp(prefix="collhive-mcp-")
        os.chmod(self.private, 0o700)
        try:
            config_path = self._config_file(values)
            env = self._environment(values, config_path)
            for arg in self.launch["args"]:
                if any(n != render.CONFIG_FILE for n in render.placeholders(arg)):
                    raise crash(
                        "LaunchError",
                        "The launch spec puts a placeholder other than {{ config_file }} in "
                        "the command line: a credential there would be readable by every "
                        "process of the sandbox.",
                    )
            args = [render.render(a, values, config_path) for a in self.launch["args"]]
        except render.RenderError as exc:
            raise tool_error(f"This tool cannot run: {exc}.") from None
        argv = [resolve_program(self.launch["program"]), *args]
        self.client = mcp.McpProcess(
            argv,
            env,
            self.private,
            max_line=MAX_LINE_BYTES,
            max_total=MAX_TOTAL_BYTES,
            scrub=scrub_text,
        )
        try:
            self.client.start()
        except OSError as exc:
            raise crash(
                "LaunchError", f"The server could not be started ({type(exc).__name__})."
            ) from None
        self.client.handshake(deadline)
        TIMINGS["start_handshake_ms"] = _ms(self.started)


# --- tools/list ---------------------------------------------------------------------------------


def _annotation(annotations: object, key: str) -> bool:
    return isinstance(annotations, dict) and annotations.get(key) is True


def list_tools(client: mcp.McpProcess, deadline: float) -> list[dict]:
    """Every tool the server lists (all pages), in the shims' list-mode shape. Read-only /
    destructive come from the annotations; a tool with neither is a write and not
    destructive. The backend validates the result."""
    tools: list[dict] = []
    cursor: str | None = None
    for _page in range(MAX_LIST_PAGES):
        params = {"cursor": cursor} if cursor else None
        try:
            result = client.request("tools/list", params, deadline, mcp.ServerCallTimeout)
        except mcp.RpcError as exc:
            raise crash("ServerProtocolError", f"tools/list failed: {exc.message[:300]}") from None
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise crash("ServerProtocolError", "tools/list returned no tools list")
        for entry in result["tools"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise crash("ServerProtocolError", "tools/list returned a tool with no name")
            annotations = entry.get("annotations")
            description = entry.get("description")
            if not isinstance(description, str) or not description.strip():
                title = entry.get("title") or (
                    annotations.get("title") if isinstance(annotations, dict) else None
                )
                # The spec makes description optional: the title, else the name.
                description = title if isinstance(title, str) and title.strip() else entry["name"]
            schema = entry.get("inputSchema")
            read_only = _annotation(annotations, "readOnlyHint")
            tools.append(
                {
                    "name": entry["name"],
                    "description": description,
                    "input_schema": schema if isinstance(schema, dict) else {},
                    "read_only": read_only,
                    # destructiveHint means something only when readOnlyHint is false (spec).
                    "destructive": False
                    if read_only
                    else _annotation(annotations, "destructiveHint"),
                }
            )
            if len(tools) > MAX_LISTED_TOOLS:
                raise crash(
                    "ServerProtocolError", f"The server lists more than {MAX_LISTED_TOOLS} tools."
                )
        cursor = result.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            return tools
    raise crash("ServerProtocolError", f"tools/list has more than {MAX_LIST_PAGES} pages")


# --- tools/call ---------------------------------------------------------------------------------


def _extension(mime: object, fallback: str) -> str:
    if isinstance(mime, str):
        known = _EXTENSIONS.get(mime.lower())
        if known:
            return known
        guessed = mimetypes.guess_extension(mime.split(";")[0].strip().lower())
        if guessed:
            return guessed
    return fallback


def _safe_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")[:_MAX_RESOURCE_NAME]
    return cleaned or fallback


def _decode(data: object, what: str) -> bytes:
    if not isinstance(data, str):
        raise tool_error(f"The server returned {what} without data.")
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise tool_error(f"The server returned {what} that is not valid base64.") from None


def _send(context: Context, name: str, data: bytes, content_type: object) -> None:
    try:
        context.send_file(name, data, content_type if isinstance(content_type, str) else None)
    except ToolError as exc:
        raise tool_error(str(exc)) from None


def _texts_and_files(content: object, context: Context) -> list[str]:
    """The text of a result's content blocks; image, audio and embedded-resource blocks
    are handed to ``context.send_file`` (the limits apply, and break the whole call)."""
    texts: list[str] = []
    counts = {"image": 0, "audio": 0, "resource": 0}
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind in ("image", "audio"):
            counts[kind] += 1
            mime = block.get("mimeType")
            name = f"{kind}-{counts[kind]}{_extension(mime, '.bin')}"
            _send(context, name, _decode(block.get("data"), f"an {kind}"), mime)
        elif kind == "resource" and isinstance(block.get("resource"), dict):
            resource = block["resource"]
            counts["resource"] += 1
            mime = resource.get("mimeType")
            path = urllib.parse.unquote(urllib.parse.urlparse(str(resource.get("uri", ""))).path)
            base = os.path.basename(path.rstrip("/"))
            fallback = f"resource-{counts['resource']}{_extension(mime, '.bin')}"
            name = _safe_name(base, fallback) if base else fallback
            if isinstance(resource.get("blob"), str):
                data = _decode(resource["blob"], "a resource")
            elif isinstance(resource.get("text"), str):
                # Text is scrubbed like every other string; blob bytes are not (as documented).
                data = scrub_text(resource["text"]).encode("utf-8")
            else:
                continue
            _send(context, name, data, mime)
        elif kind == "resource_link" and isinstance(block.get("uri"), str):
            label = block.get("name") or block.get("title")
            shown = f"{label}: " if isinstance(label, str) and label else ""
            texts.append(f"[resource link: {shown}{block['uri']}]")
    return texts


def _same_json(text: str, value: object) -> bool:
    try:
        return json.loads(text) == value
    except (ValueError, RecursionError):
        return False


def map_call_result(result: object, context: Context) -> object:
    """The tool result the model reads. ``tool_error`` (``Failure``) for ``isError``."""
    if not isinstance(result, dict):
        raise crash("ServerProtocolError", "tools/call returned a result that is not an object")
    texts = _texts_and_files(result.get("content"), context)
    joined = "\n\n".join(texts) if texts else None
    if result.get("isError") is True:
        raise tool_error(joined or "The server reported an error without a message.")
    structured = result.get("structuredContent")
    if structured is not None:
        if joined is None or _same_json(joined, structured):
            return structured
        return {"structured": structured, "text": joined}
    return joined


# --- the two modes ------------------------------------------------------------------------------


def _placeholder_context(launch: dict) -> Context:
    """The context of an extraction: values that are plausible but not real."""
    secrets = {name: f"placeholder-secret-{name.lower()}" for name in render.secret_names(launch)}
    return Context.from_payload(
        {
            "call_id": "list",
            "user": {
                "id": "00000000-0000-0000-0000-000000000000",
                "email": "placeholder@example.invalid",
                "display_name": "Placeholder",
            },
            "credential": {"scheme": "basic", "value": "placeholder-user:placeholder-password"},
            "oauth_token": "placeholder-oauth-token",
            "secrets": secrets,
        },
        LogBuffer(),
    )


def _listing(tools: list[dict]) -> dict:
    return {"runtime": RUNTIME, "context_api": CONTEXT_API, "tools": tools}


def _do_list(launch: dict, context: Context) -> list[dict]:
    started = time.monotonic()
    with Session(launch, context) as session:
        session.start(started + START_TIMEOUT_SECONDS)
        assert session.client is not None
        return list_tools(session.client, time.monotonic() + LIST_TIMEOUT_SECONDS)


def _do_call(launch: dict, context: Context, payload: dict) -> dict:
    tool, args = payload.get("tool"), payload.get("args", {})
    if not isinstance(tool, str) or not isinstance(args, dict):
        raise tool_error("The payload needs a tool name and an object of arguments.")
    started = time.monotonic()
    with Session(launch, context) as session:
        session.start(started + START_TIMEOUT_SECONDS)
        assert session.client is not None
        called = time.monotonic()
        try:
            result = session.client.request(
                "tools/call",
                {"name": tool, "arguments": args},
                time.monotonic() + CALL_TIMEOUT_SECONDS,
                mcp.ServerCallTimeout,
            )
        except mcp.RpcError as exc:
            code = f" (code {exc.code})" if isinstance(exc.code, int) else ""
            raise tool_error(f"The server refused the call: {exc.message}{code}") from None
        finally:
            TIMINGS["call_ms"] = _ms(called)
        return {"ok": True, "result": map_call_result(result, context)}


# --- serve mode ---------------------------------------------------------------------------------

#: One request line (a 16 MiB file is 21 MiB of base64 in one JSON line, twice with headroom).
MAX_REQUEST_BYTES = 64 * 1024 * 1024


def _peak_kib(pid: int) -> int:
    """VmHWM (KiB) of a live process, or 0: the server is not waited for until the session
    ends, so ``ru_maxrss`` of the children says nothing yet."""
    try:
        with open(f"/proc/{pid}/status", encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


class Serving:
    """The state of one serve session: the server process, started by the first request."""

    def __init__(self, launch: dict) -> None:
        self.launch = launch
        self.session: Session | None = None
        self.values: dict[str, str] | None = None
        #: The server could not be started: nothing is left to serve with.
        self.fatal = False

    def close(self) -> None:
        if self.session is not None:
            self.session.__exit__(None, None, None)
            self.session = None


def _serve_request(serving: Serving, raw: bytes) -> tuple[bytes, bool]:
    """One request line -> (the document line, keep serving). Never raises."""
    logs = LogBuffer()
    limit = _run.DEFAULT_MAX_DOCUMENT_BYTES
    context: Context | None = None
    keep = True
    TIMINGS.clear()
    try:
        payload = json.loads(raw, parse_constant=_run._reject_constant)
        if not isinstance(payload, dict):
            raise ValueError("the payload must be an object")
        raw_context = payload.get("context")
        limits = payload.get("limits")
        context = Context.from_payload(
            raw_context if isinstance(raw_context, dict) else {},
            logs,
            payload.get("files"),
            limits,
        )
        wanted = limits.get("max_document_bytes") if isinstance(limits, dict) else None
        if isinstance(wanted, int) and not isinstance(wanted, bool) and wanted > 0:
            limit = wanted
        values = render.values_from_context(context)
        if serving.values is None:
            # The first request, whether or not it gets as far as starting the server: its
            # context is the session's, for good.
            set_secrets(
                sorted({*context.scrub_list(), *render.scrub_forms(values)}, key=len, reverse=True)
            )
            serving.values = values
        elif values != serving.values:
            keep = False
            raise crash(
                "SessionMismatch",
                "A request carries other values than the ones this session started with.",
            )
        if payload.get("mode") == "list":
            raise tool_error("A running session serves tool calls only.")
        document = _serve_call(serving, context, payload)
    except BaseException as exc:  # noqa: BLE001 - every failure is reported as JSON
        document = _classify(exc)
        # A tool error leaves the session open; a crash (the server exited, timed out or
        # broke the protocol, the request was not a document) ends it.
        keep = keep and not serving.fatal and document.get("kind") == "tool_error"
    if serving.session is not None and serving.session.client is not None:
        pid = serving.session.client.pid
        if pid is not None:
            TIMINGS["server_peak_rss_kib"] = _peak_kib(pid)
    TIMINGS["bridge_peak_rss_kib"] = _peak_kib(os.getpid())
    document["timings"] = dict(TIMINGS)
    try:
        sent = context.sent_files() if context is not None and document.get("ok") else None
    except BaseException:  # noqa: BLE001
        sent = None
    data, _ok = _run._finish(document, logs, limit, sent)
    return data, keep


def _serve_call(serving: Serving, context: Context, payload: dict) -> dict:
    tool, args = payload.get("tool"), payload.get("args", {})
    if not isinstance(tool, str) or not isinstance(args, dict):
        raise tool_error("The payload needs a tool name and an object of arguments.")
    if serving.session is None:
        started = time.monotonic()
        session = Session(serving.launch, context)
        serving.session = session  # closed by the caller even when the start fails
        try:
            session.start(started + START_TIMEOUT_SECONDS)
        except BaseException:
            serving.fatal = True
            raise
    session = serving.session
    assert session is not None and session.client is not None
    session.client.begin_request()
    called = time.monotonic()
    try:
        result = session.client.request(
            "tools/call",
            {"name": tool, "arguments": args},
            time.monotonic() + CALL_TIMEOUT_SECONDS,
            mcp.ServerCallTimeout,
        )
    except mcp.RpcError as exc:
        code = f" (code {exc.code})" if isinstance(exc.code, int) else ""
        raise tool_error(f"The server refused the call: {exc.message}{code}") from None
    finally:
        TIMINGS["call_ms"] = _ms(called)
    return {"ok": True, "result": map_call_result(result, context)}


def _read_request(stdin) -> bytes | None:
    """The next non-empty request line from stdin, None at EOF. A line over the bound
    raises ``Failure``."""
    while True:
        raw = stdin.readline(MAX_REQUEST_BYTES + 1)
        if not raw:
            return None
        if len(raw) > MAX_REQUEST_BYTES and not raw.endswith(b"\n"):
            raise crash("RequestTooLarge", "A request line is longer than the session reads.")
        if raw.strip():
            return raw


def serve(argv: list[str]) -> int:
    pid = os.getpid()
    real_stdout = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    stdin = sys.stdin.buffer
    sys.stdin = open(os.devnull)  # noqa: SIM115 - the server and the author's code get none
    serving: Serving | None = None
    try:
        if len(argv) != 3:
            raise SystemExit("usage: bridge.py serve <launch.json>")
        serving = Serving(load_launch(argv[2]))
        while True:
            raw = _read_request(stdin)
            if raw is None:
                break
            data, keep = _serve_request(serving, raw)
            _run._write(real_stdout, data)
            if not keep:
                break
    except BaseException as exc:  # noqa: BLE001 - a launch spec or a request that cannot be read
        if os.getpid() == pid:
            document = _classify(exc)
            document["timings"] = {}
            data, _ok = _run._finish(document, LogBuffer(), _run.DEFAULT_MAX_DOCUMENT_BYTES)
            try:
                _run._write(real_stdout, data)
            except OSError:
                pass
    finally:
        if serving is not None and os.getpid() == pid:
            serving.close()
    os._exit(0)


def _classify(exc: BaseException) -> dict:
    if isinstance(exc, Failure):
        return exc.document
    if isinstance(exc, mcp.McpFailure):
        return crash(exc.type_name, str(exc)).document
    return _run._crash(exc)


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "serve":
        return serve(argv)
    pid = os.getpid()
    real_stdout = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    logs = LogBuffer()
    limit = _run.DEFAULT_MAX_DOCUMENT_BYTES
    context: Context | None = None
    document: dict
    listing_only = False
    wants_listing = False
    try:
        if len(argv) != 3 or argv[1] not in ("run", "list"):
            raise SystemExit("usage: bridge.py (run|list) <launch.json>")
        mode, launch_path = argv[1], argv[2]
        launch = load_launch(launch_path)
        if mode == "list":
            listing_only = wants_listing = True
            context = _placeholder_context(launch)
            payload: dict = {}
        else:
            raw = sys.stdin.buffer.read()
            sys.stdin = open(os.devnull)  # noqa: SIM115 - the payload is consumed
            payload = json.loads(raw, parse_constant=_run._reject_constant)
            if not isinstance(payload, dict):
                raise ValueError("the payload must be an object")
            raw_context = payload.get("context")
            limits = payload.get("limits")
            context = Context.from_payload(
                raw_context if isinstance(raw_context, dict) else {},
                logs,
                payload.get("files"),
                limits,
            )
            wanted = limits.get("max_document_bytes") if isinstance(limits, dict) else None
            if isinstance(wanted, int) and not isinstance(wanted, bool) and wanted > 0:
                limit = wanted
            wants_listing = payload.get("mode") == "list"
        # The shim's own list (plain, URL-encoded, a basic credential's base64) plus every
        # encoded form of every value this bridge renders.
        set_secrets(
            sorted(
                {*context.scrub_list(), *render.scrub_forms(render.values_from_context(context))},
                key=len,
                reverse=True,
            )
        )
        if wants_listing:
            tools = _do_list(launch, context)
            document = {"ok": True, "result": _listing(tools)}
        else:
            document = _do_call(launch, context, payload)
    except BaseException as exc:  # noqa: BLE001 - every failure is reported as JSON
        document = _classify(exc)
    if os.getpid() != pid:  # a forked child that came back here
        os._exit(0)
    # The server has been waited for by now (the session closed): its peak memory is the
    # largest of the children, ours the bridge's own (KiB on Linux).
    TIMINGS["server_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    TIMINGS["bridge_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if not listing_only:
        document["timings"] = dict(TIMINGS)
    try:
        sent = context.sent_files() if context is not None and document.get("ok") else None
    except BaseException:  # noqa: BLE001
        sent = None
    if listing_only:
        data, ok = _list_document(document)
    else:
        data, ok = _run._finish(document, logs, limit, sent)
    for stream in (sys.stderr, sys.__stdout__, sys.__stderr__):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    _run._write(real_stdout, data)
    os._exit(0 if ok else 1)


def _list_document(document: dict) -> tuple[bytes, bool]:
    """The ``list`` mode's output: the listing itself, or ``{runtime, context_api, error}``."""
    if document.get("ok"):
        body = _run._scrub(document["result"])
        return _run._encode(body), True
    message = document.get("message") or "the tool listing failed"
    error = _run._clip(str(message), _run.MAX_MESSAGE_CHARS)
    return _run._encode({"runtime": RUNTIME, "context_api": CONTEXT_API, "error": error}), False


if __name__ == "__main__":
    sys.exit(main(sys.argv))
