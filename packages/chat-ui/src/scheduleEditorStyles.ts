import type { CSSProperties } from "react";

/**
 * The schedule editor sits in two surfaces with two token families: the chat
 * full-screen pages (`--color-text-*`, `.chat-field`) and the graph composer's
 * docked panel (`--color-composer-*`, shared with the admin blueprint
 * composer). Tokens only, square corners, both themes.
 */
export type ScheduleEditorTone = "chat" | "composer";

export interface ScheduleEditorStyles {
  label: CSSProperties;
  field: CSSProperties;
  fieldClass: string | undefined;
  hint: CSSProperties;
  error: CSSProperties;
  text: CSSProperties;
  chip: (pressed: boolean) => CSSProperties;
  shortcut: CSSProperties;
  previewBox: CSSProperties;
}

const FONT_CHAT = "inherit";

export function scheduleEditorStyles(tone: ScheduleEditorTone): ScheduleEditorStyles {
  const composer = tone === "composer";
  const text = composer ? "var(--color-composer-text)" : "var(--color-text-primary)";
  const dim = composer ? "var(--color-composer-text-dim-2)" : "var(--color-text-secondary)";
  const border = composer ? "var(--color-composer-border)" : "var(--color-border-dark)";
  const fieldBg = composer
    ? "var(--color-composer-field)"
    : "color-mix(in srgb, var(--color-text-primary) 4%, transparent)";
  const danger = composer ? "var(--color-composer-danger-text)" : "var(--color-error-on-elevated)";
  const selectedBg = composer ? "var(--color-composer-accent)" : "var(--color-warm-authority)";
  const selectedInk = composer ? "var(--color-composer-accent-ink)" : "var(--color-on-accent)";
  const fontSize = composer ? 12.5 : 13;

  return {
    label: composer
      ? {
          fontSize: 9,
          fontFamily: "var(--font-composer-mono)",
          fontWeight: 500,
          letterSpacing: "0.14em",
          color: "var(--color-composer-text-faint)",
          textTransform: "uppercase",
          display: "block",
          marginBottom: 4,
        }
      : {
          fontSize: 11,
          fontWeight: 600,
          letterSpacing: "0.06em",
          textTransform: "uppercase",
          color: dim,
          display: "block",
          marginBottom: 8,
        },
    field: composer
      ? {
          width: "100%",
          maxWidth: 480,
          boxSizing: "border-box",
          background: fieldBg,
          border: `1px solid ${border}`,
          borderRadius: 0,
          padding: "9px 11px",
          fontSize,
          color: text,
          fontFamily: "var(--font-composer-sans)",
        }
      : { width: "100%", maxWidth: 480 },
    fieldClass: composer ? undefined : "chat-field",
    hint: { fontSize: 11.5, lineHeight: 1.5, color: dim },
    error: { fontSize: 12, lineHeight: 1.5, color: danger },
    text: { fontSize, color: text, fontFamily: composer ? undefined : FONT_CHAT },
    chip: (pressed: boolean) => ({
      minWidth: 44,
      height: 30,
      padding: "0 10px",
      fontSize: 11.5,
      fontWeight: 600,
      fontFamily: "inherit",
      borderRadius: 0,
      cursor: "pointer",
      border: `1px solid ${pressed ? "transparent" : border}`,
      background: pressed ? selectedBg : "transparent",
      color: pressed ? selectedInk : text,
    }),
    shortcut: {
      height: 30,
      padding: "0 10px",
      fontSize: 11.5,
      fontFamily: "inherit",
      borderRadius: 0,
      cursor: "pointer",
      border: `1px solid ${border}`,
      background: "transparent",
      color: dim,
    },
    previewBox: {
      border: `1px solid ${border}`,
      padding: "10px 12px",
      display: "flex",
      flexDirection: "column",
      gap: 6,
      maxWidth: 480,
      color: text,
    },
  };
}
