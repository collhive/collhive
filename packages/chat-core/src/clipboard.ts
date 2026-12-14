/**
 * Copies text to the clipboard, using the Clipboard API when available.
 *
 * `navigator.clipboard` is another "secure context" browser API (see id.ts's
 * doc comment for the general shape of this problem) — it only exists on
 * `https://` or `localhost`. On CollHive's supported plain-HTTP deployment mode
 * (see DEPLOYMENT.md's "Internal / no public DNS" section), the browser is in
 * a non-secure context, so `navigator.clipboard` itself is `undefined` —
 * calling `.writeText` on it throws
 * `TypeError: Cannot read properties of undefined (reading 'writeText')`.
 *
 * Do not "simplify" this back to a bare `navigator.clipboard.writeText(...)`
 * call — the plain-HTTP deployment mode is a real, currently-supported
 * deployment target, not a hypothetical.
 *
 * Returns `true` on success, `false` if the Clipboard API is unavailable or
 * the copy itself failed (e.g. denied permission) — callers should treat a
 * `false` return as "did not copy" and avoid showing a false "Copied!"
 * confirmation, never let the rejection/throw propagate.
 */
export async function copyText(text: string): Promise<boolean> {
  // NOTE: call writeText as a METHOD on the clipboard object — do NOT extract
  // it into a local first (`const f = navigator.clipboard.writeText; f(text)`).
  // Like crypto.randomUUID (see id.ts), the Clipboard API's methods are bound
  // to their receiver, so a detached call throws `TypeError: Illegal
  // invocation` in browsers — i.e. it would break the ordinary HTTPS path,
  // which is exactly what this helper exists to preserve.
  const clipboard = (globalThis as { navigator?: { clipboard?: Clipboard } }).navigator?.clipboard;
  if (!clipboard) return false;
  try {
    await clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}
