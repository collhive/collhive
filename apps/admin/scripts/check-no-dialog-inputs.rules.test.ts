/**
 * Regression test for check-no-dialog-inputs.cjs (the guard: "any dialog with typed input" must fail, allowlist-free).
 * Mirrors check-colors.rules.test.ts's own pattern — imports the REAL
 * detection function (`findDialogInputViolations`, from the .cjs script
 * itself, not a hand-copied duplicate) and drives it against synthetic
 * TSX source fixtures, both true positives (proving the guard goes red)
 * and false-positive dodges (proving it doesn't cry wolf on the plain
 * yes/no confirmations that make up the vast majority of real usage).
 */
import { describe, expect, it } from "vitest";

// biome-ignore lint/suspicious/noExplicitAny: check-no-dialog-inputs.cjs is a CommonJS script with no type declarations; this test only needs its runtime shape.
const checkNoDialogInputs = require("./check-no-dialog-inputs.cjs") as any;
const findDialogInputViolations: (
  source: string,
  filePath?: string
) => Array<{ tagName: string; line: number; typedInputTag: string }> =
  checkNoDialogInputs.findDialogInputViolations;

describe("check-no-dialog-inputs.cjs — true positives (the guard actually goes red)", () => {
  it.each([
    [
      "an <input> inside <ConfirmModal>",
      `
      function C() {
        return (
          <ConfirmModal title="Rename?" onCancel={() => {}} onConfirm={() => {}}>
            <input value={name} onChange={(e) => setName(e.target.value)} />
          </ConfirmModal>
        );
      }
      `,
      "input",
    ],
    [
      "a <select> inside <ConfirmModal>",
      `
      function C() {
        return (
          <ConfirmModal title="Change role" onCancel={() => {}} onConfirm={() => {}}>
            <select value={roleId} onChange={(e) => setRoleId(e.target.value)}>
              <option value="a">A</option>
            </select>
          </ConfirmModal>
        );
      }
      `,
      "select",
    ],
    [
      "a <textarea> inside <ConfirmModal>",
      `
      function C() {
        return (
          <ConfirmModal title="Edit note" onCancel={() => {}} onConfirm={() => {}}>
            <textarea value={note} onChange={(e) => setNote(e.target.value)} />
          </ConfirmModal>
        );
      }
      `,
      "textarea",
    ],
    [
      'a <select> inside a literal role="dialog" element (not ConfirmModal itself — the second future-primitive case the lint note names)',
      `
      function C() {
        return (
          <div role="dialog" aria-modal="true">
            <select value={x} onChange={onChange}><option value="a">A</option></select>
          </div>
        );
      }
      `,
      "select",
    ],
    [
      "an <input> nested several levels deep inside <ConfirmModal> (a wrapper div, not a direct child)",
      `
      function C() {
        return (
          <ConfirmModal title="Rename?" onCancel={() => {}} onConfirm={() => {}}>
            <div className="wrap">
              <div>
                <input value={name} onChange={onChange} />
              </div>
            </div>
          </ConfirmModal>
        );
      }
      `,
      "input",
    ],
    [
      "an <input> reached only through a JS expression (a .map() callback) inside <ConfirmModal>",
      `
      function C() {
        return (
          <ConfirmModal title="Bulk rename" onCancel={() => {}} onConfirm={() => {}}>
            {items.map((item) => <input key={item.id} value={item.name} onChange={onChange} />)}
          </ConfirmModal>
        );
      }
      `,
      "input",
    ],
    [
      // Bypass: this repo's OWN idiom. 20 real
      // files render <Input>/<Select>/<Textarea>/<Combobox>/<ModelSelect>
      // rather than a bare intrinsic — every real form was migrated
      // onto these wrappers. The wrapper's own <input> lives inside ITS
      // OWN file (Input.tsx), never inside the ConfirmModal's file, so a
      // same-file AST walk could never see it there — this was WRONGLY
      // documented below as a deliberate, safe dodge (the corrected
      // false-positive case, further down, is what's actually safe: a
      // wrapper used OUTSIDE any dialog root).
      "a custom Input WRAPPER component inside ConfirmModal (the repo's own idiom — bypass #1)",
      `
      function C() {
        return (
          <ConfirmModal title="Not a real allowed shape" onCancel={() => {}} onConfirm={() => {}}>
            <Input value={name} onChange={onChange} />
          </ConfirmModal>
        );
      }
      `,
      "Input",
    ],
    [
      "a Select/Textarea/Combobox/ModelSelect WRAPPER component inside ConfirmModal (bypass #1, the other five wrapper names)",
      `
      function C() {
        return (
          <ConfirmModal title="Not a real allowed shape" onCancel={() => {}} onConfirm={() => {}}>
            <ModelSelect value={modelId} onChange={onChange} models={models} />
          </ConfirmModal>
        );
      }
      `,
      "ModelSelect",
    ],
    [
      // Bypass: a renamed ConfirmModal import —
      // the old code compared the JSX tag's literal text against the
      // string "ConfirmModal", which a local alias defeats outright.
      "a renamed ConfirmModal import (`import { ConfirmModal as Dlg }`) — bypass #2",
      `
      import { ConfirmModal as Dlg } from "@collhive/chat-ui";
      function C() {
        return (
          <Dlg title="Rename?" onCancel={() => {}} onConfirm={() => {}}>
            <input value={name} onChange={onChange} />
          </Dlg>
        );
      }
      `,
      "input",
    ],
    [
      // Bypass: `description` is ConfirmModal's
      // real, in-use ReactNode prop (every real caller passes JSX through
      // it) — a typed input embedded THERE, on a self-closing element with
      // no children at all, was invisible to the old children-only walk.
      "JSX inside the `description` attribute of a self-closing <ConfirmModal /> — bypass #3",
      `
      function C() {
        return (
          <ConfirmModal
            title="Rename?"
            description={<input value={name} onChange={onChange} />}
            onCancel={() => {}}
            onConfirm={() => {}}
          />
        );
      }
      `,
      "input",
    ],
    [
      "JSX inside an attribute of an open/close <ConfirmModal>...</ConfirmModal> (bypass #3, the non-self-closing shape)",
      `
      function C() {
        return (
          <ConfirmModal
            title="Rename?"
            description={<select value={x} onChange={onChange}><option value="a">A</option></select>}
            onCancel={() => {}}
            onConfirm={() => {}}
          >
            <p>Confirm?</p>
          </ConfirmModal>
        );
      }
      `,
      "select",
    ],
  ])("flags: %s", (_label, source, expectedTag) => {
    const violations = findDialogInputViolations(source);
    expect(violations.length).toBeGreaterThan(0);
    expect(violations[0].typedInputTag).toBe(expectedTag);
  });
});

describe("check-no-dialog-inputs.cjs — false-positive dodges", () => {
  it.each([
    [
      "a plain yes/no ConfirmModal with no children at all — the majority real shape",
      `
      function C() {
        return (
          <ConfirmModal
            title="Deactivate Dana Whitfield?"
            description="Sessions are revoked immediately."
            onCancel={() => {}}
            onConfirm={() => {}}
            variant="danger"
          />
        );
      }
      `,
    ],
    [
      "a ConfirmModal whose children are plain text/description, no form controls",
      `
      function C() {
        return (
          <ConfirmModal title="Rotate this credential?" onCancel={() => {}} onConfirm={() => {}}>
            <p>A new secret is generated; the old one stops working immediately.</p>
          </ConfirmModal>
        );
      }
      `,
    ],
    [
      "an <input> elsewhere in the same file, NOT inside any dialog root — the exact case a line-scan (not an AST) would false-positive on",
      `
      function C() {
        return (
          <div>
            <input value={search} onChange={onChange} placeholder="Search..." />
            <ConfirmModal title="Delete?" onCancel={() => {}} onConfirm={() => {}} />
          </div>
        );
      }
      `,
    ],
    [
      "a custom Input WRAPPER component used OUTSIDE any dialog root — the genuinely safe case (bypass #1's real boundary, corrected: the wrapper tag itself is only forbidden INSIDE a dialog subtree, same as the bare intrinsic tags always were)",
      `
      function C() {
        return (
          <div>
            <Input value={search} onChange={onChange} placeholder="Search..." />
            <ConfirmModal title="Delete?" onCancel={() => {}} onConfirm={() => {}} />
          </div>
        );
      }
      `,
    ],
    [
      "a renamed import of something OTHER than ConfirmModal — the alias map must not accidentally treat every renamed import as a dialog root",
      `
      import { Card as Box } from "./Card";
      function C() {
        return (
          <Box>
            <input value={name} onChange={onChange} />
          </Box>
        );
      }
      `,
    ],
    [
      "ConfirmModal's description attribute carrying plain JSX with no typed input (DeleteBlockModal.tsx's own real shape) — proves bypass #3's fix doesn't cry wolf on ordinary attribute JSX",
      `
      function C() {
        return (
          <ConfirmModal
            title="Delete Block"
            description={<>Are you sure you want to delete <strong>{block.display_name}</strong>?</>}
            onCancel={() => {}}
            onConfirm={() => {}}
          />
        );
      }
      `,
    ],
  ])("does not flag: %s", (_label, source) => {
    expect(findDialogInputViolations(source)).toEqual([]);
  });
});
