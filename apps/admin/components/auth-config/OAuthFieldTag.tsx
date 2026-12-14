/**
 * A small read-only tag beside an OAuth field's label saying where its
 * stored value came from: "Discovered" (RFC 9728 / RFC 8414
 * discovery) or "Registered automatically" (RFC 7591 dynamic client
 * registration, for the Client ID).
 */
export function OAuthFieldTag({ text }: { text: string }) {
  return (
    <span
      className="rounded-none px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider"
      style={{
        background: "color-mix(in srgb, var(--color-accent-text) 10%, transparent)",
        color: "var(--color-accent-text)",
      }}
    >
      {text}
    </span>
  );
}
