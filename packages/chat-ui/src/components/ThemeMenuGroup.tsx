import type { ThemeStore } from "@collhive/brand/theme";
import { useThemePreference } from "../hooks/useThemePreference";
import { THEME_SWITCH_OPTIONS } from "../themeOptions";

interface Props {
  store: ThemeStore;
}

/**
 * The settings menu's first group: "Theme" — System / Dark / Light. Same icons, order and labels as the admin portal's sidebar switch
 * (both read THEME_SWITCH_OPTIONS), but with menu semantics: each option is a
 * `menuitemradio` the parent SettingsMenu's arrow keys move through. Picking
 * one applies and persists it immediately and leaves the menu open, so the
 * employee sees the result before moving on. Followed by a separator (`<hr>`),
 * then the menu's own items.
 */
export default function ThemeMenuGroup({ store }: Props) {
  const { theme, setTheme } = useThemePreference(store);

  return (
    <>
      <fieldset
        aria-label="Theme"
        style={{ border: "none", margin: 0, minWidth: 0, padding: "0 12px 12px" }}
      >
        <div
          aria-hidden="true"
          style={{
            fontSize: 10,
            fontWeight: 600,
            letterSpacing: "0.08em",
            textTransform: "uppercase",
            color: "var(--color-text-secondary)",
            padding: "8px 0",
          }}
        >
          Theme
        </div>
        <div style={{ display: "flex", border: "1px solid var(--color-border-dark)" }}>
          {THEME_SWITCH_OPTIONS.map(({ value, label, icon: Icon }, index) => {
            const active = theme === value;
            return (
              <button
                key={value}
                type="button"
                role="menuitemradio"
                aria-checked={active}
                aria-label={label}
                title={label}
                data-theme-option={value}
                onClick={() => setTheme(value)}
                style={{
                  flex: 1,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  gap: 5,
                  height: 30,
                  padding: 0,
                  border: "none",
                  borderRight:
                    index < THEME_SWITCH_OPTIONS.length - 1
                      ? "1px solid var(--color-border-dark)"
                      : "none",
                  cursor: "pointer",
                  // --color-accent-text, never the accent fill, for a
                  // foreground icon — the admin switch's own rule.
                  color: active ? "var(--color-accent-text)" : "var(--color-text-secondary)",
                  background: active
                    ? "color-mix(in srgb, var(--color-warm-authority) 14%, transparent)"
                    : "transparent",
                }}
              >
                <Icon size={13} aria-hidden="true" />
                <span style={{ fontSize: 11 }}>{label}</span>
              </button>
            );
          })}
        </div>
      </fieldset>
      <hr
        style={{
          height: 1,
          margin: "0 0 4px",
          border: "none",
          background: "var(--color-border-dark)",
        }}
      />
    </>
  );
}
