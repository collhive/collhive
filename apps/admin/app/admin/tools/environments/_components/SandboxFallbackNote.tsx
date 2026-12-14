"use client";

/** Marks an Overview field that shows the environment's current setting
 * because the running sandbox's own value is not known. */
export function SandboxFallbackNote() {
  return (
    <span className="ml-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
      environment's current setting
    </span>
  );
}
