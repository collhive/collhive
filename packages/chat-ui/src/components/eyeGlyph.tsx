/**
 * eyeGlyph — the eye / eye-off glyph shared by both `PasswordInput`
 * siblings (the two components had
 * copy-pasted this verbatim — `jscpd` found it as their largest clone —
 * so a future edit to one could silently drift from the other).
 * Exported from `chat-ui` and imported directly by
 * `apps/admin/app/admin/_components/PasswordInput.tsx` (which already
 * depends on `@collhive/chat-ui` for `ConfirmModal`/`LoginScreen`, etc.)
 * rather than duplicated a second time.
 *
 * In this app's own stroke-icon convention
 * (the design's button-icon swatches:
 * `viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width=
 * "1.7" stroke-linecap="round" stroke-linejoin="round"`). Lowercase —
 * not a component, exempt from `lint:components` by construction (it
 * returns JSX but its name isn't PascalCase) — same as this repo's other
 * lowercase JSX-returning style/glyph helpers.
 */
export function eyeGlyph(visible: boolean) {
  const shared = {
    width: 16,
    height: 16,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.7,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
  };
  // `aria-hidden` is set as a literal JSX attribute, not via the `shared`
  // spread — biome's `noSvgWithoutTitle` a11y rule only recognises it
  // statically when it's directly visible on the element.
  if (visible) {
    return (
      <svg {...shared} aria-hidden="true">
        <path d="M17.94 17.94A10.94 10.94 0 0 1 12 20c-7 0-11-8-11-8a18.6 18.6 0 0 1 5.06-5.94" />
        <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19" />
        <path d="M14.12 14.12a3 3 0 1 1-4.24-4.24" />
        <line x1="1" y1="1" x2="23" y2="23" />
      </svg>
    );
  }
  return (
    <svg {...shared} aria-hidden="true">
      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8Z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
  );
}
