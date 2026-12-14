import { Btn } from "./Btn";

/**
 * StickySaveBar — the design's `.savebar`: a bottom-pinned Cancel/Save bar for "ordinary form
 * fields" pages (per the maintainer's pattern rule,
 * 2026-09-08: "Ordinary form fields … stay always-editable with the
 * sticky save bar" — as opposed to a guarded setting's inline editor).
 * Dirty-state aware: Save is disabled until `dirty`, and the "Unsaved
 * changes" note only shows then — the bar itself always renders (a page
 * built on it keeps its own layout stable rather than reflowing when the
 * bar appears/disappears).
 *
 * **`mode="create"` (additive — default `mode` stays
 * `"edit"`, unchanged from every existing caller's point of view):** a
 * create page has no PRIOR saved state to be dirty relative to, so
 * "disabled until dirty" doesn't apply — Save/Cancel are always
 * submittable (only `saving` disables them) and validation happens
 * inside the caller's own `onSave`, on click, exactly the contract the
 * three hand-rolled `.savebar`-styled bars this mode replaces
 * (`UserNewPageInner.tsx`/`RoleNewPageInner.tsx`/
 * `McpServerNewPageInner.tsx`) always had. `dirty` is ignored in this
 * mode. The aria-live `note` has no create-mode DEFAULT (there's nothing
 * true to say unless the caller gives one — unlike edit mode's "Unsaved
 * changes") — pass `note` explicitly for copy like "Nothing is created
 * until you press Create."
 *
 * **`onCancel`/`onSave` are optional (additive)** — omit either (or
 * both) to render a note-only bar with no buttons, e.g. the MCP "Add a
 * server" page: its three kind-specific forms (Native/Local/API Wrapper)
 * each carry their OWN Register/Cancel already, so the page-level bar
 * has nothing of its own to trigger and only ever surfaced the note.
 *
 * **`cancelAlwaysEnabled` (additive — default `false`, unchanged for every existing
 * caller):** edit mode's "disabled until dirty" is correct for a
 * REVERT-style Cancel (`system/page.tsx`, `models/page.tsx`,
 * `branding/page.tsx` — `onCancel` discards the in-memory draft; with
 * nothing changed there is genuinely nothing to revert) but wrong for a
 * NAVIGATE-AWAY Cancel (`BlockForm.tsx` -> `goToList()`,
 * `LocalServerEditPageInner.tsx` -> `router.push(...)`) — those two
 * Cancels are a plain "leave this page" action that has nothing to do
 * with dirty state, and disabling it on a clean page leaves a control
 * that looks broken on a page the admin opened and chose not to change.
 * Pass `cancelAlwaysEnabled` to opt a navigate-away Cancel out of the
 * dirty gate; it still respects `saving` (no navigating away mid-request).
 * `onSave`'s dirty gate is untouched either way — Save still requires an
 * actual edit.
 */
export function StickySaveBar({
  mode = "edit",
  dirty = false,
  onCancel,
  onSave,
  saving = false,
  saveLabel = "Save",
  savingLabel = "Saving…",
  cancelLabel = "Cancel",
  saveIcon,
  note,
  cancelAlwaysEnabled = false,
}: {
  mode?: "edit" | "create";
  dirty?: boolean;
  onCancel?: () => void;
  onSave?: () => void;
  saving?: boolean;
  saveLabel?: React.ReactNode;
  savingLabel?: React.ReactNode;
  cancelLabel?: React.ReactNode;
  /** Leading icon on the Save button (e.g. a checkmark on a create page's "Create user"). */
  saveIcon?: React.ReactNode;
  /**
   * Overrides the aria-live note text. Edit mode defaults to "Unsaved
   * changes" while `dirty`, empty otherwise, same as before this prop
   * existed; create mode has no default of its own.
   */
  note?: React.ReactNode;
  /** See this component's own doc, "cancelAlwaysEnabled" section. */
  cancelAlwaysEnabled?: boolean;
}) {
  const isCreate = mode === "create";
  const saveDisabled = (isCreate ? false : !dirty) || saving;
  const cancelDisabled = cancelAlwaysEnabled ? saving : saveDisabled;
  const liveText = note ?? (!isCreate && dirty ? "Unsaved changes" : "");
  return (
    // <section> (a native region landmark, no explicit role needed) +
    // aria-live:
    // measured role:null/aria-live:null on every inline primitive in
    // this file's own family — a screen-reader user got no signal at
    // all that dirty state changed or that this bar exists as a
    // distinct landmark.
    //
    // The aria-live span is now rendered UNCONDITIONALLY, with only its
    // TEXT toggled: a screen reader has
    // to already be tracking a live region at the moment its content
    // changes in order to announce it — a `{dirty && <span aria-live>…
    // </span>}` that mounts the element fresh once `dirty` flips true
    // is exactly the case that can go unannounced, since there was
    // nothing there a moment before for the AT to have started
    // watching.
    <section
      aria-label="Save bar"
      className="flex shrink-0 items-center justify-end gap-3 px-8 py-4"
      style={{
        borderTop: "1px solid var(--color-border-dark)",
        background: "var(--color-surface)",
      }}
    >
      <span
        aria-live="polite"
        className="mr-auto text-[11px]"
        style={{ color: "var(--color-text-muted)" }}
      >
        {liveText}
      </span>
      {onCancel && (
        <Btn variant="ghost" onClick={onCancel} disabled={cancelDisabled}>
          {cancelLabel}
        </Btn>
      )}
      {onSave && (
        <Btn variant="primary" onClick={onSave} disabled={saveDisabled} icon={saveIcon}>
          {saving ? savingLabel : saveLabel}
        </Btn>
      )}
    </section>
  );
}
