#!/usr/bin/env node
/**
 * Epic guard: every `role="dialog"` subtree under
 * `apps/admin` must be a yes/no CONFIRMATION, never a form with typed
 * input. This is the design's own final decision (2026-09-08, "yes/no
 * confirmation modals stay; modals where information must be typed
 * go"): `ConfirmModal` (`@collhive/chat-ui`) stays for a plain
 * Confirm/Cancel with the consequence spelled out; a form dialog
 * (create/edit, change role, attach skill, the one-time setup link,
 * operation test/spec diff) becomes a route, an inline editor, or an
 * inline panel — every one that existed has been migrated. This script is
 * the "don't let it come back" guard, not the migration itself.
 *
 * AST-based (the `typescript` compiler API, already a dependency — see
 * check-single-component.mjs's own use of it), because "does this JSX
 * subtree contain a typed-input element" is a nesting question a
 * line-by-line regex (check-colors.cjs's own approach) cannot answer:
 * a `<ConfirmModal>` and an unrelated `<input>` fifty lines apart in the
 * same file must NOT be flagged, only an `<input>`/`<select>`/`<textarea>`
 * actually inside the dialog's own children.
 *
 * A "dialog root" is any JSX element whose tag RESOLVES (via
 * `buildImportAliasMap`, below) to `ConfirmModal`, OR that carries a
 * literal `role="dialog"` attribute (covering a future second dialog
 * primitive that doesn't route through `ConfirmModal`) — matches this
 * repo's own lint precision note (2026-09-08): "the check
 * therefore forbids importing ConfirmModal (or any component that
 * renders role=\"dialog\") under apps/admin in addition to the
 * attribute itself." No allowlist — a real exception doesn't exist
 * today, and the decision is a flat rule, not a per-file judgement
 * call.
 *
 * Deliberately does NOT flag every `role="dialog"`/`ConfirmModal` site —
 * only the ones with a typed-input DESCENDANT. A plain yes/no
 * `ConfirmModal` (the majority of real usages) is exactly what this
 * rule decided should stay.
 *
 * **Three bypasses this check closes, each covered by a synthetic offender that fails it:**
 *
 * 1. **The repo's own idiom** — `<ConfirmModal><Input/><Select/>
 *    </ConfirmModal>`. Every real form was migrated onto this
 *    app's own `Input`/`Select`/`Textarea`/`Field`/`Combobox`/
 *    `ModelSelect` wrapper components (`_components/*.tsx`) rather than
 *    bare intrinsics — 20 files use the wrappers under a dialog-bearing
 *    tree's reach, versus 9 using raw `<input>`/`<select>`/`<textarea>`.
 *    The wrapper's OWN `<input>`/`<select>`/`<textarea>` lives inside
 *    ITS OWN file (`Input.tsx` etc.), never inside the `ConfirmModal`'s
 *    file — a same-file AST walk can never see it there. Fixed by
 *    adding the wrapper names themselves to `TYPED_INPUT_TAGS` — cheap
 *    and exact, since they live in one folder (`_components/`) with
 *    fixed, well-known names, not a heuristic.
 * 2. **A renamed `ConfirmModal` import** —
 *    `import { ConfirmModal as Dlg } from "@collhive/chat-ui"` then
 *    `<Dlg><input/></Dlg>`. The old `tagNameOf` compared the JSX tag's
 *    OWN literal text against `"ConfirmModal"`, which a local alias
 *    changes. Fixed by resolving every JSX tag name through
 *    `buildImportAliasMap(sf)` first — a per-file map from local
 *    binding name to the name it was actually imported AS (named-import
 *    `propertyName`, when present) — before comparing against either
 *    `"ConfirmModal"` or `TYPED_INPUT_TAGS`. (Named imports only — a
 *    RENAMED *default* import, e.g. `import Dlg from
 *    "./ConfirmModal"`, has no `propertyName` to recover the original
 *    name from at all; not a shape this repo's `ConfirmModal` — itself
 *    a named re-export of `@collhive/chat-ui`'s barrel — or its own
 *    wrapper components use, so left unhandled rather than guessed at.)
 * 3. **JSX inside an attribute** — `<ConfirmModal description={<input/>} />`.
 *    `description: ReactNode` is `ConfirmModal`'s real, in-use API
 *    (every real caller's `description` — e.g. `DeleteBlockModal.tsx` —
 *    passes a JSX fragment through it). The old `findTypedInputDescendant`
 *    only walked a JsxElement's `.children` array and returned
 *    immediately (nothing to search) for a JsxSelfClosingElement — so a
 *    typed input embedded in ANY attribute's JSX-valued initializer,
 *    on either JSX shape, was invisible. Fixed by also walking the
 *    dialog root's own `openingElement.attributes` subtree (which
 *    covers a JSX expression nested inside `{}` the same way the
 *    existing children-walk already covered a `.map()` callback), and
 *    dropping the self-closing early return.
 *
 * Scope: apps/admin, same tree check-colors.cjs walks (node_modules/
 * .next/.turbo/test-results/e2e/scripts skipped — e2e is Playwright
 * spec code, not app source; scripts is this file's own directory).
 * `.tsx` only — JSX doesn't appear in this repo's `.ts` files.
 *
 * Usage:
 *   node apps/admin/scripts/check-no-dialog-inputs.cjs
 *
 * Exit code:
 *   0 — no violations
 *   1 — one or more dialog subtrees contain a typed-input element
 */

const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");

const ADMIN_ROOT = path.join(__dirname, "..");

// Mirrors check-colors.cjs's own SKIP_DIRS exactly (same tree, same reasons).
const SKIP_DIRS = new Set(["node_modules", ".next", ".turbo", "test-results", "e2e", "scripts"]);

// Intrinsic DOM tags, plus this app's own wrapper primitives
// (`apps/admin/app/admin/_components/*.tsx`) that render one under the
// hood in a DIFFERENT file the AST walk below never sees (bypass #1,
// see this file's header comment).
const TYPED_INPUT_TAGS = new Set([
  "input",
  "select",
  "textarea",
  "Input",
  "Select",
  "Textarea",
  "Field",
  "Combobox",
  "ModelSelect",
  // The chain picker and the shared picker shell behind both.
  "ChainSelect",
  "PickerSelect",
]);

function walk(dir, out) {
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return out;
  }
  for (const entry of entries) {
    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name)) continue;
      walk(path.join(dir, entry.name), out);
    } else if (entry.isFile() && entry.name.endsWith(".tsx")) {
      out.push(path.join(dir, entry.name));
    }
  }
  return out;
}

function relFile(absPath) {
  return path.relative(ADMIN_ROOT, absPath).split(path.sep).join("/");
}

/** The opening tag (JsxOpeningElement) for either a JsxElement or a
 * JsxSelfClosingElement — the two node kinds a JSX tag can appear as. */
function openingElementOf(node) {
  return node.kind === ts.SyntaxKind.JsxElement ? node.openingElement : node;
}

function tagNameOf(opening) {
  const name = opening.tagName;
  if (!name) return null;
  return name.escapedText ?? name.text ?? null;
}

/**
 * Per-file map from a local JSX-tag binding name to the name it was
 * actually imported AS (its named import's `propertyName`, when the
 * import renames it — `import { ConfirmModal as Dlg }` maps
 * `"Dlg" -> "ConfirmModal"`). An un-aliased named import maps a name to
 * itself (harmless no-op lookup). Default imports are not resolvable
 * this way (no `propertyName` to recover an original name from) — see
 * this file's header comment, bypass #2, for why that's an accepted
 * gap rather than a guess.
 */
function buildImportAliasMap(sf) {
  const aliasMap = new Map();
  for (const stmt of sf.statements) {
    if (stmt.kind !== ts.SyntaxKind.ImportDeclaration) continue;
    const namedBindings = stmt.importClause?.namedBindings;
    if (!namedBindings || namedBindings.kind !== ts.SyntaxKind.NamedImports) continue;
    for (const el of namedBindings.elements) {
      const local = el.name?.escapedText ?? el.name?.text;
      const original = el.propertyName?.escapedText ?? el.propertyName?.text ?? local;
      if (local) aliasMap.set(local, original);
    }
  }
  return aliasMap;
}

/** Resolves a JSX opening element's tag name through the file's import
 * alias map — see `buildImportAliasMap`'s own doc. */
function resolveTagName(opening, aliasMap) {
  const raw = tagNameOf(opening);
  if (!raw) return raw;
  return aliasMap.get(raw) ?? raw;
}

function hasLiteralDialogRole(opening) {
  const attrs = opening.attributes?.properties ?? [];
  for (const attr of attrs) {
    if (attr.kind !== ts.SyntaxKind.JsxAttribute) continue;
    const attrName = attr.name?.escapedText ?? attr.name?.text;
    if (attrName !== "role") continue;
    const init = attr.initializer;
    if (init && init.kind === ts.SyntaxKind.StringLiteral && init.text === "dialog") {
      return true;
    }
  }
  return false;
}

function isJsxTag(node) {
  return (
    node.kind === ts.SyntaxKind.JsxElement || node.kind === ts.SyntaxKind.JsxSelfClosingElement
  );
}

function isDialogRoot(node, aliasMap) {
  if (!isJsxTag(node)) return false;
  const opening = openingElementOf(node);
  return resolveTagName(opening, aliasMap) === "ConfirmModal" || hasLiteralDialogRole(opening);
}

/**
 * Depth-first search of `node`'s ENTIRE subtree for the first typed-input
 * tag — covering JS expressions inside `{}` (a `.map()` callback, a
 * ternary), AND, bypass #3, the dialog
 * root's own opening tag's ATTRIBUTES (`description={<input/>}` is
 * `ConfirmModal`'s real, in-use API — a typed input can arrive via a
 * prop, not only via JSX children). Every tag name encountered is
 * resolved through `aliasMap` first, so a renamed wrapper import is
 * still caught. Returns the offending tag's (resolved) name, or null.
 */
function findTypedInputDescendant(node, aliasMap) {
  let found = null;
  function visit(n) {
    if (found) return;
    if (isJsxTag(n)) {
      const resolved = resolveTagName(openingElementOf(n), aliasMap);
      if (resolved && TYPED_INPUT_TAGS.has(resolved)) {
        found = resolved;
        return;
      }
    }
    n.forEachChild(visit);
  }
  const opening = openingElementOf(node);
  if (opening.attributes) visit(opening.attributes);
  // Only a JsxElement (open/close form) has a separate `.children` array
  // to also walk — a JsxSelfClosingElement's only content is its own
  // attributes, already covered above.
  if (!found && node.kind === ts.SyntaxKind.JsxElement) {
    for (const child of node.children) visit(child);
  }
  return found;
}

/** Runs the check over one file's source text. Returns a list of
 * `{ tagName, line, typedInputTag }` violations — empty if clean. */
function findDialogInputViolations(source, filePath) {
  const sf = ts.createSourceFile(
    filePath ?? "file.tsx",
    source,
    ts.ScriptTarget.Latest,
    /* setParentNodes */ true,
    ts.ScriptKind.TSX
  );

  const aliasMap = buildImportAliasMap(sf);
  const violations = [];

  function visit(node) {
    if (isDialogRoot(node, aliasMap)) {
      const typedInputTag = findTypedInputDescendant(node, aliasMap);
      if (typedInputTag) {
        const opening = openingElementOf(node);
        const { line } = sf.getLineAndCharacterOfPosition(opening.getStart(sf));
        violations.push({
          tagName: resolveTagName(opening, aliasMap) ?? 'role="dialog"',
          line: line + 1,
          typedInputTag,
        });
      }
      // Deliberately does NOT `return` here — a dialog root nested inside
      // another dialog root's children (unusual, but not impossible) is
      // still checked independently.
    }
    node.forEachChild(visit);
  }
  visit(sf);
  return violations;
}

function main() {
  const files = walk(ADMIN_ROOT, []);
  const findings = [];

  for (const absPath of files) {
    const rel = relFile(absPath);
    const source = fs.readFileSync(absPath, "utf-8");
    for (const v of findDialogInputViolations(source, absPath)) {
      findings.push({ file: rel, ...v });
    }
  }

  if (findings.length > 0) {
    console.error(
      `\ncheck-no-dialog-inputs: ${findings.length} dialog subtree(s) contain typed input:\n`
    );
    for (const f of findings) {
      console.error(
        `  ${f.file}:${f.line}  <${f.tagName}> contains a <${f.typedInputTag}> descendant`
      );
    }
    console.error(
      '\nA dialog (ConfirmModal or any role="dialog" element) may only ask a yes/no ' +
        "question — typed input belongs on a route, an inline editor, or an inline panel " +
        "(the design's no-modal decision). See docs/claude-roles/CLAUDE-CODER.md / UX.md's " +
        "modal-rule section.\n"
    );
    process.exitCode = 1;
    return;
  }

  console.log(`check-no-dialog-inputs: 0 findings (${files.length} files scanned).`);
}

// Guarded so `require("./check-no-dialog-inputs.cjs")` from the test file
// doesn't also walk the whole tree and set process.exitCode as a side
// effect of importing it — same guard check-colors.cjs uses.
if (require.main === module) {
  main();
}

module.exports = { findDialogInputViolations };
