// Shared by list.mjs and run.mjs: import a service file and name its tools.
import { pathToFileURL } from "node:url";
import path from "node:path";

const MARK = Symbol.for("collhive.tool");
const HOOK = Symbol.for("collhive.hook");

function snakeCase(name) {
  return name
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1_$2")
    .toLowerCase();
}

// -> [{ name, tool }] in definition order (the order their tool() calls ran:
// a module namespace is sorted by name, so export order is not available).
export async function loadTools(file) {
  const mod = await import(pathToFileURL(path.resolve(file)).href);
  // One non-default export names the tool (`default` as well or not); only
  // `default`, or two or more non-default names, need an explicit `name:`.
  const found = new Map();
  for (const [exportName, value] of Object.entries(mod)) {
    if (!(value && typeof value === "object" && value[MARK] === true)) continue;
    if (!found.has(value)) found.set(value, []);
    found.get(value).push(exportName);
  }
  return [...found.entries()]
    .sort((a, b) => a[0].sequence - b[0].sequence)
    .map(([t, exportNames]) => {
      const named = exportNames.filter((n) => n !== "default");
      if (named.length > 1 && t.name === undefined) {
        throw new Error(
          `a tool is exported under several names (${named.join(", ")}): give it an explicit name: tool({ name: ..., ... })`,
        );
      }
      const name = t.name ?? (named.length === 0 ? undefined : snakeCase(named[0]));
      if (!name) throw new Error("the default export needs a name: tool({ name: ..., ... })");
      return { name, tool: t };
    });
}

// -> [{ name, hook }]: the hooks the module exports (forgetUser(...)), one entry per hook
// object whatever the names it is exported under. Two of one name are an error: a service
// has at most one.
export async function loadHooks(file) {
  const mod = await import(pathToFileURL(path.resolve(file)).href);
  const found = new Set();
  for (const value of Object.values(mod)) {
    if (value && typeof value === "object" && typeof value[HOOK] === "string") found.add(value);
  }
  const hooks = [...found].map((hook) => ({ name: hook[HOOK], hook }));
  const seen = new Set();
  for (const { name, hook } of hooks) {
    if (seen.has(name)) {
      const where = Number.isInteger(hook.line) && hook.line > 0 ? ` (line ${hook.line})` : "";
      throw new Error(`a service has at most one ${name} hook${where}`);
    }
    seen.add(name);
  }
  return hooks;
}
