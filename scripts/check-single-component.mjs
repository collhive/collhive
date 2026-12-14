#!/usr/bin/env node

/**
 * check-single-component.mjs
 *
 * AST-based check: every .tsx file in apps/ and packages/ must declare at most
 * one React component at module scope.
 *
 * A "component" is one of:
 *   1. A named function declaration with a PascalCase name that returns JSX
 *      (i.e. the function body contains at least one JSX element / return type
 *       is JSX, OR the file is .tsx so JSX is syntactically parsed correctly).
 *   2. A const arrow-function (or function expression) assigned to a PascalCase
 *      variable at module scope that returns JSX.
 *   3. A const with initializer React.memo(...) / React.forwardRef(...) /
 *      memo(...) / forwardRef(...) assigned to a PascalCase name.
 *   4. A `export default function PascalCase` declaration.
 *
 * NOT counted:
 *   - Hooks: functions whose name starts with "use" (camelCase hook convention)
 *   - Type/interface declarations
 *   - Non-function consts
 *   - Helper functions that don't return JSX
 *   - Re-export statements
 *   - Class components (rare/unsupported in this codebase)
 *
 * Exclusions (directories skipped entirely):
 *   node_modules, .next, dist, generated, .turbo, out, build
 *
 * Usage:
 *   node scripts/check-single-component.mjs
 *
 * Exit code:
 *   0 — all files OK
 *   1 — one or more files have >1 component (offenders printed to stdout)
 */

import { readdirSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const ROOT = join(__dirname, "..");

// Load the TypeScript compiler API from the repo's own node_modules
const require = createRequire(import.meta.url);
const ts = require("typescript");

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

const SCAN_DIRS = [join(ROOT, "apps"), join(ROOT, "packages")];

const SKIP_DIR_NAMES = new Set([
  "node_modules",
  ".next",
  "dist",
  "generated",
  ".turbo",
  "out",
  "build",
  ".git",
]);

// ---------------------------------------------------------------------------
// Collect all .tsx files
// ---------------------------------------------------------------------------

function collectTsxFiles(dir) {
  const results = [];
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return results;
  }
  for (const entry of entries) {
    if (SKIP_DIR_NAMES.has(entry.name)) continue;
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...collectTsxFiles(full));
    } else if (entry.isFile() && entry.name.endsWith(".tsx")) {
      results.push(full);
    }
  }
  return results;
}

// ---------------------------------------------------------------------------
// AST helpers
// ---------------------------------------------------------------------------

const PASCAL_RE = /^[A-Z][A-Za-z0-9]*$/;
const HOOK_RE = /^use[A-Z]/;

function isPascalCase(name) {
  return PASCAL_RE.test(name) && !HOOK_RE.test(name);
}

/**
 * Returns true if any node in the subtree is a JSX element / expression.
 */
function subtreeHasJsx(node) {
  if (
    node.kind === ts.SyntaxKind.JsxElement ||
    node.kind === ts.SyntaxKind.JsxSelfClosingElement ||
    node.kind === ts.SyntaxKind.JsxFragment
  ) {
    return true;
  }
  return node.forEachChild((child) => subtreeHasJsx(child) || undefined) === true;
}

/**
 * Returns true if the function body (Block or expression) contains a return
 * statement whose value is JSX, OR if any JSX appears anywhere in the body.
 *
 * We also accept functions whose body contains JSX even without a direct
 * return – e.g. conditional renders, early returns, etc.
 */
function functionReturnsJsx(node) {
  // node can be FunctionDeclaration, FunctionExpression, ArrowFunction
  const body = node.body;
  if (!body) return false;
  return subtreeHasJsx(body);
}

/**
 * Returns true if the call expression is memo(...) or forwardRef(...) or
 * React.memo(...) / React.forwardRef(...).
 */
function isReactWrappingCall(callExpr) {
  const expr = callExpr.expression;
  if (!expr) return false;

  // Direct: memo(...) or forwardRef(...)
  if (expr.kind === ts.SyntaxKind.Identifier) {
    const name = expr.escapedText || expr.text;
    return name === "memo" || name === "forwardRef" || name === "lazy";
  }

  // React.memo(...) / React.forwardRef(...)
  if (expr.kind === ts.SyntaxKind.PropertyAccessExpression) {
    const obj = expr.expression;
    const prop = expr.name;
    if (!obj || !prop) return false;
    const objName = obj.escapedText || obj.text;
    const propName = prop.escapedText || prop.text;
    return (
      (objName === "React" || objName === "react") &&
      (propName === "memo" || propName === "forwardRef" || propName === "lazy")
    );
  }

  return false;
}

/**
 * Determine whether a VariableDeclaration (single declarator) is a component.
 * Returns the component name string or null.
 */
function varDeclComponentName(decl) {
  // Must be a NameBinding of Identifier type with PascalCase
  const name = decl.name;
  if (!name || name.kind !== ts.SyntaxKind.Identifier) return null;
  const text = name.escapedText || name.text;
  if (!isPascalCase(text)) return null;

  const init = decl.initializer;
  if (!init) return null;

  // Arrow function or function expression that returns JSX
  if (
    (init.kind === ts.SyntaxKind.ArrowFunction || init.kind === ts.SyntaxKind.FunctionExpression) &&
    functionReturnsJsx(init)
  ) {
    return text;
  }

  // memo(...) / forwardRef(...) wrapping call
  if (init.kind === ts.SyntaxKind.CallExpression && isReactWrappingCall(init)) {
    return text;
  }

  return null;
}

/**
 * Collect all module-scope component names from a parsed source file.
 */
function collectComponents(sourceFile) {
  const components = [];

  for (const stmt of sourceFile.statements) {
    // export default function PascalCase / function PascalCase
    if (
      stmt.kind === ts.SyntaxKind.FunctionDeclaration ||
      stmt.kind === ts.SyntaxKind.ExportAssignment
    ) {
      const fd = stmt;
      const name = fd.name;
      if (name) {
        const text = name.escapedText || name.text;
        if (isPascalCase(text) && functionReturnsJsx(fd)) {
          components.push(text);
          continue;
        }
      }
    }

    // export default function (anonymous) — treat as a component if returns JSX
    // This is handled via ExportDefaultDeclaration which wraps a FunctionDeclaration
    if (stmt.kind === ts.SyntaxKind.ExportDefaultDeclaration) {
      // ts calls this ExportAssignment for `export default expr`
      // but named `export default function Foo` is actually a FunctionDeclaration
      // with modifiers. Handled above.
    }

    // const Foo = ... (possibly with export keyword)
    if (stmt.kind === ts.SyntaxKind.VariableStatement) {
      const vs = stmt;
      for (const decl of vs.declarationList.declarations) {
        const name = varDeclComponentName(decl);
        if (name) components.push(name);
      }
      continue;
    }

    // export { Foo } — skip (re-exports don't define components)
    // export default <expr> — handled below for wrapped components
    if (stmt.kind === ts.SyntaxKind.ExportAssignment) {
      // e.g. export default memo(Foo) — we DON'T count these as new definitions
      // because the actual component is defined elsewhere
    }
  }

  return components;
}

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

const allFiles = SCAN_DIRS.flatMap(collectTsxFiles);

const violations = [];

for (const filePath of allFiles) {
  let source;
  try {
    source = readFileSync(filePath, "utf8");
  } catch {
    continue;
  }

  const sf = ts.createSourceFile(
    filePath,
    source,
    ts.ScriptTarget.Latest,
    /* setParentNodes */ true,
    ts.ScriptKind.TSX
  );

  const components = collectComponents(sf);

  if (components.length > 1) {
    violations.push({ file: relative(ROOT, filePath), components });
  }
}

if (violations.length === 0) {
  console.log("check-single-component: OK — all .tsx files have at most one component.");
  process.exit(0);
} else {
  console.error(
    `check-single-component: FAIL — ${violations.length} file(s) define more than one component:\n`
  );
  for (const { file, components } of violations) {
    console.error(`  ${file}`);
    for (const name of components) {
      console.error(`    • ${name}`);
    }
  }
  process.exit(1);
}
