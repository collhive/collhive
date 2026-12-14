module.exports = {
  theme: {
    extend: {
      colors: {
        ink: "var(--color-ink)",
        slate: "var(--color-slate)",
        stone: "var(--color-stone)",
        "warm-authority": "var(--color-warm-authority)",
        "sand-accent": "var(--color-sand-accent)",
        // Chrome/surface/elevated split + accent-text/on-accent (the merged palette) — see tokens.css for the full rationale.
        // Not consumed by any apps/admin component yet; exposed
        // here now so a component can adopt them without a second preset PR.
        chrome: "var(--color-chrome)",
        surface: "var(--color-surface)",
        "surface-elevated": "var(--color-surface-elevated)",
        "accent-text": "var(--color-accent-text)",
        "on-accent": "var(--color-on-accent)",
        "text-primary": "var(--color-text-primary)",
        "text-secondary": "var(--color-text-secondary)",
        "text-muted": "var(--color-text-muted)",
        success: "var(--color-success)",
        error: "var(--color-error)",
        warning: "var(--color-warning)",
        info: "var(--color-info)",
        "border-dark": "var(--color-border-dark)",
        "border-light": "var(--color-border-light)",
        "border-accent": "var(--color-border-accent)",
      },
      fontFamily: {
        display: ["Inter", "system-ui", "sans-serif"],
        body: ["Inter", "system-ui", "sans-serif"],
        mono: ["JetBrains Mono", "Fira Code", "monospace"],
      },
      fontSize: {
        xs: "var(--text-xs)",
        sm: "var(--text-sm)",
        base: "var(--text-base)",
        md: "var(--text-md)",
        lg: "var(--text-lg)",
        // Xl retired — see tokens.css's own
        // comment: it duplicated --text-2xl's 24px with no distinct
        // design-driven value; a future `text-xl` usage falls back to
        // Tailwind's own stock default (1.25rem/20px) instead.
        "2xl": "var(--text-2xl)",
        "3xl": "var(--text-3xl)",
      },
      borderRadius: {
        sm: "var(--radius-sm)",
        md: "var(--radius-md)",
        lg: "var(--radius-lg)",
        xl: "var(--radius-xl)",
        full: "var(--radius-full)",
      },
      boxShadow: {
        sm: "var(--shadow-sm)",
        md: "var(--shadow-md)",
        lg: "var(--shadow-lg)",
        accent: "var(--shadow-accent)",
      },
    },
  },
};
