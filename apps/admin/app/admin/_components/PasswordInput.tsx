"use client";

import { eyeGlyph } from "@collhive/chat-ui";
import { useState } from "react";
import { Field } from "./Field";
import { fieldControlStyle } from "./fieldControlStyle";

/**
 * PasswordInput — a password field with an inline show/hide toggle
 * ("in that screen when we do Set your password... can we
 * have an icon to show the password").
 *
 * Built on the same foundation as `Input.tsx` — `fieldControlStyle`
 * (sharp corners, tokens only, no literal colours/radii of its own) —
 * but deliberately does NOT require a visible `label` the way `Input`
 * does: its two real call sites (the setup page, the admin local-login
 * form) are placeholder-only forms that carry their accessible name via
 * `aria-label`, not a visible `Field` label above the input, and adding
 * one would be a bigger design change than "add a toggle" asks for.
 * Pass `label` when a visible label IS wanted and this renders through
 * `Field` exactly like `Input` does (same `error`/`helper`/
 * `aria-invalid`/`aria-describedby` wiring).
 *
 * **Not for the admin's secret-editing fields** (API keys, OAuth/static
 * client secrets — `NativeEditPanel.tsx`, `AuthConfigSection.tsx`, the
 * providers page's "Change API key" panel) — those already have their
 * own masked-dots/Change reveal pattern for a value the admin can't read
 * back, which is a different problem than "let me see what I just
 * typed"; left untouched.
 *
 * The toggle button is `type="button"` (so it can never submit the
 * surrounding form), disabled whenever the field itself is, and carries
 * `aria-label`/`aria-pressed` reflecting shown/hidden. Every other
 * native `<input>` prop — including `autoComplete` — passes straight
 * through via `...props`, unmodified, same as `Input`; the toggle only
 * ever flips this component's own `type` between `"password"`/`"text"`.
 * `spellCheck` defaults to `false` (a password is never a word a
 * spell-checker should flag) but a caller can still override it.
 *
 * **`error`'s border always wins over a call site's own `style.border`**:
 * the merge applies `...style` OVER the base
 * `fieldControlStyle`, then re-applies the error border/shadow last
 * when `error` is set, so a future call site that passes both `error`
 * and its own `style.border` can't silently lose the error state — no
 * real call site does both today, but this closes the trap rather than
 * just documenting it.
 *
 * `eyeGlyph` — the glyph itself — is imported from `@collhive/chat-ui`
 * (this app already depends on it for `ConfirmModal`/`LoginScreen`)
 * rather than duplicated, so the admin and chat-ui `PasswordInput`s
 * cannot drift on what they render.
 */
export function PasswordInput({
  label,
  id,
  error,
  helper,
  disabled,
  onFocus,
  onBlur,
  style,
  ...props
}: {
  label?: string;
  id: string;
  /** Error message — renders in `--color-error` and switches the input to its error border/shadow. Only applies when `label` is set. */
  error?: string;
  /** Helper copy below the input — hidden when `error` is set. Only applies when `label` is set. */
  helper?: string;
} & Omit<React.InputHTMLAttributes<HTMLInputElement>, "type">) {
  const [focused, setFocused] = useState(false);
  const [visible, setVisible] = useState(false);
  const [toggleFocused, setToggleFocused] = useState(false);
  const errorId = error ? `${id}-error` : undefined;
  // The helper line is the input's description while no error shows.
  const helperId = label && helper && !error ? `${id}-help` : undefined;
  const hasError = Boolean(error);

  const base = fieldControlStyle({ focused, error: hasError });
  const inputStyle = { ...base, ...style, paddingRight: 40 };
  if (hasError) {
    // Re-assert the error border/shadow last — a call site's own
    // `style.border`/`style.boxShadow` must never be able to hide the
    // error state.
    inputStyle.border = base.border;
    inputStyle.boxShadow = base.boxShadow;
  }

  const field = (
    <div style={{ position: "relative", width: "100%" }}>
      <input
        id={id}
        data-agent-id={id}
        type={visible ? "text" : "password"}
        disabled={disabled}
        spellCheck={false}
        aria-invalid={error ? true : undefined}
        aria-describedby={errorId ?? helperId}
        style={inputStyle}
        onFocus={(e) => {
          setFocused(true);
          onFocus?.(e);
        }}
        onBlur={(e) => {
          setFocused(false);
          onBlur?.(e);
        }}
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
          right: 6,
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
          outline: toggleFocused ? "2px solid var(--color-accent-text)" : "none",
          outlineOffset: 2,
        }}
      >
        {eyeGlyph(visible)}
      </button>
    </div>
  );

  if (!label) return field;

  return (
    <Field
      label={label}
      id={id}
      error={error}
      helper={helper}
      errorId={errorId}
      helperId={helperId}
    >
      {field}
    </Field>
  );
}
