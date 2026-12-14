"use client";

import { useRef } from "react";
import { Btn } from "./Btn";
import { useInlineFocusTrap } from "./useInlineFocusTrap";

/**
 * InlineEditorBand — the design's `.editorband` (the no-modal
 * patterns, per the maintainer's pattern rule,
 * 2026-09-08: a **guarded** setting — one with a server guard rail or a
 * session-ending consequence, e.g. changing a role or auth sources —
 * renders read-only with a **Change** control that opens exactly this
 * band in place, Save/Cancel, Escape cancels). The row above stays
 * visible; this band expands beneath it. `saveDisabled` is the "Save
 * disabled until changed" rule — callers
 * pass `!dirty`, mirroring `StickySaveBar`.
 *
 * **Focus management:** on mount,
 * focuses the first control inside (the field being edited); while open,
 * Tab/Shift+Tab wrap within the band instead of leaking to the rest of
 * the page; Escape calls `onCancel` — all via the shared
 * `useInlineFocusTrap` hook, the same one `InlineRevealBand`/
 * `InlinePanel` use. Returning focus to whatever opened this band (a
 * row's kebab) is the CALLER's job (see `rowMenuTriggerId`) — this
 * component only knows about its own inside.
 *
 * **`dirty`:** the SAME opt-in
 * Escape-becomes-a-no-op-once-dirty policy `InlinePanel` has — see that component's own doc for the full reasoning. Defaults
 * to `false`: every existing `InlineEditorBand` caller in this repo (a
 * single-select "guarded setting" band — Users' Change role, e.g.) is a
 * pick, not typed text, and Escape-cancels-always is right for exactly that shape; this stays
 * unused by them, available for a future caller that puts a real typed
 * field in this band instead of a select.
 */
export function InlineEditorBand({
  children,
  onCancel,
  onSave,
  saveDisabled = false,
  saving = false,
  dirty = false,
  wide = false,
  initialFocusSelector,
}: {
  /** The field control(s) being edited — sized to the design's 220px column. */
  children: React.ReactNode;
  onCancel: () => void;
  onSave: () => void;
  saveDisabled?: boolean;
  saving?: boolean;
  dirty?: boolean;
  /** A multi-field editor (the model editor's tabs): the content column is up to 640px, not the 220px of a single control. */
  wide?: boolean;
  /** The control that takes focus when the band opens (default: the first focusable one). */
  initialFocusSelector?: string;
}) {
  const containerRef = useRef<HTMLElement>(null);
  useInlineFocusTrap(
    containerRef,
    dirty ? undefined : onCancel,
    undefined,
    true,
    true,
    initialFocusSelector
  );

  return (
    // <section>, not a <div role="region"> (biome's own useSemanticElements finding
    // on the first version of this fix): a labelled <section> IS a
    // region landmark natively — no explicit role needed, and it's a
    // real HTML semantic element besides. Previously measured
    // role:null/aria-label:null altogether — a screen-reader user had
    // no signal this band exists as a distinct landmark at all.
    <section
      ref={containerRef}
      aria-label="Inline editor"
      className="flex items-end gap-2 px-4 py-3"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
        borderBottom: "1px solid var(--color-border-dark)",
      }}
    >
      <div style={wide ? { flex: "0 1 640px", minWidth: 0 } : { flex: "0 0 220px" }}>
        {children}
      </div>
      <span className="flex-1" />
      <div className="flex gap-2">
        <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          Cancel
        </Btn>
        <Btn variant="primary" size="sm" onClick={onSave} disabled={saveDisabled || saving}>
          {saving ? "Saving…" : "Save"}
        </Btn>
      </div>
    </section>
  );
}
