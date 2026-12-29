// Run mode: node /opt/collhive/runtime/node/run.mjs <path-to-service.mjs>
//
// Reads ONE JSON payload on stdin,
//   {"tool": "...", "args": {...},     (or {"hook": "forget_user", "args": {"user_id": "..."}, ...})
//    "context": {"call_id", "user": {"id","email","display_name"},
//                "credential"?: {"scheme","value"}, "oauth_token"?: "...",
//                "secrets"?: {"NAME":"value"}},
//    "files"?: {"<attachment:N>": {"name","content_type"?,"size"?,"data": base64}},
//    "stream"?: {"max_fps","max_frame_bytes","kinds","window"}}   (a call that may stream a live
//    view: context.streamFrame / streamText write to the channel COLLHIVE_STREAM names)
// calls that tool of the service file and prints ONE JSON document on stdout:
//   {"ok":true,"result":...,"logs":[...],"files"?:[{"name","content_type"?,"data": base64}]}
//   {"ok":false,"kind":"tool_error"|"credential_rejected","message":...,"logs":[...]}
//   {"ok":false,"kind":"crash","type":...,"message":...,"traceback":...,"logs":[...]}
// A fifth document, {"ok":false,"kind":"result_too_large","bytes","limit","logs"},
// replaces any document over limits.max_document_bytes (payload key, default
// DEFAULT_MAX_DOCUMENT_BYTES); the files of an ok document are not counted in
// that size (limits.max_files / max_file_bytes / max_files_bytes bound them
// while context.sendFile runs) and are dropped with it. Secrets are never
// scrubbed out of file bytes. Every string of result, message, type, traceback and
// logs has the employee's secrets (credential value, basic password, OAuth
// token; 4+ characters) replaced by "[redacted]". The document is written by
// author-reachable code: a process with no parseable last line (process.exit,
// a closed fd 3, a signal) is a crash whatever its exit code.
// Exit code 0 for ok, 1 for every failure document. The tool is called as
// fn(context, args); a result of undefined is reported as null.
//
// Like list mode, the work runs in a CHILD node whose fd 1 IS this process's
// stderr and whose fd 3 carries the document, so whatever the author prints
// (even through fs.writeSync(1) or a child process) cannot reach it. The
// payload (the employee's credential) goes parent -> child over the child's
// stdin pipe only: never argv, the environment or a file name. The child runs
// with a private 0700 temp directory as HOME and TMPDIR. Nothing here imports
// CollHive's backend.

import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadHooks, loadTools } from "./tools.mjs";

const CHILD_FLAG = "--collhive-run-child";
const REPORT_FD = 3;
const REPORT_MAX_BYTES = 32 * 1024 * 1024;
const MAX_LOG_LINES = 100;
const MAX_LOG_LINE_CHARS = 2000;
const MAX_MESSAGE_CHARS = 8000;
const MAX_TRACEBACK_CHARS = 16000;
const DEFAULT_MAX_DOCUMENT_BYTES = 900 * 1024;
// The limits on the files of one call; CollHive sends its own in the payload (`limits`).
const DEFAULT_MAX_FILES = 10;
const DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024;
const DEFAULT_MAX_FILES_BYTES = 16 * 1024 * 1024;
const MIN_SECRET_CHARS = 4; // shorter values would mangle ordinary text when scrubbed
const REDACTED = "[redacted]";
const UNPRINTABLE = "<unprintable>";
const TRUNCATED = "...[truncated]";
const TOOL_ERROR = Symbol.for("collhive.tool_error");
const CREDENTIAL_REJECTED = Symbol.for("collhive.credential_rejected");

const isChild = process.argv[2] === CHILD_FLAG;
const outputFd = isChild ? REPORT_FD : 1;

// Keep the head and the tail (a stack's end names the failure).
function clip(text, limit) {
  text = scrubText(text); // before the cut: a cut must not split a secret
  if (text.length <= limit) return text;
  const head = Math.floor(limit / 4);
  return (
    text.slice(0, head) + TRUNCATED + text.slice(text.length - (limit - head - TRUNCATED.length))
  );
}

function safeString(fn) {
  try {
    const v = fn();
    return typeof v === "string" ? v : String(v);
  } catch {
    return UNPRINTABLE;
  }
}

function writeAll(fd, buffer) {
  let offset = 0;
  while (offset < buffer.length) {
    try {
      offset += fs.writeSync(fd, buffer, offset);
    } catch (err) {
      if (err.code !== "EAGAIN") throw err;
    }
  }
}

const logs = [];
let logsDropped = 0;
function logDocument() {
  return logsDropped > 0 ? { logs, logs_dropped: logsDropped } : { logs };
}

let privateDir = null;
let secrets = [];
let limit = DEFAULT_MAX_DOCUMENT_BYTES;
// The files context.sendFile collected: [{ name, data: Buffer, contentType }].
const sentFiles = [];

function scrubText(text) {
  for (const secret of secrets) text = text.split(secret).join(REDACTED);
  return text;
}

function uniqueKey(key, used) {
  if (!used.has(key)) return key;
  let n = 2;
  while (used.has(`${key}#${n}`)) n += 1;
  return `${key}#${n}`;
}

// defineProperty, so a "__proto__" key stays an ordinary key.
const put = (parent, slot, value) =>
  Object.defineProperty(parent, slot, {
    value,
    writable: true,
    enumerable: true,
    configurable: true,
  });

// A scrubbed copy, built iteratively (no recursion limit on deep nesting). A key
// that collides after scrubbing becomes key#2, key#3...
function scrub(value) {
  const root = [null];
  const stack = [[value, root, 0]];
  while (stack.length) {
    const [item, parent, slot] = stack.pop();
    if (typeof item === "string") {
      put(parent, slot, scrubText(item));
    } else if (Array.isArray(item)) {
      const list = new Array(item.length).fill(null);
      put(parent, slot, list);
      item.forEach((child, i) => {
        stack.push([child, list, i]);
      });
    } else if (item && typeof item === "object") {
      const out = {};
      put(parent, slot, out);
      const used = new Set();
      const pending = [];
      for (const [key, child] of Object.entries(item)) {
        const newKey = uniqueKey(scrubText(key), used);
        used.add(newKey);
        put(out, newKey, null);
        pending.push([child, out, newKey]);
      }
      stack.push(...pending.reverse());
    } else {
      put(parent, slot, item);
    }
  }
  return root[0];
}

// ASCII-only, so the byte count is the character count.
const encode = (document) =>
  Buffer.from(
    JSON.stringify(document).replace(
      /[\u007f-￿]/g,
      (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")
    ) + "\n"
  );

function filesPart() {
  return sentFiles.map((f) => ({
    name: scrubText(f.name),
    ...(f.contentType ? { content_type: scrubText(f.contentType) } : {}),
    data: f.data.toString("base64"),
  }));
}

function build(document) {
  try {
    for (const field of ["result", "message", "type", "traceback"]) {
      if (field in document) document[field] = scrub(document[field]);
    }
    const logPart = scrub(logDocument());
    let data = encode({ ...document, ...logPart });
    if (data.length <= limit) {
      // After the size check: the files are bounded by their own limits.
      if (document.ok === true && sentFiles.length > 0) {
        data = encode({ ...document, ...logPart, files: filesPart() });
      }
      return [data, document.ok === true];
    }
    const tooLarge = { ok: false, kind: "result_too_large", bytes: data.length, limit };
    data = encode({ ...tooLarge, ...logPart });
    if (data.length > limit)
      data = encode({ ...tooLarge, logs: [], logs_dropped: logs.length + logsDropped });
    return [data, false];
  } catch (err) {
    // e.g. a result nested too deep to encode: always leave a document.
    const type = err && typeof err.name === "string" ? err.name : "Error";
    return [
      encode({
        ok: false,
        kind: "crash",
        type,
        message: `the document could not be encoded (${type})`,
        traceback: "",
        logs: [],
      }),
      false,
    ];
  }
}

let finished = false;
function finish(document) {
  if (finished) return;
  finished = true;
  const [data, ok] = build(document);
  if (privateDir) {
    try {
      fs.rmSync(privateDir, { recursive: true, force: true });
    } catch {
      // best effort: the document matters more than the directory
    }
  }
  writeAll(outputFd, data);
  process.exit(ok ? 0 : 1);
}

function attempt(fn) {
  try {
    return { value: fn() };
  } catch {
    return { bad: true };
  }
}

const nonEmpty = (v) => typeof v === "string" && v.length > 0;

function describeError(err) {
  const isObject = err !== null && typeof err === "object";
  let type = typeof err;
  let message;
  if (isObject) {
    const name = attempt(() => err.name);
    const ctor = attempt(() => err.constructor.name);
    if (nonEmpty(name.value) && name.value !== "Error") type = name.value;
    else if (nonEmpty(ctor.value)) type = ctor.value;
    else type = nonEmpty(name.value) ? name.value : "object";
    const m = attempt(() => err.message);
    if (m.bad) message = UNPRINTABLE;
    else if (m.value === undefined) message = "";
    else message = typeof m.value === "string" ? m.value : safeString(() => String(m.value));
  } else {
    message = safeString(() => String(err));
  }
  const stack = err instanceof Error ? safeString(() => err.stack) : "";
  return { type, message, stack };
}

function crash(err) {
  const { type, message, stack } = describeError(err);
  return {
    ok: false,
    kind: "crash",
    type,
    message: clip(message, MAX_MESSAGE_CHARS),
    traceback: clip(stack, MAX_TRACEBACK_CHARS),
  };
}

function leaves(err) {
  if (
    err &&
    typeof err === "object" &&
    Array.isArray(err.errors) &&
    err.name === "AggregateError"
  ) {
    return err.errors.flatMap(leaves);
  }
  return [err];
}

function failure(err) {
  const all = leaves(err);
  const flagged = (e, sym) => e !== null && typeof e === "object" && e[sym] === true;
  const rejected = all.find((e) => flagged(e, CREDENTIAL_REJECTED));
  if (rejected) {
    return finish({
      ok: false,
      kind: "credential_rejected",
      message: clip(describeError(rejected).message, MAX_MESSAGE_CHARS),
    });
  }
  if (all.length > 0 && all.every((e) => flagged(e, TOOL_ERROR))) {
    return finish({
      ok: false,
      kind: "tool_error",
      message: clip(describeError(all[0]).message, MAX_MESSAGE_CHARS),
    });
  }
  return finish(crash(err));
}

const toolError = (message) =>
  finish({ ok: false, kind: "tool_error", message: clip(message, MAX_MESSAGE_CHARS) });

if (isChild) {
  process.stdout.write = (chunk, ...rest) => process.stderr.write(chunk, ...rest);
  for (const method of ["log", "info", "debug"]) console[method] = console.error;
  process.on("uncaughtException", failure);
  process.on("unhandledRejection", failure);
}

// The live view of a call (context API 4): the runner made a channel directory (COLLHIVE_STREAM,
// a spool/ and a FIFO bell/); a record is a file of its own, then its name on the bell, so
// concurrent writers never interleave. Best effort and never a failure of the tool: no channel, a
// limit, a full pipe or a dead relay just drops the frame (the first drop is logged once). The
// newest frame is never lost to a full spool: a frame that finds it full (or finds an older one
// parked) is written whole aside and renamed to <dir>/slot/<id> (the "latest" slot, one frame), then
// "slot-<id>" is rung and the slot files of a smaller SEQ are removed; the relay takes it after the spool's
// files and at the end of the call, and skips a ring whose file a newer frame replaced. Text is
// never parked. Threads (workers) calling streamFrame count as several writers: no order is kept.
const STREAM_SLOT_RING_PREFIX = "slot-";
// A slot file is named <SEQ><SUFFIX>: SEQ one more than the largest in the slot when the frame is
// parked (13 digits, so names sort by it), SUFFIX 8 random hex characters. A writer removes only
// the files of a smaller SEQ, so concurrent writers never delete each other's.
const STREAM_SLOT_SEQ_FIRST = 1000000000001;
const STREAM_SLOT_SUFFIX_LENGTH = 8;
// slot-cleanup:begin (a unit test runs this text on its own: keep it free of anything else)
const slotSeq = (entry) => {
  const head = entry.slice(0, entry.length - STREAM_SLOT_SUFFIX_LENGTH);
  return entry.length > STREAM_SLOT_SUFFIX_LENGTH && /^[0-9]+$/.test(head) ? Number(head) : null;
};
// A newer frame replaces the older ones in the slot (their rings are then skipped); other
// writers' files of the same or a bigger SEQ, and names that are not slot files, stay.
const forgetOlder = (slots, seq) => {
  for (const entry of fs.readdirSync(slots)) {
    const other = slotSeq(entry);
    if (other !== null && other < seq) {
      try {
        fs.unlinkSync(path.join(slots, entry));
      } catch {}
    }
  }
};
// slot-cleanup:end
const STREAM_TEXT_MAX_CHARS = 300;
const STREAM_MAX_FPS_CEILING = 30;
const STREAM_MAX_FRAME_BYTES_CEILING = 2 * 1024 * 1024;
const STREAM_SPOOL_BACKLOG_FRAMES = 4;
const STREAM_SPOOL_BACKLOG_FILES = 64;
const CONTROL = /[\p{Cc}\u2028\u2029]+/gu;

function makeStream(spec, dir, log) {
  const bounded = (v, high) => (Number.isInteger(v) && v >= 1 ? Math.min(v, high) : null);
  const fps =
    spec && typeof spec === "object" ? bounded(spec.max_fps, STREAM_MAX_FPS_CEILING) : null;
  const size =
    spec && typeof spec === "object"
      ? bounded(spec.max_frame_bytes, STREAM_MAX_FRAME_BYTES_CEILING)
      : null;
  const kinds =
    spec && Array.isArray(spec.kinds)
      ? new Set(spec.kinds.filter((k) => k === "frame" || k === "text"))
      : new Set();
  const enabled =
    typeof dir === "string" && dir !== "" && fps !== null && size !== null && kinds.size > 0;
  const window = enabled && Number.isInteger(spec.window) && spec.window >= 0 ? spec.window : 0;
  const interval = enabled ? 1000 / fps : 0;
  const last = { frame: -Infinity, text: -Infinity };
  let warned = false;
  const drop = (why) => {
    if (warned) return;
    warned = true;
    log(`live view: ${why} was dropped (later drops are not logged)`);
  };
  const slot = (kind) => {
    const now = Number(process.hrtime.bigint() / 1000000n);
    if (now - last[kind] < interval) return false;
    last[kind] = now;
    return true;
  };
  const send = (kind, payload) => {
    let name = crypto.randomBytes(8).toString("hex");
    const slots = path.join(dir, "slot");
    let file = path.join(dir, "spool", name);
    try {
      // Frames' worth of bytes (of this call's frame size) or records already waiting past which
      // none is added (the relay is behind or paused): a slow relay never fills the sandbox's /tmp,
      // and the tool never waits for it.
      const waiting = fs.readdirSync(path.join(dir, "spool"));
      let pending = 0;
      for (const entry of waiting) {
        try {
          pending += fs.statSync(path.join(dir, "spool", entry)).size;
        } catch {}
      }
      const behind =
        waiting.length >= STREAM_SPOOL_BACKLOG_FILES ||
        pending >= STREAM_SPOOL_BACKLOG_FRAMES * size;
      // A frame goes to the slot when the spool is full or an older one is parked there (this one
      // is newer, so it replaces it); text is dropped instead.
      const held = kind === "F" ? fs.readdirSync(slots) : [];
      const park = kind === "F" && (behind || held.length > 0);
      let seq = STREAM_SLOT_SEQ_FIRST;
      if (behind && !park) return drop("a record while the channel is behind");
      if (park) {
        const seqs = held.map(slotSeq).filter((n) => n !== null);
        seq = seqs.length ? Math.max(...seqs) + 1 : STREAM_SLOT_SEQ_FIRST;
        name = `${seq}${name.slice(0, STREAM_SLOT_SUFFIX_LENGTH)}`;
        file = path.join(dir, `slot.${name}`);
      }
      const fd = fs.openSync(file, "wx", 0o600);
      try {
        fs.writeSync(
          fd,
          Buffer.concat([Buffer.from(`${kind} ${payload.length} ${window}\n`), payload])
        );
      } finally {
        fs.closeSync(fd);
      }
      if (park) fs.renameSync(file, path.join(slots, name)); // whole or not at all
      // Never blocks: no reader (a dead relay) is ENXIO, a full pipe EAGAIN.
      const bell = fs.openSync(
        path.join(dir, "bell"),
        fs.constants.O_WRONLY | fs.constants.O_NONBLOCK
      );
      try {
        fs.writeSync(bell, `${park ? STREAM_SLOT_RING_PREFIX : ""}${name}\n`);
      } finally {
        fs.closeSync(bell);
      }
      if (park) forgetOlder(slots, seq);
    } catch {
      try {
        fs.unlinkSync(file);
      } catch {}
      drop("a frame could not be sent");
    }
  };
  return {
    enabled,
    frame(data) {
      try {
        if (!enabled || !kinds.has("frame")) return;
        if (!(data instanceof Uint8Array)) return drop("stream_frame needs the bytes of a JPEG");
        const bytes = Buffer.from(data.buffer, data.byteOffset, data.byteLength);
        if (bytes.length < 3 || bytes[0] !== 0xff || bytes[1] !== 0xd8 || bytes[2] !== 0xff)
          return drop("a frame that is not a JPEG");
        if (bytes.length > size) return drop(`a frame over ${size} bytes`);
        if (!slot("frame")) return drop(`frames over the rate of ${fps} a second`);
        send("F", bytes);
      } catch {
        drop("a frame could not be sent");
      }
    },
    text(text) {
      try {
        if (!enabled || !kinds.has("text")) return;
        if (typeof text !== "string") return drop("stream_text needs a string");
        const line = Array.from(scrubText(text).replace(CONTROL, " ").trim())
          .slice(0, STREAM_TEXT_MAX_CHARS)
          .join("");
        if (!line) return;
        if (!slot("text")) return drop(`status lines over the rate of ${fps} a second`);
        send("T", Buffer.from(line, "utf8"));
      } catch {
        drop("a status line could not be sent");
      }
    },
  };
}

const mb = (size) => `${(size / (1024 * 1024)).toFixed(1)} MB`;
const limitOf = (limits, key, fallback) =>
  limits && Number.isInteger(limits[key]) && limits[key] >= 0 ? limits[key] : fallback;

function makeContext(raw, rawFiles, rawLimits, rawStream) {
  const files =
    rawFiles && typeof rawFiles === "object" && !Array.isArray(rawFiles) ? rawFiles : {};
  const maxFiles = limitOf(rawLimits, "max_files", DEFAULT_MAX_FILES);
  const maxFile = limitOf(rawLimits, "max_file_bytes", DEFAULT_MAX_FILE_BYTES);
  const maxTotal = limitOf(rawLimits, "max_files_bytes", DEFAULT_MAX_FILES_BYTES);
  let sentBytes = 0;
  const fileEntry = (ref, what) => {
    const entry = typeof ref === "string" && Object.hasOwn(files, ref) ? files[ref] : undefined;
    if (!entry || typeof entry !== "object" || typeof entry.data !== "string") {
      throw Object.assign(
        new Error(
          `${what}: ${JSON.stringify(ref)} is not a file passed to this call. Give the tool an argument that is an <attachment:N> token of a file in the conversation, and pass that argument to it.`
        ),
        { name: "ToolError", [TOOL_ERROR]: true }
      );
    }
    return entry;
  };
  const limitError = (message) =>
    Object.assign(new Error(message), { name: "ToolError", [TOOL_ERROR]: true });
  const stream = makeStream(rawStream, process.env.COLLHIVE_STREAM, (message) =>
    context.log(message)
  );
  const user = raw && typeof raw.user === "object" && raw.user ? raw.user : {};
  const cred = raw && typeof raw.credential === "object" && raw.credential ? raw.credential : null;
  let credential = null;
  if (cred) {
    credential = {
      scheme: cred.scheme,
      value: cred.value,
      headerName: cred.header_name,
      basic() {
        if (cred.scheme !== "basic")
          throw new Error(
            `credential.basic() needs a 'basic' credential, this one is '${cred.scheme}'`
          );
        const text = String(cred.value);
        const at = text.indexOf(":");
        if (at < 0) throw new Error("the basic credential is not in the form user:password");
        return { username: text.slice(0, at), password: text.slice(at + 1) };
      },
    };
    // Never print the secret.
    Object.defineProperty(credential, Symbol.for("nodejs.util.inspect.custom"), {
      value: () => `Credential { scheme: '${cred.scheme}' }`,
    });
    Object.defineProperty(credential, "toJSON", { value: () => ({ scheme: cred.scheme }) });
  }
  const context = {
    callId: raw ? raw.call_id : undefined,
    user: { id: user.id, email: user.email, displayName: user.display_name },
    credential,
    readFile(ref) {
      return Buffer.from(fileEntry(ref, "readFile").data, "base64");
    },
    fileInfo(ref) {
      const entry = fileEntry(ref, "fileInfo");
      const size = Number.isInteger(entry.size)
        ? entry.size
        : Buffer.from(entry.data, "base64").length;
      return { name: entry.name, contentType: entry.content_type, size };
    },
    sendFile(name, data, contentType) {
      if (typeof name !== "string" || !name.trim())
        throw new TypeError("sendFile: name must be a non-empty string");
      if (!(data instanceof Uint8Array)) {
        throw new TypeError(
          `sendFile: data must be a Buffer or Uint8Array, got ${typeof data} (encode a string first, e.g. Buffer.from(text))`
        );
      }
      if (contentType !== undefined && contentType !== null && typeof contentType !== "string") {
        throw new TypeError("sendFile: contentType must be a string");
      }
      const shown = JSON.stringify(scrubText(name).slice(0, 80));
      if (sentFiles.length >= maxFiles) {
        throw limitError(
          `sendFile: ${shown} was not sent: a call can send at most ${maxFiles} file${maxFiles === 1 ? "" : "s"}.`
        );
      }
      if (data.length > maxFile) {
        throw limitError(
          `sendFile: ${shown} is ${mb(data.length)}, over the ${mb(maxFile)} limit for one file.`
        );
      }
      if (sentBytes + data.length > maxTotal) {
        throw limitError(
          `sendFile: ${shown} would take the call's files over the ${mb(maxTotal)} limit for one call.`
        );
      }
      sentFiles.push({ name, data: Buffer.from(data), contentType: contentType || undefined });
      sentBytes += data.length;
    },
    secretOrigin(name) {
      const origins =
        raw && typeof raw.secret_origins === "object" && raw.secret_origins
          ? raw.secret_origins
          : {};
      return typeof origins[name] === "string" ? origins[name] : null;
    },
    streamFrame(data) {
      stream.frame(data);
    },
    streamText(text) {
      stream.text(text);
    },
    log(message) {
      if (logs.length >= MAX_LOG_LINES) {
        logsDropped += 1;
        return;
      }
      const text = scrubText(safeString(() => String(message))); // before the cut
      logs.push(
        text.length <= MAX_LOG_LINE_CHARS
          ? text
          : text.slice(0, MAX_LOG_LINE_CHARS - TRUNCATED.length) + TRUNCATED
      );
    },
  };
  // Context API 5: true when this call has a live-view channel. Fixed before the tool runs;
  // not writable (and, with no setter, an assignment never changes it).
  Object.defineProperty(context, "streaming", {
    value: stream.enabled,
    enumerable: true,
    writable: false,
  });
  // Non-enumerable, so spreading, JSON.stringify and console.log(context) omit it.
  Object.defineProperty(context, "oauthToken", {
    value: raw && typeof raw.oauth_token === "string" ? raw.oauth_token : null,
    enumerable: false,
  });
  // The service's own secrets: a frozen NAME -> value map, hidden from spreading,
  // JSON.stringify and console.log (names only).
  const secretValues = Object.create(null);
  const rawSecrets = raw && typeof raw.secrets === "object" && raw.secrets ? raw.secrets : {};
  for (const [name, value] of Object.entries(rawSecrets)) {
    if (typeof value === "string") secretValues[name] = value;
  }
  Object.defineProperty(secretValues, "toJSON", {
    value: () => ({ names: Object.keys(secretValues) }),
  });
  Object.defineProperty(secretValues, Symbol.for("nodejs.util.inspect.custom"), {
    value: () => `Secrets { names: ${JSON.stringify(Object.keys(secretValues))} }`,
  });
  Object.freeze(secretValues);
  Object.defineProperty(context, "secrets", { value: secretValues, enumerable: false });
  // The service's settings (context API 8): a frozen NAME -> typed value map (boolean, number,
  // string or array of strings), read afresh for each call.
  const settingValues = Object.create(null);
  const rawSettings = raw && typeof raw.settings === "object" && raw.settings ? raw.settings : {};
  for (const [name, value] of Object.entries(rawSettings)) {
    settingValues[name] = Array.isArray(value) ? Object.freeze([...value]) : value;
  }
  Object.freeze(settingValues);
  Object.defineProperty(context, "settings", { value: settingValues, enumerable: true });
  Object.defineProperty(context, "toJSON", {
    value: () => ({ callId: context.callId, user: context.user }),
  });
  Object.defineProperty(context, Symbol.for("nodejs.util.inspect.custom"), {
    value: () => `Context { callId: '${context.callId}' }`,
  });
  return context;
}

function secretsOf(raw) {
  const plain = [];
  const cred = raw && raw.credential && typeof raw.credential === "object" ? raw.credential : null;
  if (cred && typeof cred.value === "string" && cred.value) {
    plain.push(cred.value);
    if (cred.scheme === "basic") plain.push(cred.value.slice(cred.value.indexOf(":") + 1));
  }
  if (raw && typeof raw.oauth_token === "string" && raw.oauth_token) plain.push(raw.oauth_token);
  const own = [];
  if (raw && typeof raw.secrets === "object" && raw.secrets) {
    for (const value of Object.values(raw.secrets))
      if (typeof value === "string" && value) own.push(value);
  }
  // What the employee typed for THIS call (secret parameters): scrubbed whatever its length.
  const typed =
    raw && Array.isArray(raw.typed_values)
      ? raw.typed_values.filter((v) => typeof v === "string" && v)
      : [];
  const found = [
    ...plain,
    ...own,
    ...plain.map(encodeURIComponent),
    ...own.map(encodeURIComponent),
  ];
  if (cred && cred.scheme === "basic" && plain.length)
    found.push(Buffer.from(plain[0]).toString("base64"));
  const kept = found.filter((v) => v.length >= MIN_SECRET_CHARS);
  return [...new Set([...kept, ...typed, ...typed.map(encodeURIComponent)])].sort(
    (a, b) => b.length - a.length
  );
}

const SCALARS = {
  string: (v) => typeof v === "string",
  integer: (v) => Number.isInteger(v),
  number: (v) => typeof v === "number" && Number.isFinite(v),
  boolean: (v) => typeof v === "boolean",
};

// -> the args object to call with, or a message (string) when they do not match.
function buildArguments(parameters, args) {
  if (args === null || typeof args !== "object" || Array.isArray(args))
    return "the arguments must be a JSON object";
  const unknown = Object.keys(args).filter((k) => !Object.hasOwn(parameters, k));
  if (unknown.length) return `unknown argument(s): ${unknown.sort().join(", ")}`;
  const call = {};
  const missing = [];
  for (const [name, schema] of Object.entries(parameters)) {
    const optional = schema.optional === true;
    if (Object.hasOwn(args, name)) {
      const value = args[name];
      if (value === null) {
        if (!optional) return `argument '${name}' must not be null`;
        call[name] = undefined;
        continue;
      }
      const check = SCALARS[schema.type];
      if (check && !check(value))
        return `argument '${name}' must be ${/^[aeiou]/.test(schema.type) ? "an" : "a"} ${schema.type}`;
      if (Array.isArray(schema.enum) && !schema.enum.includes(value)) {
        return `argument '${name}' must be one of ${JSON.stringify(schema.enum)}`;
      }
      call[name] = value;
    } else if ("default" in schema) {
      call[name] = schema.default;
    } else if (optional) {
      call[name] = undefined; // optional, no default: absent means undefined
    } else {
      missing.push(name);
    }
  }
  if (missing.length) return `missing required argument(s): ${missing.join(", ")}`;
  return call;
}

async function runTool(file, payload) {
  const isObject = payload !== null && typeof payload === "object";
  if (!isObject || (typeof payload.tool === "string") === (typeof payload.hook === "string")) {
    throw new TypeError("the payload must be an object with a 'tool' name or a 'hook' name");
  }
  const context = makeContext(payload.context, payload.files, payload.limits, payload.stream);
  secrets = secretsOf(payload.context);
  const wanted = payload.limits && payload.limits.max_document_bytes;
  if (Number.isInteger(wanted) && wanted > 0) limit = wanted;
  if (typeof payload.hook === "string") {
    // A hook CollHive calls (never a tool): its one argument is the user's id; the result is
    // ignored (success is "it returned").
    const found = (await loadHooks(file)).find((h) => h.name === payload.hook);
    if (!found) return toolError(`the service declares no '${payload.hook}' hook`);
    const userId =
      payload.args && typeof payload.args === "object" ? payload.args.user_id : undefined;
    if (typeof userId !== "string" || !userId)
      return toolError("the hook's arguments must be {'user_id': <string>}");
    await found.hook.fn(context, userId);
    return finish({ ok: true, result: null });
  }
  const tools = await loadTools(file);
  const found = tools.find((t) => t.name === payload.tool);
  if (!found) return toolError(`unknown tool '${payload.tool}'`);
  const call = buildArguments(
    found.tool.parameters,
    payload.args === undefined ? {} : payload.args
  );
  if (typeof call === "string") return toolError(call);
  const result = await found.tool.fn(context, call);
  let text;
  try {
    text = result === undefined ? "null" : JSON.stringify(result);
  } catch (err) {
    throw new TypeError(`the tool returned a value that is not JSON-serialisable (${err.message})`);
  }
  if (text === undefined) {
    throw new TypeError(
      `the tool returned a value that is not JSON-serialisable (type ${typeof result})`
    );
  }
  finish({ ok: true, result: JSON.parse(text) });
}

function relay(file) {
  let input;
  try {
    input = fs.readFileSync(0);
  } catch (err) {
    input = Buffer.alloc(0);
  }
  const child = spawnSync(process.execPath, [fileURLToPath(import.meta.url), CHILD_FLAG, file], {
    input,
    stdio: ["pipe", 2, 2, "pipe"],
    maxBuffer: REPORT_MAX_BYTES,
  });
  const report = child.output && child.output[REPORT_FD];
  // Partial bytes are never relayed: any child error (ENOBUFS, ...) or a report
  // that is not one complete line is a crash document of the parent's own.
  const complete = report && report.length > 0 && report[report.length - 1] === 10;
  if (child.error || !complete) {
    const why = child.error
      ? child.error.message
      : child.signal
        ? `signal ${child.signal}`
        : `exit code ${child.status}`;
    finish(crash(new Error(`the run process ended without a complete document (${why})`)));
    return;
  }
  writeAll(1, report);
  process.exit(child.status === 0 ? 0 : 1);
}

const file = isChild ? process.argv[3] : process.argv[2];
if (!file || process.argv.length !== (isChild ? 4 : 3)) {
  finish(crash(new Error("usage: node run.mjs <path-to-service.mjs>")));
} else if (!isChild) {
  relay(file);
} else {
  try {
    const raw = fs.readFileSync(0, "utf8");
    const private_ = fs.mkdtempSync(path.join(os.tmpdir(), "collhive-"));
    privateDir = private_;
    fs.chmodSync(private_, 0o700);
    process.env.HOME = private_;
    process.env.TMPDIR = private_;
    await runTool(path.resolve(file), JSON.parse(raw));
  } catch (err) {
    failure(err);
  }
}
