"use client";

import { useId, useRef } from "react";
import { Btn } from "./Btn";
import { useInlineFocusTrap } from "./useInlineFocusTrap";

/**
 * InlinePanel — the design's `.inlinepanel`/`.iphead` (the no-modal
 * patterns): a row-attached panel that expands beneath a table row —
 * e.g. testing a tool operation, a spec diff — with its own Close at
 * the header's right. Never blocks the page underneath (no scrim, no
 * fixed positioning — a plain block that pushes the rows below it
 * down, same as `InlineEditorBand`/`InlineRevealBand`).
 *
 * **`<section>`/`aria-labelledby`**: a labelled `<section>` IS a region landmark natively —
 * no explicit `role` needed. Measured role:null/aria-label:null before
 * this fix — a screen-reader user had no signal this panel exists as a
 * distinct landmark. `aria-labelledby` (pointing at the already-visible
 * title span) rather than a second, duplicate `aria-label` string — this
 * file already has the title text on screen, no need to repeat it.
 *
 * **Focus management:** on mount,
 * focuses the first control inside `children` — NOT the header's own
 * `Close` button, even though `Close` renders first in DOM order (its
 * top-right layout puts it before the content) — via
 * `useInlineFocusTrap`'s `initialFocusRef`, pointed at the content
 * wrapper rather than the whole section. Tab/Shift+Tab wrap within the
 * WHOLE panel (header included, so Close stays reachable); Escape calls
 * `onClose`. Returning focus to whatever opened this panel (a row's
 * kebab, an Edit button) is the CALLER's job (see `rowMenuTriggerId`).
 *
 * **`contentReady`:** for a
 * panel whose `children` is a loading spinner at mount (its real data
 * hasn't arrived yet), pass `false` until it has — the initial-focus
 * step is skipped rather than falling back to `Close` (see
 * `useInlineFocusTrap`'s own doc on this param), then runs for real once
 * the caller flips it back to `true`. Defaults to `true`, so every
 * pre-existing caller (content ready synchronously at mount) is
 * unaffected. If the SAME `InlinePanel` JSX position can show two
 * genuinely different panels in sequence without unmounting (e.g. a
 * row's kebab menu opens a different action on the same row), give the
 * caller's own element a `key` that changes with the panel's identity —
 * `contentReady` alone does not help across that case; a `key` change is
 * what makes React actually remount this component and re-run the
 * mount-time effect from scratch.
 *
 * **`dirty` — Escape policy for a real form:** InlineEditorBand/InlinePanel keep
 * Escape->cancel for single-select bands, since nothing unrecoverable
 * is at stake there. Genuine multi-field forms now live inside `InlinePanel`
 * (NativeEditPanel, PersonaEditForm, ManualWrapperForm) — for those, an
 * accidental Escape mid-edit should NOT silently discard typed input the
 * way it did for a role picker. Pass `dirty={true}` once the caller's
 * own form has unsaved changes: Escape becomes a no-op (the SAME
 * `onEscapeRef.current?.()` call in `useInlineFocusTrap` already no-ops
 * on `undefined`, so this needs no change to the hook itself) and Close/
 * Cancel becomes the only way out, exactly like a real dialog's own
 * "confirm before discarding" instinct without adding a second confirm
 * dialog. Defaults to `false` — every pre-existing caller (a plain
 * single-select band, or a panel with nothing to lose) is unaffected.
 */
export function InlinePanel({
  title,
  onClose,
  children,
  contentReady = true,
  dirty = false,
  embedded = false,
}: {
  title: React.ReactNode;
  onClose: () => void;
  children: React.ReactNode;
  contentReady?: boolean;
  dirty?: boolean;
  /** Nested in another focus-trapped surface: Tab is not wrapped inside this panel, Escape still closes it. */
  embedded?: boolean;
}) {
  const titleId = useId();
  const containerRef = useRef<HTMLElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  useInlineFocusTrap(
    containerRef,
    dirty ? undefined : onClose,
    contentRef,
    contentReady,
    !embedded
  );

  return (
    <section
      ref={containerRef}
      aria-labelledby={titleId}
      className="p-4"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
        borderTop: "1px solid var(--color-border-dark)",
        borderBottom: "1px solid var(--color-border-dark)",
      }}
    >
      <div className="mb-3 flex items-center gap-2">
        <span
          id={titleId}
          className="text-xs font-semibold uppercase"
          style={{ letterSpacing: "0.04em", color: "var(--color-text-secondary)" }}
        >
          {title}
        </span>
        <span className="ml-auto">
          <Btn variant="ghost" size="sm" onClick={onClose}>
            Close
          </Btn>
        </span>
      </div>
      <div ref={contentRef}>{children}</div>
    </section>
  );
}
