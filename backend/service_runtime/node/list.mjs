// List mode: node /opt/collhive/runtime/node/list.mjs <path-to-service.mjs>
//
// Imports the service file, collects its exported tools in definition order
// (the order their tool() calls ran: a module namespace is sorted by name, so
// export order is not available) and prints ONE JSON document on stdout:
//   {"runtime":"node","context_api":6,"tools":[...],"hooks":["forget_user"]}
//   {"runtime":"node","context_api":6,"error":"<one line>"}      (exit 1)
// The author's top-level code runs here. Node cannot dup2, so the file
// descriptor itself is isolated by running the listing in a CHILD node whose
// fd 1 IS this process's stderr and whose fd 3 is the report channel: a
// synchronous fs.writeSync(1), a child process with inherited stdio or a
// native addon then reach stderr, never the report. The parent relays the
// report to stdout as its LAST line (CollHive's backend parses the last non-empty
// line, so a stray line before it is harmless). Nothing here imports
// CollHive's backend.

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import { fileURLToPath } from "node:url";
import { loadHooks, loadTools } from "./tools.mjs";

const RUNTIME = "node";
const CONTEXT_API = 6;

const CHILD_FLAG = "--collhive-list-child";
const REPORT_FD = 3;
const REPORT_MAX_BYTES = 16 * 1024 * 1024;
const isChild = process.argv[2] === CHILD_FLAG;
// The parent writes the report to its stdout; the child to the report channel.
const outputFd = isChild ? REPORT_FD : 1;
const toStderr = (chunk, ...rest) => process.stderr.write(chunk, ...rest);
process.stdout.write = toStderr;
for (const method of ["log", "info", "debug"]) console[method] = console.error;

function oneLine(text) {
  return String(text).replace(/\s+/g, " ").trim().slice(0, 2000);
}

function describe(name, t) {
  const properties = {};
  const required = [];
  for (const [pname, schema] of Object.entries(t.parameters)) {
    const { optional, ...rest } = schema;
    properties[pname] = rest;
    if (!("default" in schema) && optional !== true) required.push(pname);
  }
  return {
    name,
    description: t.description,
    input_schema: { type: "object", properties, required, additionalProperties: false },
    read_only: t.readOnly,
    destructive: t.destructive,
    ...(Number.isInteger(t.line) && t.line > 0 ? { line: t.line } : {}),
  };
}

// The line of the service file an error points at, as " (line N)"; "" when
// there is none. An error thrown by the author's code carries it in its stack;
// a syntax error found by import() does not, so `node --check` (which parses
// without running anything) is asked where it is.
function lineNote(err) {
  if (!sourceFile || !(err instanceof Error)) return "";
  const base = sourceFile
    .split("/")
    .pop()
    .replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const fromStack = new RegExp(`${base}:(\\d+)`).exec(String(err.stack || ""));
  if (fromStack) return ` (line ${fromStack[1]})`;
  if (err.name === "SyntaxError") {
    const checked = spawnSync(process.execPath, ["--check", sourceFile], {
      encoding: "utf8",
      timeout: 10000,
      stdio: ["ignore", "ignore", "pipe"],
    });
    const header = new RegExp(`${base}:(\\d+)\\s*$`, "m").exec(checked.stderr || "");
    if (header) return ` (line ${header[1]})`;
  }
  return "";
}

async function collect(file) {
  return (await loadTools(file)).map(({ name, tool: t }) => describe(name, t));
}

function finish(document, code) {
  const text = JSON.stringify(document) + "\n";
  // ASCII-only, so the byte count is the character count.
  const safe = text.replace(
    /[\u007f-￿]/g,
    (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")
  );
  const buffer = Buffer.from(safe);
  let offset = 0;
  while (offset < buffer.length) {
    try {
      offset += fs.writeSync(outputFd, buffer, offset);
    } catch (err) {
      if (err.code !== "EAGAIN") throw err;
    }
  }
  process.exit(code);
}

let sourceFile;
const failure = (err) =>
  finish(
    {
      runtime: RUNTIME,
      context_api: CONTEXT_API,
      error: oneLine(
        (err instanceof Error ? `${err.name}: ${err.message}` : String(err)) + lineNote(err)
      ),
    },
    1
  );

process.on("uncaughtException", failure);
process.on("unhandledRejection", failure);

function relay() {
  const child = spawnSync(
    process.execPath,
    [fileURLToPath(import.meta.url), CHILD_FLAG, process.argv[2]],
    {
      stdio: ["ignore", 2, 2, "pipe"],
      maxBuffer: REPORT_MAX_BYTES,
    }
  );
  const report = child.output && child.output[REPORT_FD];
  // Partial bytes are never relayed (a killed child, ENOBUFS): only one complete line.
  const complete = report && report.length > 0 && report[report.length - 1] === 10;
  if (child.error || !complete) {
    const why = child.error
      ? child.error.message
      : child.signal
        ? `signal ${child.signal}`
        : `exit code ${child.status}`;
    failure(new Error(`the listing process ended without a complete report (${why})`));
    return;
  }
  let offset = 0;
  while (offset < report.length) {
    try {
      offset += fs.writeSync(1, report, offset);
    } catch (err) {
      if (err.code !== "EAGAIN") throw err;
    }
  }
  process.exit(child.status === 0 ? 0 : 1);
}

const file = isChild ? process.argv[3] : process.argv[2];
sourceFile = file;
if (!file || process.argv.length !== (isChild ? 4 : 3)) {
  failure(new Error("usage: node list.mjs <path-to-service.mjs>"));
} else if (!isChild) {
  relay();
} else {
  try {
    const tools = await collect(file);
    const hooks = (await loadHooks(file)).map((h) => h.name);
    finish({ runtime: RUNTIME, context_api: CONTEXT_API, tools, hooks }, 0);
  } catch (err) {
    failure(err);
  }
}
