"use client";

const ITEMS = [
  { title: "Tools discovered automatically", sub: "From the server's own MCP manifest" },
  { title: "Appears in Skills once tools are attached", sub: "Nothing is granted to any role yet" },
  {
    title: "Set up authentication next",
    sub: "On the server's Edit panel, which opens after you register: Static API Key or OAuth 2.0",
  },
];

/**
 * The "After you register" card. The first two items follow the
 * original design; the third deliberately differs from
 * it: it replaces the design's "Auth stays changeable" item, because
 * authentication is no longer chosen at create time but on the server's
 * Edit panel, which opens right after registering.
 */
export function AfterRegisterCard() {
  return (
    <div
      className="rounded-none border p-5"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        borderColor: "var(--color-border-dark)",
      }}
    >
      <p
        className="mb-3 text-xs font-semibold uppercase tracking-wider"
        style={{ color: "var(--color-text-muted)" }}
      >
        After you register
      </p>
      <ul className="flex flex-col gap-3">
        {ITEMS.map((item) => (
          <li key={item.title}>
            <p className="text-sm" style={{ color: "var(--color-text-primary)" }}>
              {item.title}
            </p>
            <p className="mt-0.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
              {item.sub}
            </p>
          </li>
        ))}
      </ul>
    </div>
  );
}
