"use client";

import { THEME_SWITCH_OPTIONS } from "@collhive/chat-ui";
import { THEMES } from "@/lib/theme";
import { useTheme } from "@/lib/useTheme";

interface ThemeSwitchProps {
  /** Mirrors the sidebar's own collapsed state — hidden when collapsed (no
   * room for a 3-way labelled control at the 48px icon-rail width; the
   * nav items above solve this by dropping their label text only, but a
   * segmented control has no single "current" icon to fall back to). */
  collapsed: boolean;
}

/**
 * System / Dark / Light theme switch. Lives in the sidebar
 * footer, next to the account/Sign out area — see AdminShell.tsx. Persists
 * to localStorage (lib/theme.ts's THEME_STORAGE_KEY) and applies
 * immediately; the options (icons, order, labels) are chat-ui's
 * THEME_SWITCH_OPTIONS, shared with the employee chat's settings-menu
 * group. The actual no-flash-on-reload behaviour comes from the
 * inline bootstrap script in the root layout, not from this component
 * (this only handles the *interactive* change, post-mount).
 */
export function ThemeSwitch({ collapsed }: ThemeSwitchProps) {
  const { theme, setTheme } = useTheme();

  if (collapsed) return null;

  return (
    // biome-ignore lint/a11y/useSemanticElements: a <fieldset> would render form-control chrome (border/legend) around a compact icon row — role="group" on a div is the correct ARIA-in-HTML pattern here, same as the nav groups above in AdminShell.tsx
    <div
      data-agent-id="theme-switch"
      role="group"
      aria-label="Theme"
      className="mb-2 flex overflow-hidden rounded-none border"
      style={{ borderColor: "var(--color-border-dark)" }}
    >
      {THEME_SWITCH_OPTIONS.map(({ value, label, icon: Icon }) => {
        const active = theme === value;
        return (
          <button
            key={value}
            type="button"
            data-agent-id={`theme-switch-${value}`}
            aria-pressed={active}
            aria-label={label}
            title={label}
            onClick={() => setTheme(value)}
            className="flex flex-1 items-center justify-center gap-1.5 py-1.5 text-[11px] font-medium transition-colors"
            style={{
              // --color-accent-text, never the accent FILL
              // (--color-warm-authority): the fill is for backgrounds/wash,
              // not literal foreground text/icon colour (see its own
              // comment in tokens.css). Byte-identical to the fill in dark
              // today (#c8ab6b, so this is a no-op change now), but in
              // light --color-accent-text is #6f5932 (5.40:1 on
              // --color-chrome) vs the fill's #c8ab6b (1.79:1) — the exact
              // substitution made everywhere
              // else. Fixed here, before the sidebar moves off --color-slate onto --color-chrome and would
              // otherwise turn this into a real light-theme regression.
              color: active ? "var(--color-accent-text)" : "var(--color-text-muted)",
              background: active
                ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
                : "transparent",
              borderRight:
                value !== THEMES[THEMES.length - 1] ? "1px solid var(--color-border-dark)" : "none",
            }}
          >
            <Icon size={13} className="shrink-0" />
          </button>
        );
      })}
    </div>
  );
}
