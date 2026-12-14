// Square initials avatar for a persona (an uploaded icon image when set,
// otherwise two-letter initials on an accent wash). Decision
// 2026-10-08: ONE accent colour for every persona (square, accent wash,
// initials in --color-accent-text) — the earlier five-colour name-hash
// rotation (including the non-token --color-debug) is retired; personas are
// told apart by their initials or icon. Light-theme contrast: --color-accent-text on a 16% gold wash over
// the surface it sits on stays >= 4.5:1 (see the web e2e contrast probe).

function initialsFor(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "?";
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}

interface Props {
  name: string;
  iconUrl?: string | null;
  size?: number;
  /**
   * Dims the avatar (the pinned/scoped
   * selection's "unavailable" rendering: the backing skill group has been
   * disabled or ungranted since the persona was selected, so it no longer
   * routes — see ConversationListItem.tsx). Default
   * false (full opacity), so every pre-existing caller is unaffected.
   */
  dim?: boolean;
}

export default function PersonaAvatar({ name, iconUrl, size = 22, dim = false }: Props) {
  const opacity = dim ? 0.4 : 1;

  if (iconUrl) {
    return (
      <img
        src={iconUrl}
        alt=""
        style={{
          width: size,
          height: size,
          objectFit: "cover",
          flexShrink: 0,
          opacity,
        }}
      />
    );
  }

  return (
    <span
      style={{
        width: size,
        height: size,
        // Opaque over --color-ink, not a translucent wash: the avatar sits on
        // washed rows (a selected conversation, an expanded persona card) and
        // a second wash under 7px initials measured 3.9:1 in dark.
        background: "color-mix(in srgb, var(--color-warm-authority) 16%, var(--color-ink))",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        fontSize: Math.max(7, Math.round(size * 0.38)),
        color: "var(--color-accent-text)",
        fontFamily: "var(--font-mono)",
        fontWeight: 500,
        flexShrink: 0,
        opacity,
      }}
    >
      {initialsFor(name)}
    </span>
  );
}
