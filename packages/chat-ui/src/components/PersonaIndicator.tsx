import type { Persona } from "@collhive/chat-core";
import { Sparkles } from "lucide-react";

export type { Persona };

interface Props {
  persona: Persona | null;
}

export default function PersonaIndicator({ persona }: Props) {
  if (!persona) return null;

  return (
    <div
      data-testid="persona-indicator"
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 8,
        padding: "2px 8px 2px 2px",
        background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
        border: "1px solid var(--color-border-accent)",
        maxWidth: "100%",
      }}
    >
      {persona.iconUrl ? (
        <img src={persona.iconUrl} alt="" style={{ width: 18, height: 18, objectFit: "cover" }} />
      ) : (
        <span
          style={{
            width: 18,
            height: 18,
            background: "color-mix(in srgb, var(--color-warm-authority) 16%, var(--color-ink))",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontSize: 9,
            color: "var(--color-accent-text)",
            fontFamily: "var(--font-mono)",
            flexShrink: 0,
          }}
        >
          <Sparkles size={9} aria-hidden="true" />
        </span>
      )}
      <span
        style={{
          fontSize: 11,
          color: "var(--color-accent-text)",
          fontFamily: "var(--font-mono)",
          letterSpacing: "0.04em",
          whiteSpace: "nowrap",
          overflow: "hidden",
          textOverflow: "ellipsis",
        }}
      >
        {persona.name}
      </span>
    </div>
  );
}
