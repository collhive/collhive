# Service runtime shims

CollHive-owned code that is copied into every *service* image
(`backend/environments/image.py::service_shim_lines`) and runs inside the
sandbox. It imports nothing from `backend`, and the backend never imports it.

- `python/collhive/` - `from collhive import tool, ToolError`; list mode is
  `python3 -m collhive._list <service.py>`.
- `node/collhive/` - `import { tool, ToolError } from "collhive"`; list mode is
  `node /opt/collhive/runtime/node/list.mjs <service.mjs>`.

List mode loads the author's file and prints one JSON document:
`{"runtime", "context_api": 2, "tools": [...]}` or `{"runtime", "context_api": 2, "error": "..."}`.
The author's own output is kept off the document: Python dup2s fd 1 onto stderr; Node (which cannot dup2) re-runs itself in a child whose fd 1 is the parent's stderr and whose fd 3 carries the report. The backend still reads only the LAST non-empty stdout line. The Python path entry is inserted at the front of `sys.path` (a `.pth` file), so an installed `collhive` package cannot shadow the shim.
Run mode (`python3 -I -m collhive._run <service.py>` / `node run.mjs <service.mjs>`) reads one JSON payload on stdin (`{tool, args, context, limits, files?}`; the credential travels there only), calls the tool in a private 0700 temp dir used as `HOME`/`TMPDIR`, and prints one document last: `{ok: true, result, logs}`, or `{ok: false, kind: "tool_error" | "credential_rejected" | "crash", ..., logs}`. Output is diverted exactly as in list mode. `tools.mjs` is shared by both Node modes. Exit code 0 for ok, 1 for any failure document.
The payload may carry `limits: {max_document_bytes, max_files, max_file_bytes, max_files_bytes}` (`max_document_bytes` default 900 KiB): a larger document becomes `{ok: false, kind: "result_too_large", bytes, limit, logs}` (logs dropped if even that is too big). The shim replaces the employee's secrets (credential value, basic password, OAuth token; 4+ characters) with `[redacted]` in every string of `result`, `message`, `type`, `traceback` and `logs`. The document is written by code the author's code can reach and can be forged, so the host must trust no field more than the author; a process whose last stdout line is not a parseable document (`os._exit`, a signal, a closed fd 3) is a crash whatever its exit code.
The shims only extract in list mode; the backend validates the result. Editing any file here
changes the image hash (`service_shim_digest`), so every service image rebuilds.

**`context.secrets` (a minor addition to `context` API v1, part of v2).** The service's own secrets, set by an admin on the service's page, arrive in the payload as `context.secrets` (`{NAME: value}`): a read-only mapping in Python (`context.secrets["API_KEY"]`, `.get("API_KEY")`; a missing name is a `KeyError` saying it is not set), a frozen object in Node (`context.secrets.API_KEY`; a missing name is `undefined`). They travel on stdin only, are scrubbed from every string of the document like the credential, and printing the object shows names only. List mode's tool entries carry the `line` the tool is defined on, and its error text names the line it refers to (`(line N)`), so the page can point at it; `line` is not stored with the tool.

**Author contract for `CredentialRejected`.** Raise it when the target system refuses the employee's credential, and where possible BEFORE any side effect: CollHive treats it as "the credential is stale" and never retries it with the same credential (a stale password must not lock an AD account). For an OAuth service CollHive refreshes the token and re-runs a tool classified read-only once - with the same `call_id` - but it never re-runs a mutating tool, because a rejection that comes after a side effect cannot be told from one that comes before. Within one answer (and one automation run) a later call to any tool of the service is refused before it reaches the target.

## Helper files

A service may carry text **helper files** next to its code (the definition's `helpers`, or the page's "Helper files" card), a module its source imports. They need `requires.context_api: 6`. Each file is written, with the entry file, into the sandbox's `/work` folder at its relative path, read-only (mode 0444, or 0555 when it is marked executable), at extraction and at every container start; they are versioned with the code.

- **Python:** the entry file's folder is added to the END of `sys.path`, so `import helper_module` and `from pkg import mod` find them, and a helper can never shadow the standard library or `collhive`. A folder needs no `__init__.py` (namespace packages).
- **Node.js:** import them relative to the entry file: `import { x } from "./helper.mjs"`. A helper written as CommonJS is loaded with `require("./helper.cjs")`.
- A helper is text only (UTF-8): at most 32 files, 256 KiB each, 1 MiB in all. A `stdio_mcp` service takes none.

## Secret inputs: a password the model never sees

A tool may take a **secret**: a password or a one-time code the employee types into a masked field, so the model never reads it. The model asks the employee (`ask_user` with a `secret` question naming your tool), gets a placeholder (`secret:N`), and passes exactly that as the input. CollHive swaps in the real value when it calls your tool, and replaces any exact copy of it in your tool's result with `[secret]`. The value lasts only for the turn it was asked in. It needs `requires.context_api: 7` (a service) or `requires.definition_schema: 6` (a workspace); an older CollHive says "needs a newer CollHive".

- **Declare it.** In a service, mark the parameter with the `Secret` type (Python) or `secret("description")` (Node):

  ```python
  from collhive import tool, Secret


  @tool
  def sign_in(context, username: str, password: Secret):
      """Sign in to the portal."""
      origin = context.secret_origin("password")  # the site it was asked for, or None
  ```

  ```js
  import { tool, secret } from "collhive";
  export const signIn = tool({
    description: "Sign in to the portal.",
    parameters: { username: "string", password: secret("The account password.") },
  }, (args, context) => { const origin = context.secretOrigin("password"); /* ... */ });
  ```

  In a workspace tool, put `"x-collhive-secret": true` on a string property of the tool's `input_schema`. A secret is a plain string (no `enum`, `pattern`, default or length rule the model could use to guess it), at most 2 per tool, and never a `{placeholder}` or a group's `when` in `argv_template`.
- **Read it.** A **service** gets the real value as the parameter. A **workspace tool** reads one JSON object from **stdin**, and nothing else carries it (not argv, not the environment, not a file):

  ```json
  {"collhive_stdin": 1, "inputs": {"password": {"value": "...", "origin": "https://example.com"}}}
  ```

  A tool that takes no secret gets empty stdin, as always.
- **Your tool, not CollHive, checks where the value is used.** CollHive passes the origin it was told and nothing more: a browser tool should compare the page's origin with it before typing, and type only into the field it was meant for. **Never echo the value.** The scrub replaces only exact copies; a base64, URL-encoded or line-split copy is not caught. The site the value is typed into sees it.
- **A workspace that takes secrets offers no model-written code.** Such a workspace keeps its `exec` tool off (turning it on is refused), has no `write_file`, and keeps no helpers, so nothing the assistant wrote runs beside a secret. `read_file`, `import_attachment` and the session tools stay; their output is scrubbed.

## Settings: values the admin sets in Studio

A service may declare **settings** in its definition (`settings:` in `definition.yaml`, up to 32, at most 16 of them secrets). They need `requires.context_api: 8` (an older CollHive says "needs a newer CollHive"). An admin sets them on the service's Settings tab; every call reads the **current** value, and an unset setting is its declared default.

```yaml
requires: {definition_schema: 1, context_api: 8}
settings:
  - {name: MAX_RESULTS, label: Maximum results, type: integer, default: 20, min: 1, max: 100}
  - {name: REGION, label: Region, type: text, default: "", required: true}
  - {name: API_KEY, label: API key, type: secret, required: true}
```

Types: `boolean`, `integer`, `number` (optional `min` / `max`), `choice` (`choices`, 2 to 20), `text` (`max_length` up to 1000), `list` of text (`max_items` up to 50, `max_length` up to 200) and `secret` (a value of up to 8 KiB, no default). `default` is required and must satisfy the limits, except for a secret. `required` exists only for a `text` (whose default is then empty) and a `secret`; a call is refused ("needs an administrator to set ... in Studio") while a required setting is not set.

In a tool, an ordinary setting is typed: `context.settings["MAX_RESULTS"]` is an `int` (a boolean a `bool`, a number a `float`, text and choices `str`, a list a `list[str]`; Node `context.settings.MAX_RESULTS`, with arrays frozen). A **secret** setting is read as `context.secrets["API_KEY"]`, like any service secret, and is scrubbed from the call's output; both arrive in the call's stdin payload, never in the environment. A stdio MCP service takes only secret settings. A daemon of the service gets the ordinary settings as `COLLHIVE_SETTING_<NAME>` environment variables when it starts (read when the container next starts) and never a secret setting. Settings are one value per service: not per employee and not per persona. A new version keeps the admin's values by name: a value that no longer fits goes back to the default, and a dropped setting is hidden until it returns.

**Size budget (workspaces and services alike).** A declaration is refused, on save and on import, when its ordinary settings could take more than **48 KiB** of a call's environment at their largest values; the message names the total and the limit. Each setting counts `COLLHIVE_SETTING_<NAME>=value` at the most its type accepts: a boolean 5 bytes, an `integer` 20 (a signed 64-bit whole number, also the bound of `min`, `max` and the value), a `number` 32, a `choice` its longest choice in UTF-8, a `text` 4 bytes for each of `max_length` characters, and a `list` a JSON array of `max_items` items of up to 4 bytes for each of `max_length` characters. So two lists left at the default limits (50 items of 200 characters, about 40 KB each), or 13 texts left at the default `max_length` of 1000, are over it: set the real `max_length` / `max_items` you need. A list item holds no control character. Secret settings are not in the environment; they travel in the stdin document, and the size of a secret is checked when an admin sets it (the document with the other secrets, JSON-escaped, must stay under 240 KiB).

## `context` API reference (v2)

> The Studio Assistant writes services from a restatement of this table and of the launch spec's placeholders (`_CODE_RULES` and `_STDIO_RULES` in `backend/admin_agent/tools/services_write.py`). `backend/tests/unit/test_assistant_service_authoring_prompt.py` reads this file and fails when a `context.*` member or a placeholder is added here that those texts do not name - update them in the same change.

Python (`context`) and Node (`context`, camelCase). Version 1 is the tools, `context`, credentials, secrets and files. **Version 2** adds the persistent data folder (`COLLHIVE_DATA_DIR`, the definition's `storage` block) and the `forget_user` hook. **Version 3** adds [daemons](#daemons) (the definition's `daemons` block); it changes nothing the code sees through `context`, because daemons are run by the sandbox runner from outside, so the shims keep reporting `context_api: 2` and the extraction still accepts a listing of 1 from an image built before the upgrade. **Version 4** adds the [live view](#live-view) (the definition's `stream` block), see below; it changes nothing the code sees through `context` by itself. **Version 5** adds the read-only `context.streaming` (see "Live view"). **Version 6** adds [helper files](#helper-files). **Version 7** adds [secret inputs](#secret-inputs-a-password-the-model-never-sees). **Version 8** adds [settings](#settings-values-the-admin-sets-in-studio) (`context.settings`). A definition that uses a feature older CollHives cannot handle must raise `requires.context_api` (a service) or `definition_schema`, so that an older CollHive says "needs a newer CollHive" instead of failing on an unknown field; a service definition with a `storage` block that requires less than 2 is refused at import. A service that uses none of the v2 additions is unchanged.

| Python | Node | What |
|---|---|---|
| `context.call_id` | `context.callId` | This call's id. |
| `context.user` (`.id`, `.email`, `.display_name`) | `context.user` (`.id`, `.email`, `.displayName`) | The employee. |
| `context.credential` (`.scheme`, `.value`, `.basic()`) | `context.credential` (`.scheme`, `.value`, `.headerName`, `.basic()`) | The employee's own static credential, or `None`/`null`. |
| `context.oauth_token` | `context.oauthToken` | The employee's OAuth access token, or `None`/`null`. |
| `context.secrets` | `context.secrets` | The service's own secrets (read-only; a missing name is a `KeyError` / `undefined`). |
| `context.settings` | `context.settings` | The service's settings (context API 8), typed as declared (read-only; a missing name is a `KeyError` / `undefined`). See "Settings". |
| `context.log(message)` | `context.log(message)` | A line for the administrators. |
| `context.read_file(ref) -> bytes` | `context.readFile(ref) -> Buffer` | The bytes of a file passed to this call. |
| `context.file_info(ref) -> {"name", "content_type", "size"}` | `context.fileInfo(ref) -> {name, contentType, size}` | Name, media type and size of that file. |
| `context.send_file(name, data, content_type=None)` | `context.sendFile(name, data, contentType?)` | Send the employee a file with the answer. |
| `context.stream_frame(data)` | `context.streamFrame(data)` | Show the employee a live view while the call runs: one JPEG (`bytes` / `Buffer`). Context API 4; see "Live view". |
| `context.stream_text(text)` | `context.streamText(text)` | A one-line status next to the live view (cut at 300 characters). |
| `context.streaming` | `context.streaming` | `True`/`true` when this call has a live-view channel, `False`/`false` otherwise. Introduced in context API 5; see "Live view". |
| `collhive.Attachment` (an annotation) | `attachment(description?)` | Marks a string parameter as a file. |

### Files (the file bridge)

A tool reads and sends files of the **conversation** with no callback to CollHive: everything it may read travels in on stdin, everything it sent travels out in its result document.

**Reading.** The files a tool can name are the ones the turn lists with its message: this turn's uploads and, because the persona attaches a service (or an environment), the newest earlier attachments of the conversation (the employee's uploads and files delivered earlier, by any tool); a persona with neither never sees an earlier file. The model fills a string parameter with an `<attachment:N>` token (the one listed with the message). CollHive checks the token against the conversation's own attachments (owner- and conversation-scoped, like an environment's `import_attachment`) before the call is dispatched, and **leaves the argument as the token**: your tool receives the string `"<attachment:0>"`, never the file. Pass it to `context.read_file(ref)`:

```python
from collhive import tool, Attachment


@tool
def upload(context, file: Attachment, folder: str):
    """Upload a file to a folder.

    Args:
        file: The file to upload.
        folder: Where to put it.
    """
    data = context.read_file(file)  # bytes
    name = context.file_info(file)["name"]
    ...
```

```js
import { tool, attachment } from "collhive";
export const upload = tool(
  { description: "Upload a file to a folder.",
    parameters: { file: attachment("The file to upload."), folder: { type: "string" } } },
  async (context, { file, folder }) => {
    const data = context.readFile(file);     // Buffer
    ...
  });
```

`read_file` / `readFile` reads only a file passed to **this call** in a tool argument that is exactly a token. Any other `ref` raises a `ToolError` (the model reads it): `read_file: '<ref>' is not a file passed to this call. Give the tool an argument that is an <attachment:N> token of a file in the conversation, and pass that argument to it.` An unknown token, or one of another employee's or conversation's files, is refused by CollHive before your code runs. An automation run has no conversation and so no files. It needs no running environment.

`Attachment` / `attachment()` is optional help: the parameter is a string whose description tells the model to pass an `<attachment:N>` token, and it is listed with `"x-collhive-attachment": true` (hidden from the model, used by the admin's Try it to show a file input). Tokens are resolved whether or not the marker is set. It only applies to a `str` parameter (`Attachment | None` for an optional one; in Node `{ ...attachment(), optional: true }`).

**Sending.** `send_file(name, data, content_type=None)`: `data` is `bytes` (also `bytearray` / `memoryview`; Node: `Buffer` / `Uint8Array`), not a string. The file reaches the employee as a chat attachment of the answer (stored like any file a tool delivers, shown as a file card; in an automation it goes on the run's log and chat delivery), only if the call **succeeds**: a call that raises `ToolError` / `CredentialRejected` or crashes sends nothing. CollHive names the file (a path or odd characters in `name` are removed) and takes its media type from the file's **bytes**; `content_type` only lets a plain-text file be called CSV, Markdown and a few other passive text types. The tool's result the model reads then also lists the files delivered (name, size, type, never the bytes).

Limits (CollHive's, in `backend/constants.py`; the shim also checks them while `send_file` runs and raises a `ToolError` naming the file): **sending**: at most `SERVICE_CALL_FILES_MAX_COUNT` (10) files per call; **reading** has no file-count limit but is bounded by the byte limits; in each direction each file is at most 16 MiB and 16 MiB in all (`SERVICE_CALL_FILES_MAX_BYTES`) per call; and what is left of the answer's budget (10 files, 64 MiB in all). A file over a limit makes the call fail with a message naming the file, and **nothing is delivered**. A file over the 16 MiB read limit is refused before the call runs.

**Document shape.** On stdin: `{"tool", "args", "context", "limits", "files": {"<attachment:0>": {"name", "content_type", "size", "data": <base64>}}}` (`files` only when an argument names one). On stdout, an ok document: `{"ok": true, "result": ..., "logs": [...], "files": [{"name", "content_type"?, "data": <base64>}]}` (`files` only when the tool sent any). The files are not part of the `max_document_bytes` result limit and are dropped from a `result_too_large` or failure document. The runner's request-body limit for a call is raised by the files' allowance (`SERVICE_CALL_FILES_WIRE_BYTES`), and a call's output cap is its own `SERVICE_CALL_OUTPUT_MAX_BYTES` (the result document, that allowance and stderr room, independent of the environment exec cap), so a file is never cut off.

**What is and is not scrubbed.** The employee's secrets are scrubbed from every text of the document (`result`, `message`, logs, ...) but **not from file bytes**: CollHive does not look inside a file. Do not write a credential into a file you send. File bytes are never in a log, trace, audit row, the DEBUG stream or the Studio Assistant: CollHive records names, sizes and types only (and `context.log` lines are never stored).

**Writing a file somewhere else** (an upload to a share, an email attachment) is a write: a tool not marked `read_only` asks the employee first (Approve / Decline card), and the card shows the token the model passed, never the file.

## Persistent data folder

A service may ask for a folder that **outlives its containers**. It is off unless the definition (or the admin, on the service's page or through the Assistant) turns it on:

```yaml
storage:
  enabled: true
  size_mb: 512        # 16 to 10240, default 512
```

When it is on, the code finds the folder at the path in the `COLLHIVE_DATA_DIR` environment variable (always `/data`; read the variable, do not hard-code the path), in every call and kept process:

```python
import os, pathlib

folder = pathlib.Path(os.environ["COLLHIVE_DATA_DIR"]) / context.user.id
folder.mkdir(exist_ok=True)
```

```js
const folder = `${process.env.COLLHIVE_DATA_DIR}/${context.user.id}`;
```

What to know:

- **One folder per service, shared by every employee's calls** and by every published version. CollHive does not separate employees in it: keeping each employee's files apart (for example one subfolder per `context.user.id`) is the code's job.
- **Files are shared between calls through a group.** Each call runs as its own user id, so the folder is owned by a fixed group and calls run with that group and a umask of `007`: what one call writes, the next call can read and rewrite. Do not `chmod` a file to `600` or `700`, or the next call cannot open it. Nothing outside the folder is shared.
- **It survives** the container being removed, the idle clean-up, a runner restart, the host rebooting and a new published version. **It is removed only with the service** (deleting the service removes it from its runner). Turning the setting off does not delete the data.
- The folder lives on the host's disk of the runner that runs the service; encryption at rest is that disk's job, and CollHive does not back it up. The folder's contents are never read by CollHive. A service that holds data cannot be moved to another runner: an admin deletes its stored data first (the data is not copied).
- **`size_mb` is a limit CollHive measures and enforces.** The runner measures the folder about once a minute. When it holds more than `size_mb`, the folder becomes **read-only**: the service's next calls still run and can read everything, but a write to the folder fails with the operating system's "read-only file system" error (`EROFS`, `OSError: [Errno 30]` in Python, `EROFS` in Node), which is the service's own error to handle. While the folder is read-only the environment variable `COLLHIVE_DATA_READONLY` is `1` in every call and kept process (it is not set otherwise), so the code can say so instead of failing:

  ```python
  if os.environ.get("COLLHIVE_DATA_READONLY") == "1":
      return {"error": "the storage is full: ask an admin to raise its size or delete data"}
  ```

  The change takes effect on the next call after the measurement: a running container cannot change how its folder is mounted, so CollHive stops it and the next call starts one with the folder read-only (a call in flight at that moment is lost). The folder is writable again, the same way, once it is under the limit: the admin raises `size_mb`, or deletes the stored data. Data the service itself deleted before the lock stays deleted; a read-only folder cannot be cleaned by the service.
- The mount cannot be `noexec`: a file written there can be executed by the service's own code, as in its `/tmp`.

### Forgetting a deleted employee: the `forget_user` hook

CollHive cannot look inside the folder, so it cannot remove a deleted employee's data itself. A service with a data folder may declare **one function** that CollHive calls when an employee is deleted, so the service can erase that employee's data:

```python
from collhive import forget_user


@forget_user
def forget(context, user_id: str) -> None:
    shutil.rmtree(pathlib.Path(os.environ["COLLHIVE_DATA_DIR"]) / user_id, ignore_errors=True)
```

```js
import { forgetUser } from "collhive";

export const forget = forgetUser(async (context, userId) => {
  await fs.rm(`${process.env.COLLHIVE_DATA_DIR}/${userId}`, { recursive: true, force: true });
});
```

- **Signature.** Python: `def forget(context, user_id: str) -> None` (sync or `async`; the parameters must be named `context` and `user_id`). Node: `forgetUser(async (context, userId) => { ... })`, exported like a tool. The return value is ignored.
- **At most one per service.** A second one is a definition error of the version (the listing fails, as for any other mistake in the source). A function cannot be both a tool and the hook.
- **It is not a tool.** The model never sees it, no persona can call it, and an employee cannot trigger it. Only CollHive calls it, and only for an employee who was deleted.
- **When it runs.** In the same moment the employee is deleted, CollHive records one job for every service whose **published** version declares the hook (the job waits while storage is turned off). A background worker then runs the job in the service's own sandbox, on its runner, as for any call (same limits, same group for the data folder). A version that is only a draft is not asked; a service without a published version with the hook, and every service that runs an existing stdio MCP server (it has no CollHive SDK), is never called. The admin's Storage card says so: "This service does not delete a removed employee's data". Jobs recorded for a version that later lost the hook wait until a version with it is published, and the card says how many.
- **What it gets.** `user_id` is the deleted employee's id, the same string `context.user.id` carried in their calls. `context.user` has **only** `id` (no email, no name), and there is no `context.credential` and no `context.oauth_token`: the employee is gone. `context.secrets` (the service's own) and `COLLHIVE_DATA_DIR` are there as in any call. `context.read_file` and `context.send_file` have nothing to work with.
- **Retries.** A call that raises (a `ToolError` or any exception), crashes, times out (5 minutes, not the service's own call timeout), or cannot be run now (the runner is down) is tried again later: after 1 minute, then 2, 4, 8 ... up to once an hour, **for ever**: the data must go eventually. The admin sees how many are failing, with the last error, on the Storage card. The job ends the first time the function returns.
- **Make it idempotent.** It may run more than once for one employee (a retry after a call that did the work but was cut off, or an employee whose data is already gone): a missing folder or record is not an error. It must delete **every** record of that user (files, rows, caches, the user's name inside shared files), not only the obvious folder.
- **A full folder.** The folder of a service that is full is read-only for its calls (above), but a hook call gets it **writable**: deleting data is how a full folder gets room again. CollHive runs the hook in a short-lived sandbox of its own, removed right after the call, so the service's running containers (and any call in flight in them) are never touched; the folder is locked again for tool calls as above.
- **Turning storage off** keeps the pending jobs (and the data); they run once storage is on again, and an employee deleted meanwhile still gets a job. A job also waits, failing and retrying, if the service was moved to another runner than the one holding its folder. **Deleting the service**, or an admin deleting its stored data, removes them.
- Each success writes one audit row (`service_user_data_forgotten`: the service and the employee's id), so the erasure can be shown.

## Network

A service has network access only when its definition lists hosts; every connection then goes through CollHive's egress proxy and that allowlist, and the sandbox has no DNS of its own. Calls and daemons run under `proxychains4`, which hooks the C library's resolver and `connect`, so most clients need nothing.

**Proxy variables (`context` API 3).** A service of context API 3 with network access also gets `HTTPS_PROXY` and `https_proxy` (`http://<proxy address>:<port>`), and `NO_PROXY` / `no_proxy` = `localhost,127.0.0.1,::1,127.0.0.0/8`, in every call and every daemon. **Never `HTTP_PROXY`:** plain `http://` stays on proxychains, which tunnels it unchanged (a plain-HTTP request sent through the proxy would lose `Upgrade` and keep-alive, which breaks WebSockets and NTLM). A service of an older context API, and a service with no network access, gets none of these. CollHive treats a service as context API 3 when the revision it runs declares daemons or build-time files (the stored revision does not keep the `requires.context_api` it was imported with). The runner sets the variables last, so a daemon's `env` cannot replace them. The proxy enforces the same allowlist for a client that connects to it directly (`CONNECT host:port`) as for one under `proxychains4`.

A client with its **own resolver** (libcurl built with c-ares, as in `curl_cffi`; Go programs; anything that does not use the C library's `getaddrinfo`) bypasses the proxychains hook and fails with "could not resolve host". For https such a client must use `HTTPS_PROXY`: most HTTP libraries read it by default, otherwise pass `os.environ["HTTPS_PROXY"]` as the proxy explicitly. Loopback (a call reaching a daemon on `127.0.0.1`) is listed in `NO_PROXY` and never goes through the proxy; `urllib` ignores the CIDR entry but honours the literal ones.

**A stdio MCP service does not get the proxy variables** (`mcp/bridge.py` starts the MCP server with a minimal environment that passes through only the proxychains variables); its server's traffic goes through proxychains alone. Passing them through is a follow-up (it changes the shim, so every service image would rebuild).

## Daemons

A service may keep **long-running processes** up in its container beside the calls: a search engine, a headless browser, a local database or cache. The tool code then talks to them on `127.0.0.1`. They need `requires.context_api: 3` in the definition (an older CollHive says "needs a newer CollHive" instead of failing on the unknown block) and are off unless the definition declares them (up to 4 per service):

```yaml
requires:
  context_api: 3
daemons:
  - name: searxng            # lower-case letters, digits and "-", at most 32 characters, unique
    command: ["/usr/local/searxng/run.sh"]   # an argv list, not a shell line
    ready:                    # optional; without it the daemon counts as ready once started
      port: 8888              # a port on 127.0.0.1 that must accept a connection ...
      # command: ["/srv/check.sh"]   # ... or a command that must exit 0 (exactly one of the two)
      timeout_seconds: 30     # 1 to 600, default 60: how long a call waits for it
    restart: on_failure       # on_failure (default) or never
    memory_mib: 256           # 16 to 8192, default 256: added on top of the container's memory
    max_processes: 64         # 1 to 1024, default 64: added on top of the container's limit
    env:                      # optional plain environment variables (up to 32)
      SEARXNG_SETTINGS_PATH: /etc/searxng/settings.yml
```

The daemon's files come from the service's image (the definition's `packages`, its [build-time files](#build-time-files) and the base image); a daemon cannot be started from the tool code.

- **Reaching it.** The daemon and the calls share the container's network namespace, so a daemon that listens on `127.0.0.1:8888` is reached at `http://127.0.0.1:8888` from a tool. Listen on the loopback only. Loopback traffic never goes through the egress proxy; everything else from a daemon goes through the same allowlist as a call (a service with no network access cannot reach out from a daemon either).
- **Daemons ride with the version.** Like the code and the packages, the daemons are saved into the draft and **run once that version is published**; a rollback brings the older version's back. A draft that differs only in its daemons is a new version.
- **Shared by every employee.** There is one of each daemon per container, whoever calls: it serves every employee's calls and runs with no employee's credential or identity. Never keep one employee's data in a daemon's memory or files where another employee's call could read it.
- **No employee data outside `/data`.** Keep what a daemon stores in the [data folder](#persistent-data-folder) (`COLLHIVE_DATA_DIR`, if the service has one) and key it by `context.user.id`. The `forget_user` hook runs in its own short-lived sandbox **without any daemon**, so it can only erase what is in `/data`: anything a daemon keeps elsewhere (its own memory, `/tmp`, a database inside the container) is not reachable by the hook and is not erased when an employee is deleted.
- **No secrets in `command` or `env`.** A process's argv is readable by every process in the container, its environment by anything running as the daemon's own user (the service's code can reach it), and the definition (with its `command` and `env`) is exported and shown to admins, so no secret belongs in either. Read a secret from the call (`context.secrets`) and pass it to the daemon in each request, never put it in the daemon's definition.
- **Ready checks.** The first call into a container waits until every daemon with a `ready` check is ready, for at most that daemon's `timeout_seconds` and never longer than the call's own timeout; a daemon that is not ready in time fails the call with the daemon's name, its state and the end of its output. A port check passes when a socket of the daemon's own user listens on that port (another process on the same port does not count). A command check runs as the daemon's user and passes on exit code 0. A daemon without a check is ready once started, and a call does not wait for it.
- **Restarts.** With `restart: on_failure` a daemon that exits is started again in place after 1 s, 2 s, 4 s ... up to 60 s; the count of failures in a row resets after a run that stays up for 60 s. After 5 failures in a row it is **out of restarts** (`exhausted`). `restart: never` runs it once. A call that finds an exhausted daemon makes CollHive replace the container once (so the next call starts a fresh one); if the daemon runs out of restarts again in the fresh container, it is **failed**: calls then run **without** it (a tool that needs it must handle that) until 30 minutes pass, a new version is published, or an admin presses **Restart daemons** on the service's Status tab. The Status tab shows each daemon's state, restart count, last exit code, the end of its log and when a failed daemon will be tried again.
- **Limits.** Each daemon runs as its own user (never one a call uses) with its own `max_processes` (a limit on processes and threads of that user, host-wide) and `memory_mib`. The memory limit is a limit on the daemon's **data segment per process** (`RLIMIT_DATA`: the process's heap and other private writable memory), **not** on the whole daemon: a daemon with several processes can use that much in each, and the container as a whole is capped by its memory (the service's memory plus every daemon's `memory_mib`, which the runner checks fits). A runtime that reserves memory up front must be told to stay inside it: for **Java** set `-Xmx` (and `-XX:MaxMetaspaceSize`) below `memory_mib`, because the JVM sizes its default heap from the machine, not from this limit, and is killed (or fails to start) when it goes over. The same goes for Node (`--max-old-space-size`) and similar.
- **Logs.** A daemon's stdout and stderr are kept (the last 64 KiB, in the runner's memory only, so a restart of the runner or the container forgets them) and shown to admins on the Status tab, scrubbed of the service's secrets, and the end of them goes into the error of a call that failed because of the daemon. They are never shown to employees. Log what an administrator needs to diagnose a start. Never log credentials, tokens or employees' queries or data: only the service's own secrets are scrubbed, and the log is shown to every admin and to the Studio Assistant (as untrusted text).
- **What a daemon cannot do.** It has no `context`, no credential and no way to call a tool; it runs in the container's filesystem like a call (the data folder, if any, is mounted at `/data`, writable unless full), and it ends with the container (SIGTERM, 3 s, then SIGKILL). A container idles out like any other and starts again, daemons included, on the next call.

## Live view

A tool may show the employee a live view of what it does while it runs (JPEG pictures and text status lines). It is off unless the definition names the tool (`stream.tools`) or an admin switches it on for the tool on the service's page, and it needs `requires.context_api: 4` (an older CollHive says "needs a newer CollHive"; a definition with a `stream` block that requires less is refused at import):

```yaml
requires:
  context_api: 4
stream:
  tools: [browse]            # names of tools the code defines; a name the code does not define fails the build
  kinds: [video, text]       # closed set, default both, at least one
  max_fps: 10                # 1 to 30, default 10
  max_frame_bytes: 524288    # 16384 to 2097152, default 524288
  daemon_safe: false         # see below
```

- **Sending a picture or a status line.** Inside a tool that streams, call `context.stream_frame(jpeg_bytes)` (Node `context.streamFrame(buffer)`) for a picture and `context.stream_text("Opening the page")` (`streamText`) for a one-line status (cut at 300 characters, control characters become spaces). A frame must be a JPEG (its first bytes are checked). The shims report `context_api: 8`.

- **Knowing whether this call may stream.** `context.streaming` (Python and Node, introduced in context API 5) is `True` when this call has a live-view channel, that is, whenever the tool may stream, **even when nobody is watching** (a Try it, an automation run or an unwatched chat call all read `True`). It is `False` when the tool has no live view, the admin switched it off, or the channel could not start. It is set before your tool runs, is the same for the whole call and is read-only (assigning to it raises in Python and in strict-mode Node). Check it before work that exists only for the live view (taking screenshots, encoding frames); when it is false, `stream_frame` and `stream_text` would do nothing anyway. A stdio MCP service has no `context`. Code that reads the flag directly (`context.streaming` in Python and Node) must declare `context_api: 5`, so an older CollHive says "needs a newer CollHive" instead of failing with a missing attribute. Code that falls back when the flag is missing (Python `getattr(context, "streaming", None)`, Node `context.streaming ?? true` or `'streaming' in context`) may keep its older `context_api` and still imports on an older CollHive; there it should assume the call may stream, since `stream_frame` and `stream_text` do nothing when nothing streams. An export declares `context_api: 5` whenever the code mentions `.streaming`, comments included; that over-declares for code with a fallback, and is harmless.

  ```python
  @tool
  def browse(context, url: str):
      """Open a page."""
      page = open_page(url)  # your own code
      context.stream_text(f"Loaded {url}")
      context.stream_frame(page.screenshot_jpeg())
      return page.title
  ```

- **Best effort, and never a failure.** Neither method ever raises into your tool or fails the call. A status line is scrubbed of the call's secrets, credential and OAuth token like a log line (`[redacted]`), before it is cut. When the runner is behind (a slow viewer path, or the whole runner busy), what the tool writes is dropped at the source, never waited for: your code is not slowed. Status lines are dropped then; frames are not all kept either (a few in the channel wait their turn, the rest between are replaced) but **the newest frame is never lost**: a frame the full channel cannot take waits in a one-frame "latest" slot that a newer frame replaces (several threads calling `stream_frame` count as several writers: no order is kept between their frames), and the runner reads it after the others and at the end of the call, so the picture kept on the answer is the last one you sent (within the rate and size limits below). A frame is dropped, silently apart from one line in the call's `logs` the first time, when it is over the tool's rate (`max_fps`) or size (`max_frame_bytes`), of a kind the tool may not send (`kinds`), not a JPEG, or sent when the call may not stream at all (the tool has no live view, the admin switched it off, or the channel could not start): then both methods do nothing, so the same code runs everywhere. Send at most about `max_fps` frames a second; the newest frame replaces the last. Sending is not free: do it between your own steps, not in a tight loop.
- **The last frame is kept.** The final frame stays with the answer as an attachment, and a few seconds of it may be seen by the employee while the call runs: **never stream a secret**, a password field, a token, or another person's data. `context.secrets`, the credential and the OAuth token are scrubbed from your `logs` and result, **not from a picture**.
- **Over a daemon, a kept process or a shell command.** A daemon has no `context` and cannot stream. A tool of a service that keeps a process per employee (`per_user`) streams per request: what it writes between requests is dropped. A shell tool of an environment streams with the `collhive-stream` command (`collhive-stream frame FILE.jpg`, `text LINE`, `frames` on stdin; ARCHITECTURE.md, "The live view channel"). `frames` makes one file per whole JPEG (it reads the pipe until a frame's end marker), so a frame that arrives in several reads counts once, and its newest frame is kept in the latest slot like a shim's; a frame over 448 KiB is cut into pieces and, while the channel is full, may be lost whole. An environment's commands share one sandbox user, so any process in the sandbox can write into a running streaming tool's view; a service call's view is private to its own uid.
- **Daemons.** A daemon is shared by every employee's calls, so a service with `daemons` may stream only when the definition states `stream.daemon_safe: true` (or the admin confirms it on the service page): the statement that nothing a daemon draws or produces is shown. An export writes the settings in force, and declares `context_api: 4` when any tool streams, and 5 when the code reads `.streaming`.
- **Not for the model.** The model is never told a tool has a live view, and its tool list is unchanged.

## Build-time files

`apt`, `pip` and `npm` cannot provide everything (a source archive that is not on PyPI, a model, a dataset). A `python` or `node` service definition may list **pinned build-time files**, the same field a workspace has:

```yaml
requires: {definition_schema: 1, context_api: 3}
files:
  - url: https://example.com/searxng-1.0.tar.gz
    sha256: <64 lower-case hex characters>
    path: /opt/searxng
    unpack: true
    strip_components: 1
```

- **Fields.** `url`: public `https://`, no credentials in it. `sha256`: **required**, 64 lower-case hex characters; the file is pinned by its content and a mismatch fails the build. `path`: absolute, under `/opt/` or `/usr/local/share/`, never under `/opt/collhive/` (which belongs to CollHive). `unpack` (default false): extract an archive (`.zip`, `.tar`, `.tar.gz`/`.tgz`, `.tar.xz`/`.txz`, `.tar.bz2`, by the URL's suffix) into the folder `path`, by CollHive's own code; without it the file is placed at `path`. `strip_components` (0 to 3, only with `unpack`) drops that many leading folders from every member.
- **Limits and rules.** At most 32 files; no two share a path, a URL or a sha256. Entries are applied in order: a later one may sit inside an earlier archive's folder but never replaces anything already there. The rules and refusal codes (`file_url_invalid`, `file_sha256_invalid`, `file_path_invalid`, `file_unpack_invalid`, `file_strip_invalid`, ...) are the workspaces'.
- **Nothing runs at build time.** The files are fetched and checked in a separate first build stage, then copied into the image **after** the shim and every package step, so no step runs after them. Make the code call the program by its absolute path (a definition cannot set `PATH`).
- **Version.** A definition with `files` needs `requires.context_api: 3`; an import declaring less is refused, and an export declares 3 when the exported version has files. The key is omitted from an export when there are none.
- **Not for `stdio_mcp`.** Such a service's image is its one package (`files_need_code_service`).
- **Image hash.** The files join the service's image hash only when present; a service without files keeps its hash, so none is rebuilt by this.

## `mcp/` - the bridge to an existing stdio MCP server

A service with `runtime: stdio_mcp` has no code of its own: its source is a **launch spec** that names an existing stdio MCP server, and CollHive's bridge (`mcp/bridge.py`, run by CollHive's own Python) starts that server as a child, inside the service sandbox, **once per call**. Nothing is kept between calls. Only `tools/list` and `tools/call` are used.

**The launch spec** (the service's versioned source; stored in a canonical form, so comments do not survive):

```yaml
package: "@scope/name@1.2.3"            # or "name==1.2.3" (pip): ONE package, an exact version
command: ["server-bin", "--fixed", "arg"]   # a bin the package installs, then fixed arguments
env:
  GITHUB_TOKEN: "{{ credential.value }}"
config_file:                              # optional
  template: '{"token": "{{ credential.value }}"}'
  filename: server.json                   # optional, a plain file name (default "config")
  path_in: {env: CONFIG_PATH}             # or {arg_placeholder: true} and "{{ config_file }}" in command
```

- The package is installed into the image when it is built (npm: `npm install --global --prefix /opt/collhive/mcp`, scripts off unless the service allows them; pip: a venv at `/opt/collhive/mcp`, wheels only unless allowed, bytecode compiled). Never `npx`, `uvx` or `@latest` at call time. The build checks that the program is one of the package's own bins and records its path (`installed.mcp_bin`).
- No shell. The program is a plain bin name; a package runner, an interpreter or a shell is refused (`launch_command_runner`, `launch_command_shell`).
- **Placeholders** are a closed set: `{{ credential.value }}`, `{{ credential.username }}`, `{{ credential.password }}` (a basic credential), `{{ oauth_token }}`, `{{ secrets.NAME }}`, `{{ user.id }}`, `{{ user.email }}` and `{{ config_file }}`. They may appear in `env` values and the config template. In `command` only `{{ config_file }}` may appear: **a credential is never on the command line** (every process of the sandbox can read it).
- The server is started with a minimal environment (`PATH`, `HOME`, `TMPDIR` = a private 0700 directory removed afterwards, the rendered `env`, and the proxychains variables the runner sets for a service with a network allowlist, but not the proxy variables above). The config file is written 0600 in that directory.

**What the bridge does.**

- `bridge.py run /work/launch.json` reads the same stdin payload the shims read (`{tool, args, context, limits, files?}`; an optional `"mode": "list"` lists the tools with the call's real values, for "Read tools as me"), runs `initialize` (no client capabilities), `notifications/initialized` and one `tools/call`, and writes the shims' result document last. A JSON-RPC error or `isError: true` is a `tool_error` (the text content). `structuredContent` is the result (with the text beside it when the text is not just its JSON); text is the result otherwise; image, audio and embedded-resource content become files through `context.send_file` (the limits and all-or-nothing rule apply). A server crash, a start or call timeout, a line over the size bound and a malformed message are `crash` documents (`ServerExited`, `ServerStartTimeout`, `ServerCallTimeout`, `ServerOutputTooLarge`, `ServerProtocolError`). There is no `credential_rejected`: an MCP server's authentication failure is its own error text, a `tool_error`.
- A server-to-client request (sampling, elicitation, roots) is answered with a JSON-RPC "method not found" error (`ping` gets its empty result); notifications and lines that are not JSON are ignored; resources and prompts are never requested.
- Every value it rendered (the credential, a basic password, the OAuth token, the service's secrets) and each of its URL-encoded, JSON-escaped and base64 forms (standard and URL-safe, padded or not) is scrubbed out of every string of the document, so a server that echoes its credential in an error or a log is redacted. The text of an embedded text resource is scrubbed before it becomes a file; blob bytes are not (as for the shims).
- The bridge itself refuses any placeholder in the arguments other than `{{ config_file }}` (`LaunchError`), whatever the backend validated.
- The server's whole process group is killed when the call ends.
- The document carries `timings` (`start_handshake_ms`, `call_ms`, `server_peak_rss_kib`, `bridge_peak_rss_kib`); the backend keeps them in the call's admin trace part only.
- `bridge.py list /work/launch.json` takes no stdin: it renders the templates with **placeholder** values and prints `{runtime: "stdio_mcp", context_api: 2, tools: [...]}` (or `{..., error}` and exit code 1 when the server will not start without a real credential). The tools are the server's own: `readOnlyHint` / `destructiveHint` set `read_only` / `destructive` (an unannotated tool is a write and not destructive; `readOnlyHint: true` wins over `destructiveHint: true`, as the spec says destructive is meaningful only when read-only is false), a missing description falls back to the tool's title and then its name, and the server's JSON Schema is kept as sent.

**Serve mode.** `bridge.py serve /work/launch.json` is `run` kept open: the runner starts it once for a **process session** and sends it one request per line on stdin (the payload `run` reads, on ONE line), reading one document per line on stdout (the document `run` writes, on one line). The first request's context (the employee's credential, OAuth token, the service's secrets, the user) renders the env and the config file, starts the server and runs `initialize` once; every request after it is one `tools/call` answered with the same document (the same scrubbing, caps, files mapping and `timings`, whose `start_handshake_ms` is on the first request only; `server_peak_rss_kib` is read from `/proc` since the server is not waited for until the end). A `tool_error` (an `isError` result, a JSON-RPC error) leaves the session open; the server exiting, a start or call timeout, a protocol break, a start that fails, a request that is not a document, or a request whose rendered values differ from the first's (`SessionMismatch`: the backend's key must never let that happen, this is the second wall) end it after that request's document, and the bridge exits. End of stdin ends it and kills the server's process group. A server may keep state between ONE employee's calls (the process belongs to the session's key), never between employees. Per-call mode (`run`) is exactly as it was.

The session itself is the runner's generic primitive (`backend/sandbox_runner/process_sessions.py`), and it knows no MCP: a call with `session: {key, idle_seconds, max_lifetime_seconds, meta}` runs in a process kept open under a uid leased for the session (the same pool, first-use cleanup, `prlimit` limits and private `TMPDIR` as a call), one request at a time per key. The runner holds at most one answer line (the call output cap) of a kept process's unread stdout: a process that writes more while no request is in flight, or a line past the cap, is cut off and its session ended; stdout bytes found waiting when a request is about to be sent are a protocol break (the process is never reused and the request goes to a fresh one), and bytes found after the answer line end the session with that request (the answer is still returned). A reused session takes the service's current idle window and lifetime on each request and is judged against them before it is reused. It ends on idle, lifetime, a call timeout, the process exiting, an explicit end, eviction (a full container ends the session idle longest, never one that is running a request) and the container's end; every end kills the uid's processes, removes its files and hands the uid and the call slot back. Each session holds one of its container's call slots for its life, so the memory shares still add up. A later shim serve mode only adds its entry to `SERVICE_SESSION_COMMANDS` and widens the service layer's `lifecycle_not_supported` rule.

Editing any file in `mcp/` changes the image hash of a stdio MCP service (`service_shim_digest`), so its image rebuilds; a code service's image does not.

**Known limits of a stdio MCP service.**

- **Transitive dependencies float.** Only the one package named in the launch spec is pinned. Its own dependencies are resolved by pip or npm when the image is built, so two builds of the same pinned package on different days can differ, and a new release of a dependency can break an old server (`mcp-server-time==2025.7.1` stopped importing against a newer `mcp`). A lock or constraints file is a future decision; today the versions a build installed are recorded with the build (`installed`), and an admin re-pins a newer package when one breaks.
- **Tool names and descriptions** are the server's own: letters, digits, `_` and `-`, up to 64 characters (even an environment's built-in name such as `read_file`; the model-facing name of an attached tool is made unique per server), and descriptions up to 8000 characters. A tool's description for the model can be overridden per tool by an admin (a live setting, with the enabled switch and the read-only / destructive classification).
- **Schemas** are kept as the server sent them (`$schema`, arrays, nested objects). CollHive checks only that the input schema is an object schema with well-formed `properties` and `required`, and that it is not larger than 32 KiB; the server validates the values it is called with. A code service still gets the strict check. At dispatch an object schema that does not say `additionalProperties: false` (or has no `properties`) takes arguments it does not list; the server judges them.
- **"Read tools as me"** changes the tools of a version that is not published, never of the published one (409 `read_tools_published`, also when a publish races the read): a published version's tools change only through a new version and a publish.
