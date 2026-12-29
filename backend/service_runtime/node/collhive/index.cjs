"use strict";
// CollHive's service runtime for Node.js (context API v4).
//
//   import { tool, ToolError, attachment, secret, forgetUser } from "collhive";
//   export const searchFiles = tool(
//     { description: "Search the archive.", readOnly: true,
//       parameters: { query: { type: "string" }, limit: { type: "integer", default: 10 } } },
//     async (context, { query, limit }) => { ... });
//
// This runs inside a sandbox: it must not require anything from CollHive's backend.

const CONTEXT_API = 8;
const ATTACHMENT_KEYWORD = "x-collhive-attachment";
const SECRET_KEYWORD = "x-collhive-secret";
const SECRET_HINT =
  "A secret the user types: ask for it first (ask_user with secret) and pass exactly the secret:N it returns.";
const ATTACHMENT_HINT =
  "A file from the conversation: pass its <attachment:N> token exactly as listed with the message.";
// Symbol.for, so list mode finds a tool even if two copies of this module load.
const MARK = Symbol.for("collhive.tool");
// The hooks CollHive calls (never tools): marked the same way, with the hook's name.
const HOOK = Symbol.for("collhive.hook");
const HOOK_FORGET_USER = "forget_user";
const OPTIONS = new Set(["name", "description", "readOnly", "destructive", "parameters"]);
let sequence = 0;

class ToolError extends Error {
  constructor(message) {
    super(message);
    this.name = "ToolError";
  }
}

class CredentialRejected extends Error {
  constructor(message) {
    super(message);
    this.name = "CredentialRejected";
  }
}

// Symbols, so run mode recognises them even if two copies of this module load.
ToolError.prototype[Symbol.for("collhive.tool_error")] = true;
CredentialRejected.prototype[Symbol.for("collhive.credential_rejected")] = true;

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

// The line of the author's tool(...) call: the first stack frame outside this file.
function callerLine() {
  const frames = String(new Error().stack || "")
    .split("\n")
    .slice(1);
  for (const frame of frames) {
    if (frame.includes(__filename)) continue;
    const match = /:(\d+):\d+\)?$/.exec(frame.trim());
    if (match) return Number(match[1]);
  }
  return undefined;
}

function tool(options, fn) {
  const line = callerLine();
  if (!isPlainObject(options)) throw new TypeError("tool(options, fn): options must be an object");
  for (const key of Object.keys(options)) {
    if (!OPTIONS.has(key)) {
      throw new TypeError(`tool(): unknown option '${key}' (allowed: ${[...OPTIONS].join(", ")})`);
    }
  }
  const label = typeof options.name === "string" ? `tool '${options.name}'` : "tool()";
  if (typeof fn !== "function")
    throw new TypeError(`${label}: the second argument must be a function`);
  if (options.name !== undefined && (typeof options.name !== "string" || !options.name)) {
    throw new TypeError(`${label}: name must be a non-empty string`);
  }
  if (typeof options.description !== "string" || !options.description.trim()) {
    throw new TypeError(`${label}: description is required`);
  }
  for (const flag of ["readOnly", "destructive"]) {
    if (options[flag] !== undefined && typeof options[flag] !== "boolean") {
      throw new TypeError(`${label}: ${flag} must be true or false`);
    }
  }
  if (options.readOnly && options.destructive) {
    throw new TypeError(`${label}: a tool cannot be both readOnly and destructive`);
  }
  const parameters = options.parameters === undefined ? {} : options.parameters;
  if (!isPlainObject(parameters)) {
    throw new TypeError(`${label}: parameters must be an object mapping names to JSON Schemas`);
  }
  for (const [pname, schema] of Object.entries(parameters)) {
    if (!isPlainObject(schema)) {
      throw new TypeError(`${label}, parameter '${pname}': the schema must be an object`);
    }
    if (schema.optional !== undefined && typeof schema.optional !== "boolean") {
      throw new TypeError(`${label}, parameter '${pname}': optional must be true or false`);
    }
  }
  return Object.freeze({
    [MARK]: true,
    sequence: sequence++,
    line,
    name: options.name,
    description: options.description.trim(),
    readOnly: options.readOnly === true,
    destructive: options.destructive === true,
    parameters,
    fn,
  });
}

// The function CollHive calls when an employee is deleted, so the service can remove that
// employee's data from its own storage (the folder named by COLLHIVE_DATA_DIR). Export it like a
// tool; it is NOT a tool: the model never sees it and no persona can call it. At most one per
// service. It may run more than once for one employee (a failed run is retried), so it must be
// idempotent, and it must delete every record of that user. Throw to have the call retried.
//   export const forget = forgetUser(async (context, userId) => { ... });
function forgetUser(fn) {
  if (typeof fn !== "function") throw new TypeError("forgetUser(fn): fn must be a function");
  return Object.freeze({ [HOOK]: HOOK_FORGET_USER, line: callerLine(), fn });
}

// A string parameter that takes an <attachment:N> token of a file in the
// conversation; read its bytes with context.readFile(value).
//   parameters: { file: attachment("The file to upload.") }
function attachment(description) {
  if (description !== undefined && typeof description !== "string") {
    throw new TypeError("attachment(description): description must be a string");
  }
  const text = description && description.trim();
  return {
    type: "string",
    description: text ? `${text} ${ATTACHMENT_HINT}` : ATTACHMENT_HINT,
    [ATTACHMENT_KEYWORD]: true,
  };
}

// (context API 7) A string parameter that takes a secret the employee typed into a question the
// model asked: the model never sees its value. The tool receives the REAL value, and
// context.secretOrigin(name) is the site it was asked for. Never log or return it: CollHive
// replaces any exact occurrence in the result with [secret], but where a tool sends it is the
// tool's own decision (it should check the origin).
//   parameters: { password: secret("The account password.") }
function secret(description) {
  if (description !== undefined && typeof description !== "string") {
    throw new TypeError("secret(description): description must be a string");
  }
  const text = description && description.trim();
  return {
    type: "string",
    description: text ? `${text} ${SECRET_HINT}` : SECRET_HINT,
    [SECRET_KEYWORD]: true,
  };
}

exports.tool = tool;
exports.secret = secret;
exports.forgetUser = forgetUser;
exports.attachment = attachment;
exports.ToolError = ToolError;
exports.CredentialRejected = CredentialRejected;
exports.CONTEXT_API = CONTEXT_API;
