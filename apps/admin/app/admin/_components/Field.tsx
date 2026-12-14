import type React from "react";

/**
 * Field — a labelled form-field wrapper (8px gap): the label above
 * `children`, and an optional `helper` or `error` line
 * beneath them (the design's `.field .helper`/`.field .errortext`). `error` (a string) takes priority over `helper`
 * when both are given, same as the design's own error state replacing the
 * helper line rather than stacking both.
 *
 * **`aria-invalid`/`aria-describedby`:** the actual `aria-invalid`/`aria-describedby`
 * attributes live on the leaf `Input`/`Select`/`Textarea` components'
 * own `<input>`/`<select>`/`<textarea>` — `Field` only ever received
 * opaque `children` (see below), so it cannot reach into an arbitrary
 * child to set an attribute on it. What `Field` DOES own is the error
 * `<p>` those attributes point at: `errorId`, when given, becomes that
 * paragraph's `id` so a leaf component's own `aria-describedby={errorId}`
 * resolves to it. Every leaf component builds `errorId` as `` `${id}-error`
 * `` and passes it straight through to both places — see `Input.tsx`.
 *
 * **Label stays an explicit `text-[11px]`, not the `text-xs` utility**
 * — the design's `.field label`
 * is 11px, distinct from `.field .helper`/`.errortext`'s 12px —
 * `--text-xs` was fixed to 12px (`packages/brand/src/tokens.css`) to
 * match the LATTER pair (and 8 other sites across this change's new
 * primitives), which would have silently pushed this label from its
 * already-correct 11px to a now-wrong 12px had it stayed on the
 * utility. The helper/error lines below, by contrast, correctly ride
 * the now-fixed `text-xs` utility — no override needed there.
 *
 * **Backward compatible**: every earlier call site (`<Field label id>
 * <select .../></Field>`, e.g. `PlatformTab.tsx`/`ChatDataTab.tsx`/
 * `IdentitySsoTab.tsx`/`branding/page.tsx`) passes only `label`, `id` and
 * `children` — none needed a change. The border/focus/error styling the
 * design puts ON the input itself (`.field.focus input`/`.field.err
 * input`) lives on the leaf `Input`/`Select`/`Textarea` components' own
 * `error` prop, not here — `Field` only ever received arbitrary
 * `children`, so it cannot reach into an arbitrary child to restyle it.
 */
export function Field({
  label,
  id,
  children,
  helper,
  error,
  errorId,
  helperId,
  labelAccessory,
  labelFor,
}: {
  label: string;
  id: string;
  children: React.ReactNode;
  /** Helper copy below the field — hidden when `error` is set. */
  helper?: string;
  /** Error copy below the field, in `--color-error` — takes priority over `helper`. */
  error?: string;
  /** `id` for the rendered error `<p>` — a caller's own control points its `aria-describedby` at this. */
  errorId?: string;
  /** `id` for the rendered helper `<p>` — the control's `aria-describedby` target while no error shows. */
  helperId?: string;
  /** A small element beside the label (e.g. a "Discovered" tag); outside the `<label>`, so it never joins the control's name. */
  labelAccessory?: React.ReactNode;
  /**
   * What the label names. Defaults to `id`. `null` renders the
   * label as a plain `<span id="{id}-label">` for a group with no single
   * control to point at (e.g. a masked secret with its "Change" button) —
   * the group names itself with `aria-labelledby`.
   */
  labelFor?: string | null;
}) {
  const labelClass = "text-[11px] font-semibold uppercase tracking-wider";
  const labelStyle = { color: "var(--color-text-secondary)" };
  const labelEl =
    labelFor === null ? (
      <span id={`${id}-label`} className={labelClass} style={labelStyle}>
        {label}
      </span>
    ) : (
      <label className={labelClass} style={labelStyle} htmlFor={labelFor ?? id}>
        {label}
      </label>
    );
  return (
    <div className="flex flex-col gap-2">
      {labelAccessory ? (
        <div className="flex items-center gap-2">
          {labelEl}
          {labelAccessory}
        </div>
      ) : (
        labelEl
      )}
      {children}
      {error ? (
        <p id={errorId} className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      ) : (
        helper && (
          <p id={helperId} className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {helper}
          </p>
        )
      )}
    </div>
  );
}
