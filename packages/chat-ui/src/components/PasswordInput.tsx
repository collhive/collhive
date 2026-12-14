/**
 * PasswordInput — a password field with an inline show/hide toggle
 *matching the existing inline input style shared by
 * `LocalLoginForm.tsx` and the employee web app's `/setup/[token]` page
 * (rounded 8px corners, `--color-text-muted` border, `--color-ink`
 * background, `--color-text-primary` text) — this package carries no
 * sharp-corners rule the way `apps/admin` does, so the toggle is added
 * to the SAME visual language rather than the admin's `Input` primitive.
 *
 * The toggle button is `type="button"` (so it can never submit the
 * surrounding form) and carries `aria-label`/`aria-pressed` reflecting
 * shown/hidden; it's disabled whenever the field itself is (the input already respected `disabled`, the toggle
 * didn't). Every other native `<input>` prop — including
 * `autoComplete` — passes straight through via `...props`, unmodified;
 * the toggle only ever flips this component's own `type` between
 * `"password"`/`"text"`. `spellCheck` defaults to `false` (a password
 * value is never a word a spell-checker should flag or offer to
 * correct) but a caller can still override it via its own prop.
 */
import type { CSSProperties } from "react";
import { useState } from "react";
import { eyeGlyph } from "./eyeGlyph";

interface Props extends Omit<React.InputHTMLAttributes<HTMLInputElement>, "type"> {
  /** Base style for the `<input>` itself — merged with the toggle's own `paddingRight`. */
  style?: CSSProperties;
}

export default function PasswordInput({ style, disabled, ...props }: Props) {
  const [visible, setVisible] = useState(false);
  const [toggleFocused, setToggleFocused] = useState(false);

  return (
    <div style={{ position: "relative", width: "100%" }}>
      <input
        type={visible ? "text" : "password"}
        disabled={disabled}
        spellCheck={false}
        style={{ ...style, paddingRight: 40 }}
        {...props}
      />
      <button
        type="button"
        disabled={disabled}
        aria-label={visible ? "Hide password" : "Show password"}
        aria-pressed={visible}
        onClick={() => setVisible((v) => !v)}
        onFocus={() => setToggleFocused(true)}
        onBlur={() => setToggleFocused(false)}
        style={{
          position: "absolute",
          top: "50%",
          right: 8,
          transform: "translateY(-50%)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          width: 24,
          height: 24,
          padding: 0,
          background: "transparent",
          border: "none",
          appearance: "none",
          WebkitAppearance: "none",
          color: "var(--color-text-secondary)",
          cursor: disabled ? "not-allowed" : "pointer",
          opacity: disabled ? 0.4 : 1,
          outline: toggleFocused ? "2px solid var(--color-warm-authority)" : "none",
          outlineOffset: 2,
        }}
      >
        {eyeGlyph(visible)}
      </button>
    </div>
  );
}
