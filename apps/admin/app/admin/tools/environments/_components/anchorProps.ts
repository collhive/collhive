/**
 * The ARIA props that make an input stand for a list-level error (one with
 * no input of its own — "use every parameter", a tool's schema, the package
 * or tool count): `aria-invalid`, so a refused save's focus step lands on
 * it, and `aria-describedby` naming its own error (`Input`'s `${id}-error`)
 * plus the list-level message. Empty when there is no such error, so
 * `Input` keeps its own wiring.
 */
export function anchorProps(
  id: string,
  ownError: string | undefined,
  anchorErrorId: string | undefined
): { "aria-invalid"?: true; "aria-describedby"?: string } {
  if (!anchorErrorId) return {};
  return {
    "aria-invalid": true,
    "aria-describedby": [ownError ? `${id}-error` : null, anchorErrorId].filter(Boolean).join(" "),
  };
}
